import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "smartdesk.db"
INDEX_PATH = BASE_DIR / "index.html"

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]

# Per-IP rate limiter (max 12 triage calls per 60s)
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 12
ip_request_log: dict[str, list[float]] = defaultdict(list)


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_and_seed_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_name TEXT NOT NULL,
                issue_text TEXT NOT NULL,
                diag_logs TEXT,
                fault_type TEXT NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL,
                assigned_team TEXT NOT NULL,
                bot_steps TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'TIER1_ACTIVE',
                escalation_note TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        count = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        if count == 0:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            seed_tickets = [
                (
                    "Chinedu Okafor (Audit)",
                    "Wi-Fi shows connected on my ThinkPad, but internal intranet pages and Outlook won't load.",
                    "IPv4 Address: 169.254.84.12 | Default Gateway: blank",
                    "Logical/Software",
                    "Network",
                    "Low",
                    "Network Admin",
                    json.dumps([
                        "Toggle Wi-Fi off for 10 seconds and reconnect to the corporate SSID.",
                        "Open Command Prompt and run 'ipconfig /release' followed by 'ipconfig /renew'.",
                        "Run 'ipconfig /flushdns' and reload the intranet page."
                    ]),
                    "AUTO_RESOLVED",
                    "Self-service completed; DHCP lease renewed and verified by user.",
                    now,
                ),
                (
                    "Amina Bello (Finance)",
                    "2nd Floor HP LaserJet network printer is jammed and displaying Fuser Error 50.2.",
                    None,
                    "Physical/Hardware",
                    "Hardware",
                    "High",
                    "Field Support",
                    json.dumps([
                        "Physical hardware fault detected — self-service bypassed.",
                        "Ticket dispatched directly to on-site Field Support technician."
                    ]),
                    "ESCALATED_IMMEDIATE",
                    "Immediate physical hardware dispatch triggered by AT1 triage filter.",
                    now,
                ),
                (
                    "Tunde Adeyemi (Operations)",
                    "Mapped Finance shared drive (\\\\fileserver\\finance) throws 'Access Denied' after password change.",
                    "System error 5 has occurred. Access is denied.",
                    "Logical/Software",
                    "Access",
                    "Medium",
                    "Desktop Support",
                    json.dumps([
                        "Lock and unlock your Windows session (Win + L) to refresh Kerberos credentials.",
                        "Open Windows Credential Manager and remove cached entries for 'fileserver'.",
                        "Disconnect and remap the network drive using your updated domain credentials."
                    ]),
                    "ESCALATED_L2",
                    "User attempted all 3 Tier-1 credential refresh steps; issue persists. Routed to Desktop Support.",
                    now,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO tickets (
                    user_name, issue_text, diag_logs, fault_type, category,
                    priority, assigned_team, bot_steps, status, escalation_note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_tickets,
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_and_seed_db()
    yield


app = FastAPI(
    title="SmartDesk AT1 — GLPI-Compatible Triage Engine",
    version="1.0.0",
    lifespan=lifespan,
)


class TriageRequest(BaseModel):
    user_name: str = Field(default="Guest Staff", max_length=60)
    issue_text: str = Field(..., min_length=5, max_length=600)
    diag_logs: Optional[str] = Field(default=None, max_length=1000)


class EscalateRequest(BaseModel):
    note: Optional[str] = Field(
        default="User attempted Tier-1 self-service checklist; issue persists.",
        max_length=400,
    )


def build_glpi_payload(row: sqlite3.Row) -> dict:
    """Formats internal ticket record into a GLPI REST API POST /apirest.php/Ticket payload."""
    status_map = {
        "TIER1_ACTIVE": 1,         # 1 = New / Incoming
        "ESCALATED_IMMEDIATE": 2,  # 2 = Processing (Assigned)
        "ESCALATED_L2": 2,         # 2 = Processing (Assigned)
        "AUTO_RESOLVED": 6,        # 6 = Closed (Deflected by Tier-1 Bot)
    }
    priority_map = {"Low": 2, "Medium": 3, "High": 4, "Critical": 5}
    category_id_map = {"Network": 101, "Hardware": 102, "Software": 103, "Access": 104}

    steps = json.loads(row["bot_steps"])
    content_lines = [
        f"Reporter: {row['user_name']}",
        f"Fault Classification: {row['fault_type']} | Assigned Queue: {row['assigned_team']}",
        f"Issue Summary: {row['issue_text']}",
    ]
    if row["diag_logs"]:
        content_lines.append(f"Attached CLI Diagnostics:\n{row['diag_logs']}")
    content_lines.append("Tier-1 Triage Log:\n- " + "\n- ".join(steps))
    if row["escalation_note"]:
        content_lines.append(f"Handover Note: {row['escalation_note']}")

    return {
        "endpoint": "POST /apirest.php/Ticket",
        "input": {
            "name": f"[AT1-{1000 + row['id']}] {row['category']} — {row['issue_text'][:65]}",
            "content": "\n\n".join(content_lines),
            "status": status_map.get(row["status"], 2),
            "type": 1,  # 1 = Incident
            "urgency": priority_map.get(row["priority"], 3),
            "priority": priority_map.get(row["priority"], 3),
            "itilcategories_id": category_id_map.get(row["category"], 103),
        },
    }


def serialize_ticket(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "ticket_code": f"AT1-{1000 + row['id']}",
        "user_name": row["user_name"],
        "issue_text": row["issue_text"],
        "diag_logs": row["diag_logs"],
        "fault_type": row["fault_type"],
        "category": row["category"],
        "priority": row["priority"],
        "assigned_team": row["assigned_team"],
        "bot_steps": json.loads(row["bot_steps"]),
        "status": row["status"],
        "escalation_note": row["escalation_note"],
        "created_at": row["created_at"],
        "glpi_payload": build_glpi_payload(row),
    }


def deterministic_fallback(issue_text: str) -> dict:
    """Offline/fallback classifier if API key is missing or unreachable."""
    lowered = issue_text.lower()
    physical_keywords = ["printer", "jam", "broken", "screen", "cable", "port", "battery", "keyboard", "power"]
    if any(word in lowered for word in physical_keywords):
        return {
            "fault_type": "Physical/Hardware",
            "category": "Hardware",
            "priority": "High",
            "assigned_team": "Field Support",
            "steps": [
                "Physical hardware fault detected — self-service bypassed.",
                "Ticket routed immediately to on-site Field Support technician."
            ],
        }
    return {
        "fault_type": "Logical/Software",
        "category": "Network" if any(w in lowered for w in ["wifi", "internet", "network", "dns", "vpn"]) else "Software",
        "priority": "Medium",
        "assigned_team": "Network Admin" if "wifi" in lowered or "network" in lowered else "Desktop Support",
        "steps": [
            "Save open work and restart the affected application or network adapter.",
            "Verify your corporate network connection and sign-in session.",
            "If the error persists, click 'Still Not Working — Send to IT Specialist' to forward diagnostics."
        ],
    }


def run_ai_triage(issue_text: str, diag_logs: Optional[str]) -> dict:
    if not GROQ_API_KEY:
        return deterministic_fallback(issue_text)

    system_prompt = (
        "You are SmartDesk AT1, a Tier-1 Enterprise IT Help Desk Triage Engine modeled on GLPI workflows. "
        "Analyze the employee's IT issue (and optional CLI diagnostic output) and return ONLY valid JSON with these exact keys:\n"
        "- 'fault_type': either 'Physical/Hardware' (for broken hardware, jammed printers, damaged cables/ports, power failures) "
        "or 'Logical/Software' (for OS settings, Wi-Fi/DNS glitches, software crashes, access/permissions).\n"
        "- 'category': one of 'Network', 'Hardware', 'Software', or 'Access'.\n"
        "- 'priority': one of 'Low', 'Medium', 'High', or 'Critical'.\n"
        "- 'assigned_team': one of 'Field Support' (for Physical/Hardware), 'Network Admin' (for Network/VPN/DNS), "
        "or 'Desktop Support' (for Software/OS/Access).\n"
        "- 'steps': if fault_type is 'Physical/Hardware', return an array of 2 brief notices explaining that self-service "
        "was bypassed for physical technician dispatch. Otherwise, return an array of exactly 3 clear, safe, actionable "
        "self-troubleshooting steps the employee can perform on their laptop."
    )

    user_message = f"Issue: {issue_text}"
    if diag_logs:
        user_message += f"\n\nAttached CLI Diagnostics:\n{diag_logs}"

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    for model in GROQ_MODELS:
        try:
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
                "max_tokens": 450,
            }
            resp = requests.post(GROQ_URL, headers=headers, json=payload, timeout=15)
            if resp.status_code == 200:
                raw_content = resp.json()["choices"][0]["message"]["content"]
                parsed = json.loads(raw_content)

                fault_type = (
                    "Physical/Hardware"
                    if "physical" in str(parsed.get("fault_type", "")).lower()
                    else "Logical/Software"
                )
                category = parsed.get("category", "Software")
                if category not in {"Network", "Hardware", "Software", "Access"}:
                    category = "Hardware" if fault_type == "Physical/Hardware" else "Software"

                priority = parsed.get("priority", "Medium")
                if priority not in {"Low", "Medium", "High", "Critical"}:
                    priority = "Medium"

                assigned_team = parsed.get("assigned_team", "Desktop Support")
                if assigned_team not in {"Field Support", "Network Admin", "Desktop Support"}:
                    assigned_team = "Field Support" if fault_type == "Physical/Hardware" else "Desktop Support"

                steps = parsed.get("steps", [])
                if not isinstance(steps, list) or not steps:
                    return deterministic_fallback(issue_text)

                return {
                    "fault_type": fault_type,
                    "category": category,
                    "priority": priority,
                    "assigned_team": assigned_team,
                    "steps": [str(s) for s in steps[:3]],
                }
        except Exception:
            continue

    return deterministic_fallback(issue_text)


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(client_ip: str) -> None:
    now = time.time()
    recent = [t for t in ip_request_log[client_ip] if now - t < RATE_LIMIT_WINDOW]
    if len(recent) >= RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail="Rate limit reached (12 triage requests/minute). Please wait a moment and try again.",
        )
    recent.append(now)
    ip_request_log[client_ip] = recent


@app.get("/", include_in_schema=False)
def serve_home():
    if INDEX_PATH.exists():
        return FileResponse(INDEX_PATH)
    return RedirectResponse(url="/docs")


@app.get("/api/health")
def health_check():
    return {
        "status": "online",
        "triage_engine": "active" if GROQ_API_KEY else "rule_fallback",
    }


@app.post("/api/triage")
def create_and_triage_ticket(payload: TriageRequest, request: Request):
    enforce_rate_limit(get_client_ip(request))

    triage = run_ai_triage(payload.issue_text.strip(), payload.diag_logs)
    is_physical = triage["fault_type"] == "Physical/Hardware"

    status = "ESCALATED_IMMEDIATE" if is_physical else "TIER1_ACTIVE"
    escalation_note = (
        "Immediate physical hardware dispatch triggered by AT1 triage filter."
        if is_physical
        else None
    )
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO tickets (
                user_name, issue_text, diag_logs, fault_type, category,
                priority, assigned_team, bot_steps, status, escalation_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.user_name.strip() or "Guest Staff",
                payload.issue_text.strip(),
                payload.diag_logs.strip() if payload.diag_logs else None,
                triage["fault_type"],
                triage["category"],
                triage["priority"],
                triage["assigned_team"],
                json.dumps(triage["steps"]),
                status,
                escalation_note,
                created_at,
            ),
        )
        new_id = cur.lastrowid
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (new_id,)).fetchone()

    return serialize_ticket(row)


