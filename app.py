import hashlib
import os
import re
import sqlite3
import smtplib
import threading
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Tuple

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template_string, request

load_dotenv()

TARGET_URL = os.getenv(
    "TARGET_URL",
    "https://sede.administracionespublicas.gob.es/icpplus/index.html",
)
PROVINCE = "SALAMANCA"
COUNTRY = "SPAIN"
NATIONALITY = "MOROCCAN"
PROCEDURE = "POLICIA – TOMA DE HUELLAS (EXPEDICIÓN DE TARJETA)"

MIN_INTERVAL_SECONDS = 180
CHECK_INTERVAL_SECONDS = max(
    MIN_INTERVAL_SECONDS, int(os.getenv("CHECK_INTERVAL_SECONDS", "600"))
)

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
DEFAULT_NOTIFICATION_EMAIL = os.getenv(
    "NOTIFICATION_EMAIL", "elalaouifarouk794@gmail.com"
).strip()

DB_PATH = os.getenv("DB_PATH", "monitor.db")
FLASK_HOST = os.getenv("FLASK_HOST", "127.0.0.1")
FLASK_PORT = int(os.getenv("FLASK_PORT", "5000"))
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")

BLOCK_MARKERS = [
    "captcha",
    "recaptcha",
    "hcaptcha",
    "cloudflare",
    "access denied",
    "too many requests",
    "verificación",
    "cola",
    "robot",
]

NO_SLOT_MARKERS = [
    "en este momento no hay citas disponibles",
    "no hay citas disponibles",
    "no existen citas disponibles",
]


def utc_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monitor_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                status TEXT NOT NULL DEFAULT 'STOPPED',
                availability_state TEXT NOT NULL DEFAULT 'UNCHECKED',
                last_check TEXT,
                last_success_check TEXT,
                next_check TEXT,
                total_checks INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                last_email_status TEXT NOT NULL DEFAULT 'NOT_SENT',
                last_alert_hash TEXT,
                notification_email TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS monitor_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checked_at TEXT NOT NULL,
                classification TEXT NOT NULL,
                details TEXT NOT NULL,
                email_sent INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO monitor_state (
                id, status, availability_state, total_checks,
                last_email_status, notification_email, interval_seconds
            ) VALUES (1, 'STOPPED', 'UNCHECKED', 0, 'NOT_SENT', ?, ?)
            """,
            (DEFAULT_NOTIFICATION_EMAIL, CHECK_INTERVAL_SECONDS),
        )
        conn.commit()


def read_state() -> Dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM monitor_state WHERE id = 1").fetchone()
        return dict(row) if row else {}


def write_state(**kwargs: Any) -> None:
    if not kwargs:
        return
    cols = ", ".join(f"{k} = ?" for k in kwargs.keys())
    vals = list(kwargs.values()) + [1]
    with get_db() as conn:
        conn.execute(f"UPDATE monitor_state SET {cols} WHERE id = ?", vals)
        conn.commit()


def record_history(classification: str, details: str, email_sent: bool = False) -> None:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO monitor_history (checked_at, classification, details, email_sent)
            VALUES (?, ?, ?, ?)
            """,
            (utc_now_str(), classification, details, 1 if email_sent else 0),
        )
        conn.commit()


def read_history(limit: int = 100) -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, checked_at, classification, details, email_sent
            FROM monitor_history
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def send_email_alert(subject: str, body: str) -> Tuple[bool, str]:
    state = read_state()
    recipient = (state.get("notification_email") or DEFAULT_NOTIFICATION_EMAIL).strip()
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        return False, "SMTP_EMAIL or SMTP_PASSWORD not configured in environment."

    msg = MIMEMultipart()
    msg["From"] = SMTP_EMAIL
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.send_message(msg)
        return True, f"SENT to {recipient} at {utc_now_str()}"
    except Exception as exc:
        return False, f"FAILED: {exc}"


