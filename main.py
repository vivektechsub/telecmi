"""
TeleCMI Agent Dashboard - FastAPI Backend
==========================================
Proxies REST calls to the TeleCMI CHUB API (https://doc.telecmi.com/chub/docs/get-started)
so that the agent id/password/app-secret never sit in browser JS, and stores
short-lived server-side state: agent session, current status (Available /
Dialer / Break), auto-answer preference and an in-memory call log fed by the
TeleCMI CDR webhook.

Actual call media (ringing/answer/hold/mute/hangup) is handled client side in
the browser via the PIOPIY WebRTC SDK (piopiyjs) — that part cannot go through
a Python backend because it is a live WebRTC/SIP session in the browser.

Run:
    pip install fastapi uvicorn httpx --break-system-packages
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

import time
from datetime import datetime, timezone
from typing import Optional, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

TELECMI_BASE = "https://rest.telecmi.com/v2"
SBC_LOGOUT_URL = "https://rest.connle.com/sbc/logout"

app = FastAPI(title="TeleCMI Agent Dashboard")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# In-memory state (swap for Redis/DB in production — this resets on restart)
# ---------------------------------------------------------------------------

SESSIONS: dict[str, dict] = {}          # token -> {agent_id, name, ...}
AGENT_STATE: dict[str, dict] = {}       # agent_id -> {status, auto_answer, status_since}
CALL_LOG: list[dict] = []               # rolling log fed by the CDR webhook
NOTES_LOG: dict[str, list[dict]] = {}   # from_number -> [ {msg, date, agent} ]

MAX_CALL_LOG = 200

StatusType = Literal["available", "dialer", "break"]


def _agent_bucket(agent_id: str) -> dict:
    if agent_id not in AGENT_STATE:
        AGENT_STATE[agent_id] = {
            "status": "available",
            "auto_answer": False,
            "status_since": time.time(),
        }
    return AGENT_STATE[agent_id]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    id: str
    password: str


class LogoutRequest(BaseModel):
    agent_id: str
    password: str
    domain: str = "sbcind.telecmi.com"


class StatusRequest(BaseModel):
    agent_id: str
    status: StatusType


class AutoAnswerRequest(BaseModel):
    agent_id: str
    enabled: bool


class NoteRequest(BaseModel):
    token: str
    name: str = "Unknown"
    from_number: int
    msg: str


class HistoryRequest(BaseModel):
    token: str
    type: int = 1          # 0 = missed, 1 = answered
    from_ts: Optional[int] = None
    to_ts: Optional[int] = None
    page: int = 1
    limit: int = 10


# ---------------------------------------------------------------------------
# Static frontend
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def index():
    return FileResponse("static/index.html")


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@app.post("/api/login")
async def login(payload: LoginRequest):
    """
    Exchanges agent id/password for a TeleCMI user token.
    https://rest.telecmi.com/v2/user/login
    """
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{TELECMI_BASE}/user/login", json=payload.model_dump())

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail="Invalid agent id or password")

    data = r.json()
    token = data.get("token")
    agent = data.get("agent", {})
    agent_id = agent.get("id", payload.id)

    SESSIONS[token] = {"agent_id": agent_id, "agent": agent, "logged_in_at": time.time()}
    _agent_bucket(agent_id)  # ensure a status bucket exists, defaults to "available"

    return {"token": token, "agent": agent}


@app.post("/api/logout")
async def logout(payload: LogoutRequest):
    """
    Cleanly ends the SBC session.
    https://rest.connle.com/sbc/logout
    """
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(SBC_LOGOUT_URL, json=payload.model_dump())

    AGENT_STATE.pop(payload.agent_id, None)
    return JSONResponse(status_code=r.status_code, content=r.json() if r.content else {})


# ---------------------------------------------------------------------------
# Agent status: Available / Dialer / Break + auto-answer toggle
#
# NOTE: TeleCMI's public REST API does not expose a "set agent status"
# endpoint (only "Get Break" for reporting on remaining break time). Live
# presence/ACD routing is managed inside the TeleCMI dashboard itself.
# These endpoints let *this* app track and display status for the agent's
# own UI, break-duration timestamps, and to gate auto-answer behaviour.
# ---------------------------------------------------------------------------

@app.post("/api/status")
def set_status(payload: StatusRequest):
    bucket = _agent_bucket(payload.agent_id)
    bucket["status"] = payload.status
    bucket["status_since"] = time.time()
    return {"agent_id": payload.agent_id, **bucket}


@app.get("/api/status/{agent_id}")
def get_status(agent_id: str):
    return {"agent_id": agent_id, **_agent_bucket(agent_id)}


@app.post("/api/auto-answer")
def set_auto_answer(payload: AutoAnswerRequest):
    bucket = _agent_bucket(payload.agent_id)
    bucket["auto_answer"] = payload.enabled
    return {"agent_id": payload.agent_id, **bucket}


@app.post("/api/break-remaining")
async def break_remaining(payload: dict):
    """
    Proxies TeleCMI's 'Get Break' endpoint: remaining break allowance today.
    https://rest.telecmi.com/v2/user_get_break
    """
    token = payload.get("token")
    if not token:
        raise HTTPException(400, "token is required")
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{TELECMI_BASE}/user_get_break", json={"token": token})
    return JSONResponse(status_code=r.status_code, content=r.json())


# ---------------------------------------------------------------------------
# Post-call notes
# ---------------------------------------------------------------------------

@app.post("/api/notes")
async def add_note(payload: NoteRequest):
    """
    https://rest.telecmi.com/v2/user/notes/add
    """
    body = {
        "token": payload.token,
        "name": payload.name,
        "from": payload.from_number,
        "date": int(time.time() * 1000),
        "msg": payload.msg,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{TELECMI_BASE}/user/notes/add", json=body)

    if r.status_code == 200:
        NOTES_LOG.setdefault(str(payload.from_number), []).append(
            {"msg": payload.msg, "date": body["date"], "agent": payload.name}
        )
    return JSONResponse(status_code=r.status_code, content=r.json())


@app.get("/api/notes/{from_number}")
def get_local_notes(from_number: str):
    """Locally cached notes for quick display (bypasses needing a fresh token)."""
    return {"from": from_number, "notes": NOTES_LOG.get(from_number, [])}


# ---------------------------------------------------------------------------
# Call history (server-proxied) — https://rest.telecmi.com/v2/user/in_cdr
# ---------------------------------------------------------------------------

@app.post("/api/history")
async def call_history(payload: HistoryRequest):
    now_ms = int(time.time() * 1000)
    body = {
        "type": payload.type,
        "token": payload.token,
        "from": payload.from_ts or (now_ms - 24 * 3600 * 1000),
        "to": payload.to_ts or now_ms,
        "page": payload.page,
        "limit": min(payload.limit, 10),
    }
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(f"{TELECMI_BASE}/user/in_cdr", json=body)
    return JSONResponse(status_code=r.status_code, content=r.json())


# ---------------------------------------------------------------------------
# Live call log fed by the TeleCMI CDR webhook
# Configure this URL (https://YOUR_DOMAIN/webhook/cdr) in the TeleCMI
# dashboard under Settings -> Webhooks so completed calls show up here.
# https://doc.telecmi.com/chub/docs/webhooks-overview
# ---------------------------------------------------------------------------

@app.post("/webhook/cdr")
async def telecmi_webhook(request: Request):
    cdr = await request.json()
    cdr["_received_at"] = datetime.now(timezone.utc).isoformat()
    CALL_LOG.insert(0, cdr)
    del CALL_LOG[MAX_CALL_LOG:]
    return {"status": "ok"}


@app.get("/api/call-log")
def call_log(limit: int = 25):
    return {"calls": CALL_LOG[:limit]}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)