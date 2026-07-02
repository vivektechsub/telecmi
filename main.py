"""
TeleCMI Agent Dashboard - FastAPI Backend
Handles: Agent login, status toggle, call events via webhook, notes management
"""

from fastapi import FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import httpx
import asyncio
import json
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="TeleCMI Agent Dashboard")

# Auto-create static folder if missing, then mount it
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Auto-download PIOPIY SDK on startup if missing ──────────────────────────
PIOPIY_SDK = STATIC_DIR / "piopiy.min.js"
PIOPIY_NPM_TARBALL = "https://registry.npmjs.org/piopiyjs/-/piopiyjs-0.15.0.tgz"

@app.on_event("startup")
async def download_sdk_if_missing():
    if PIOPIY_SDK.exists():
        return
    print("📦 Downloading PIOPIY SDK...")
    import tarfile, io
    async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
        try:
            resp = await client.get(PIOPIY_NPM_TARBALL)
            with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
                member = tar.getmember("package/dist/piopiy.min.js")
                f = tar.extractfile(member)
                PIOPIY_SDK.write_bytes(f.read())
            print(f"✅ PIOPIY SDK saved to {PIOPIY_SDK}")
        except Exception as e:
            print(f"⚠️  Could not download PIOPIY SDK: {e}")
            print("   Place piopiy.min.js manually in the 'static' folder.")

# ─── In-memory store (replace with DB in production) ─────────────────────────
session_store: dict = {}          # token → agent info
active_call_store: dict = {}      # token → current call details
notes_store: list = []            # all notes (keyed by call/number)
websocket_clients: list = []      # live WebSocket connections

TELECMI_BASE = "https://rest.telecmi.com/v2"

# ─── Pydantic Models ──────────────────────────────────────────────────────────
class LoginRequest(BaseModel):
    user_id: str
    password: str

class StatusToggleRequest(BaseModel):
    token: str
    status: str   # "available" | "dialer" | "break"

class AddNoteRequest(BaseModel):
    token: str
    name: str
    phone: str
    msg: str

class CallActionRequest(BaseModel):
    token: str
    action: str   # answer | reject | hangup | hold | unhold | mute | unmute

class ManualCallRequest(BaseModel):
    token: str
    to: str           # destination number with country code
    callerid: str = ""  # optional caller ID override
    region: str = "global"  # "india" | "global"

# ─── WebSocket broadcast helper ──────────────────────────────────────────────
async def broadcast(data: dict):
    dead = []
    for ws in websocket_clients:
        try:
            await ws.send_json(data)
        except Exception:
            dead.append(ws)
    for ws in dead:
        websocket_clients.remove(ws)

# ═══════════════════════════════════════════════════════════════════════════════
# AUTH ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════
@app.post("/api/login")
async def agent_login(req: LoginRequest):
    """Login agent and get user token from TeleCMI."""
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                f"{TELECMI_BASE}/user/login",
                json={"id": req.user_id, "password": req.password},
                timeout=10,
            )
            data = resp.json()
        except Exception as e:
            raise HTTPException(502, f"TeleCMI unreachable: {e}")

    if data.get("code") != 200:
        raise HTTPException(401, "Invalid credentials")

    token = data["token"]
    session_store[token] = {
        "token": token,
        "agent": data["agent"],
        "status": "dialer",           # dialer | break
        "logged_in_at": datetime.now(timezone.utc).isoformat(),
    }
    return {"success": True, "token": token, "agent": data["agent"]}


@app.post("/api/logout")
async def agent_logout(req: dict):
    token = req.get("token")
    session_store.pop(token, None)
    active_call_store.pop(token, None)
    return {"success": True}


@app.get("/api/session/{token}")
async def get_session(token: str):
    session = session_store.get(token)
    if not session:
        raise HTTPException(404, "Session not found")
    return session

# ═══════════════════════════════════════════════════════════════════════════════
# STATUS TOGGLE  (Available | Dialer | Break)
# NOTE: TeleCMI has NO REST API for setting agent status. The PIOPIY SDK login
# state is the only switch TeleCMI knows about. These labels are stored locally
# in our session and broadcast via WebSocket to keep all browser tabs in sync.
# ═══════════════════════════════════════════════════════════════════════════════
@app.post("/api/status")
async def set_agent_status(req: StatusToggleRequest):
    """Store status locally; broadcast to all WebSocket clients.
    TeleCMI has no REST API for agent status — PIOPIY SDK login/logout is the
    only on/off mechanism. We track the label here for UI sync purposes only.
    """
    session = session_store.get(req.token)
    if not session:
        raise HTTPException(401, "Not authenticated")

    if req.status not in ("available", "dialer", "break"):
        raise HTTPException(400, "status must be available | dialer | break")

    prev = session.get("status", "dialer")
    session["status"] = req.status
    session["status_changed_at"] = datetime.now(timezone.utc).isoformat()
    session_store[req.token] = session

    await broadcast({
        "event": "status_change",
        "status": req.status,
        "prev_status": prev,
        "agent": session["agent"],
    })
    return {"success": True, "status": req.status}


@app.get("/api/break/{token}")
async def get_break_info(token: str):
    """Fetch remaining break hours from TeleCMI."""
    if token not in session_store:
        raise HTTPException(401, "Not authenticated")

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                f"{TELECMI_BASE}/user_get_break",
                json={"token": token},
                timeout=10,
            )
            return resp.json()
        except Exception as e:
            raise HTTPException(502, f"TeleCMI error: {e}")