def send_appointment_email(details: str) -> Tuple[bool, str]:
    detected_at = utc_now_str()
    subject = "NEW TIE FINGERPRINT APPOINTMENT — SALAMANCA"
    body = (
        f"Province: Salamanca\n"
        f"Procedure: {PROCEDURE}\n"
        f"Public Appointment Info: {details}\n"
        f"Detection Timestamp: {detected_at}\n"
        f"Official Booking Link: {TARGET_URL}\n\n"
        f"Note: Read-only monitor. Complete booking manually on the official portal."
    )
    return send_email_alert(subject, body)


def perform_readonly_check() -> Dict[str, str]:
    headers = {
        "User-Agent": "SalamancaCitaMonitorAI/1.0 (ReadOnlyAvailabilityCheck)",
        "Accept-Language": "es-ES,es;q=0.9",
    }
    try:
        resp = requests.get(TARGET_URL, headers=headers, timeout=20, allow_redirects=True)
    except requests.RequestException as exc:
        return {
            "classification": "ERROR",
            "availability_state": "MONITORING_ERROR",
            "details": f"Network request failed: {exc}",
        }

    if resp.status_code in (401, 403, 429, 503):
        return {
            "classification": "VERIFICATION_REQUIRED",
            "availability_state": "WEBSITE_VERIFICATION_REQUIRED",
            "details": f"HTTP {resp.status_code} returned. Automated requests paused; verify manually at {TARGET_URL}.",
        }

    if resp.status_code >= 400:
        return {
            "classification": "ERROR",
            "availability_state": "MONITORING_ERROR",
            "details": f"HTTP {resp.status_code} received from official portal.",
        }

    text = re.sub(r"<[^>]+>", " ", resp.text)
    normalized = re.sub(r"\s+", " ", text).strip().lower()

    for marker in BLOCK_MARKERS:
        if marker in normalized:
            return {
                "classification": "VERIFICATION_REQUIRED",
                "availability_state": "WEBSITE_VERIFICATION_REQUIRED",
                "details": f"Security/queue marker detected ('{marker}'). Manual browser check required.",
            }

    if any(m in normalized for m in NO_SLOT_MARKERS):
        return {
            "classification": "NO_APPOINTMENTS",
            "availability_state": "NO_APPOINTMENTS_CONFIRMED",
            "details": "Portal text indicates no appointments currently available.",
        }

    excerpt = normalized[:260] if normalized else "Landing page responded without no-slot marker."
    return {
        "classification": "REAL_CHANGE_DETECTED",
        "availability_state": "REAL_APPOINTMENT_POSSIBLE",
        "details": f"Landing page reachable (HTTP {resp.status_code}); verify Salamanca Toma de Huellas manually. Excerpt: {excerpt}",
    }


