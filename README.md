[README.md](https://github.com/user-attachments/files/36617341/README.md)
# SALAMANCA CITA MONITOR AI

Production-minded Flask + SQLite + Vanilla JS dashboard for **assisted monitoring** of the official Spanish immigration fingerprint appointment portal (**POLICIA – TOMA DE HUELLAS**, Province: **Salamanca**).

Official portal: `https://sede.administracionespublicas.gob.es/icpplus/index.html`

## Safety & Compliance Boundaries
- **No CAPTCHA / queue / rate-limit bypass**: Checks stop and flag `verification_required` whenever challenges occur.
- **No automated booking**: Final slot selection and submission are manual and require explicit applicant approval.
- **Privacy**: Raw NIE numbers are never persisted in SQLite or frontend code; only a masked representation is stored.
- **Demo vs. Real**: Demo checks are explicitly labeled `[DEMO]` and never trigger real availability emails.

## Local Setup
```bash
git clone <your-repo-url>
cd SALAMANCA-CITA-MONITOR
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your SECRET_KEY and Gmail App Password
gunicorn app:app --bind 127.0.0.1:10000 --workers 1 --threads 4
```

## Deploy to Render (GitHub -> Render Web Service)
1. Push `SALAMANCA-CITA-MONITOR` to GitHub (ensure `.env` and `instance/` are ignored).
2. On Render, create a **Blueprint / Web Service** using `render.yaml`.
3. Attach the persistent disk at `/var/data` (`DATABASE_PATH=/var/data/salamanca_monitor.db`). **Render's ephemeral free filesystem is wiped on restarts/redeploys.**
4. Set `SMTP_USER` and `SMTP_PASSWORD` (Gmail App Password) in Render Environment Variables.
5. Free/sleeping plans may spin down idle web services; background threads pause while asleep. For reliable periodic checks, use a paid always-on plan or an external scheduler hitting `/api/health`.

## Verification & Tests
```bash
# 1. Health check & CSRF token
curl -s http://127.0.0.1:10000/api/health

# 2. Database & dashboard state
curl -s http://127.0.0.1:10000/api/dashboard | head -c 400

# 3. Validation error check (400 expected)
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:10000/api/bookings/confirm -H "Content-Type: application/json" -d "{}"

# 4. Test email (requires valid CSRF cookie/header & SMTP env vars)
python3 -c "import database; database.init_db(); print('DB OK')"
```
