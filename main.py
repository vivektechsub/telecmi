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

import os
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Literal

import httpx
import gspread
from google.oauth2.service_account import Credentials
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

TELECMI_BASE = "https://rest.telecmi.com/v2"
SBC_LOGOUT_URL = "https://rest.connle.com/sbc/logout"

# ---------------------------------------------------------------------------
# Google Sheets config — two tabs in the same spreadsheet:
#   "Call Notes" -> one row per *saved note*   (Number, UserID, Agent Name, Call Duration, Call Type, Notes, Timestamp)
#   "Call_Logs"  -> one row per *every call*, written automatically the moment
#                   the call ends, no user action needed
#                   (Number, UserID, Agent Name, Call Duration, Call Type, Timestamp)
#
# Set these env vars before starting the app:
#   GOOGLE_SHEETS_CREDENTIALS_FILE  -> path to a service-account JSON key
#   GOOGLE_SHEET_ID                 -> the spreadsheet ID (from its URL)
#   GOOGLE_SHEET_TAB                -> notes tab name (default "Call Notes")
#   GOOGLE_CALL_LOG_TAB             -> auto call-log tab name (default "Call_Logs")
# The service account's email (inside the JSON file) must be shared on the
# sheet with Editor access, same as sharing it with any other person.
# ---------------------------------------------------------------------------
GOOGLE_SHEETS_CREDENTIALS_FILE = os.environ.get("GOOGLE_SHEETS_CREDENTIALS_FILE")
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID")
GOOGLE_SHEET_TAB = os.environ.get("GOOGLE_SHEET_TAB", "Call Notes")
GOOGLE_CALL_LOG_TAB = os.environ.get("GOOGLE_CALL_LOG_TAB", "Call_Logs")

_NOTES_HEADER = ["Number", "UserID", "Agent Name", "Call Duration", "Call Type", "Notes", "Timestamp"]
_CALL_LOG_HEADER = ["Number", "UserID", "Agent Name", "Call Duration", "Call Type", "Timestamp"]

_gs_client = None
_worksheet_cache: dict[str, "gspread.Worksheet"] = {}


def _get_gs_client():
    global _gs_client
    if _gs_client is not None:
        return _gs_client
    if not GOOGLE_SHEETS_CREDENTIALS_FILE or not GOOGLE_SHEET_ID:
        return None  # not configured yet — caller should treat this as "skip sheet write"
    creds = Credentials.from_service_account_file(
        GOOGLE_SHEETS_CREDENTIALS_FILE,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    _gs_client = gspread.authorize(creds)
    return _gs_client


def _get_or_create_worksheet(tab_name: str, header: list[str]):
    """Returns the cached gspread Worksheet for `tab_name`, creating the tab + header row on first use."""
    if tab_name in _worksheet_cache:
        return _worksheet_cache[tab_name]
    client = _get_gs_client()
    if client is None:
        return None
    sh = client.open_by_key(GOOGLE_SHEET_ID)
    try:
        ws = sh.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=1000, cols=len(header))
        ws.append_row(header)
    _worksheet_cache[tab_name] = ws
    return ws


IST = timezone(timedelta(hours=5, minutes=30))  # fixed offset — India has no DST, so no tzdata dependency needed


def _ist_timestamp() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"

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
            "forward_number": None,
            "forward_on": ["dialer", "break"],
            "forward_enabled": False,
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


class ForwardRequest(BaseModel):
    agent_id: str
    forward_number: str          # agent's real mobile, e.g. "919XXXXXXXXX"
    forward_on: list[StatusType] = ["dialer", "break"]   # which statuses trigger forwarding
    enabled: bool = True


CallType = Literal["connected", "not_connected"]


class NoteRequest(BaseModel):
    number: str                 # caller/callee number
    user_id: str                 # agent's TeleCMI login ID (e.g. "101_1111112")
    agent_name: str
    duration_seconds: int = 0
    call_type: CallType
    notes: str
    token: Optional[str] = None  # if provided, the note is also pushed into TeleCMI itself


class CallLogRequest(BaseModel):
    number: str
    user_id: str
    agent_name: str
    duration_seconds: int = 0
    call_type: CallType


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


@app.post("/api/forward")
def set_forward(payload: ForwardRequest):
    """Configure which real mobile number picks up calls, and during which statuses."""
    bucket = _agent_bucket(payload.agent_id)
    bucket["forward_number"] = payload.forward_number
    bucket["forward_on"] = payload.forward_on
    bucket["forward_enabled"] = payload.enabled
    return {"agent_id": payload.agent_id, **bucket}


@app.get("/api/forward/{agent_id}")
def get_forward(agent_id: str):
    bucket = _agent_bucket(agent_id)
    return {
        "agent_id": agent_id,
        "forward_number": bucket["forward_number"],
        "forward_on": bucket["forward_on"],
        "forward_enabled": bucket["forward_enabled"],
    }


