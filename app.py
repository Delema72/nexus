import os
import sqlite3
from datetime import datetime
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "nexus.db")
app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "replace-this-secret-before-public-deploy"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax"
)
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins=[])
online = {}

def db():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            recipient_id INTEGER NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS msg_pair ON messages(sender_id,recipient_id,id)")

def logged_in(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return fn(*a, **kw)
    return inner

def user_exists(uid):
    with db() as c:
        return c.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone() is not None

@app.route("/")
def index():
    return redirect(url_for("chat") if session.get("user_id") else url_for("login"))

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if not (3 <= len(name) <= 24 and name.replace("_", "").isalnum()):
            flash("Логин: 3–24 символа, буквы, цифры и _")
        elif len(password) < 8:
            flash("Пароль должен быть не короче 8 символов.")
        else:
            try:
                with db() as c:
                    cur = c.execute("INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                        (name, generate_password_hash(password), datetime.utcnow().isoformat()))
                    uid = cur.lastrowid
                session.clear()
                session["user_id"], session["username"] = uid, name
                return redirect(url_for("chat"))
            except sqlite3.IntegrityError:
                flash("Этот логин уже занят.")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with db() as c:
            u = c.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
        if u and check_password_hash(u["password_hash"], password):
            session.clear()
            session["user_id"], session["username"] = u["id"], u["username"]
            return redirect(url_for("chat"))
        flash("Неверный логин или пароль.")
    return render_template("auth.html", mode="login")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/chat")
@logged_in
def chat():
    return render_template("chat.html", username=session["username"], user_id=session["user_id"])

@app.get("/api/users")
@logged_in
def api_users():
    uid = session["user_id"]
    with db() as c:
        rows = c.execute("SELECT id,username FROM users WHERE id<>? ORDER BY username COLLATE NOCASE", (uid,)).fetchall()
    return jsonify([{"id": r["id"], "username": r["username"], "online": bool(online.get(r["id"]))} for r in rows])

@app.get("/api/messages/<int:other>")
@logged_in
def api_messages(other):
    me = session["user_id"]
    if not user_exists(other):
        return jsonify({"error": "Пользователь не найден"}), 404
    with db() as c:
        rows = c.execute("""SELECT id,sender_id,recipient_id,body,created_at FROM messages
            WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)
            ORDER BY id LIMIT 300""", (me, other, other, me)).fetchall()
    return jsonify([{"id": r["id"], "sender_id": r["sender_id"], "recipient_id": r["recipient_id"],
        "body": r["body"], "time": datetime.fromisoformat(r["created_at"]).strftime("%H:%M")} for r in rows])

@socketio.on("connect")
def connected():
    uid = session.get("user_id")
    if not uid:
        return False
    online.setdefault(uid, set()).add(request.sid)
    join_room("user:" + str(uid))
    emit("presence", {"user_id": uid, "online": True}, broadcast=True)

@socketio.on("disconnect")
def disconnected():
    uid = session.get("user_id")
    if uid is None:
        return
    sockets = online.get(uid, set())
    sockets.discard(request.sid)
    if not sockets:
        online.pop(uid, None)
        emit("presence", {"user_id": uid, "online": False}, broadcast=True)

@socketio.on("send_message")
def send_message(data):
    me = session.get("user_id")
    if not me or not isinstance(data, dict):
        return
    try:
        target = int(data.get("recipient_id"))
    except (TypeError, ValueError):
        return
    body = str(data.get("body", "")).strip()
    if not body or len(body) > 4000 or target == me or not user_exists(target):
        return
    now = datetime.utcnow().isoformat()
    with db() as c:
        cur = c.execute("INSERT INTO messages(sender_id,recipient_id,body,created_at) VALUES(?,?,?,?)",
                        (me, target, body, now))
        mid = cur.lastrowid
    payload = {"id": mid, "sender_id": me, "recipient_id": target, "body": body,
               "time": datetime.fromisoformat(now).strftime("%H:%M")}
    emit("new_message", payload, room=f"user:{me}")
    emit("new_message", payload, room=f"user:{target}")

# WebRTC signaling. For calls across networks configure HTTPS and a TURN server.
def valid_target(data):
    try:
        target = int(data.get("target_id"))
    except (TypeError, ValueError, AttributeError):
        return None
    me = session.get("user_id")
    return target if me and target != me and user_exists(target) else None

@socketio.on("call_offer")
def call_offer(data):
    target = valid_target(data)
    if target:
        emit("incoming_call", {"from_id": session["user_id"], "from_name": session.get("username"),
             "offer": data.get("offer"), "video": bool(data.get("video"))}, room=f"user:{target}")

@socketio.on("call_answer")
def call_answer(data):
    target = valid_target(data)
    if target:
        emit("call_answered", {"from_id": session["user_id"], "answer": data.get("answer")}, room=f"user:{target}")

@socketio.on("ice_candidate")
def ice_candidate(data):
    target = valid_target(data)
    if target:
        emit("ice_candidate", {"from_id": session["user_id"], "candidate": data.get("candidate")}, room=f"user:{target}")

@socketio.on("call_end")
def call_end(data):
    target = valid_target(data)
    if target:
        emit("call_ended", {"from_id": session["user_id"]}, room=f"user:{target}")

@app.errorhandler(500)
def server_error(error):
    app.logger.exception("Internal server error: %s", error)
    return "Внутренняя ошибка сервера. Проверьте консоль Pyto.", 500

init_db()
if __name__ == "__main__":
    import os

    port = int(os.environ.get("PORT", 5001))

    socketio.run(
        app,
        host="0.0.0.0",
        port=port,
        allow_unsafe_werkzeug=True
    )
