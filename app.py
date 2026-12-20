import os
import sqlite3
import json
import secrets
import re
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
room_members = {}  # room code -> {user_id: set(socket sid)}
sid_rooms = {}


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
            created_at TEXT NOT NULL,
            email TEXT,
            email_verified INTEGER NOT NULL DEFAULT 0,
            email_marketing INTEGER NOT NULL DEFAULT 0
        )""")
        # Safe migration for databases created by earlier NEXUS builds.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "email" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "email_verified" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1")
        if "email_marketing" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email_marketing INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE users SET email_verified=1 WHERE email_verified=0")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique ON users(email) WHERE email IS NOT NULL")
        conn.execute("""CREATE TABLE IF NOT EXISTS email_tokens (
            user_id INTEGER PRIMARY KEY,
            token_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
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
        conn.execute("""CREATE TABLE IF NOT EXISTS cinema_rooms (
            code TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            source_type TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            state_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(owner_id) REFERENCES users(id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS cinema_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(room_code) REFERENCES cinema_rooms(code) ON DELETE CASCADE,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS friendships (user_low INTEGER NOT NULL,user_high INTEGER NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(user_low,user_high),CHECK(user_low<user_high),FOREIGN KEY(user_low) REFERENCES users(id) ON DELETE CASCADE,FOREIGN KEY(user_high) REFERENCES users(id) ON DELETE CASCADE)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS friend_requests (id INTEGER PRIMARY KEY AUTOINCREMENT,sender_id INTEGER NOT NULL,recipient_id INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created_at TEXT NOT NULL,updated_at TEXT NOT NULL,FOREIGN KEY(sender_id) REFERENCES users(id) ON DELETE CASCADE,FOREIGN KEY(recipient_id) REFERENCES users(id) ON DELETE CASCADE)""")
        conn.execute("CREATE INDEX IF NOT EXISTS friend_requests_recipient ON friend_requests(recipient_id,status,id)")
        conn.execute("""CREATE TABLE IF NOT EXISTS watch_requests (id INTEGER PRIMARY KEY AUTOINCREMENT,sender_id INTEGER NOT NULL,recipient_id INTEGER NOT NULL,room_code TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created_at TEXT NOT NULL,updated_at TEXT NOT NULL,FOREIGN KEY(sender_id) REFERENCES users(id) ON DELETE CASCADE,FOREIGN KEY(recipient_id) REFERENCES users(id) ON DELETE CASCADE,FOREIGN KEY(room_code) REFERENCES cinema_rooms(code) ON DELETE CASCADE)""")
        conn.execute("CREATE INDEX IF NOT EXISTS watch_requests_recipient ON watch_requests(recipient_id,status,id)")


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
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        marketing_opt_in = 1 if request.form.get("email_marketing") == "yes" else 0
        if not (3 <= len(name) <= 24 and name.replace("_", "").isalnum()):
            flash("Логин: 3–24 символа, буквы, цифры и _")
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Укажи корректный адрес электронной почты.")
        elif len(password) < 10:
            flash("Пароль должен быть не короче 10 символов.")
        else:
            try:
                with db() as conn:
                    conn.execute(
                        "INSERT INTO users(username,password_hash,created_at,email,email_verified,email_marketing) VALUES(?,?,?,?,1,?)",
                        (name, generate_password_hash(password), utc_now(), email, marketing_opt_in),
                    )
                flash("Аккаунт создан. Теперь можно войти.")
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                flash("Такой логин или адрес почты уже зарегистрирован.")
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



@app.get("/cinema")
@logged_in
def cinema():
    return render_template(
        "cinema.html",
        username=session["username"],
        user_id=session["user_id"],
    )


def valid_video_source(source_type, source_url):
    source_type = str(source_type or "").lower()
    source_url = str(source_url or "").strip()
    if source_type not in ("youtube", "vk"):
        return False
    if not source_url.startswith(("https://", "http://")):
        return False
    from urllib.parse import urlparse
    host = (urlparse(source_url).hostname or "").lower()
    if source_type == "youtube":
        return host in ("youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com")
    return host == "vk.com" or host.endswith(".vk.com") or host == "vkvideo.ru" or host.endswith(".vkvideo.ru")


@app.post("/api/cinema/rooms")
@logged_in
def cinema_create_room():
    code = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8].upper()
    with db() as conn:
        conn.execute(
            "INSERT INTO cinema_rooms(code,owner_id,created_at,state_json) VALUES(?,?,?,?)",
            (code, session["user_id"], utc_now(), json.dumps({"playing": False, "currentTime": 0, "updatedAt": datetime.now(timezone.utc).timestamp()})),
        )
    return jsonify(code=code, url=url_for("cinema", room=code, _external=True))


