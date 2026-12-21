import os
import sqlite3
import json
import secrets
import re
import urllib.parse
import urllib.request
import mimetypes
import privacy
import music
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", str(BASE_DIR / "nexus.db")))
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(BASE_DIR / "uploads")))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, template_folder="templates", static_folder="static")
secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    # Local-development fallback. Set SECRET_KEY in Render environment variables.
    secret_file = DATABASE_PATH.parent / ".nexus-secret"
    if not secret_file.exists():
        secret_file.write_text(secrets.token_hex(32))
        secret_file.chmod(0o600)
    secret_key = secret_file.read_text().strip()
    app.logger.warning("SECRET_KEY is not set; using a generated local key.")
app.config.update(
    SECRET_KEY=secret_key,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    MAX_CONTENT_LENGTH=32 * 1024 * 1024,
)

# One process is intentional: online presence is held in memory.
socketio = SocketIO(
    app,
    async_mode="threading",
    cors_allowed_origins=None,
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
    return datetime.now(timezone.utc).isoformat()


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
        for col, definition in {"display_name":"TEXT", "bio":"TEXT NOT NULL DEFAULT ''", "avatar":"TEXT", "city":"TEXT", "website":"TEXT", "role":"TEXT NOT NULL DEFAULT 'user'", "is_banned":"INTEGER NOT NULL DEFAULT 0"}.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {definition}")
        admin_names = [x.strip().lower() for x in os.environ.get("ADMIN_USERNAMES", "").split(",") if x.strip()]
        for admin_name in admin_names:
            conn.execute("UPDATE users SET role='admin' WHERE username=? COLLATE NOCASE", (admin_name,))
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
        conn.execute("CREATE TABLE IF NOT EXISTS music_tracks (id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,title TEXT NOT NULL,artist TEXT NOT NULL DEFAULT '',filename TEXT NOT NULL,created_at TEXT NOT NULL,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)")
        conn.execute("CREATE INDEX IF NOT EXISTS music_tracks_user ON music_tracks(user_id, id DESC)")
        conn.execute("CREATE TABLE IF NOT EXISTS communities (id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,slug TEXT UNIQUE NOT NULL,description TEXT NOT NULL DEFAULT '',owner_id INTEGER NOT NULL,created_at TEXT NOT NULL,FOREIGN KEY(owner_id) REFERENCES users(id))")
        conn.execute("CREATE TABLE IF NOT EXISTS community_members (community_id INTEGER NOT NULL,user_id INTEGER NOT NULL,role TEXT NOT NULL DEFAULT 'member',joined_at TEXT NOT NULL,PRIMARY KEY(community_id,user_id),FOREIGN KEY(community_id) REFERENCES communities(id) ON DELETE CASCADE,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)")
        conn.execute("CREATE TABLE IF NOT EXISTS moderation_reports (id INTEGER PRIMARY KEY AUTOINCREMENT,reporter_id INTEGER NOT NULL,target_type TEXT NOT NULL,target_id INTEGER NOT NULL,reason TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'open',created_at TEXT NOT NULL,FOREIGN KEY(reporter_id) REFERENCES users(id))")
        conn.execute("CREATE TABLE IF NOT EXISTS community_posts (id INTEGER PRIMARY KEY AUTOINCREMENT,community_id INTEGER NOT NULL,user_id INTEGER NOT NULL,body TEXT NOT NULL,created_at TEXT NOT NULL,FOREIGN KEY(community_id) REFERENCES communities(id) ON DELETE CASCADE,FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)")


def logged_in(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        with db() as conn:
            state = privacy.authorized(conn,session["user_id"],session.get("auth_epoch",0))
        if not state:
            session.clear()
            flash("Доступ к аккаунту ограничен.")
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
    return redirect(url_for("feed") if session.get("user_id") else url_for("login"))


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
        elif password != request.form.get("confirm_password", password):
            flash("Пароли не совпадают.")
        elif not 6 <= len(password) <= 128:
            flash("Пароль должен быть не короче 6 символов.")
        else:
            try:
                with db() as conn:
                    conn.execute(
                        "INSERT INTO users(username,password_hash,created_at,email,email_verified,email_marketing) VALUES(?,?,?,?,0,?)",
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
                "SELECT id, username, password_hash, is_banned, auth_epoch FROM users WHERE username=? COLLATE NOCASE OR email=? COLLATE NOCASE",
                (name,name),
            ).fetchone()
        if user and not user["is_banned"] and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["auth_epoch"] = user["auth_epoch"]
            return redirect(url_for("feed"))
        flash("Неверный логин или пароль.")
    return render_template("auth.html", mode="login")


@app.post("/logout")
@logged_in
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/feed")
@logged_in
def feed():
    with db() as conn:
        profile_row = conn.execute("SELECT username,display_name,avatar FROM users WHERE id=?", (session["user_id"],)).fetchone()
    return render_template("feed.html", user=profile_row, username=session["username"])


@app.get("/other")
@logged_in
def other():
    return render_template("other.html", username=session["username"])


@app.get("/chat")
@logged_in
def chat():
    with db() as conn:
        profile_row=conn.execute("SELECT role,avatar FROM users WHERE id=?",(session["user_id"],)).fetchone()
    role=profile_row["role"]
    return render_template(
        "chat.html",
        username=session["username"],
        user_id=session["user_id"],
        role=role,
        avatar=profile_row["avatar"],
    )



@app.get("/profile")
@logged_in
def profile():
    with db() as conn:
        user = conn.execute("SELECT username,display_name,bio,avatar,city,website,role FROM users WHERE id=?", (session["user_id"],)).fetchone()
    return render_template("profile.html", user=user, username=session["username"])


@app.post("/profile")
@logged_in
def profile_update():
    display_name=request.form.get("display_name", "").strip()[:40]
    bio=request.form.get("bio", "").strip()[:500]
    city=request.form.get("city", "").strip()[:80]
    website=request.form.get("website", "").strip()[:160]
    avatar=request.files.get("avatar")
    avatar_path=None
    if avatar and avatar.filename:
        ext=Path(secure_filename(avatar.filename)).suffix.lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            flash("Аватар должен быть PNG, JPG или WEBP.")
            return redirect(url_for("profile"))
        data=avatar.read(3*1024*1024+1)
        if len(data)>3*1024*1024:
            flash("Размер аватара не должен превышать 3 МБ.")
            return redirect(url_for("profile"))
        filename=f"avatar_{session['user_id']}_{secrets.token_hex(8)}{ext}"
        (UPLOAD_DIR/filename).write_bytes(data)
        avatar_path=filename
    with db() as conn:
        if avatar_path:
            old=conn.execute("SELECT avatar FROM users WHERE id=?",(session["user_id"],)).fetchone()[0]
            conn.execute("UPDATE users SET display_name=?,bio=?,city=?,website=?,avatar=? WHERE id=?",(display_name,bio,city,website,avatar_path,session["user_id"]))
            if old:
                try: (UPLOAD_DIR/Path(old).name).unlink(missing_ok=True)
                except OSError: pass
        else:
            conn.execute("UPDATE users SET display_name=?,bio=?,city=?,website=? WHERE id=?",(display_name,bio,city,website,session["user_id"]))
    flash("Профиль обновлён.")
    return redirect(url_for("profile"))


@app.get("/uploads/<path:filename>")
@logged_in
def uploaded_file(filename):
    from flask import send_from_directory
    safe=secure_filename(Path(filename).name)
    if safe != filename or not (UPLOAD_DIR/safe).is_file():
        return "Not found",404
    # Published music is available to every signed-in NEXUS user.
    if safe.startswith("track_"):
        with db() as conn:
            owner=conn.execute("SELECT u.is_banned FROM music_tracks t JOIN users u ON u.id=t.user_id WHERE t.filename=?",(safe,)).fetchone()
        if not owner or owner[0]:return "Not found",404
    return send_from_directory(UPLOAD_DIR,safe,conditional=True)


@app.get("/music")
@logged_in
def music_page():
    return render_template("music.html", username=session["username"])


@app.get("/api/music/search")
@logged_in
def music_search():
    query=request.args.get("q", "").strip()[:100]
    client_id=os.environ.get("JAMENDO_CLIENT_ID", "559fef55").strip()
    if not client_id:
        return jsonify(error="Каталог Jamendo ещё не подключён. Добавь JAMENDO_CLIENT_ID в переменные Render.",tracks=[],setup_required=True),503
    params={"client_id":client_id,"format":"json","limit":30,"audioformat":"mp32","include":"licenses","type":"single albumtrack"}
    if query: params["search"]=query
    endpoint="https://api.jamendo.com/v3.0/tracks/?"+urllib.parse.urlencode(params)
    try:
        req=urllib.request.Request(endpoint,headers={"User-Agent":"NEXUS-Messenger/1.0"})
        with urllib.request.urlopen(req,timeout=12) as response:
            payload=json.loads(response.read(2_000_000).decode("utf-8"))
        if payload.get("headers",{}).get("status")!="success":
            raise ValueError(payload.get("headers",{}).get("error_message") or "Jamendo API error")
        tracks=[]
        for t in payload.get("results",[]):
            license_url=(t.get("license_ccurl") or "").replace("http://creativecommons.org/","https://creativecommons.org/")
            if not t.get("audio") or not license_url: continue
            tracks.append({"id":t.get("id"),"title":t.get("name","Без названия"),"artist":t.get("artist_name") or "Неизвестный исполнитель","duration":int(float(t.get("duration") or 0)),"cover":t.get("album_image") or t.get("image"),"audio":t.get("audio"),"source":"Jamendo","license":license_url,"source_url":t.get("shareurl") or t.get("shorturl") or "https://www.jamendo.com"})
        return jsonify(tracks=tracks,source="Jamendo")
    except Exception as exc:
        app.logger.warning("Jamendo catalog unavailable: %s",exc)
        return jsonify(error="Каталог Jamendo временно недоступен. Проверь JAMENDO_CLIENT_ID и попробуй позже.",tracks=[]),502


@app.get("/api/music/mine")
@logged_in
def music_mine():
    with db() as conn:
        rows=conn.execute("SELECT t.* FROM music_tracks t JOIN users u ON u.id=t.user_id WHERE u.is_banned=0 AND (t.user_id=? OR EXISTS(SELECT 1 FROM music_favorites f WHERE f.track_id=t.id AND f.user_id=?)) ORDER BY t.id DESC",(session["user_id"],session["user_id"])).fetchall()
        return jsonify([music.record(r,session["user_id"]) for r in rows])


@app.post("/api/music/upload")
@app.post("/api/music/import-vk")
@logged_in
def music_upload():
    vk=request.path.endswith("import-vk")
    if request.form.get("rights")!="1":
        return jsonify(error="Подтверди право на публикацию для всех пользователей"),400
    info=dict(source_url=None,vk_kind=None,vk_owner=None,vk_item=None,vk_key=None)
    if vk:
        try: info=music.vk_link(request.form.get("source_url",""))
        except ValueError as exc:return jsonify(error=str(exc)),400
    f=request.files.get("audio")
    title=(request.form.get("title") or "").strip()[:120]
    artist=(request.form.get("artist") or "").strip()[:120]
    raw=None;filename=""
    if f and f.filename:
        ext=Path(f.filename).suffix.lower()
        if ext not in (".mp3",".ogg",".wav",".m4a",".aac",".flac",".opus"):
            return jsonify(error="Поддерживаются MP3, OGG, WAV, M4A, AAC, FLAC и OPUS"),400
        raw=f.read(25*1024*1024+1)
        if len(raw)>25*1024*1024: return jsonify(error="Максимальный размер файла 25 МБ"),413
        if not music.audio_valid(ext,raw):return jsonify(error="Файл не похож на выбранный аудиоформат"),400
        filename=f"track_{session['user_id']}_{secrets.token_hex(16)}{ext}"
        if not title:title=Path(f.filename.replace(chr(92),"/")).stem[:120] or "Моя музыка"
    elif not vk:
        return jsonify(error="Выбери аудиофайл"),400
    if not title:return jsonify(error="Укажи название трека или плейлиста"),400
    if vk and raw and info["vk_kind"]=="playlist":
        return jsonify(error="Для аудиофайла укажи ссылку на отдельный трек, а не плейлист"),400
    uid=session["user_id"]
    try:
        if raw is not None:(UPLOAD_DIR/filename).write_bytes(raw)
        with db() as conn:
            cur=conn.execute("INSERT INTO music_tracks(user_id,title,artist,filename,created_at,source,source_url,vk_kind,vk_owner,vk_item,vk_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(uid,title,artist or (session["username"] if not vk else ""),filename,utc_now(),"vk" if vk else "upload",info["source_url"],info["vk_kind"],info["vk_owner"],info["vk_item"],info["vk_key"]))
            row=conn.execute("SELECT * FROM music_tracks WHERE id=?",(cur.lastrowid,)).fetchone()
    except Exception:
        if filename:(UPLOAD_DIR/filename).unlink(missing_ok=True)
        raise
    return jsonify(ok=True,**music.record(row,uid))


@app.delete("/api/music/<int:track_id>")
@logged_in
def music_delete(track_id):
    uid=session["user_id"]
    with db() as conn:
        row=conn.execute("SELECT filename FROM music_tracks WHERE id=? AND user_id=?",(track_id,uid)).fetchone()
        if not row: return jsonify(error="Удалять публикацию может только её автор"),403
        conn.execute("DELETE FROM music_tracks WHERE id=?",(track_id,))
    if row["filename"]:
        try: (UPLOAD_DIR/Path(row["filename"]).name).unlink(missing_ok=True)
        except OSError: pass
    return jsonify(ok=True)


@app.get("/communities")
@logged_in
def communities_page():
    return render_template("communities.html", username=session["username"])


@app.get("/api/communities")
@logged_in
def communities_list():
    with db() as conn:
        rows=conn.execute("SELECT c.id,c.name,c.slug,c.description,c.owner_id,u.username owner,COUNT(m.user_id) members,EXISTS(SELECT 1 FROM community_members mine WHERE mine.community_id=c.id AND mine.user_id=?) joined FROM communities c JOIN users u ON u.id=c.owner_id LEFT JOIN community_members m ON m.community_id=c.id GROUP BY c.id ORDER BY c.id DESC LIMIT 100",(session["user_id"],)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/communities")
@logged_in
def community_create():
    data=request.get_json(silent=True) or {}; name=str(data.get("name","")).strip()[:60]; desc=str(data.get("description","")).strip()[:500]
    if len(name)<3: return jsonify(error="Название должно быть не короче 3 символов"),400
    slug=secrets.token_urlsafe(7).replace("-","").replace("_","").lower()
    with db() as conn:
        cur=conn.execute("INSERT INTO communities(name,slug,description,owner_id,created_at) VALUES(?,?,?,?,?)",(name,slug,desc,session["user_id"],utc_now()))
        conn.execute("INSERT INTO community_members(community_id,user_id,role,joined_at) VALUES(?,?,'owner',?)",(cur.lastrowid,session["user_id"],utc_now()))
    return jsonify(ok=True,id=cur.lastrowid)


@app.post("/api/communities/<int:community_id>/join")
@logged_in
def community_join(community_id):
    with db() as conn:
        exists=conn.execute("SELECT 1 FROM communities WHERE id=?",(community_id,)).fetchone()
        if not exists: return jsonify(error="Сообщество не найдено"),404
        conn.execute("INSERT OR IGNORE INTO community_members(community_id,user_id,role,joined_at) VALUES(?,?,'member',?)",(community_id,session["user_id"],utc_now()))
    return jsonify(ok=True)


@app.get("/communities/<int:community_id>")
@logged_in
def community_detail(community_id):
    with db() as conn:
        community=conn.execute("SELECT c.*,u.username owner FROM communities c JOIN users u ON u.id=c.owner_id WHERE c.id=?",(community_id,)).fetchone()
        member=conn.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(community_id,session["user_id"])).fetchone()
    if not community: return "Сообщество не найдено",404
    return render_template("community_detail.html",community=community,member=bool(member),username=session["username"])


@app.get("/api/communities/<int:community_id>/posts")
@logged_in
def community_posts(community_id):
    with db() as conn:
        member=conn.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(community_id,session["user_id"])).fetchone()
        if not member: return jsonify(error="Сначала вступи в сообщество"),403
        rows=conn.execute("SELECT p.id,p.body,p.created_at,u.username,u.display_name,u.avatar FROM community_posts p JOIN users u ON u.id=p.user_id WHERE p.community_id=? ORDER BY p.id DESC LIMIT 100",(community_id,)).fetchall()
    return jsonify([dict(r,avatar=url_for("uploaded_file",filename=r["avatar"]) if r["avatar"] else None) for r in rows])


@app.post("/api/communities/<int:community_id>/posts")
@logged_in
def community_post_create(community_id):
    data=request.get_json(silent=True) or {}; body=str(data.get("body","")).strip()[:3000]
    if not body: return jsonify(error="Напиши текст сообщения"),400
    with db() as conn:
        member=conn.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(community_id,session["user_id"])).fetchone()
        if not member: return jsonify(error="Сначала вступи в сообщество"),403
        conn.execute("INSERT INTO community_posts(community_id,user_id,body,created_at) VALUES(?,?,?,?)",(community_id,session["user_id"],body,utc_now()))
    return jsonify(ok=True)


def admin_required(fn):
    @wraps(fn)
    def inner(*args,**kwargs):
        with db() as conn:
            row=conn.execute("SELECT role FROM users WHERE id=?",(session.get("user_id"),)).fetchone() if session.get("user_id") else None
        if not row or row["role"] not in ("admin", "moderator"): return "Доступ запрещён",403
        return fn(*args,**kwargs)
    return inner


@app.get("/admin")
@logged_in
@admin_required
def admin_page():
    return render_template("admin.html", username=session["username"])


@app.get("/api/admin/overview")
@logged_in
@admin_required
def admin_overview():
    with db() as conn:
        actor=conn.execute("SELECT role FROM users WHERE id=?",(session["user_id"],)).fetchone()
        users=conn.execute("SELECT id,username,email,role,is_banned,created_at FROM users ORDER BY id DESC LIMIT 200").fetchall() if actor and actor["role"]=="admin" else []
        reports=conn.execute("SELECT r.*,u.username reporter FROM moderation_reports r JOIN users u ON u.id=r.reporter_id WHERE r.status='open' ORDER BY r.id DESC LIMIT 100").fetchall()
        counts={"users":conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],"communities":conn.execute("SELECT COUNT(*) FROM communities").fetchone()[0],"tracks":conn.execute("SELECT COUNT(*) FROM music_tracks").fetchone()[0]}
    return jsonify(users=[dict(x) for x in users],reports=[dict(x) for x in reports],counts=counts)


