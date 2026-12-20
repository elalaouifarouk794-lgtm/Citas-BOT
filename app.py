"""Salamanca Cita Monitor AI - local TIE fingerprint appointment assistant.
Runs a VISIBLE browser so you solve CAPTCHAs yourself. It never bypasses CAPTCHA,
queues or authentication, and never submits the final step without your approval.
The NIE is kept in memory only: never stored on disk, never logged, never sent anywhere."""
import os, queue, smtplib, sqlite3, threading, time
from datetime import datetime
from email.message import EmailMessage
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory

load_dotenv()
BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "cita.db")
URL = "https://sede.administracionespublicas.gob.es/icpplus/index.html"
PROVINCE = "Salamanca"
PROCEDURE_KEY = "TOMA DE HUELLAS"
NOTIFY = os.getenv("NOTIFY_EMAIL", "elalaouifarouk794@gmail.com")
INTERVAL = max(5, int(os.getenv("CHECK_INTERVAL_MIN", "10"))) * 60

app = Flask(__name__)
lock = threading.Lock()
tasks: "queue.Queue[str]" = queue.Queue()
state = {"bot": "OFFLINE", "availability": "UNKNOWN", "last_check": None, "booking": "IDLE",
         "email": "NOT SENT", "monitoring": False, "message": "", "summary": None}
secret = {"nie": None}          # memory only
confirm_flag = threading.Event()
ctx = {"page": None}


# ---------- database ----------
def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS profile(id INTEGER PRIMARY KEY CHECK(id=1), name TEXT, nationality TEXT, province TEXT, status TEXT, procedure TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, ts TEXT, availability TEXT, booking TEXT, reference TEXT, detail TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, ok INTEGER)")

def log_history(availability, booking, ref="", detail=""):
    with db() as c:
        c.execute("INSERT INTO history(ts,availability,booking,reference,detail) VALUES(?,?,?,?,?)",
                  (datetime.now().isoformat(timespec="seconds"), availability, booking, ref, detail))

def get_profile():
    with db() as c:
        r = c.execute("SELECT * FROM profile WHERE id=1").fetchone()
    return dict(r) if r else None


# ---------- email ----------
def notify(kind, subject, body):
    ok = 0
    try:
        msg = EmailMessage(); msg["Subject"] = f"[Cita Monitor] {subject}"
        msg["From"] = os.environ["SMTP_USER"]; msg["To"] = NOTIFY; msg.set_content(body)
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587")), timeout=20) as s:
            s.starttls(); s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"]); s.send_message(msg)
        ok = 1
    except Exception as e:  # never log personal data
        state["message"] = f"Email failed: {type(e).__name__}"
    state["email"] = "SENT" if ok else "FAILED"
    with db() as c:
        c.execute("INSERT INTO notifications(ts,kind,ok) VALUES(?,?,?)", (datetime.now().isoformat(timespec="seconds"), kind, ok))


# ---------- browser automation (one worker thread owns Playwright) ----------
def page_text(p):
    try: return p.inner_text("body").lower()
    except Exception: return ""

def try_click(p, sel):
    try: p.click(sel, timeout=4000); p.wait_for_load_state("domcontentloaded"); return True
    except Exception: return False

def navigate(p, fill):
    """Open official site and walk to the availability screen. Returns 'ok' or a pause reason."""
    p.goto(URL); p.wait_for_load_state("domcontentloaded")
    try:
        p.select_option("#form", label=PROVINCE, timeout=5000)
        try_click(p, "#btnAceptar")
        opts = p.eval_on_selector_all("select[name='tramiteGrupo[0]'] option", "e=>e.map(o=>o.textContent)")
        match = next((o for o in opts if PROCEDURE_KEY in o.upper()), None)
        if not match: return "manual: procedure not found in list - select it yourself in the browser"
        p.select_option("select[name='tramiteGrupo[0]']", label=match.strip())
        try_click(p, "#btnAceptar"); try_click(p, "#btnEntrar")
        if fill:
            prof, nie = get_profile(), secret["nie"]
            if not (prof and nie): return "manual: save your profile and enter your NIE first"
            p.fill("#txtIdCitado", nie); p.fill("#txtDesCitado", prof["name"])
            try: p.select_option("#txtPaisNac", label=prof["nationality"].upper())
            except Exception: pass
        return "ok"
    except Exception as e:
        return f"manual: could not drive the form ({type(e).__name__}) - continue in the browser window"

def needs_human(t):
    return any(k in t for k in ("captcha", "código de seguridad", "codigo de seguridad", "i'm not a robot", "no soy un robot"))

def do_check(p, fill=True):
    res = navigate(p, fill)
    if res != "ok": return "MANUAL", res
    if not try_click(p, "#btnEnviar"): pass
    t = page_text(p)
    if needs_human(t): return "MANUAL", "Verification required - solve it in the browser window, then press Check again"
    try_click(p, "#btnEnviar")
    t = page_text(p)
    if needs_human(t): return "MANUAL", "Verification required - solve it in the browser window"
    if "no hay citas disponibles" in t: return "UNAVAILABLE", "No appointments right now"
    if "seleccione la oficina" in t or p.query_selector("#idSede"): return "AVAILABLE", "Offices with availability are listed"
    return "UNKNOWN", "Unrecognised page - review it in the browser window"

