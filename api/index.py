import os
import re
import ssl
import json
import hmac
import html
import time
import smtplib
import random
import urllib.request
import urllib.error
from pathlib import Path
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, formatdate
from flask import Flask, request, render_template, redirect, url_for, jsonify, session, Response

BASE_DIR = Path(__file__).resolve().parent.parent
app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static",
)

handler = app
application = app

SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or "change-this-to-any-long-random-secret-1234567890"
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
SMTP_TIMEOUT = 30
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


def parse_spintax(text):
    """Resolves {Option A|Option B|Option C} spintax variations dynamically."""
    if not text:
        return ""
    spun = str(text)
    pattern = re.compile(r"\{([^{}|]+\|[^{}]+)\}")
    iterations = 0
    while pattern.search(spun) and iterations < 25:
        spun = pattern.sub(lambda m: random.choice(m.group(1).split("|")).strip(), spun)
        iterations += 1
    return spun


def normalize_recipient(item):
    if isinstance(item, str):
        item = {"email": item}
    if not isinstance(item, dict):
        return None
    addr = str(item.get("email", "")).strip().lower()
    if not valid_email(addr):
        return None
    out = {"email": addr}
    for k in ("name", "hi", "hello", "thanks", "ref_code"):
        out[k] = clean(item.get(k, ""), 150)
    if not out["name"]:
        raw_prefix = addr.split("@")[0]
        clean_name = re.sub(r"[0-9_.-]+", " ", raw_prefix).strip().title()
        out["name"] = clean_name if clean_name else "there"
    if not out["hi"]:
        out["hi"] = random.choice(["Hi", "Hello", "Hey"])
    if not out["hello"]:
        out["hello"] = random.choice(["Hello", "Hi there", "Greetings"])
    if not out["thanks"]:
        out["thanks"] = random.choice(["Thanks", "Best regards", "Thank you"])
    if not out["ref_code"]:
        out["ref_code"] = f"REF-{random.randint(10000, 99999)}"
    return out


def personalize(v, r):
    # First resolve spintax variations, then replace recipient placeholders
    res = parse_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = re.sub(r"\{\{\s*" + k + r"\s*\}\}", r.get(k, ""), res, flags=re.IGNORECASE)
    return res


def build_email_message(sender_email, sender_name, subject, body, is_html, r):
    msg = EmailMessage()
    final_subject = clean(personalize(subject, r), 250)
    final_body = personalize(body, r)

    msg["Subject"] = final_subject
    msg["From"] = formataddr((clean(sender_name, 200), sender_email))
    msg["To"] = r["email"]
    msg["Reply-To"] = sender_email
    msg["Date"] = formatdate(localtime=True)
    domain = sender_email.split("@")[1] if "@" in sender_email else "gmail.com"
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["MIME-Version"] = "1.0"

    if is_html:
        plain_fallback = html_to_text(final_body) or "Please view this message in an HTML-compatible email client."
        msg.set_content(plain_fallback)
        msg.add_alternative(final_body, subtype="html")
    else:
        msg.set_content(final_body)
        # Adding clean minimal HTML alternative improves primary inbox placement
        safe_html = "<div dir='ltr' style='font-family: Arial, sans-serif; font-size: 14px; color: #222222; line-height: 1.5;'>" + html.escape(final_body).replace("\n", "<br>") + "</div>"
        msg.add_alternative(safe_html, subtype="html")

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
    if request.path.startswith("/send-batch") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Not found"}), 404
    return redirect(url_for("home"))


@app.errorhandler(500)
def server_error(e):
    if request.path.startswith("/send-batch") or request.path.startswith("/health"):
        return jsonify({"success": False, "message": "Server error, please try again."}), 500
    return render_template("login.html", error="Something went wrong. Please login again."), 500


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


@app.route("/logout",