@app.post("/api/admin/user")
@logged_in
@admin_required
def admin_user_action():
    with db() as conn:
        actor=conn.execute("SELECT role FROM users WHERE id=?",(session["user_id"],)).fetchone()
    if not actor or actor["role"]!="admin": return jsonify(error="Только администратор может менять роли и блокировки"),403
    data=request.get_json(silent=True) or {}
    try: target=int(data.get("user_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректный пользователь"),400
    action=data.get("action")
    if target==session["user_id"]: return jsonify(error="Нельзя менять собственную учётную запись"),400
    if action not in ("ban","unban","moderator","user"): return jsonify(error="Некорректное действие"),400
    with db() as conn:
        if action in ("ban","unban"): conn.execute("UPDATE users SET is_banned=? WHERE id=?",(1 if action=="ban" else 0,target))
        else: conn.execute("UPDATE users SET role=? WHERE id=?",("moderator" if action=="moderator" else "user",target))
    return jsonify(ok=True)


@app.post("/api/moderation/report")
@logged_in
def moderation_report():
    data=request.get_json(silent=True) or {}; typ=str(data.get("target_type","")); reason=str(data.get("reason","")).strip()[:500]
    try: target=int(data.get("target_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректная цель"),400
    if typ not in ("user","community","track") or not reason: return jsonify(error="Укажи причину"),400
    with db() as conn: conn.execute("INSERT INTO moderation_reports(reporter_id,target_type,target_id,reason,created_at) VALUES(?,?,?,?,?)",(session["user_id"],typ,target,reason,utc_now()))
    return jsonify(ok=True)


@app.post("/api/admin/report/resolve")
@logged_in
@admin_required
def admin_report_resolve():
    data=request.get_json(silent=True) or {}
    try: rid=int(data.get("report_id"))
    except (TypeError,ValueError): return jsonify(error="Некорректная жалоба"),400
    with db() as conn: conn.execute("UPDATE moderation_reports SET status='resolved' WHERE id=? AND status='open'",(rid,))
    return jsonify(ok=True)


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
            rows=conn.execute("""SELECT u.id,u.username,u.display_name,u.avatar,CASE WHEN f.user_low IS NOT NULL THEN 'friend' WHEN EXISTS(SELECT 1 FROM friend_requests r WHERE r.status='pending' AND r.sender_id=u.id AND r.recipient_id=?) THEN 'incoming' WHEN EXISTS(SELECT 1 FROM friend_requests r WHERE r.status='pending' AND r.sender_id=? AND r.recipient_id=u.id) THEN 'outgoing' ELSE 'none' END relation FROM users u LEFT JOIN friendships f ON f.user_low=MIN(u.id,?) AND f.user_high=MAX(u.id,?) WHERE u.id<>? AND u.username LIKE ? COLLATE NOCASE ORDER BY u.username COLLATE NOCASE LIMIT 60""",(me,me,me,me,me,f"%{query}%")).fetchall()
        else:
            rows=conn.execute("SELECT u.id,u.username,u.display_name,u.avatar,'friend' relation FROM friendships f JOIN users u ON u.id=CASE WHEN f.user_low=? THEN f.user_high ELSE f.user_low END WHERE f.user_low=? OR f.user_high=? ORDER BY u.username COLLATE NOCASE",(me,me,me)).fetchall()
    with db() as conn:
        return jsonify([{"id":r["id"],"username":r["username"],"display_name":r["display_name"] or r["username"],"avatar":url_for("uploaded_file",filename=r["avatar"]) if r["avatar"] else None,"relation":r["relation"],"online":bool(online.get(r["id"])) if privacy.allows(conn,r["id"],me,"online") else None} for r in rows if not privacy.blocked(conn,me,r["id"]) and (not query or privacy.allows(conn,r["id"],me,"search"))])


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
        if not privacy.allows(conn,target,me,"requests"):return jsonify(error="Пользователь ограничил заявки в друзья"),403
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
        sender=row["sender_id"]
        if action=="accept" and privacy.blocked(conn,sender,me):return jsonify(error="Заявка недоступна"),403
        conn.execute("UPDATE friend_requests SET status=?,updated_at=? WHERE id=?",("accepted" if action=="accept" else "declined",now,rid))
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
        if not are_friends(conn,me,target) or not privacy.allows(conn,target,me,"calls"): return jsonify(error="Пользователь ограничил приглашения"),403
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
        status="accepted" if action=="accept" and valid and not privacy.blocked(conn,me,row["sender_id"]) else "declined"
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
        if not (privacy.allows(conn,other,me,"messages") or conn.execute("SELECT 1 FROM messages WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?) LIMIT 1",(me,other,other,me)).fetchone()):
            return jsonify({"error": "Переписка недоступна"}), 403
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


def publish_presence(uid,state):
    with db() as conn:
        for viewer in list(online):
            if privacy.allows(conn,uid,viewer,"online"):
                socketio.emit("presence",{"user_id":uid,"online":state},room=f"user:{viewer}")
@socketio.on("connect")
def connected(auth=None):
    user_id = session.get("user_id")
    if not user_id:
        return False
    with db() as conn:
        if not privacy.authorized(conn,user_id,session.get("auth_epoch",0)):return False
        conn.execute("UPDATE messages SET delivered_at=COALESCE(delivered_at,?) WHERE recipient_id=?",(utc_now(),user_id))
    online.setdefault(user_id, set()).add(request.sid)
    join_room(f"user:{user_id}")
    publish_presence(user_id,True)


@socketio.on("disconnect")
def disconnected(reason=None):
    user_id = session.get("user_id")
    cleanup=app.extensions.get("nexus_call_cleanup")
    if cleanup: cleanup(user_id,request.sid)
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
        publish_presence(user_id,False)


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
        if not privacy.authorized(conn,me,session.get("auth_epoch",0)) or not privacy.allows(conn,target,me,"messages"):
            emit("message_error", {"message": "Пользователь ограничил личные сообщения"})
            return
        cur = conn.execute(
            "INSERT INTO messages(sender_id,recipient_id,body,created_at) VALUES(?,?,?,?)",
            (me, target, body, now),
        )
        message_id = cur.lastrowid
        privacy.notify(conn,target,me,session["username"]+": "+body[:100],f"/chat?open=u{me}","messages",now)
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
    with db() as conn:
        if privacy.blocked(conn,me,target):return
    payload = data.get("payload")
    if not isinstance(payload, dict): return
    signal = {"from_id":me,"from_name":session.get("username"),"payload":payload}
    # Deliver only to this participant's sockets in this room, not every tab/account session.
    for target_sid in list(members.get(target, set())):
        emit("cinema_signal", signal, to=target_sid)


def valid_target(data,offer=False):
    if not isinstance(data, dict):
        return None
    try:
        target = int(data.get("target_id"))
    except (TypeError, ValueError):
        return None
    me = session.get("user_id")
    if not me or target==me: return None
    with db() as conn:
        return target if privacy.authorized(conn,me,session.get("auth_epoch",0)) and (privacy.allows(conn,target,me,"calls") or (not offer and privacy.allows(conn,me,target,"calls"))) else None


@socketio.on("call_offer")
def call_offer(data):
    target = valid_target(data,offer=True)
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
from social import install
install(app,db,socketio,logged_in,utc_now,online,UPLOAD_DIR,are_friends)

# Persist notification events for existing API paths as well as the new UI.
with db() as conn:
    conn.executescript("""
    DROP TRIGGER IF EXISTS notify_friend_request;
    DROP TRIGGER IF EXISTS notify_friend_accept;
    DROP TRIGGER IF EXISTS notify_watch_request;
    CREATE TRIGGER notify_friend_request AFTER INSERT ON friend_requests WHEN NEW.status='pending' AND (SELECT notify_friends FROM users WHERE id=NEW.recipient_id)=1 BEGIN
      INSERT INTO notifications(user_id,body,href,created_at,kind) VALUES(NEW.recipient_id,(SELECT username FROM users WHERE id=NEW.sender_id)||' отправил заявку в друзья','/friends?tab=requests',NEW.created_at,'friends');
    END;
    CREATE TRIGGER notify_friend_accept AFTER UPDATE OF status ON friend_requests WHEN NEW.status='accepted' AND OLD.status<>'accepted' AND (SELECT notify_friends FROM users WHERE id=NEW.sender_id)=1 BEGIN
      INSERT INTO notifications(user_id,body,href,created_at,kind) VALUES(NEW.sender_id,(SELECT username FROM users WHERE id=NEW.recipient_id)||' принял заявку','/profile/'||NEW.recipient_id,NEW.updated_at,'friends');
    END;
    CREATE TRIGGER notify_watch_request AFTER INSERT ON watch_requests WHEN NEW.status='pending' AND (SELECT notify_calls FROM users WHERE id=NEW.recipient_id)=1 BEGIN
      INSERT INTO notifications(user_id,body,href,created_at,kind) VALUES(NEW.recipient_id,(SELECT username FROM users WHERE id=NEW.sender_id)||' приглашает в кинозал','/notifications',NEW.created_at,'calls');
    END;
    """)
from collections import defaultdict, deque
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
rate_buckets=defaultdict(deque)
rate_lock=Lock()
@app.before_request
def request_protection():
    if request.method not in ("POST","PATCH","PUT","DELETE"): return
    if request.is_json and not isinstance(request.get_json(silent=True),dict): return jsonify(error="Некорректный запрос"),400
    origin=request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site")=="cross-site" or (origin and urlsplit(origin).netloc!=request.host):
        return jsonify(error="Запрос с чужого сайта"),403
    # Limits for repeated authentication and write operations; one process deployment.
    auth=request.path in ("/login","/register","/api/v2/settings/account","/api/v2/settings/password","/api/v2/settings/sessions")
    key=(request.remote_addr if auth else session.get("user_id",request.remote_addr), "auth" if auth else "write")
    t=monotonic(); window=60; limit=12 if auth else 100
    with rate_lock:
        queue=rate_buckets[key]
        while queue and queue[0]<t-window: queue.popleft()
        if len(queue)>=limit: return jsonify(error="Слишком много запросов. Попробуй через минуту."),429
        queue.append(t)
@app.after_request
def headers(response):
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="same-origin"
    response.headers["X-Frame-Options"]="SAMEORIGIN"
    if session.get("user_id") and not request.path.startswith("/static/"): response.headers["Cache-Control"]="private, no-store"
    return response

if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5001")),
        debug=False,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