@app.get("/api/cinema/rooms/<code>")
@logged_in
def cinema_get_room(code):
    with db() as conn:
        room = conn.execute(
            "SELECT code,owner_id,source_type,source_url,state_json FROM cinema_rooms WHERE code=?",
            (code.upper(),),
        ).fetchone()
    if not room:
        return jsonify(error="Кинозал не найден"), 404
    try:
        state = json.loads(room["state_json"] or "{}")
    except (TypeError, ValueError):
        state = {}
    participants = [{"id": uid, "name": get_username(uid)} for uid in room_members.get(room["code"], {})]
    return jsonify(
        code=room["code"], owner_id=room["owner_id"],
        source_type=room["source_type"], source_url=room["source_url"],
        state=state, is_owner=room["owner_id"] == session["user_id"], participants=participants
    )


@app.get("/api/rtc-config")
@logged_in
def rtc_config():
    servers = [{"urls": ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"]}]
    turn_url = os.environ.get("TURN_URL")
    if turn_url and os.environ.get("TURN_USERNAME") and os.environ.get("TURN_CREDENTIAL"):
        servers.append({"urls": turn_url.split(","), "username": os.environ["TURN_USERNAME"], "credential": os.environ["TURN_CREDENTIAL"]})
    return jsonify(iceServers=servers)


def are_friends(conn, a, b):
    low, high = sorted((int(a), int(b)))
    return conn.execute("SELECT 1 FROM friendships WHERE user_low=? AND user_high=?", (low, high)).fetchone() is not None


@app.get("/api/users")
@logged_in
def api_users():
    me=session["user_id"]; query=request.args.get("q", "").strip()[:40]
    with db() as conn:
        if query:
            rows=conn.execute("""SELECT u.id,u.username,CASE WHEN f.user_low IS NOT NULL THEN 'friend' WHEN EXISTS(SELECT 1 FROM friend_requests r WHERE r.status='pending' AND r.sender_id=u.id AND r.recipient_id=?) THEN 'incoming' WHEN EXISTS(SELECT 1 FROM friend_requests r WHERE r.status='pending' AND r.sender_id=? AND r.recipient_id=u.id) THEN 'outgoing' ELSE 'none' END relation FROM users u LEFT JOIN friendships f ON f.user_low=MIN(u.id,?) AND f.user_high=MAX(u.id,?) WHERE u.id<>? AND u.username LIKE ? COLLATE NOCASE ORDER BY u.username COLLATE NOCASE LIMIT 60""",(me,me,me,me,me,f"%{query}%")).fetchall()
        else:
            rows=conn.execute("SELECT u.id,u.username,'friend' relation FROM friendships f JOIN users u ON u.id=CASE WHEN f.user_low=? THEN f.user_high ELSE f.user_low END WHERE f.user_low=? OR f.user_high=? ORDER BY u.username COLLATE NOCASE",(me,me,me)).fetchall()
    return jsonify([{"id":r["id"],"username":r["username"],"relation":r["relation"],"online":bool(online.get(r["id"]))} for r in rows])


@app.get("/api/friends/requests")
@logged_in
def friend_requests_list():
    me=session["user_id"]
    with db() as conn:
        rows=conn.execute("SELECT r.id,r.sender_id,u.username FROM friend_requests r JOIN users u ON u.id=r.sender_id WHERE r.recipient_id=? AND r.status='pending' ORDER BY r.id DESC",(me,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/friends/request")
@logged_in
def friend_request_create():
    me=session["user_id"]; data=request.get_json(silent=True) or {}
    try: target=int(data.get("user_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректный пользователь"),400
    if target==me or not user_exists(target): return jsonify(error="Пользователь не найден"),404
    now=utc_now()
    with db() as conn:
        if are_friends(conn,me,target): return jsonify(error="Вы уже друзья"),409
        reverse=conn.execute("SELECT id FROM friend_requests WHERE sender_id=? AND recipient_id=? AND status='pending'",(target,me)).fetchone()
        if reverse: return jsonify(error="Пользователь уже отправил вам заявку. Примите её во входящих."),409
        if conn.execute("SELECT 1 FROM friend_requests WHERE sender_id=? AND recipient_id=? AND status='pending'",(me,target)).fetchone(): return jsonify(error="Заявка уже отправлена"),409
        cur=conn.execute("INSERT INTO friend_requests(sender_id,recipient_id,status,created_at,updated_at) VALUES(?,?,'pending',?,?)",(me,target,now,now))
        uname=conn.execute("SELECT username FROM users WHERE id=?",(me,)).fetchone()[0]
    socketio.emit("friend_request_received",{"id":cur.lastrowid,"sender_id":me,"sender_name":uname},room=f"user:{target}")
    return jsonify(ok=True)


@app.post("/api/friends/respond")
@logged_in
def friend_request_respond():
    me=session["user_id"]; data=request.get_json(silent=True) or {}
    try: rid=int(data.get("request_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректная заявка"),400
    action=data.get("action")
    if action not in ("accept","decline"): return jsonify(error="Некорректное действие"),400
    now=utc_now()
    with db() as conn:
        row=conn.execute("SELECT sender_id FROM friend_requests WHERE id=? AND recipient_id=? AND status='pending'",(rid,me)).fetchone()
        if not row: return jsonify(error="Заявка не найдена"),404
        sender=row["sender_id"]; conn.execute("UPDATE friend_requests SET status=?,updated_at=? WHERE id=?",("accepted" if action=="accept" else "declined",now,rid))
        if action=="accept":
            low,high=sorted((me,sender)); conn.execute("INSERT OR IGNORE INTO friendships(user_low,user_high,created_at) VALUES(?,?,?)",(low,high,now))
    socketio.emit("friend_list_changed",{},room=f"user:{sender}"); socketio.emit("friend_list_changed",{},room=f"user:{me}")
    return jsonify(ok=True)


@app.get("/api/watch/requests")
@logged_in
def watch_requests_list():
    me=session["user_id"]
    with db() as conn:
        rows=conn.execute("SELECT r.id,r.sender_id,r.room_code,u.username FROM watch_requests r JOIN users u ON u.id=r.sender_id WHERE r.recipient_id=? AND r.status='pending' ORDER BY r.id DESC",(me,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/watch/request")
@logged_in
def watch_request_create():
    me=session["user_id"]; data=request.get_json(silent=True) or {}
    try: target=int(data.get("user_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректный пользователь"),400
    code=str(data.get("room_code","")).upper()[:16]
    if target==me or not user_exists(target): return jsonify(error="Пользователь не найден"),404
    with db() as conn:
        if not are_friends(conn,me,target): return jsonify(error="Приглашать можно только друзей"),403
        room=conn.execute("SELECT owner_id FROM cinema_rooms WHERE code=?",(code,)).fetchone()
        if not room or room["owner_id"]!=me: return jsonify(error="Создайте свой кинозал перед отправкой предложения"),400
        now=utc_now(); conn.execute("UPDATE watch_requests SET status='cancelled',updated_at=? WHERE sender_id=? AND recipient_id=? AND status='pending'",(now,me,target))
        cur=conn.execute("INSERT INTO watch_requests(sender_id,recipient_id,room_code,status,created_at,updated_at) VALUES(?,?,?,'pending',?,?)",(me,target,code,now,now))
        uname=conn.execute("SELECT username FROM users WHERE id=?",(me,)).fetchone()[0]
    socketio.emit("watch_request_received",{"id":cur.lastrowid,"sender_id":me,"sender_name":uname,"room_code":code},room=f"user:{target}")
    return jsonify(ok=True)


@app.post("/api/watch/respond")
@logged_in
def watch_request_respond():
    me=session["user_id"]; data=request.get_json(silent=True) or {}
    try: rid=int(data.get("request_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректная заявка"),400
    action=data.get("action")
    if action not in ("accept","decline"): return jsonify(error="Некорректное действие"),400
    with db() as conn:
        row=conn.execute("SELECT sender_id,room_code FROM watch_requests WHERE id=? AND recipient_id=? AND status='pending'",(rid,me)).fetchone()
        if not row: return jsonify(error="Предложение не найдено"),404
        valid=conn.execute("SELECT 1 FROM cinema_rooms WHERE code=?",(row["room_code"],)).fetchone()
        status="accepted" if action=="accept" and valid else "declined"
        conn.execute("UPDATE watch_requests SET status=?,updated_at=? WHERE id=?",(status,utc_now(),rid))
        sender=row["sender_id"]; code=row["room_code"]
    socketio.emit("watch_request_updated", {"status":status,"user_id":me}, room=f"user:{sender}")
    return jsonify(ok=True,room_url=url_for("cinema",room=code,_external=True) if status=="accepted" else None)


@app.get("/api/messages/<int:other>")
@logged_in
def api_messages(other):
    me = session["user_id"]
    if other == me or not user_exists(other):
        return jsonify({"error": "Пользователь не найден"}), 404
    with db() as conn:
        if not are_friends(conn, me, other):
            return jsonify({"error": "Сначала добавьте пользователя в друзья"}), 403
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
    for code in list(sid_rooms.pop(request.sid, set())):
        members = room_members.get(code, {})
        if user_id in members:
            members[user_id].discard(request.sid)
            if not members[user_id]:
                members.pop(user_id, None)
                emit("cinema_member_left", {"id": user_id}, room=f"cinema:{code}")
        if not members:
            room_members.pop(code, None)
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
        if not are_friends(conn, me, target):
            emit("message_error", {"message": "Переписка доступна только между друзьями"})
            return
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



def cinema_room_exists(code):
    with db() as conn:
        return conn.execute("SELECT 1 FROM cinema_rooms WHERE code=?", (str(code).upper(),)).fetchone() is not None


@socketio.on("cinema_join")
def cinema_join(data):
    if not session.get("user_id") or not isinstance(data, dict):
        return
    code = str(data.get("code", "")).upper()[:16]
    with db() as conn:
        room = conn.execute(
            "SELECT code,owner_id,source_type,source_url,state_json FROM cinema_rooms WHERE code=?",
            (code,),
        ).fetchone()
    if not room:
        emit("cinema_error", {"message": "Кинозал не найден"})
        return
    join_room(f"cinema:{code}")
    members = room_members.setdefault(code, {})
    is_new_participant = session["user_id"] not in members
    members.setdefault(session["user_id"], set()).add(request.sid)
    sid_rooms.setdefault(request.sid, set()).add(code)
    participants = [{"id": uid, "name": get_username(uid)} for uid in members]
    if is_new_participant:
        emit("cinema_member_joined", {"id": session["user_id"], "name": session.get("username")}, room=f"cinema:{code}", include_self=False)
    try:
        state = json.loads(room["state_json"] or "{}")
    except (TypeError, ValueError):
        state = {}
    emit("cinema_snapshot", {
        "code": code, "owner_id": room["owner_id"],
        "source_type": room["source_type"], "source_url": room["source_url"],
        "state": state, "user_id": session["user_id"], "participants": participants
    })


@socketio.on("cinema_source")
def cinema_source(data):
    me = session.get("user_id")
    if not me or not isinstance(data, dict):
        return
    code = str(data.get("code", "")).upper()[:16]
    source_type = str(data.get("source_type", "")).lower()
    source_url = str(data.get("source_url", "")).strip()[:2000]
    if not valid_video_source(source_type, source_url):
        emit("cinema_error", {"message": "Поддерживается ссылка YouTube или VK Видео"})
        return
    with db() as conn:
        room = conn.execute("SELECT owner_id FROM cinema_rooms WHERE code=?", (code,)).fetchone()
        if not room or room["owner_id"] != me:
            emit("cinema_error", {"message": "Только создатель кинозала может менять фильм"})
            return
        conn.execute(
            "UPDATE cinema_rooms SET source_type=?,source_url=?,state_json=? WHERE code=?",
            (source_type, source_url, json.dumps({"playing": False, "currentTime": 0, "updatedAt": datetime.now(timezone.utc).timestamp()}), code),
        )
    emit("cinema_source_changed", {
        "source_type": source_type, "source_url": source_url,
        "state": {"playing": False, "currentTime": 0}
    }, room=f"cinema:{code}")


@socketio.on("cinema_control")
def cinema_control(data):
    me = session.get("user_id")
    if not me or not isinstance(data, dict):
        return
    code = str(data.get("code", "")).upper()[:16]
    action = str(data.get("action", ""))
    if action not in ("play", "pause", "seek") or me not in room_members.get(code, {}):
        return
    try:
        current = max(0.0, min(float(data.get("currentTime", 0)), 86400.0))
    except (TypeError, ValueError):
        return
    with db() as conn:
        room = conn.execute("SELECT owner_id,state_json FROM cinema_rooms WHERE code=?", (code,)).fetchone()
        if not room:
            return
        try:
            state = json.loads(room["state_json"] or "{}")
        except (TypeError, ValueError):
            state = {}
        now_ts = datetime.now(timezone.utc).timestamp()
        was_playing = bool(state.get("playing", False))
        state["currentTime"] = current
        state["playing"] = False if action == "pause" else (True if action == "play" else was_playing)
        state["updatedAt"] = now_ts
        state["startedAt"] = now_ts if state["playing"] else None
        conn.execute("UPDATE cinema_rooms SET state_json=? WHERE code=?", (json.dumps(state), code))
    emit("cinema_remote_control", {
        "action": action, "currentTime": current,
        "playing": state["playing"], "updatedAt": state["updatedAt"],
        "from_id": me
    }, room=f"cinema:{code}", include_self=False)


def get_username(uid):
    with db() as conn:
        row = conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
    return row["username"] if row else "Участник"


@app.get("/api/cinema/rooms/<code>/messages")
@logged_in
def cinema_room_messages(code):
    code = code.upper()[:16]
    user_id = session.get("user_id")
    if user_id not in room_members.get(code, {}):
        return jsonify(error="Сначала войдите в кинозал"), 403
    with db() as conn:
        rows = conn.execute("SELECT username,body,created_at FROM cinema_messages WHERE room_code=? ORDER BY id DESC LIMIT 100", (code.upper(),)).fetchall()
    return jsonify([{"username":r["username"],"body":r["body"],"created_at":r["created_at"]} for r in reversed(rows)])


@socketio.on("cinema_chat_message")
def cinema_chat_message(data):
    me = session.get("user_id")
    if not me or not isinstance(data, dict): return
    code = str(data.get("code", "")).upper()[:16]
    body = str(data.get("body", "")).strip()[:1500]
    if not body or request.sid not in [sid for sids in room_members.get(code, {}).values() for sid in sids]: return
    username = session.get("username", "Участник")
    now = utc_now()
    with db() as conn:
        conn.execute("INSERT INTO cinema_messages(room_code,user_id,username,body,created_at) VALUES(?,?,?,?,?)", (code,me,username,body,now))
    emit("cinema_chat_message", {"username":username,"body":body,"created_at":now,"user_id":me}, room=f"cinema:{code}")


@socketio.on("cinema_signal")
def cinema_signal(data):
    me = session.get("user_id")
    if not me or not isinstance(data, dict): return
    code = str(data.get("code", "")).upper()[:16]
    try: target = int(data.get("target_id"))
    except (TypeError, ValueError): return
    members = room_members.get(code, {})
    if me not in members or target not in members: return
    payload = data.get("payload")
    if not isinstance(payload, dict): return
    signal = {"from_id":me,"from_name":session.get("username"),"payload":payload}
    # Deliver only to this participant's sockets in this room, not every tab/account session.
    for target_sid in list(members.get(target, set())):
        emit("cinema_signal", signal, to=target_sid)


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