@app.post("/api/tickets/{ticket_id}/resolve")
def resolve_ticket(ticket_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        conn.execute(
            """
            UPDATE tickets
            SET status = 'AUTO_RESOLVED',
                escalation_note = 'Self-service completed and verified by user; auto-logged as closed.'
            WHERE id = ?
            """,
            (ticket_id,),
        )
        updated = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    return serialize_ticket(updated)


@app.post("/api/tickets/{ticket_id}/escalate")
def escalate_ticket(ticket_id: int, payload: EscalateRequest):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Ticket not found.")
        note = (payload.note or "").strip() or "User attempted Tier-1 checklist; escalated to specialist."
        conn.execute(
            "UPDATE tickets SET status = 'ESCALATED_L2', escalation_note = ? WHERE id = ?",
            (note, ticket_id),
        )
        updated = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    return serialize_ticket(updated)


@app.get("/api/tickets")
def list_tickets():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tickets ORDER BY id DESC").fetchall()

    tickets = [serialize_ticket(r) for r in rows]
    auto_resolved = [t for t in tickets if t["status"] == "AUTO_RESOLVED"]
    escalated = [t for t in tickets if t["status"] in {"ESCALATED_IMMEDIATE", "ESCALATED_L2"}]
    active_triage = [t for t in tickets if t["status"] == "TIER1_ACTIVE"]

    total_closed_or_escalated = len(auto_resolved) + len(escalated)
    deflection_rate = (
        round((len(auto_resolved) / total_closed_or_escalated) * 100)
        if total_closed_or_escalated > 0
        else 0
    )

    return {
        "metrics": {
            "total_tickets": len(tickets),
            "auto_resolved_count": len(auto_resolved),
            "escalated_count": len(escalated),
            "active_triage_count": len(active_triage),
            "deflection_rate_pct": deflection_rate,
        },
        "escalated_queue": escalated,
        "auto_resolved_log": auto_resolved,
        "all_tickets": tickets,
    }