"""Server-side account preferences and access decisions (shared by HTTP and Socket.IO)."""
import re
import sqlite3
from flask import session, request, jsonify
from werkzeug.security import generate_password_hash, check_password_hash

# Defaults preserve v8 behavior. Privacy means other signed-in NEXUS users.
OPTIONS={
    "profile":("everyone","friends"),
    "age":("everyone","friends","nobody"),
    "city":("everyone","friends","nobody"),
    "posts":("everyone","friends","nobody"),
    "friends":("everyone","friends","nobody"),
    "music":("everyone","friends","nobody"),
    "online":("everyone","friends","nobody"),
    "search":("everyone","friends","nobody"),
    "messages":("everyone","friends","nobody"),
    "calls":("everyone","friends","nobody"),
    "requests":("everyone","mutual","nobody"),
    "groups":("friends","nobody"),
    "comments":("everyone","friends","nobody"),
}
DEFAULTS={k:("friends" if k in ("messages","calls","groups") else "nobody" if k=="music" else "everyone") for k in OPTIONS}
NOTICE_KINDS=("messages","friends","activity","calls","groups")
THEMES=("graphite","night","light","system")

def migrate(db):
    with db() as c:
        cols={r[1] for r in c.execute("PRAGMA table_info(users)")}
        for k,v in DEFAULTS.items():
            col="priv_"+k
            if col not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT NOT NULL DEFAULT '{v}'")
                if k in ("music","friends"):
                    c.execute(f"UPDATE users SET {col}=CASE WHEN show_{k}=1 THEN 'everyone' ELSE 'nobody' END")
        extras={**{"notify_"+k:"INTEGER NOT NULL DEFAULT 1" for k in NOTICE_KINDS},"theme":"TEXT NOT NULL DEFAULT 'graphite'","auth_epoch":"INTEGER NOT NULL DEFAULT 0"}
        for k,definition in extras.items():
            if k not in cols: c.execute(f"ALTER TABLE users ADD COLUMN {k} {definition}")
        c.execute("""CREATE TABLE IF NOT EXISTS blocks(owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            blocked_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,created_at TEXT NOT NULL,
            PRIMARY KEY(owner_id,blocked_id),CHECK(owner_id<>blocked_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS blocks_reverse ON blocks(blocked_id,owner_id)")
        ncols={r[1] for r in c.execute("PRAGMA table_info(notifications)")}
        if "kind" not in ncols: c.execute("ALTER TABLE notifications ADD COLUMN kind TEXT NOT NULL DEFAULT 'activity'")

def blocked(c,a,b):
    if a==b: return False
    return bool(c.execute("SELECT 1 FROM blocks WHERE (owner_id=? AND blocked_id=?) OR (owner_id=? AND blocked_id=?)",(a,b,b,a)).fetchone())

def friendship(c,a,b):
    if a==b:return False
    return bool(c.execute("SELECT 1 FROM friendships WHERE user_low=? AND user_high=?",tuple(sorted((a,b)))).fetchone())

def mutual(c,a,b):
    return bool(c.execute("""SELECT 1 FROM friendships x JOIN friendships y
        ON CASE WHEN x.user_low=? THEN x.user_high ELSE x.user_low END
        =CASE WHEN y.user_low=? THEN y.user_high ELSE y.user_low END
        WHERE (x.user_low=? OR x.user_high=?) AND (y.user_low=? OR y.user_high=?) LIMIT 1""",(a,b,a,a,b,b)).fetchone())

def allows(c,owner,viewer,field,row=None):
    if owner==viewer: return True
    if not viewer or field not in OPTIONS or blocked(c,owner,viewer):return False
    u=row if row is not None else c.execute("SELECT * FROM users WHERE id=?",(owner,)).fetchone()
    if not u or u["is_banned"]:return False
    r=u["priv_"+field]
    if r=="everyone":return True
    if r=="friends":return friendship(c,owner,viewer)
    if r=="mutual":return mutual(c,owner,viewer)
    return False

def personal_visible(c,owner,viewer,field,row=None):
    return allows(c,owner,viewer,"profile",row) and allows(c,owner,viewer,field,row)

def notify(c,uid,actor,body,href,kind,now):
    if uid==actor or blocked(c,uid,actor) or kind not in NOTICE_KINDS: return
    row=c.execute(f"SELECT notify_{kind} FROM users WHERE id=?",(uid,)).fetchone()
    if row and row[0]: c.execute("INSERT INTO notifications(user_id,body,href,created_at,kind) VALUES(?,?,?,?,?)",(uid,body,href,now,kind))

def authorized(c,uid,epoch):
    if not uid:return False
    r=c.execute("SELECT is_banned,auth_epoch FROM users WHERE id=?",(uid,)).fetchone()
    return bool(r and not r[0] and r[1]==epoch)

def install_settings(app,db,sio,logged_in,now,online):
    def ep(rule,methods=("GET",)):
        def deco(fn):
            app.add_url_rule("/api/v2"+rule,endpoint="settings_"+fn.__name__,view_func=logged_in(fn),methods=list(methods))
            return fn
        return deco
    def error(msg,code=400):return jsonify(error=msg),code
    def me():return session["user_id"]
    def rotate(c,uid):
        c.execute("UPDATE users SET auth_epoch=auth_epoch+1 WHERE id=?",(uid,))
        return c.execute("SELECT auth_epoch FROM users WHERE id=?",(uid,)).fetchone()[0]
    def revoke_sockets(uid):
        # Socket sessions are snapshots of the signed HTTP session.
        for sid in list(online.get(uid,set())):sio.server.disconnect(sid,namespace="/")
    @ep("/settings")
    def settings():
        with db() as c:
            u=c.execute("SELECT * FROM users WHERE id=?",(me(),)).fetchone()
            return jsonify(privacy={k:u["priv_"+k] for k in OPTIONS},notifications={k:bool(u["notify_"+k]) for k in NOTICE_KINDS},theme=u["theme"],
                           account={"username":u["username"],"email":u["email"] or "","email_marketing":bool(u["email_marketing"]),"created_at":u["created_at"]})
    @ep("/settings/privacy",("PATCH",))
    def update_privacy():
        d=request.get_json(silent=True) or {}
        if not d or any(k not in OPTIONS or v not in OPTIONS[k] for k,v in d.items()):return error("Некорректная настройка приватности")
        with db() as c:
            for k,v in d.items():
                c.execute(f"UPDATE users SET priv_{k}=? WHERE id=?",(v,me()))
                if k in ("music","friends"):c.execute(f"UPDATE users SET show_{k}=? WHERE id=?",(int(v!="nobody"),me()))
        # Clients refetch authoritative presence/profile on this non-sensitive event.
        sio.emit("social_refresh",{},namespace="/")
        return jsonify(ok=True)
    @ep("/settings/notifications",("PATCH",))
    def update_notices():
        d=request.get_json(silent=True) or {}
        if not d or any(k not in NOTICE_KINDS or not isinstance(v,bool) for k,v in d.items()):return error("Некорректная настройка уведомлений")
        with db() as c:
            for k,v in d.items():c.execute(f"UPDATE users SET notify_{k}=? WHERE id=?",(int(v),me()))
        return jsonify(ok=True)
    @ep("/settings/appearance",("PATCH",))
    def appearance():
        d=request.get_json(silent=True) or {}
        if d.get("theme") not in THEMES:return error("Выбери тему")
        with db() as c:c.execute("UPDATE users SET theme=? WHERE id=?",(d["theme"],me()))
        return jsonify(ok=True)
    @ep("/settings/account",("PATCH",))
    def account():
        d=request.get_json(silent=True) or {}
        if set(d)-{"username","email","email_marketing","password"}:return error("Некорректная настройка аккаунта")
        uid=me(); changed=False; epoch=None
        with db() as c:
            u=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
            name=str(d.get("username",u["username"])).strip()
            email=str(d.get("email",u["email"] or "")).strip().lower()
            marketing=d.get("email_marketing",bool(u["email_marketing"]))
            if not isinstance(marketing,bool):return error("Некорректная подписка")
            if not 3<=len(name)<=24 or not name.replace("_","").isalnum():return error("Логин: от 3 до 24 букв, цифр или _")
            if len(email)>254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email):return error("Укажи корректную почту")
            changed=(name!=u["username"] or email!=(u["email"] or ""))
            pw=d.get("password")
            if changed and (not isinstance(pw,str) or len(pw)>128 or not check_password_hash(u["password_hash"],pw)):return error("Неверный текущий пароль",403)
            try:
                c.execute("UPDATE users SET username=?,email=?,email_verified=CASE WHEN email=? THEN email_verified ELSE 0 END,email_marketing=? WHERE id=?",(name,email,email,int(marketing),uid))
            except sqlite3.IntegrityError:return error("Этот логин или почта уже заняты",409)
            if changed:epoch=rotate(c,uid)
        if changed:
            session["username"]=name;session["auth_epoch"]=epoch;revoke_sockets(uid)
        return jsonify(ok=True,reload=changed)
    @ep("/settings/password",("POST",))
    def password():
        d=request.get_json(silent=True) or {}
        old=d.get("current_password");new=d.get("new_password");repeat=d.get("confirm_password")
        if not isinstance(new,str) or not 6<=len(new)<=128:return error("Пароль должен содержать от 6 до 128 символов")
        if new!=repeat:return error("Новые пароли не совпадают")
        if not isinstance(old,str) or len(old)>128:return error("Неверный текущий пароль",403)
        uid=me()
        with db() as c:
            u=c.execute("SELECT password_hash FROM users WHERE id=?",(uid,)).fetchone()
            if not check_password_hash(u[0],old):return error("Неверный текущий пароль",403)
            if old==new:return error("Новый пароль должен отличаться от старого")
            c.execute("UPDATE users SET password_hash=? WHERE id=?",(generate_password_hash(new),uid));epoch=rotate(c,uid)
        session["auth_epoch"]=epoch;revoke_sockets(uid)
        return jsonify(ok=True,reload=True)
    @ep("/settings/sessions",("POST",))
    def sessions():
        d=request.get_json(silent=True) or {};uid=me()
        with db() as c:
            u=c.execute("SELECT password_hash FROM users WHERE id=?",(uid,)).fetchone()
            pw=d.get("password")
            if not isinstance(pw,str) or len(pw)>128 or not check_password_hash(u[0],pw):return error("Неверный текущий пароль",403)
            epoch=rotate(c,uid)
        session["auth_epoch"]=epoch;revoke_sockets(uid)
        return jsonify(ok=True,reload=True)
    @ep("/settings/blocks")
    def blocks():
        with db() as c:
            return jsonify([{"id":r["id"],"name":r["display_name"] or r["username"],"username":r["username"],"avatar":"/uploads/"+r["avatar"] if r["avatar"] else None}
                for r in c.execute("SELECT u.* FROM blocks b JOIN users u ON u.id=b.blocked_id WHERE b.owner_id=? ORDER BY b.created_at DESC",(me(),))])
    @ep("/settings/blocks/<int:uid>",("POST","DELETE"))
    def block_user(uid):
        who=me()
        if uid==who:return error("Нельзя заблокировать себя")
        with db() as c:
            if not c.execute("SELECT 1 FROM users WHERE id=?",(uid,)).fetchone():return error("Пользователь не найден",404)
            if request.method=="POST":
                c.execute("INSERT OR IGNORE INTO blocks VALUES(?,?,?)",(who,uid,now()))
                c.execute("DELETE FROM friendships WHERE user_low=? AND user_high=?",tuple(sorted((who,uid))))
                for table in ("friend_requests","watch_requests"):
                    c.execute(f"UPDATE {table} SET status='cancelled',updated_at=? WHERE status='pending' AND ((sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?))",(now(),who,uid,uid,who))
            else:c.execute("DELETE FROM blocks WHERE owner_id=? AND blocked_id=?",(who,uid))
        if request.method=="POST":
            end=app.extensions.get("nexus_block_pair")
            if end:end(who,uid)
            sio.emit("call_ended",{"from_id":uid},room=f"user:{who}")
            sio.emit("call_ended",{"from_id":who},room=f"user:{uid}")
        for i in (who,uid):sio.emit("social_refresh",{},room=f"user:{i}")
        return jsonify(ok=True)