def read_summary(p):
    office = ""
    try: office = p.eval_on_selector("#idSede option:checked", "e=>e.textContent").strip()
    except Exception: pass
    return {"province": PROVINCE, "office": office or "see browser window", "procedure": "POLICIA - TOMA DE HUELLAS (EXPEDICION DE TARJETA)"}

def worker():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = None
        while True:
            task = tasks.get()
            try:
                if browser is None:
                    browser = pw.chromium.launch(headless=False)   # visible on purpose
                    ctx["page"] = browser.new_page(); state["bot"] = "ONLINE"
                p = ctx["page"]
                if p.is_closed(): ctx["page"] = p = browser.new_page()
                if task in ("check", "assist"):
                    state["booking"] = "CHECKING"
                    av, msg = do_check(p, fill=(task == "assist"))
                    prev = state["availability"]
                    state.update(availability=av, message=msg, last_check=datetime.now().strftime("%H:%M:%S"))
                    log_history(av, "MANUAL VERIFICATION" if av == "MANUAL" else "CHECKED", detail=msg)
                    if av == "AVAILABLE":
                        state["booking"] = "AWAITING REVIEW"; state["summary"] = read_summary(p)
                        if prev != "AVAILABLE": notify("availability", "Appointment availability detected", "Availability was detected for Salamanca fingerprints. Open the dashboard to review.")
                    elif av == "MANUAL":
                        state["booking"] = "MANUAL VERIFICATION"; notify("manual", "Manual verification required", msg)
                    else: state["booking"] = "IDLE"
                elif task == "confirm":
                    if not confirm_flag.is_set(): continue
                    confirm_flag.clear()
                    for sel in ("#btnConfirmar", "#btnGrabar", "text=Confirmar"): 
                        if try_click(p, sel): break
                    t = page_text(p)
                    if any(k in t for k in ("justificante", "código de verificación", "codigo de verificacion", "cita confirmada")):
                        ref = ""
                        try: ref = p.eval_on_selector("#codigo, .codCita, #justificanteCita", "e=>e.textContent").strip()
                        except Exception: pass
                        prof = get_profile() or {}
                        state["booking"] = "CONFIRMED"; log_history("AVAILABLE", "CONFIRMED", ref, "Official confirmation page received")
                        notify("success", "Appointment confirmed",
                               f"Applicant: {prof.get('name')}\nProvince: {PROVINCE}\nConfirmation text (official page):\n{p.inner_text('body')[:1500]}\nReference: {ref or 'see official page / PDF'}")
                    else:
                        state["booking"] = "UNVERIFIED"; state["message"] = "No official confirmation detected. Check the browser window; no success email sent."
                        log_history("AVAILABLE", "UNVERIFIED", detail="No official confirmation found"); notify("error", "Booking not confirmed", state["message"])
            except Exception as e:
                state["message"] = f"Error: {type(e).__name__}"; state["booking"] = "ERROR"
                log_history(state["availability"], "ERROR", detail=type(e).__name__); notify("error", "Booking error", state["message"])
                browser = None; state["bot"] = "OFFLINE"

def monitor_loop():
    while True:
        time.sleep(5)
        if state["monitoring"] and tasks.empty():
            tasks.put("check")
            for _ in range(INTERVAL):
                time.sleep(1)
                if not state["monitoring"]: break


# ---------- API ----------
@app.get("/")
def index(): return send_from_directory(BASE, "index.html")

@app.get("/api/status")
def status():
    d = dict(state); d["profile"] = bool(get_profile()); d["nie_set"] = secret["nie"] is not None
    return jsonify(d)

@app.route("/api/profile", methods=["GET", "POST", "DELETE"])
def profile():
    if request.method == "GET": return jsonify(get_profile() or {})
    if request.method == "DELETE":
        with db() as c: c.execute("DELETE FROM profile")
        secret["nie"] = None; return jsonify(ok=True)
    d = request.get_json(force=True)
    nie = (d.get("nie") or "").strip().upper()
    if nie: secret["nie"] = nie           # memory only
    with db() as c:
        c.execute("INSERT OR REPLACE INTO profile VALUES(1,?,?,?,?,?)", (d.get("name", ""), d.get("nationality", ""), PROVINCE, d.get("status", ""), d.get("procedure", "")))
    return jsonify(ok=True)

@app.post("/api/monitor/<act>")
def monitor(act):
    state["monitoring"] = act == "start"
    return jsonify(ok=True)

@app.post("/api/check")
def check(): tasks.put("check"); return jsonify(ok=True)

@app.post("/api/assist")
def assist(): tasks.put("assist"); return jsonify(ok=True)

@app.post("/api/confirm")
def confirm():
    if state["booking"] != "AWAITING REVIEW" or not request.get_json(force=True).get("approved"):
        return jsonify(ok=False, error="Review the booking and approve explicitly first"), 400
    confirm_flag.set(); tasks.put("confirm"); return jsonify(ok=True)

@app.get("/api/history")
def history():
    with db() as c:
        return jsonify(history=[dict(r) for r in c.execute("SELECT * FROM history ORDER BY id DESC LIMIT 100")],
                       notifications=[dict(r) for r in c.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT 50")])

if __name__ == "__main__":
    init_db()
    for f in (worker, monitor_loop): threading.Thread(target=f, daemon=True).start()
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")))