# ---------------------------------------------------------------------------
# TeleCMI HTTP Call Flow webhook
#
# Wire this into TeleCMI's Call Flow builder: drag an "HTTP" block into the
# flow for the number/extension you want dynamically routed, and point it at
#   https://YOUR_DOMAIN/api/callflow?agent_id=101_1111112
# TeleCMI calls this URL (GET or POST) on every incoming call and expects a
# JSON routing decision back. https://doc.telecmi.com/chub/docs/http
#
# Logic: if the agent's current status is one of forward_on (default
# dialer/break) and forwarding is enabled with a number set, ring their real
# mobile via followme. Otherwise ring their WebRTC browser session as normal.
# ---------------------------------------------------------------------------

@app.api_route("/api/callflow", methods=["GET", "POST"])
async def call_flow(request: Request, agent_id: Optional[str] = None):
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
    else:
        body = dict(request.query_params)

    agent_id = agent_id or body.get("agent_id")
    if not agent_id:
        # Fall back to the only known agent if there's just one (single-agent setups)
        if len(AGENT_STATE) == 1:
            agent_id = next(iter(AGENT_STATE))
        else:
            return {"code": 400, "action": "hangup", "hangup": True}

    bucket = _agent_bucket(agent_id)
    should_forward = (
        bucket["forward_enabled"]
        and bucket["forward_number"]
        and bucket["status"] in bucket["forward_on"]
    )

    if should_forward:
        return {
            "code": 200,
            "loop": 1,
            "followme": True,
            "hangup": False,
            "timeout": 30,
            "result": [{"phone": bucket["forward_number"]}],
        }

    # Default: ring the agent's WebRTC browser session
    return {
        "code": 200,
        "loop": 1,
        "followme": False,
        "hangup": False,
        "timeout": 20,
        "result": [{"agent_id": agent_id}],
    }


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
    Appends one row per call to the Google Sheet:
    Number | UserID | Agent Name | Call Duration | Call Type | Notes | Timestamp

    If a TeleCMI `token` is also supplied, the note text is additionally
    pushed into TeleCMI's own notes (https://rest.telecmi.com/v2/user/notes/add) —
    that part is best-effort and never blocks the sheet write.
    """
    duration_str = _format_duration(payload.duration_seconds)
    call_type_label = "Connected" if payload.call_type == "connected" else "Not Connected"
    timestamp = _ist_timestamp()

    row = [
        payload.number,
        payload.user_id,
        payload.agent_name,
        duration_str,
        call_type_label,
        payload.notes,
        timestamp,
    ]

    sheet_saved = False
    sheet_error = None
    try:
        ws = _get_or_create_worksheet(GOOGLE_SHEET_TAB, _NOTES_HEADER)
        if ws is None:
            sheet_error = "Google Sheet not configured (set GOOGLE_SHEETS_CREDENTIALS_FILE and GOOGLE_SHEET_ID)"
        else:
            ws.append_row(row, value_input_option="USER_ENTERED")
            sheet_saved = True
    except Exception as e:
        sheet_error = str(e)

    telecmi_saved = None
    if payload.token:
        try:
            digits = int("".join(ch for ch in payload.number if ch.isdigit()) or 0)
            body = {
                "token": payload.token,
                "name": payload.agent_name,
                "from": digits,
                "date": int(time.time() * 1000),
                "msg": payload.notes,
            }
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.post(f"{TELECMI_BASE}/user/notes/add", json=body)
            telecmi_saved = r.status_code == 200
        except Exception:
            telecmi_saved = False

    NOTES_LOG.setdefault(payload.number, []).append(
        {"msg": payload.notes, "date": timestamp, "agent": payload.agent_name}
    )

    if not sheet_saved:
        raise HTTPException(status_code=502, detail=f"Could not write to Google Sheet: {sheet_error}")

    return {"sheet_saved": sheet_saved, "telecmi_saved": telecmi_saved, "row": row}


@app.get("/api/notes/{number}")
def get_local_notes(number: str):
    """Locally cached notes for quick display."""
    return {"number": number, "notes": NOTES_LOG.get(number, [])}


# ---------------------------------------------------------------------------
# Automatic call log -> "Call_Logs" tab
# Called by the frontend the instant a call ends (answered, missed, or
# rejected) — no note or agent action required. One row per call:
# Number | UserID | Agent Name | Call Duration | Call Type | Timestamp
# ---------------------------------------------------------------------------

@app.post("/api/log-call")
def log_call(payload: CallLogRequest):
    duration_str = _format_duration(payload.duration_seconds)
    call_type_label = "Connected" if payload.call_type == "connected" else "Not Connected"
    timestamp = _ist_timestamp()
    row = [payload.number, payload.user_id, payload.agent_name, duration_str, call_type_label, timestamp]

    try:
        ws = _get_or_create_worksheet(GOOGLE_CALL_LOG_TAB, _CALL_LOG_HEADER)
        if ws is None:
            raise HTTPException(
                status_code=502,
                detail="Google Sheet not configured (set GOOGLE_SHEETS_CREDENTIALS_FILE and GOOGLE_SHEET_ID)",
            )
        ws.append_row(row, value_input_option="USER_ENTERED")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not write to Call_Logs: {e}")

    return {"logged": True, "row": row}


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
    cdr["_received_at"] = _ist_timestamp()
    CALL_LOG.insert(0, cdr)
    del CALL_LOG[MAX_CALL_LOG:]
    return {"status": "ok"}


@app.get("/api/call-log")
def call_log(limit: int = 25):
    return {"calls": CALL_LOG[:limit]}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)