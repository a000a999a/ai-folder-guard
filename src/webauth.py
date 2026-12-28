"""AI Folder Guard — login and access rules for the web UI."""
import hmac
import ipaddress
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from datetime import timedelta

from flask import abort, redirect, request, session, url_for
from jinja2 import Template
from werkzeug.security import check_password_hash, generate_password_hash

import core

AUTH_FILE    = core.CONFIG_DIR / "web-auth.json"
MIN_LENGTH   = 12
MAX_FAILURES = 5
LOCK_SECONDS = 60
SESSION_TIME = timedelta(hours=8)

_LOGIN = Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Folder Guard — {{ hostname }}</title>
<style>
:root{color-scheme:light dark}
body{font:15px/1.6 system-ui,sans-serif;max-width:340px;margin:12vh auto;padding:0 16px}
h1{font-size:1.8rem;line-height:1.1}
input,button{width:100%;box-sizing:border-box;padding:9px 10px;margin:4px 0 12px;font:inherit}
.err{color:#dc2626}
</style></head><body>
<h1>{{ hostname }}</h1><p>AI Folder Guard</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/login">
<label>User<input name="user" autocomplete="username" required autofocus></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit">Log in</button>
</form></body></html>""", autoescape=True)

_lock = threading.Lock()
_failures = 0
_locked_until = 0.0


def set_password(user: str, password: str) -> None:
    """Store the hash (never the password) and a new session key, mode 0600."""
    if len(password) < MIN_LENGTH:
        raise ValueError(f"The password needs at least {MIN_LENGTH} characters.")
    data = {"user": user, "hash": generate_password_hash(password),
            "session_key": secrets.token_hex(32)}
    core.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=core.CONFIG_DIR, prefix=".web-auth-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, AUTH_FILE)
    except BaseException:
        os.unlink(tmp)
        raise


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def setup(app, allow=(), tls=False) -> None:
    """Protect every route of the app. Raises if no password is set."""
    auth = json.loads(AUTH_FILE.read_text())
    user, pw_hash = auth["user"], auth["hash"]
    allowed = {ipaddress.ip_address(a) for a in allow}

    app.secret_key = auth["session_key"]
    app.permanent_session_lifetime = SESSION_TIME
    app.config.update(SESSION_COOKIE_NAME="folder_guard",
                      SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=tls)

    @app.before_request
    def protect():
        addr = ipaddress.ip_address(request.remote_addr)
        if not addr.is_loopback and addr not in allowed:
            abort(403)
        # A form sent from any other website carries that site's Origin.
        if request.method == "POST" and \
                request.headers.get("Origin") != request.host_url.rstrip("/"):
            abort(403)
        if request.endpoint == "login" or session.get("user") == user:
            return None
        if request.method == "GET" and request.endpoint == "index":
            return redirect(url_for("login"))
        abort(403)

    @app.after_request
    def headers(resp):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    @app.route("/login", methods=["GET", "POST"])
    def login():
        global _failures, _locked_until
        error, status = None, 200
        if request.method == "POST":
            with _lock:
                if time.monotonic() < _locked_until:
                    error, status = "Too many wrong tries. Wait a minute.", 429
                else:
                    ok_user = hmac.compare_digest(
                        request.form.get("user", "").encode(), user.encode())
                    ok_pw = check_password_hash(
                        pw_hash, request.form.get("password", ""))
                    if ok_user and ok_pw:
                        _failures = 0
                        session.clear()
                        session.permanent = True
                        session["user"] = user
                        return redirect(url_for("index"))
                    _failures += 1
                    if _failures >= MAX_FAILURES:
                        _failures = 0
                        _locked_until = time.monotonic() + LOCK_SECONDS
                    error, status = "Wrong user or password.", 401
        return _LOGIN.render(hostname=socket.gethostname(), error=error), status

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))
