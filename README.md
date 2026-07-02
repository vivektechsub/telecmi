# TeleCMI Agent Dashboard

A full-stack FastAPI + WebRTC application for call centre agents.  
Built on the TeleCMI CHUB API and PIOPIY Browser SDK.

---

## Features

| Feature | How it works |
|---|---|
| **Agent login** | Authenticates via TeleCMI `/v2/user/login`, stores token |
| **WebRTC calling** | PIOPIY JS SDK — answer, reject, hangup, hold, mute, transfer |
| **Incoming call toast** | Real-time popup with Answer / Reject buttons |
| **Live call panel** | Caller number, direction, status, live timer |
| **Agent status toggle** | One-click Dialer ↔ Break, synced with TeleCMI |
| **Break time display** | Fetches remaining break via `/v2/user_get_break` |
| **Post-call notes** | Saved via `/v2/user/notes/add`, shown instantly |
| **Call history** | Incoming & outgoing logs from TeleCMI API |
| **Webhook receiver** | `/webhook/cdr` + `/webhook/live` for server-push events |
| **Real-time WebSocket** | All events broadcast to browser instantly |
| **Event log** | Colour-coded live stream of all SDK + API events |

---

## Project Structure

```
telecmi_agent/
├── main.py              # FastAPI backend (all API routes + WebSocket)
├── requirements.txt
├── templates/
│   └── index.html       # Full single-page UI (HTML + CSS + JS)
└── README.md
```

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Run the server

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

Open **http://localhost:8000** in your browser.

### 3. Configure TeleCMI webhooks

In your TeleCMI dashboard → Settings → Webhooks, add:

| Type | Method | URL |
|---|---|---|
| Call Report (CDR) | POST | `https://YOUR_DOMAIN/webhook/cdr` |
| Live Events | POST | `https://YOUR_DOMAIN/webhook/live` |

> For local development, use [ngrok](https://ngrok.com):
> ```bash
> ngrok http 8000
> ```
> Then use the ngrok HTTPS URL in TeleCMI dashboard.

---

## API Reference (your FastAPI endpoints)

### Auth
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/login` | Login agent, get token |
| POST | `/api/logout` | Logout agent |
| GET  | `/api/session/{token}` | Get current session |

### Status
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/status` | Toggle Dialer / Break |
| GET  | `/api/break/{token}` | Get remaining break time |

### Calls
| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/active-call/{token}` | Current live call |
| GET | `/api/calls/incoming/{token}` | Incoming call history |
| GET | `/api/calls/outgoing/{token}` | Outgoing call history |

### Notes
| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/notes/add` | Add a post-call note |
| GET  | `/api/notes` | Get recent notes |

### Webhooks (TeleCMI → your server)
| Method | Endpoint | Description |
|---|---|---|
| POST | `/webhook/cdr` | Receive Call Detail Record |
| POST | `/webhook/live` | Receive live call events |

### WebSocket
| Path | Description |
|---|---|
| `ws://localhost:8000/ws` | Real-time push to browser |

---

## Login Parameters

| Field | Description |
|---|---|
| Agent User ID | Your TeleCMI user ID (e.g. `103_1111112`) |
| Password | Your TeleCMI user password |
| SBC Region | Choose based on your geography (India: `sbcind.telecmi.com`) |

---

## How the real-time flow works

```
Browser (PIOPIY SDK)
    │
    │ WebRTC SIP events (answered, hangup, hold…)
    ▼
JS Event Handlers → UI updates instantly

TeleCMI Platform
    │
    │ HTTP POST (CDR / Live Events)
    ▼
FastAPI /webhook/cdr
FastAPI /webhook/live
    │
    │ broadcast()
    ▼
WebSocket → All connected browsers → UI updates
```

---

## Notes on Production

- Replace the in-memory `session_store`, `active_call_store`, `notes_store`  
  with a proper DB (Redis / PostgreSQL).
- Add HTTPS (required for WebRTC microphone access in browsers).
- Store your TeleCMI App ID and Secret in environment variables, not in code.
- The PIOPIY SDK token auth runs client-side; keep credentials out of logs.
