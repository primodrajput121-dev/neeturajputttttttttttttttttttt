import os
import re
import ssl
import json
import hmac
import html
import smtplib
import random
import urllib.request
import urllib.error
from pathlib import Path
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr
from flask import Flask, request, render_template, redirect, url_for, jsonify, session

BASE_DIR = Path(__file__).resolve().parent.parent

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static",
)

SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or "secure-mail-console-v3-secret-key-55443322"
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
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def clean(v, limit=250):
    return str(v or "").replace("\r", " ").replace("\n", " ").strip()[:limit]


def valid_email(v):
    return isinstance(v, str) and len(v.strip()) <= 254 and bool(EMAIL_RE.fullmatch(v.strip()))


def logged_in():
    return session.get("authenticated") is True


def error(msg, status=400):
    return jsonify({"success": False, "message": msg}), status


def html_to_text(v):
    v = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", v)
    v = re.sub(r"(?i)</\s*(p|div|li|h[1-6])\s*>", "\n", v)
    v = re.sub(r"<[^>]*>", " ", v)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(v)).strip()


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
        "thanks": random.choice(["Thanks", "Best", "Regards"]),
        "ref_code": f"REF-{random.randint(10000, 99999)}",
    }


def personalize(v, r):
    res = parse_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = re.sub(r"\{\{\s*" + k + r"\s*\}\}", r.get(k, ""), res, flags=re.IGNORECASE)
    return res


def build_authentic_message(sender_email, sender_name, subject, body, is_html, r):
    msg = EmailMessage()
    final_subject = clean(personalize(subject, r), 250)
    final_body = personalize(body, r)

    # Do NOT forge Message-ID or X-Mailer; let Gmail's own SMTP server generate its native trusted headers
    msg["Subject"] = final_subject
    msg["From"] = formataddr((clean(sender_name, 200), sender_email))
    msg["To"] = r["email"]

    if is_html:
        plain_fallback = html_to_text(final_body) or "Please view this message in an HTML-compatible client."
        msg.set_content(plain_fallback)
        msg.add_alternative(final_body, subtype="html")
    else:
        # 100% Pure Plain Text (exact match to a real person typing in Gmail)
        msg.set_content(final_body)

    return msg


def send_via_resend(to_email, sender_name, subject, body, is_html, r):
    final_subject = clean(personalize(subject, r), 250)
    final_body = personalize(body, r)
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode()[:300]
        except Exception:
            detail = str(e)
        raise Exception(f"Resend error {e.code}: {detail}")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/send-one") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Not found"}), 404
    return redirect(url_for("home"))


@app.errorhandler(500)
def server_error(e):
    if request.path.startswith("/send-one") or request.path.startswith("/health"):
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
    mode = "Resend Custom Domain" if RESEND_API_KEY and FROM_EMAIL else "Gmail Pure Plain-Text Mode"
    return jsonify({"status": "ok", "mode": mode})


@app.route("/send-one", methods=["POST"])
def send_one():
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
    recipient_raw = data.get("recipient", "")
    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not sender_name or not subject or not body.strip():
        return error("Sender name, subject and body are required.")
    if not use_resend and (not valid_email(gmail) or not gmail.endswith("@gmail.com") or len(password) != 16):
        return error("Enter valid @gmail.com and 16-character App Password.")

    r = normalize_recipient(recipient_raw)
    if not r:
        return error("Invalid recipient email address.")

    try:
        if use_resend:
            send_via_resend(r["email"], sender_name, subject, body, is_html, r)
        else:
            msg = build_authentic_message(gmail, sender_name, subject, body, is_html, r)
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=SMTP_TIMEOUT) as smtp:
                smtp.ehlo()
                smtp.login(gmail, password)
                refused = smtp.send_message(msg, from_addr=gmail, to_addrs=[r["email"]])
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)

        return jsonify({"success": True, "recipient": r["email"]})
    except Exception as exc:
        return jsonify({"success": False, "recipient": r["email"], "message": str(exc)[:250]}), 500
