"""Notifications, Sonarr "Connect" style: a list of connections, each one of these implementations, each with
switches for the events it should hear about. Requesters can also be told about their own requests, using the
address or key they put in their profile (email, Pushover, ntfy, Telegram, Discord).

Sending never blocks the caller: messages go out on a background thread, failures are logged.
"""
import base64
import json
import secrets
import smtplib
import ssl
import threading
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage

import config
import core

EVENTS = [
    ("on_request", "Request needs approval", "A request is waiting for you to approve it."),
    ("on_grab", "Grabbed", "A release was sent to a download client."),
    ("on_available", "Available", "A book was imported and is in Audiobookshelf."),
    ("on_failed", "Failed", "A download or import failed."),
    ("on_review", "Needs a pick", "Bookarr found possible matches but none it's sure of."),
    ("on_issue", "Problem reported", "Someone reported a problem with a book."),
    ("on_health", "Health issue", "Something needs attention (indexer down, low disk space, MAM session...)."),
    ("on_update", "Update available", "A new Bookarr version is out."),
]
COMMON = [("name", "Name", "text", "", ""), ("enabled", "Enable", "bool", "", True)] + \
         [(k, label, "bool", help_, k in ("on_request", "on_available", "on_failed", "on_issue", "on_health")) for k, label, help_ in EVENTS]
REQUESTER = [("notify_requester", "Also tell the requester", "bool",
              "When their own request is approved, declined, available or failed, using the details in their profile.", False)]
IMPLEMENTATIONS = {
    "discord": {"label": "Discord", "fields": [
        ("webhook_url", "Webhook URL", "password", "Discord: channel settings, Integrations, Webhooks.", "")] + REQUESTER},
    "ntfy": {"label": "ntfy", "fields": [
        ("url", "Server", "text", "e.g. https://ntfy.sh or your own server.", "https://ntfy.sh"),
        ("topic", "Topic", "text", "", ""), ("token", "Access token", "password", "Optional.", "")] + REQUESTER},
    "pushover": {"label": "Pushover", "fields": [
        ("app_token", "Application token", "password", "Create an application at pushover.net.", ""),
        ("user_key", "User key", "password", "", "")] + REQUESTER},
    "telegram": {"label": "Telegram", "fields": [
        ("bot_token", "Bot token", "password", "From @BotFather.", ""),
        ("chat_id", "Chat id", "text", "", "")] + REQUESTER},
    "gotify": {"label": "Gotify", "fields": [
        ("url", "Server", "text", "e.g. http://gotify:80", ""), ("app_token", "Application token", "password", "", "")]},
    "email": {"label": "Email", "fields": [
        ("host", "SMTP server", "text", "", ""), ("port", "Port", "number", "587 for STARTTLS, 465 for SSL.", 587),
        ("security", "Security", "text", "starttls, ssl or none.", "starttls"),
        ("username", "Username", "text", "", ""), ("password", "Password", "password", "", ""),
        ("sender", "From address", "text", "", ""), ("to", "To address", "text", "Your address for admin messages.", "")] + REQUESTER},
    "webhook": {"label": "Webhook", "fields": [
        ("url", "URL", "text", "Bookarr POSTs JSON: {event, title, message, book, url}.", ""),
        ("token", "Bearer token", "password", "Optional.", "")]},
}
# what a user can fill in on their profile, and which connection type uses it
USER_FIELDS = {"email": "email", "pushover_user": "pushover", "ntfy_topic": "ntfy", "telegram_chat": "telegram", "discord_id": "discord"}
REQUESTER_EVENTS = {"approved", "declined", "available", "failed", "issue resolved"}


def schema():
    return {k: {"label": v["label"], "protocol": "", "info": "",
                "fields": [dict(key=f[0], label=f[1], type=f[2], help=f[3], default=f[4]) for f in COMMON + v["fields"]]}
            for k, v in IMPLEMENTATIONS.items()}


def new_id():
    return secrets.token_hex(4)


def configured(enabled_only=True):
    return [n for n in config.get("notifications") or [] if n.get("implementation") in IMPLEMENTATIONS and (n.get("enabled") or not enabled_only)]


def get(cfg):
    return Connection(cfg)


def _post(url, payload=None, headers=None, data=None, timeout=20):
    body = data if data is not None else json.dumps(payload).encode()
    h = {"Content-Type": "application/json"} if data is None else {}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers={"User-Agent": core.UA, **h}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(65536)


