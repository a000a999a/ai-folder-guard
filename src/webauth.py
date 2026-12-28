"""AI Folder Guard — login and access rules for the web UI."""
import hashlib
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

_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Folder Guard — {{ hostname }}</title>
<style>
:root{color-scheme:light dark}
body{font:15px/1.6 system-ui,sans-serif;max-width:340px;margin:12vh auto;padding:0 16px}
h1{font-size:1.8rem;line-height:1.1}
input,button{width:100%;box-sizing:border-box;padding:9px 10px;margin:4px 0 12px;font:inherit}
.err{color:#dc2626}
ol{padding-left:1.3em}li{margin-bottom:8px}
pre{margin:4px 0;padding:8px 10px;border:1px solid #8886;border-radius:6px;overflow-x:auto}
</style></head><body>
<h1>{{ hostname }}</h1>
"""

_LOGIN = Template(_HEAD + """<p>AI Folder Guard</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/login">
<label>User<input name="user" autocomplete="username" required autofocus></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit">Log in</button>
</form>
<details{% if error %} open{% endif %}><summary>Forgot the password?</summary>
<ol>
<li>Open a terminal on <b>{{ hostname }}</b>, logged in as yourself (not root). From another computer, connect with SSH first.</li>
<li>Run this command:<pre>folder-guard set-password</pre></li>
<li>Type your <b>Linux password</b> for {{ hostname }} and press Enter. Nothing shows while you type.</li>
<li>Type a <b>new page password</b> (at least {{ min_length }} characters, not your Linux password), press Enter, and type it again.</li>
<li>Wait until it says &ldquo;Password saved&rdquo;.</li>
<li>Come back to this page and log in with your Linux <b>user name</b> and the <b>new page password</b>.</li>
</ol>
<p>The new password works at once, and every open session is logged out. After {{ max_failures }} wrong tries, wait a minute before you log in.</p>
<p>Never type your Linux password on this page.</p>
</details>
<p>To change a password you still know, log in and choose &ldquo;Change password&rdquo;.</p>
</body></html>""", autoescape=True)

_CHANGE = Template(_HEAD + """<p>Change the page password</p>
{% if error %}<p class="err">{{ error }}</p>{% endif %}
<form method="post" action="/password">
<label>Current password<input name="current" type="password" autocomplete="current-password" required autofocus></label>
<label>New password (at least {{ min_length }} characters)<input name="new" type="password" autocomplete="new-password" required></label>
<label>Repeat the new password<input name="repeat" type="password" autocomplete="new-password" required></label>
<button type="submit">Change password</button>
</form><p><a href="/">Back</a></p></body></html>""", autoescape=True)

_lock = threading.Lock()
_failures = 0
_locked_until = 0.0
_auth = {}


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


def _load(app) -> dict:
    """Login data; read again when the file changes, so a reset works at once."""
    global _auth
    st = AUTH_FILE.stat()
    version = (st.st_mtime_ns, st.st_ino)
    auth = _auth
    if auth.get("version") != version:
        auth = json.loads(AUTH_FILE.read_text())
        auth["version"] = version
        # Ties a session to one password: every change logs out all sessions.
        auth["login_id"] = hashlib.sha256(auth["session_key"].encode()).hexdigest()[:16]
        app.secret_key = auth["session_key"]
        _auth = auth
    return auth


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _attempt(check):
    """Run one password check. Returns None if it is right, else (message, status)."""
    global _failures, _locked_until
    with _lock:
        if time.monotonic() < _locked_until:
            return "Too many wrong tries. Wait a minute.", 429
        if check():
            _failures = 0
            return None
        _failures += 1
        if _failures >= MAX_FAILURES:
            _failures = 0
            _locked_until = time.monotonic() + LOCK_SECONDS
        return "Wrong user or password.", 401


def setup(app, allow=(), tls=False) -> None:
    """Protect every route of the app. Raises if no password is set."""
    allowed = {ipaddress.ip_address(a) for a in allow}
    _load(app)
    app.permanent_session_lifetime = SESSION_TIME
    app.config.update(SESSION_COOKIE_NAME="folder_guard",
                      SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=tls)

    def start_session():
        session.clear()
        session.permanent = True
        session["login"] = _load(app)["login_id"]

    @app.before_request
    def protect():
        addr = ipaddress.ip_address(request.remote_addr)
        if not addr.is_loopback and addr not in allowed:
            abort(403)
        # A form sent from any other website carries that site's Origin.
        if request.method == "POST" and \
                request.headers.get("Origin") != request.host_url.rstrip("/"):
            abort(403)
        login_id = _load(app)["login_id"]
        if request.endpoint == "login" or session.get("login") == login_id:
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
        error, status = None, 200
        if request.method == "POST":
            auth = _load(app)
            user = request.form.get("user", "").encode()
            password = request.form.get("password", "")

            def check():
                ok_user = hmac.compare_digest(user, auth["user"].encode())
                return check_password_hash(auth["hash"], password) and ok_user

            failed = _attempt(check)
            if not failed:
                start_session()
                return redirect(url_for("index"))
            error, status = failed
        return _LOGIN.render(hostname=socket.gethostname(), error=error,
                             min_length=MIN_LENGTH, max_failures=MAX_FAILURES), status

    @app.route("/password", methods=["GET", "POST"])
    def change_password():
        error, status = None, 200
        if request.method == "POST":
            auth = _load(app)
            new = request.form.get("new", "")
            if new != request.form.get("repeat", ""):
                error, status = "The two new passwords are different.", 400
            elif len(new) < MIN_LENGTH:
                error, status = f"The password needs at least {MIN_LENGTH} characters.", 400
            else:
                failed = _attempt(lambda: check_password_hash(
                    auth["hash"], request.form.get("current", "")))
                if not failed:
                    set_password(auth["user"], new)
                    start_session()
                    return redirect(url_for("index"))
                error, status = failed
        return _CHANGE.render(hostname=socket.gethostname(), error=error,
                              min_length=MIN_LENGTH), status

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))
