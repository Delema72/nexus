import os
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", str(BASE_DIR / "nexus.db")))
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, template_folder="templates", static_folder="static")
secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    # Local-development fallback. Set SECRET_KEY in Render environment variables.
    secret_key = "dev-only-change-this-secret-before-deploying"
    app.logger.warning("SECRET_KEY is not set; using an insecure development key.")
app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
    MAX_CONTENT_LENGTH=1 * 1024 * 1024,
)

# One process is intentional: online presence is held in memory.
socketio = SocketIO(
    app,
    async_mode="threading",
    cors_allowed_origins=[],
    logger=False,
    engineio_logger=False,
)
online = {}


def db():
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            recipient_id INTEGER NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(sender_id) REFERENCES users(id),
            FOREIGN KEY(recipient_id) REFERENCES users(id)
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS msg_pair ON messages(sender_id, recipient_id, id)"
        )


def logged_in(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return inner


def user_exists(uid):
    with db() as conn:
        return conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is not None


@app.get("/health")
def health():
    try:
        with db() as conn:
            conn.execute("SELECT 1")
        return jsonify(status="ok"), 200
    except sqlite3.Error:
        app.logger.exception("Database health check failed")
        return jsonify(status="error"), 500


@app.get("/")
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
                with db() as conn:
                    cur = conn.execute(
                        "INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                        (name, generate_password_hash(password), utc_now()),
                    )
                    user_id = cur.lastrowid
                session.clear()
                session["user_id"] = user_id
                session["username"] = name
                return redirect(url_for("chat"))
            except sqlite3.IntegrityError:
                flash("Этот логин уже занят.")
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with db() as conn:
            user = conn.execute(
                "SELECT id, username, password_hash FROM users WHERE username=? COLLATE NOCASE",
                (name,),
            ).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("chat"))
        flash("Неверный логин или пароль.")
    return render_template("auth.html", mode="login")


@app.post("/logout")
@logged_in
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/chat")
@logged_in
def chat():
    return render_template(
        "chat.html",
        username=session["username"],
        user_id=session["user_id"],
    )


@app.get("/api/users")
@logged_in
def api_users():
    user_id = session["user_id"]
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username FROM users WHERE id<>? ORDER BY username COLLATE NOCASE",
            (user_id,),
        ).fetchall()
    return jsonify([
        {"id": row["id"], "username": row["username"], "online": bool(online.get(row["id"]))}
        for row in rows
    ])


@app.get("/api/messages/<int:other>")
@logged_in
def api_messages(other):
    me = session["user_id"]
    if other == me or not user_exists(other):
        return jsonify({"error": "Пользователь не найден"}), 404
    with db() as conn:
        rows = conn.execute("""
            SELECT id, sender_id, recipient_id, body, created_at
            FROM (
                SELECT id, sender_id, recipient_id, body, created_at
                FROM messages
                WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)
                ORDER BY id DESC
                LIMIT 300
            )
            ORDER BY id ASC
        """, (me, other, other, me)).fetchall()
    result = []
    for row in rows:
        stamp = datetime.fromisoformat(row["created_at"])
        result.append({
            "id": row["id"],
            "sender_id": row["sender_id"],
            "recipient_id": row["recipient_id"],
            "body": row["body"],
            "time": stamp.astimezone().strftime("%H:%M"),
        })
    return jsonify(result)


@socketio.on("connect")
def connected(auth=None):
    user_id = session.get("user_id")
    if not user_id:
        return False
    online.setdefault(user_id, set()).add(request.sid)
    join_room(f"user:{user_id}")
    emit("presence", {"user_id": user_id, "online": True}, broadcast=True)


@socketio.on("disconnect")
def disconnected(reason=None):
    user_id = session.get("user_id")
    if user_id is None:
        return
    sockets = online.get(user_id, set())
    sockets.discard(request.sid)
    if not sockets:
        online.pop(user_id, None)
        emit("presence", {"user_id": user_id, "online": False}, broadcast=True)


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

    now = utc_now()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO messages(sender_id,recipient_id,body,created_at) VALUES(?,?,?,?)",
            (me, target, body, now),
        )
        message_id = cur.lastrowid
    payload = {
        "id": message_id,
        "sender_id": me,
        "recipient_id": target,
        "body": body,
        "time": datetime.fromisoformat(now).astimezone().strftime("%H:%M"),
    }
    emit("new_message", payload, room=f"user:{me}")
    emit("new_message", payload, room=f"user:{target}")


def valid_target(data):
    if not isinstance(data, dict):
        return None
    try:
        target = int(data.get("target_id"))
    except (TypeError, ValueError):
        return None
    me = session.get("user_id")
    return target if me and target != me and user_exists(target) else None


@socketio.on("call_offer")
def call_offer(data):
    target = valid_target(data)
    if target:
        emit(
            "incoming_call",
            {
                "from_id": session["user_id"],
                "from_name": session.get("username"),
                "offer": data.get("offer"),
                "video": bool(data.get("video")),
            },
            room=f"user:{target}",
        )


@socketio.on("call_answer")
def call_answer(data):
    target = valid_target(data)
    if target:
        emit(
            "call_answered",
            {"from_id": session["user_id"], "answer": data.get("answer")},
            room=f"user:{target}",
        )


@socketio.on("ice_candidate")
def ice_candidate(data):
    target = valid_target(data)
    if target:
        emit(
            "ice_candidate",
            {"from_id": session["user_id"], "candidate": data.get("candidate")},
            room=f"user:{target}",
        )


@socketio.on("call_end")
def call_end(data):
    target = valid_target(data)
    if target:
        emit("call_ended", {"from_id": session["user_id"]}, room=f"user:{target}")


@app.errorhandler(500)
def server_error(error):
    app.logger.exception("Unhandled server error: %s", error)
    return "Внутренняя ошибка сервера. Проверьте логи приложения.", 500


init_db()

if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
