import os
import re
import ssl
import json
import hmac
import html
import time
import string
import smtplib
import random
import urllib.request
import urllib.error
from pathlib import Path
from datetime import timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from email import charset
from flask import Flask, request, render_template, redirect, url_for, jsonify, session, Response

# Remove Python's default base64/quoted-printable script fingerprint to match native Gmail web client
charset.add_charset('utf-8', charset.SHORTEST, None, 'utf-8')

BASE_DIR = Path(__file__).resolve().parent.parent

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static",
)

SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or "secure-mail-inbox-v9-secret-99881122"
LOGIN_PASSWORD = os.environ.get("LOGIN_PASSWORD", "").strip() or "1234"
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
FROM_EMAIL = os.environ.get("FROM_EMAIL", "").strip()

is_vercel = bool(os.environ.get("VERCEL"))
app.secret_key = SESSION_SECRET
app.config.update(
    SESSION_COOKIE_SECURE=is_vercel,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=1000000,
)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 25
MAX_RECIPIENTS = 25
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def clean(v, limit=250):
    return str(v or "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def valid_email(v):
    return isinstance(v, str) and len(v.strip()) <= 254 and bool(EMAIL_RE.fullmatch(v.strip()))


def logged_in():
    return session.get("authenticated") is True


def error(msg, status=400):
    return jsonify({"success": False, "message": msg}), status


def event_line(d):
    return json.dumps(d, ensure_ascii=False) + "\n"


def html_to_text(v):
    v = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", v)
    v = re.sub(r"(?i)</\s*(p|div|li|h[1-6])\s*>", "\n", v)
    v = re.sub(r"<[^>]*>", " ", v)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(v)).strip()


def generate_unique_ref():
    digits = random.randint(10000, 99999)
    tag = "".join(random.choices(string.ascii_uppercase, k=2))
    return f"#{digits}-{tag}"


def parse_spintax(text):
    if not text:
        return ""
    spun = str(text)
    pattern = re.compile(r"\{([^{}|]+\|[^{}]+)\}")
    iterations = 0
    while pattern.search(spun) and iterations < 25:
        spun = pattern.sub(lambda m: random.choice(m.group(1).split("|")).strip(), spun)
        iterations += 1
    return spun


def normalize_recipient(addr_raw):
    addr = str(addr_raw or "").strip().lower()
    if not valid_email(addr):
        return None
    raw_prefix = addr.split("@")[0]
    clean_name = re.sub(r"[0-9_.-]+", " ", raw_prefix).strip().title()
    return {
        "email": addr,
        "name": clean_name if clean_name else "there",
        "hi": random.choice(["Hi", "Hello", "Hey"]),
        "hello": random.choice(["Hello", "Hi there", "Greetings"]),
        "thanks": random.choice(["Thanks", "Best", "Regards", "Kind regards"]),
        "ref_code": generate_unique_ref(),
    }


def personalize(v, r, auto_append_ref=False):
    raw_str = str(v or "")
    has_manual_ref = bool(re.search(r"\{\{\s*ref_code\s*\}\}", raw_str, flags=re.IGNORECASE))
    res = parse_spintax(raw_str)
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = re.sub(r"\{\{\s*" + k + r"\s*\}\}", r.get(k, ""), res, flags=re.IGNORECASE)

    if auto_append_ref and not has_manual_ref:
        res = f"{res.rstrip()}\n\n--\nRef: {r['ref_code']}"
    return res


def apply_natural_variation(text):
    lines = [line.rstrip() for line in text.strip().splitlines()]
    if len(lines) > 1 and random.choice([True, False]):
        return "\n".join(lines) + "\n"
    return "\n".join(lines)


def build_inbox_mime(sender_email, sender_name, subject, body, is_html, r, auto_ref=True):
    final_subject = clean(personalize(subject, r, auto_append_ref=False), 250)
    final_body = apply_natural_variation(personalize(body, r, auto_append_ref=auto_ref))

    if is_html:
        msg = MIMEMultipart("alternative")
        plain_fallback = html_to_text(final_body) or "Please view this message in an HTML email client."
        html_body = final_body
        if auto_ref and r["ref_code"] not in html_body:
            html_body = f"{html_body}<br><br><small style='color:#64748b;'>Ref: {r['ref_code']}</small>"
        msg.attach(MIMEText(plain_fallback, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(final_body, "plain", "utf-8")

    msg["Subject"] = final_subject
    msg["From"] = formataddr((clean(sender_name, 200), sender_email))
    msg["To"] = r["email"]
    return msg


def send_via_resend(to_email, sender_name, subject, body, is_html, r, auto_ref=True):
    final_subject = clean(personalize(subject, r, auto_append_ref=False), 250)
    final_body = personalize(body, r, auto_append_ref=auto_ref)
    payload = {
        "from": f"{sender_name} <{FROM_EMAIL}>",
        "to": [to_email],
        "reply_to": FROM_EMAIL,
        "subject": final_subject,
        "text": html_to_text(final_body) if is_html else final_body,
    }
    if is_html:
        payload["html"] = final_body

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode()[:300]
        except Exception:
            detail = str(e)
        raise Exception(f"Resend error {e.code}: {detail}")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/send-chunk") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Not found"}), 404
    return redirect(url_for("home"))