class MonitorEngine:
    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> Tuple[bool, str]:
        with self._lock:
            if self.is_running():
                return False, "Monitoring is already RUNNING."
            self._stop_event.clear()
            write_state(status="RUNNING", last_error=None, next_check="Running immediate check...")
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            return True, "Monitoring started."

    def stop(self) -> Tuple[bool, str]:
        with self._lock:
            self._stop_event.set()
            write_state(status="STOPPED", next_check=None)
            return True, "Monitoring stopped."

    def run_once(self) -> Dict[str, Any]:
        checked_at = utc_now_str()
        state = read_state()
        total = int(state.get("total_checks") or 0) + 1

        result = perform_readonly_check()
        classification = result["classification"]
        availability_state = result["availability_state"]
        details = result["details"]

        email_sent = False
        email_status = state.get("last_email_status") or "NOT_SENT"
        last_alert_hash = state.get("last_alert_hash")
        last_error = None
        last_success_check = state.get("last_success_check")
        new_status = "RUNNING" if self.is_running() else "STOPPED"

        if classification == "VERIFICATION_REQUIRED":
            new_status = "PAUSED_VERIFICATION_REQUIRED"
            last_error = details
            self._stop_event.set()
            alert_body = (
                f"Province: Salamanca\n"
                f"Procedure: {PROCEDURE}\n"
                f"Status: Verification / manual check required\n"
                f"Details: {details}\n"
                f"Timestamp: {checked_at}\n"
                f"Official Portal: {TARGET_URL}"
            )
            ok, msg = send_email_alert(
                "ACTION REQUIRED: VERIFICATION NEEDED — SALAMANCA", alert_body
            )
            email_sent = ok
            email_status = msg
        elif classification == "ERROR":
            last_error = details
        else:
            last_success_check = checked_at
            if classification == "REAL_CHANGE_DETECTED":
                digest = hashlib.sha256(details.encode("utf-8")).hexdigest()
                if digest != last_alert_hash:
                    ok, msg = send_appointment_email(details)
                    email_sent = ok
                    email_status = msg
                    if ok:
                        last_alert_hash = digest
                else:
                    email_status = "DEDUPLICATED (already notified)"
            else:
                last_alert_hash = None

        write_state(
            status=new_status,
            availability_state=availability_state,
            last_check=checked_at,
            last_success_check=last_success_check,
            total_checks=total,
            last_error=last_error,
            last_email_status=email_status,
            last_alert_hash=last_alert_hash,
            next_check=None if new_status != "RUNNING" else state.get("next_check"),
        )
        record_history(classification, details, email_sent=email_sent)

        return {
            "classification": classification,
            "availability_state": availability_state,
            "details": details,
            "email_sent": email_sent,
        }

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.run_once()
            if self._stop_event.is_set():
                break
            state = read_state()
            interval = max(
                MIN_INTERVAL_SECONDS,
                int(state.get("interval_seconds") or CHECK_INTERVAL_SECONDS),
            )
            next_dt = datetime.now() + timedelta(seconds=interval)
            write_state(next_check=next_dt.strftime("%Y-%m-%d %H:%M:%S"))
            if self._stop_event.wait(interval):
                break


init_db()
engine = MonitorEngine()
app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY


@app.route("/")
def serve_index():
    here = os.path.dirname(os.path.abspath(__file__))
    index_path = os.path.join(here, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        return render_template_string(f.read())


@app.get("/api/status")
def api_status():
    state = read_state()
    return jsonify(
        {
            "state": state,
            "is_running": engine.is_running(),
            "target": {
                "country": COUNTRY,
                "province": PROVINCE,
                "city": PROVINCE,
                "nationality": NATIONALITY,
                "procedure": PROCEDURE,
                "official_url": TARGET_URL,
            },
        }
    )


@app.get("/api/history")
def api_history():
    limit = min(500, max(1, int(request.args.get("limit", 100))))
    return jsonify({"history": read_history(limit=limit)})


@app.post("/api/start")
def api_start():
    ok, message = engine.start()
    return jsonify({"ok": ok, "message": message, "is_running": engine.is_running()})


@app.post("/api/stop")
def api_stop():
    ok, message = engine.stop()
    return jsonify({"ok": ok, "message": message, "is_running": engine.is_running()})


@app.post("/api/check-now")
def api_check_now():
    res = engine.run_once()
    return jsonify({"ok": True, **res, "state": read_state()})


@app.post("/api/settings")
def api_settings():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("notification_email") or "").strip()
    interval = int(payload.get("interval_seconds") or CHECK_INTERVAL_SECONDS)
    if "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"ok": False, "message": "Invalid notification email."}), 400
    clamped = max(MIN_INTERVAL_SECONDS, interval)
    write_state(notification_email=email, interval_seconds=clamped)
    return jsonify(
        {
            "ok": True,
            "message": f"Saved (interval clamped to {clamped}s minimum).",
            "state": read_state(),
        }
    )


@app.post("/api/test-email")
def api_test_email():
    body = (
        f"Test notification from SALAMANCA CITA MONITOR AI.\n"
        f"Province: Salamanca\n"
        f"Procedure: {PROCEDURE}\n"
        f"Official Portal: {TARGET_URL}\n"
        f"Timestamp: {utc_now_str()}"
    )
    ok, msg = send_email_alert("TEST ALERT — SALAMANCA CITA MONITOR AI", body)
    write_state(last_email_status=msg)
    return jsonify({"ok": ok, "message": msg})


if __name__ == "__main__":
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=False)