# ═══════════════════════════════════════════════════════════════════════════════
# WEBHOOK — TeleCMI sends CDR & Live Events here
# ═══════════════════════════════════════════════════════════════════════════════
@app.post("/webhook/cdr")
async def receive_cdr(request: Request):
    """Receive Call Detail Record from TeleCMI after call ends."""
    data = await request.json()
    data["received_at"] = datetime.now(timezone.utc).isoformat()
    await broadcast({"event": "cdr", "data": data})
    return JSONResponse({"status": "ok"})


@app.post("/webhook/live")
async def receive_live_event(request: Request):
    """Receive live call events (incoming, answered, hangup etc.) from TeleCMI."""
    data = await request.json()
    event_type = data.get("event") or data.get("status") or "unknown"

    # Store current call in memory keyed by agent extension
    agent_ext = str(data.get("agent_ext") or data.get("user_ext") or "")
    if agent_ext:
        if event_type in ("ended", "hangup", "missed"):
            active_call_store.pop(agent_ext, None)
        else:
            active_call_store[agent_ext] = {
                **data,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }

    await broadcast({"event": "live_event", "type": event_type, "data": data})
    return JSONResponse({"status": "ok"})


@app.get("/api/active-call/{token}")
async def get_active_call(token: str):
    """Return current live call info for logged-in agent."""
    session = session_store.get(token)
    if not session:
        raise HTTPException(401, "Not authenticated")

    ext = str(session["agent"].get("inet_no", ""))
    call = active_call_store.get(ext)
    return {"active_call": call}

# ═══════════════════════════════════════════════════════════════════════════════
# MANUAL CALL  (Click-to-Call via TeleCMI API)
# ═══════════════════════════════════════════════════════════════════════════════
@app.post("/api/call/manual")
async def place_manual_call(req: ManualCallRequest):
    """Place an outbound call using TeleCMI Click-to-Call API."""
    session = session_store.get(req.token)
    if not session:
        raise HTTPException(401, "Not authenticated")

    # Choose India or global endpoint
    endpoint = (
        f"{TELECMI_BASE}/ind/click2call"
        if req.region == "india"
        else f"{TELECMI_BASE}/click2call"
    )

    payload: dict = {"token": req.token, "to": int(req.to)}
    if req.callerid:
        payload["callerid"] = int(req.callerid)

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(endpoint, json=payload, timeout=15)
            data = resp.json()
        except Exception as e:
            raise HTTPException(502, f"TeleCMI error: {e}")

    if data.get("code") == 200:
        call_info = {
            "direction": "Outgoing",
            "number": req.to,
            "status": "Dialing",
            "request_id": data.get("request_id", ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        ext = str(session["agent"].get("inet_no", req.token))
        active_call_store[ext] = call_info
        await broadcast({"event": "manual_call_started", "data": call_info})

    return data


@app.get("/api/callerids/{token}")
async def get_caller_ids(token: str):
    """Fetch available caller IDs for this agent."""
    if token not in session_store:
        raise HTTPException(401, "Not authenticated")
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                f"{TELECMI_BASE}/get_callerid",
                json={"token": token},
                timeout=10,
            )
            return resp.json()
        except Exception as e:
            raise HTTPException(502, f"TeleCMI error: {e}")

# ═══════════════════════════════════════════════════════════════════════════════
# NOTES
# ═══════════════════════════════════════════════════════════════════════════════
@app.post("/api/notes/add")
async def add_note(req: AddNoteRequest):
    """Add a note for a contact via TeleCMI API."""
    session = session_store.get(req.token)
    if not session:
        raise HTTPException(401, "Not authenticated")

    ts = int(time.time() * 1000)   # UTC ms timestamp

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(
                f"{TELECMI_BASE}/user/notes/add",
                json={
                    "token": req.token,
                    "name": req.name,
                    "from": int(req.phone),
                    "date": ts,
                    "msg": req.msg,
                },
                timeout=10,
            )
            result = resp.json()
        except Exception as e:
            raise HTTPException(502, f"TeleCMI error: {e}")

    # Also cache locally for instant display
    local_note = {
        "id": ts,
        "name": req.name,
        "phone": req.phone,
        "msg": req.msg,
        "agent": session["agent"].get("name"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    notes_store.insert(0, local_note)

    await broadcast({"event": "new_note", "note": local_note})
    return {"success": True, "note": local_note, "telecmi": result}


@app.get("/api/notes")
async def get_notes():
    """Return all locally cached notes."""
    return {"notes": notes_store[:50]}   # last 50

# ═══════════════════════════════════════════════════════════════════════════════
# CALL HISTORY (from TeleCMI)
# ═══════════════════════════════════════════════════════════════════════════════
@app.get("/api/calls/incoming/{token}")
async def incoming_calls(token: str):
    if token not in session_store:
        raise HTTPException(401, "Not authenticated")
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{TELECMI_BASE}/user/incoming",
            json={"token": token},
            timeout=10,
        )
        return resp.json()


@app.get("/api/calls/outgoing/{token}")
async def outgoing_calls(token: str):
    if token not in session_store:
        raise HTTPException(401, "Not authenticated")
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{TELECMI_BASE}/user/outgoing",
            json={"token": token},
            timeout=10,
        )
        return resp.json()

# ═══════════════════════════════════════════════════════════════════════════════
# WEBSOCKET — Browser connects here for real-time push
# ═══════════════════════════════════════════════════════════════════════════════
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    websocket_clients.append(websocket)
    try:
        while True:
            await websocket.receive_text()   # keep alive
    except WebSocketDisconnect:
        if websocket in websocket_clients:
            websocket_clients.remove(websocket)

# ═══════════════════════════════════════════════════════════════════════════════
# FRONTEND — Serve the single-page UI
# ═══════════════════════════════════════════════════════════════════════════════
@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    html_path = BASE_DIR / "templates" / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)