class Connection:
    def __init__(self, cfg):
        self.cfg = cfg
        self.name = cfg.get("name") or IMPLEMENTATIONS[cfg["implementation"]]["label"]

    def test(self):
        self.send("Bookarr test", "If you can read this, notifications work.", None)
        return f"Sent a test message through {self.name}."

    def send(self, title, message, link, to=None):
        """to: a per-user address/key/topic/chat id to use instead of the configured one."""
        c, impl = self.cfg, self.cfg["implementation"]
        try:
            if impl == "discord":
                text = (f"<@{to}> " if to and str(to).isdigit() else "") + message
                _post(c["webhook_url"], {"username": "Bookarr", "allowed_mentions": {"parse": [], "users": [str(to)] if to and str(to).isdigit() else []}, "embeds": [{"title": title, "description": text, **({"url": link} if link else {}),
                                                                             "color": 0x6366F1}]})
            elif impl == "ntfy":
                topic = to or c.get("topic")
                h = {"Title": title.encode("ascii", "replace").decode(), "Tags": "books"}
                if link:
                    h["Click"] = link
                if c.get("token"):
                    h["Authorization"] = "Bearer " + c["token"]
                _post(c["url"].rstrip("/") + "/" + urllib.parse.quote(topic), data=message.encode(), headers=h)
            elif impl == "pushover":
                f = {"token": c["app_token"], "user": to or c["user_key"], "title": title, "message": message}
                if link:
                    f.update(url=link, url_title="Open in Bookarr")
                _post("https://api.pushover.net/1/messages.json", data=urllib.parse.urlencode(f).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
            elif impl == "telegram":
                text = f"<b>{_html(title)}</b>\n{_html(message)}" + (f'\n<a href="{_html(link)}">Open in Bookarr</a>' if link else "")
                _post(f"https://api.telegram.org/bot{c['bot_token']}/sendMessage",
                      {"chat_id": to or c["chat_id"], "text": text, "parse_mode": "HTML", "disable_web_page_preview": True})
            elif impl == "gotify":
                _post(c["url"].rstrip("/") + "/message", {"title": title, "message": message + (f"\n{link}" if link else ""), "priority": 5},
                      headers={"X-Gotify-Key": c["app_token"]})
            elif impl == "email":
                m = EmailMessage()
                m["Subject"], m["From"], m["To"] = title, c["sender"] or c["username"], to or c["to"]
                m.set_content(message + (f"\n\n{link}" if link else "") + "\n\nBookarr")
                send_email(c, m)
            elif impl == "webhook":
                h = {"Authorization": "Bearer " + c["token"]} if c.get("token") else {}
                _post(c["url"], {"event": title, "title": title, "message": message, "url": link}, headers=h)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{self.name}: HTTP {e.code} {e.read(200).decode('utf-8', 'replace')}") from None
        except Exception as e:
            raise RuntimeError(f"{self.name}: {_scrub(str(e), c)}") from None


def _html(s):
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _scrub(text, cfg):
    for k in ("webhook_url", "token", "app_token", "user_key", "bot_token", "password"):
        if cfg.get(k):
            text = text.replace(str(cfg[k]), "…")
    return text


def send_email(c, msg, timeout=30):
    port, sec = int(c.get("port") or 587), (c.get("security") or "starttls").lower()
    ctx = ssl.create_default_context()
    if sec == "ssl":
        s = smtplib.SMTP_SSL(c["host"], port, timeout=timeout, context=ctx)
    else:
        s = smtplib.SMTP(c["host"], port, timeout=timeout)
        if sec == "starttls":
            s.starttls(context=ctx)
    with s:
        if c.get("username"):
            s.login(c["username"], c.get("password") or "")
        s.send_message(msg)


def email_connection():
    return next((n for n in configured() if n["implementation"] == "email" and n.get("host")), None)


# ---------------------------------------------------------------- events

MESSAGES = {
    "requested": ("on_request", "Request needs approval", "{who} requested {book}."),
    "approved": (None, "Request approved", "{book} was approved and Bookarr is looking for it."),
    "declined": (None, "Request declined", "{book} was declined."),
    "found": (None, None, None),
    "grabbed": ("on_grab", "Grabbed", "{book}: {detail}"),
    "imported": ("on_available", "Available", "{book} is now in Audiobookshelf."),
    "failed": ("on_failed", "Failed", "{book}: {detail}"),
    "needs review": ("on_review", "Needs a pick", "{book}: {detail}"),
    "issue": ("on_issue", "Problem reported", "{who} reported a problem with {book}: {detail}"),
    "issue resolved": (None, "Problem resolved", "Your report about {book} was looked at: {detail}"),
}
_recent = {}


def link_for(asin=None):
    base = (config.get("general.app_url") or "").rstrip("/")
    if not base:
        return None
    return f"{base}/#/book/{asin}" if asin else base + "/"


def book_event(event, r, detail="", requester=None, who=""):
    """Called from history events. r: the request row. requester: user row of whoever requested it."""
    key, title, tmpl = MESSAGES.get(event, (None, None, None))
    if not title:
        return
    book = f"{r.get('title')} ({r.get('kind')})"
    text = tmpl.format(book=book, detail=detail or "", who=who or r.get("requested_by") or "Someone")
    link = link_for(r.get("asin"))
    user_event = {"imported": "available"}.get(event, event)
    jobs = []
    for c in configured():
        if key and c.get(key):
            jobs.append((c, None))
        if requester and c.get("notify_requester") and user_event in REQUESTER_EVENTS and not requester.get("admin"):
            field = next((f for f, impl in USER_FIELDS.items() if impl == c["implementation"]), None)
            to = (json.loads(requester.get("notify") or "{}") if field else {}).get(field)
            if to:
                jobs.append((c, to))
    _send_all(jobs, title, text, link)


def system_event(key, title, text, once_key=None):
    """Health issues and update notices; once_key stops the same message repeating within a day."""
    if once_key:
        if time.time() - _recent.get(once_key, 0) < 86400:
            return
        _recent[once_key] = time.time()
    _send_all([(c, None) for c in configured() if c.get(key)], title, text, link_for())


def _send_all(jobs, title, text, link):
    if not jobs:
        return

    def run():
        for c, to in jobs:
            try:
                Connection(c).send(title, text, link, to=to)
            except Exception as e:
                core_log(f"notification failed: {e}")
    threading.Thread(target=run, daemon=True).start()


def core_log(msg):
    print(msg, flush=True)
    if _logger:
        _logger(msg)


_logger = None


def set_logger(fn):
    global _logger
    _logger = fn