@app.errorhandler(500)
def server_error(e):
    if request.path.startswith("/send-chunk") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Server error, please try again."}), 500
    return render_template("login.html", error="Session expired. Please login again."), 500


@app.route("/login", methods=["GET", "POST"])
def login():
    if logged_in():
        return redirect(url_for("home"))
    if request.method == "GET":
        return render_template("login.html", error=None)
    if not hmac.compare_digest(str(request.form.get("password", "")), LOGIN_PASSWORD):
        return render_template("login.html", error="Incorrect password."), 401
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    return redirect(url_for("home"))


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def home():
    if not logged_in():
        return redirect(url_for("login"))
    return render_template("index.html")


@app.route("/health")
def health():
    mode = "Resend Custom Domain" if RESEND_API_KEY and FROM_EMAIL else "Gmail Pure Inbox Mode"
    return jsonify({"status": "ok", "mode": mode, "max_recipients": MAX_RECIPIENTS})


@app.route("/send-chunk", methods=["POST"])
def send_chunk():
    if not logged_in():
        return jsonify({"success": False, "message": "Please log in again.", "login_required": True}), 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Invalid JSON request.")

    sender_name = clean(data.get("sender_name", ""))
    gmail = clean(data.get("gmail", ""), 254).lower()
    password = re.sub(r"\s+", "", str(data.get("app_password", "")).strip())
    subject = clean(data.get("subject", ""), 250)
    body = str(data.get("body", ""))
    is_html = data.get("is_html") is True
    auto_ref = data.get("auto_ref", True) is True
    incoming = data.get("recipients", [])
    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not sender_name or not subject or not body.strip():
        return error("Sender name, subject and body are required.")
    if not use_resend and (not valid_email(gmail) or not gmail.endswith("@gmail.com") or len(password) != 16):
        return error("Enter valid @gmail.com and 16-character App Password.")
    if not isinstance(incoming, list):
        return error("Recipients must be a list.")

    recipients, seen = [], set()
    for item in incoming:
        r = normalize_recipient(item)
        if r and r["email"] not in seen:
            seen.add(r["email"])
            recipients.append(r)

    if not recipients:
        return error("No valid recipients found.")
    if len(recipients) > MAX_RECIPIENTS:
        return error(f"Maximum {MAX_RECIPIENTS} unique recipients allowed.")

    def generate():
        if use_resend:
            for idx, r in enumerate(recipients):
                try:
                    send_via_resend(r["email"], sender_name, subject, body, is_html, r, auto_ref=auto_ref)
                    yield event_line({"type": "progress", "recipient": r["email"], "ref": r["ref_code"], "result": "sent"})
                except Exception as exc:
                    yield event_line({"type": "progress", "recipient": r["email"], "result": "failed", "error": str(exc)[:200]})
                if idx < len(recipients) - 1:
                    time.sleep(random.uniform(1.0, 1.8))
        else:
            ctx = ssl.create_default_context()
            try:
                with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=SMTP_TIMEOUT) as smtp:
                    smtp.ehlo("gmail.com")
                    smtp.login(gmail, password)

                    for idx, r in enumerate(recipients):
                        try:
                            msg = build_inbox_mime(gmail, sender_name, subject, body, is_html, r, auto_ref=auto_ref)
                            refused = smtp.sendmail(gmail, [r["email"]], msg.as_string())
                            if refused:
                                raise smtplib.SMTPRecipientsRefused(refused)
                            yield event_line({"type": "progress", "recipient": r["email"], "ref": r["ref_code"], "result": "sent"})
                        except Exception as exc:
                            yield event_line({"type": "progress", "recipient": r["email"], "result": "failed", "error": str(exc)[:200]})

                        # Safe 1.8s - 3.2s pacing inside 3-email micro-chunks for Primary Inbox delivery
                        if idx < len(recipients) - 1:
                            time.sleep(random.uniform(1.8, 3.2))
            except Exception as exc:
                yield event_line({"type": "error", "message": f"SMTP Auth/Connection Error: {str(exc)[:200]}"})
                return

        yield event_line({"type": "chunk_done"})

    resp = Response(generate(), content_type="application/x-ndjson; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store, no-cache, no-transform"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp
