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

SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip() or "secure-mail-console-v2-secret-key-99887766"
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
URL_RE = re.compile(r"(https?://[^\s<>\"']+)")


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
        out["thanks"] = random.choice(["Thanks", "Best regards", "Kind regards"])
    if not out["ref_code"]:
        out["ref_code"] = f"REF-{random.randint(10000, 99999)}"
    return out


def personalize(v, r):
    res = parse_spintax(str(v or ""))
    for k in ("hi", "hello", "thanks", "name", "email", "ref_code"):
        res = re.sub(r"\{\{\s*" + k + r"\s*\}\}", r.get(k, ""), res, flags=re.IGNORECASE)
    return res


def format_clean_html_body(plain_text):
    """Formats plain text and links into a natural, clean 1-on-1 Gmail layout that avoids spam triggers."""
    escaped = html.escape(plain_text)
    # Format URLs cleanly without spammy button wrappers
    def link_replacer(match):
        url = match.group(1)
        display_url = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
        return f'<a href="{url}" style="color: #1a73e8; text-decoration: underline;" target="_blank" rel="noopener">{display_url}</a>'

    linked_text = URL_RE.sub(link_replacer, escaped)
    paragraphs = [p.strip() for p in linked_text.split("\n\n") if p.strip()]
    html_paragraphs = "".join(
        f'<p style="margin: 0 0 14px 0; font-family: Arial, Helvetica, sans-serif; font-size: 14px; line-height: 1.6; color: #202124;">{p.replace(chr(10), "<br>")}</p>'
        for p in paragraphs
    )
    return f'<div dir="ltr" style="max-width: 600px; color: #202124;">{html_paragraphs}</div>'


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
        clean_html = format_clean_html_body(final_body)
        msg.add_alternative(clean_html, subtype="html")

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
        "html": final_body if is_html else format_clean_html_body(final_body),
    }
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
    mode = "Resend (Inbox)" if RESEND_API_KEY and FROM_EMAIL else "Gmail SMTP (Primary Inbox Mode)"
    return jsonify({"status": "ok", "mode": mode, "max_recipients": MAX_RECIPIENTS})


@app.route("/favicon.ico")
def favicon():
    return Response("", status=204)


@app.route("/sw.js")
def sw():
    return Response("", mimetype="application/javascript")


@app.route("/send-batch", methods=["POST"])
def send_batch():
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
    incoming = data.get("recipients", [])
    use_resend = bool(RESEND_API_KEY and FROM_EMAIL)

    if not sender_name or not subject or not body.strip():
        return error("Sender name, subject and body are required.")
    if not use_resend and (not valid_email(gmail) or not gmail.endswith("@gmail.com") or len(password) != 16):
        return error("Enter valid @gmail.com and 16-character App Password.")
    if len(body) > 100000:
        return error("Email body is too large.")
    if not isinstance(incoming, list):
        return error("Recipients must be a list.")
    if data.get("consent_confirmed") is not True:
        return error("Confirm recipients have permission to receive this email.")

    recipients, seen, invalid = [], set(), 0
    for item in incoming:
        r = normalize_recipient(item)
        if not r:
            invalid += 1
        elif r["email"] not in seen:
            seen.add(r["email"])
            recipients.append(r)
    if not recipients:
        return error("No valid recipients found.")
    if len(recipients) > MAX_RECIPIENTS:
        return error(f"Maximum {MAX_RECIPIENTS} unique recipients per batch.")

    def generate():
        total, sent, failed = len(recipients), 0, 0
        yield event_line({"type": "start", "total": total, "sent": 0, "failed": 0, "remaining": total, "invalid_skipped": invalid})

        if use_resend:
            for idx, r in enumerate(recipients):
                try:
                    send_via_resend(r["email"], sender_name, subject, body, is_html, r)
                    sent += 1
                    item = {"type": "progress", "recipient": r["email"], "result": "sent"}
                except Exception as exc:
                    failed += 1
                    item = {"type": "progress", "recipient": r["email"], "result": "failed", "error": str(exc)[:250]}
                item.update({"total": total, "sent": sent, "failed": failed, "remaining": total - sent - failed})
                yield event_line(item)
                if idx < total - 1:
                    time.sleep(random.uniform(0.8, 1.6))
        else:
            ctx = ssl.create_default_context()
            try:
                with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=SMTP_TIMEOUT) as smtp:
                    smtp.ehlo()
                    smtp.login(gmail, password)

                    for idx, r in enumerate(recipients):
                        try:
                            msg = build_email_message(gmail, sender_name, subject, body, is_html, r)
                            refused = smtp.send_message(msg, from_addr=gmail, to_addrs=[r["email"]])
                            if refused:
                                raise smtplib.SMTPRecipientsRefused(refused)
                            sent += 1
                            item = {"type": "progress", "recipient": r["email"], "result": "sent"}
                        except Exception as exc:
                            failed += 1
                            item = {"type": "progress", "recipient": r["email"], "result": "failed", "error": str(exc)[:250]}

                        item.update({"total": total, "sent": sent, "failed": failed, "remaining": total - sent - failed})
                        yield event_line(item)

                        if idx < total - 1:
                            time.sleep(random.uniform(1.2, 2.5))
            except Exception as exc:
                yield event_line({"type": "error", "message": f"SMTP Connection Error: {str(exc)[:250]}"})
                return

        yield event_line({
            "type": "complete",
            "success": failed == 0,
            "message": "Batch sending finished.",
            "total": total,
            "sent": sent,
            "failed": failed,
            "remaining": 0
        })

    resp = Response(generate(), content_type="application/x-ndjson; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store, no-cache, no-transform"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp
