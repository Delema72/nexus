"""NEXUS social features; additive migration of the Stage 1 database."""
import re
import secrets
import time
import math
from datetime import date
from pathlib import Path
from urllib.parse import urlparse
from flask import request, session, jsonify, render_template, url_for, abort
from werkzeug.utils import secure_filename
import privacy
import music

def install(app, db, socketio, logged_in, utc_now, online, upload_dir, are_friends):
    def migrate():
        with db() as c:
            def add(table, fields):
                cols={r[1] for r in c.execute(f"PRAGMA table_info({table})")}
                for name, spec in fields.items():
                    if name not in cols: c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
            add("users", {"birth_date":"TEXT", "cover":"TEXT", "show_music":"INTEGER NOT NULL DEFAULT 0", "show_friends":"INTEGER NOT NULL DEFAULT 1"})
            add("messages", {"media":"TEXT", "read_at":"TEXT", "delivered_at":"TEXT"})
            add("communities", {"avatar":"TEXT", "cover":"TEXT"})
            c.executescript("""
            CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), community_id INTEGER REFERENCES communities(id) ON DELETE CASCADE, body TEXT NOT NULL DEFAULT '', media TEXT, media_type TEXT, created_at TEXT NOT NULL, updated_at TEXT, repost_id INTEGER REFERENCES posts(id) ON DELETE SET NULL, legacy_id INTEGER UNIQUE);
            CREATE TABLE IF NOT EXISTS post_likes(post_id INTEGER REFERENCES posts(id) ON DELETE CASCADE,user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,PRIMARY KEY(post_id,user_id));
            CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY,post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,user_id INTEGER NOT NULL REFERENCES users(id),parent_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,body TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,body TEXT NOT NULL,href TEXT NOT NULL,created_at TEXT NOT NULL,read_at TEXT);
            CREATE INDEX IF NOT EXISTS notices_user ON notifications(user_id,id DESC);
            CREATE TABLE IF NOT EXISTS groups_chat(id INTEGER PRIMARY KEY,name TEXT NOT NULL,owner_id INTEGER NOT NULL REFERENCES users(id),created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS group_people(group_id INTEGER REFERENCES groups_chat(id) ON DELETE CASCADE,user_id INTEGER REFERENCES users(id),joined_at TEXT NOT NULL,left_at TEXT,last_read INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(group_id,user_id));
            CREATE TABLE IF NOT EXISTS group_messages(id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL REFERENCES groups_chat(id) ON DELETE CASCADE,user_id INTEGER NOT NULL REFERENCES users(id),body TEXT NOT NULL DEFAULT '',media TEXT,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS direct_chats(user_low INTEGER REFERENCES users(id),user_high INTEGER REFERENCES users(id),created_at TEXT NOT NULL,PRIMARY KEY(user_low,user_high));
            CREATE TABLE IF NOT EXISTS saved_tracks(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),external_id TEXT NOT NULL,title TEXT NOT NULL,artist TEXT,cover TEXT,audio TEXT,license TEXT,source_url TEXT,UNIQUE(user_id,external_id));
            CREATE TABLE IF NOT EXISTS playlists(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id),name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS playlist_items(playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE,kind TEXT NOT NULL,track_id INTEGER NOT NULL,PRIMARY KEY(playlist_id,kind,track_id));
            CREATE INDEX IF NOT EXISTS posts_author ON posts(user_id,id DESC);
            CREATE INDEX IF NOT EXISTS posts_community ON posts(community_id,id DESC);
            CREATE INDEX IF NOT EXISTS group_msg ON group_messages(group_id,id DESC);
            INSERT OR IGNORE INTO posts(user_id,community_id,body,created_at,legacy_id) SELECT user_id,community_id,body,created_at,id FROM community_posts;
            CREATE TRIGGER IF NOT EXISTS mirror_legacy_community_post AFTER INSERT ON community_posts BEGIN
               INSERT OR IGNORE INTO posts(user_id,community_id,body,created_at,legacy_id) VALUES(NEW.user_id,NEW.community_id,NEW.body,NEW.created_at,NEW.id);
            END;
            CREATE TABLE IF NOT EXISTS call_history(id TEXT PRIMARY KEY,caller_id INTEGER NOT NULL REFERENCES users(id),recipient_id INTEGER NOT NULL REFERENCES users(id),video INTEGER NOT NULL,created_at TEXT NOT NULL,ended_at TEXT,connected_at TEXT,status TEXT NOT NULL);
            UPDATE call_history SET status='interrupted' WHERE status IN ('ringing','connected');
            
            """)
    migrate()
    privacy.migrate(db)
    music.migrate(db)
    privacy.install_settings(app,db,socketio,logged_in,utc_now,online)

    def me(): return session["user_id"]
    def err(msg,status=400): return jsonify(error=msg),status
    def data(): return request.get_json(silent=True) or {} if request.is_json else request.form
    def txt(d,key,maxlen): return str(d.get(key) or "").strip()[:maxlen]
    def fileurl(value): return url_for("uploaded_file",filename=value) if value else None
    def user(c,uid):
        return c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
    def age(birth):
        try:
            d=date.fromisoformat(birth); today=date.today()
            return today.year-d.year-((today.month,today.day)<(d.month,d.day))
        except (ValueError,TypeError): return None
    def public(c,u):
        viewers=me(); uid=u["id"]
        return dict(id=uid,username=u["username"],name=u["display_name"] or u["username"],avatar=fileurl(u["avatar"]),age=age(u["birth_date"]) if privacy.personal_visible(c,uid,viewers,"age",u) else None,online=bool(online.get(uid)) if privacy.allows(c,uid,viewers,"online",u) else None)
    def permissions(c,u):
        uid=u["id"]
        return {"can_message":privacy.allows(c,uid,me(),"messages",u),"can_call":privacy.allows(c,uid,me(),"calls",u),"can_request":privacy.allows(c,uid,me(),"requests",u),"can_invite":privacy.allows(c,uid,me(),"groups",u)}
    def relation(c,uid):
        if uid==me(): return "self"
        if are_friends(c,me(),uid): return "friend"
        r=c.execute("SELECT sender_id FROM friend_requests WHERE status='pending' AND ((sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)) ORDER BY id DESC LIMIT 1",(me(),uid,uid,me())).fetchone()
        return ("outgoing" if r["sender_id"]==me() else "incoming") if r else "none"
    def friends(c,uid):
        return [public(c,r)|permissions(c,r) for r in c.execute("SELECT u.* FROM friendships f JOIN users u ON u.id=CASE WHEN f.user_low=? THEN f.user_high ELSE f.user_low END WHERE (f.user_low=? OR f.user_high=?) AND u.is_banned=0 ORDER BY COALESCE(u.display_name,u.username)",(uid,uid,uid)) if not privacy.blocked(c,me(),r["id"])]
    def notify(c,uid,body,href,kind="activity"):
        privacy.notify(c,uid,me(),body,href,kind,utc_now())
    def mentions(c,body,href):
        for name in list(set(re.findall(r"(?<!\w)@([\w]{3,24})",body)))[:20]:
            r=c.execute("SELECT id FROM users WHERE username=? COLLATE NOCASE",(name,)).fetchone()
            if r: notify(c,r[0],session["username"]+" упомянул тебя",href)
    def media(field,prefix,allowed,maxmb=25):
        f=request.files.get(field)
        if not f or not f.filename: return None
        ext=Path(f.filename).suffix.lower()
        if ext not in allowed: raise ValueError("Неподдерживаемый тип файла")
        raw=f.read(maxmb*1024*1024+1)
        if not raw or len(raw)>maxmb*1024*1024: raise ValueError(f"Файл пустой или больше {maxmb} МБ")
        # Reject executable/HTML masquerading as common media; served with nosniff.
        ok=(ext in (".jpg",".jpeg") and raw.startswith(b"\xff\xd8\xff")) or (ext==".png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or (ext==".webp" and raw[:4]==b"RIFF" and raw[8:12]==b"WEBP") or (ext==".gif" and raw.startswith((b"GIF87a",b"GIF89a"))) or (ext in (".mp4",".mov") and raw[4:8]==b"ftyp") or (ext==".webm" and raw.startswith(b"\x1a\x45\xdf\xa3"))
        if not ok: raise ValueError("Файл не похож на выбранное фото или видео")
        name=f"{prefix}_{me()}_{secrets.token_hex(16)}{ext}"
        (upload_dir/name).write_bytes(raw)
        return name
    images={".jpg",".jpeg",".png",".webp",".gif"}
    videos={".mp4",".webm",".mov"}
    def endpoint(rule,methods=("GET",)):
        def deco(fn):
            app.add_url_rule("/api/v2"+rule,endpoint="v2_"+fn.__name__,view_func=logged_in(fn),methods=list(methods))
            return fn
        return deco
    def shell():
        with db() as c: u=user(c,me())
        return render_template("social.html",me=public(c,u)|{"theme":u["theme"]},role=u["role"])
    # Preserve public URLs; legacy cinema and moderation remain available.
    for route in ("feed","other","chat","profile","music_page","communities_page","community_detail"):
        app.view_functions[route]=logged_in(lambda **kwargs:shell())
    for route in ("/friends","/notifications","/profile/edit","/profile/<int:uid>","/settings"):
        app.add_url_rule(route,endpoint="shell_"+route,view_func=logged_in(lambda **kwargs:shell()))

    @endpoint("/me")
    def current():
        with db() as c:
            u=user(c,me())
            return jsonify(public(c,u)|{"birth_date":u["birth_date"],"city":u["city"],"bio":u["bio"],"cover":fileurl(u["cover"]),"show_music":bool(u["show_music"]),"show_friends":bool(u["show_friends"]),"website":u["website"],"role":u["role"],"theme":u["theme"]})

    @endpoint("/profile/<int:uid>")
    def profile(uid):
        with db() as c:
            u=user(c,uid)
            if not u or u["is_banned"] or privacy.blocked(c,me(),uid): return err("Профиль недоступен",404)
            viewer=me(); opened=privacy.allows(c,uid,viewer,"profile",u)
            return jsonify(public(c,u)|permissions(c,u)|{"closed":not opened,"city":u["city"] if privacy.personal_visible(c,uid,viewer,"city",u) else None,"bio":u["bio"] if opened else None,"website":u["website"] if opened else None,"cover":fileurl(u["cover"]) if opened else None,"relation":relation(c,uid),"friends":friends(c,uid) if privacy.personal_visible(c,uid,viewer,"friends",u) else [],"music":tracks(c,uid) if privacy.personal_visible(c,uid,viewer,"music",u) else [],"friends_hidden":not privacy.personal_visible(c,uid,viewer,"friends",u),"music_hidden":not privacy.personal_visible(c,uid,viewer,"music",u),"posts_hidden":not privacy.personal_visible(c,uid,viewer,"posts",u)})
    @endpoint("/profile",("POST",))
    def edit_profile():
        d=data(); birth=txt(d,"birth_date",10)
        if birth and (age(birth) is None or not 0<=age(birth)<=120): return err("Проверь дату рождения")
        try:
            av=media("avatar","avatar",images,5); cv=media("cover","cover",images,8)
        except ValueError as ex: return err(str(ex))
        with db() as c:
            c.execute("UPDATE users SET display_name=?,city=?,bio=?,website=?,birth_date=?,avatar=COALESCE(?,avatar),cover=COALESCE(?,cover) WHERE id=?",(txt(d,"name",40),txt(d,"city",80),txt(d,"bio",500),txt(d,"website",160),birth or None,av,cv,me()))
            for k in ("music","friends"):
                if "show_"+k in d:
                    enabled=d.get("show_"+k)=="1"
                    c.execute(f"UPDATE users SET show_{k}=?,priv_{k}=? WHERE id=?",(int(enabled),"everyone" if enabled else "nobody",me()))
        return jsonify(ok=True)
    @endpoint("/people")
    def people():
        q=request.args.get("q","").strip()[:80]
        with db() as c:
            if q:
                rows=[r for r in c.execute("SELECT * FROM users WHERE id<>? AND is_banned=0",(me(),)) if q.casefold() in (r["username"]+" "+(r["display_name"] or "")).casefold() and privacy.allows(c,r["id"],me(),"search",r)][:80]
                return jsonify([public(c,r)|permissions(c,r)|{"relation":relation(c,r["id"])} for r in rows])
            return jsonify([r|{"relation":"friend"} for r in friends(c,me())])
    @endpoint("/requests")
    def requests():
        with db() as c:
            rows=c.execute("SELECT u.*,r.id request_id FROM friend_requests r JOIN users u ON u.id=r.sender_id WHERE r.recipient_id=? AND r.status='pending' AND u.is_banned=0 ORDER BY r.id",(me(),)).fetchall()
            return jsonify([public(c,r)|{"request_id":r["request_id"]} for r in rows])
    @endpoint("/friends/<int:uid>",("DELETE",))
    def remove_friend(uid):
        with db() as c: c.execute("DELETE FROM friendships WHERE user_low=? AND user_high=?",tuple(sorted((uid,me()))))
        socketio.emit("social_refresh",{},room=f"user:{uid}")
        return jsonify(ok=True)
    @endpoint("/notifications")
    def notices():
        with db() as c:
            rows=[dict(r) for r in c.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 150",(me(),))]
            count=c.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL",(me(),)).fetchone()[0]
            watches=[dict(r) for r in c.execute("SELECT r.id,r.room_code,u.username FROM watch_requests r JOIN users u ON u.id=r.sender_id WHERE recipient_id=? AND status='pending'",(me(),))]
        return jsonify(items=rows,count=count,watches=watches)
    @endpoint("/notifications/read",("POST",))
    def notices_read():
        with db() as c: c.execute("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL",(utc_now(),me()))
        return jsonify(ok=True)
    def can_post(c,p):
        if not p: return False
        return privacy.personal_visible(c,p["user_id"],me(),"posts") if p["community_id"] is None else bool(c.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(p["community_id"],me())).fetchone())
    def post_json(c,p,depth=0):
        a=user(c,p["user_id"])
        comments=[]
        for cm in c.execute("SELECT * FROM comments WHERE post_id=? ORDER BY id DESC LIMIT 100",(p["id"],)):
            comments.append(dict(cm)|{"author":public(c,user(c,cm["user_id"]))})
        repost=None
        if p["repost_id"] and depth==0:
            original=c.execute("SELECT * FROM posts WHERE id=?",(p["repost_id"],)).fetchone()
            if can_post(c,original): repost=post_json(c,original,1)
        return dict(p)|{"author":public(c,a),"media":fileurl(p["media"]),"likes":c.execute("SELECT COUNT(*) FROM post_likes WHERE post_id=?",(p["id"],)).fetchone()[0],"liked":bool(c.execute("SELECT 1 FROM post_likes WHERE post_id=? AND user_id=?",(p["id"],me())).fetchone()),"comments":list(reversed(comments)),"can_comment":bool(p["community_id"]) or privacy.allows(c,p["user_id"],me(),"comments"),"repost":repost}
    @endpoint("/posts")
    def posts():
        community=request.args.get("community",type=int)
        author=request.args.get("author",type=int)
        one=request.args.get("id",type=int)
        with db() as c:
            if one:
                rows=c.execute("SELECT * FROM posts WHERE id=?",(one,)).fetchall()
            elif community:
                rows=c.execute("SELECT * FROM posts WHERE community_id=? ORDER BY id DESC LIMIT 100",(community,)).fetchall()
            elif author:
                rows=c.execute("SELECT * FROM posts WHERE user_id=? AND community_id IS NULL ORDER BY id DESC LIMIT 100",(author,)).fetchall()
            else:
                rows=c.execute("SELECT * FROM posts p WHERE community_id IS NULL AND (user_id=? OR EXISTS(SELECT 1 FROM friendships f WHERE f.user_low=MIN(p.user_id,?) AND f.user_high=MAX(p.user_id,?))) ORDER BY id DESC LIMIT 100",(me(),me(),me())).fetchall()
            return jsonify([post_json(c,p) for p in rows if can_post(c,p)])
    @endpoint("/posts",("POST",))
    def create_post():
        d=data(); body=txt(d,"body",5000)
        try: cid=int(d.get("community_id") or 0) or None; rid=int(d.get("repost_id") or 0) or None
        except (ValueError,TypeError): return err("Некорректная запись")
        with db() as c:
            if cid and not c.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(cid,me())).fetchone(): return err("Вступи в сообщество",403)
            if rid:
                original=c.execute("SELECT * FROM posts WHERE id=?",(rid,)).fetchone()
                if not can_post(c,original) or original["community_id"]: return err("Репост этой записи недоступен",403)
            try: f=media("media","post",images|videos)
            except ValueError as ex: return err(str(ex))
            if not (body or f or rid): return err("Добавь текст, фото или видео")
            cur=c.execute("INSERT INTO posts(user_id,community_id,body,media,media_type,created_at,repost_id) VALUES(?,?,?,?,?,?,?)",(me(),cid,body,f,"video" if f and Path(f).suffix in videos else "image" if f else None,utc_now(),rid))
            mentions(c,body,f"/feed?post={cur.lastrowid}")
        return jsonify(ok=True,id=cur.lastrowid)
    @endpoint("/posts/<int:pid>",("PATCH","DELETE"))
    def edit_post(pid):
        with db() as c:
            p=c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone()
            if not can_post(c,p): return err("Запись недоступна",404)
            admin=p["community_id"] and c.execute("SELECT 1 FROM communities WHERE id=? AND owner_id=?",(p["community_id"],me())).fetchone()
            if p["user_id"]!=me() and not (admin and request.method=="DELETE"): return err("Нет доступа",403)
            if request.method=="DELETE":
                if p["legacy_id"]: c.execute("DELETE FROM community_posts WHERE id=?",(p["legacy_id"],))
                c.execute("DELETE FROM posts WHERE id=?",(pid,))
            else:
                body=txt(data(),"body",5000)
                if not body and not p["media"] and not p["repost_id"]: return err("Пустая запись")
                c.execute("UPDATE posts SET body=?,updated_at=? WHERE id=?",(body,utc_now(),pid))
                if p["legacy_id"]: c.execute("UPDATE community_posts SET body=? WHERE id=?",(body,p["legacy_id"]))
        return jsonify(ok=True)
    @endpoint("/posts/<int:pid>/like",("POST",))
    def like(pid):
        with db() as c:
            p=c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone()
            if not can_post(c,p): return err("Запись недоступна",404)
            if c.execute("DELETE FROM post_likes WHERE post_id=? AND user_id=?",(pid,me())).rowcount: return jsonify(liked=False)
            c.execute("INSERT INTO post_likes VALUES(?,?)",(pid,me()))
            notify(c,p["user_id"],session["username"]+" понравилась твоя запись",f"/feed?post={pid}")
        return jsonify(liked=True)
    @endpoint("/posts/<int:pid>/comment",("POST",))
    def comment(pid):
        d=data(); body=txt(d,"body",2000)
        if not body: return err("Напиши комментарий")
        try: parent=int(d.get("parent_id") or 0) or None
        except (TypeError,ValueError): return err("Некорректный ответ")
        with db() as c:
            p=c.execute("SELECT * FROM posts WHERE id=?",(pid,)).fetchone()
            if not can_post(c,p): return err("Запись недоступна",404)
            if not p["community_id"] and not privacy.allows(c,p["user_id"],me(),"comments"):return err("Автор ограничил комментарии",403)
            if parent:
                pr=c.execute("SELECT user_id FROM comments WHERE id=? AND post_id=?",(parent,pid)).fetchone()
                if not pr: return err("Комментарий не найден",404)
                notify(c,pr[0],session["username"]+" ответил на комментарий",f"/feed?post={pid}")
            c.execute("INSERT INTO comments(post_id,user_id,parent_id,body,created_at) VALUES(?,?,?,?,?)",(pid,me(),parent,body,utc_now()))
            notify(c,p["user_id"],session["username"]+" оставил комментарий",f"/feed?post={pid}")
            mentions(c,body,f"/feed?post={pid}")
        return jsonify(ok=True)
    def pair(uid): return tuple(sorted((me(),uid)))
    def direct_access(c,uid):
        return user(c,uid) and uid!=me() and (privacy.allows(c,uid,me(),"messages") or are_friends(c,me(),uid) or c.execute("SELECT 1 FROM direct_chats WHERE user_low=? AND user_high=?",pair(uid)).fetchone() or c.execute("SELECT 1 FROM messages WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?) LIMIT 1",(me(),uid,uid,me())).fetchone())
    @endpoint("/chats")
    def chats():
        q=request.args.get("q","").lower()
        with db() as c:
            rows=c.execute("""SELECT DISTINCT u.* FROM users u WHERE u.id<>? AND (EXISTS(SELECT 1 FROM direct_chats d WHERE d.user_low=MIN(u.id,?) AND d.user_high=MAX(u.id,?)) OR EXISTS(SELECT 1 FROM messages m WHERE (m.sender_id=u.id AND m.recipient_id=?) OR (m.recipient_id=u.id AND m.sender_id=?)))""",(me(),me(),me(),me(),me())).fetchall()
            output=[]
            for u in rows:
                uid=u["id"]; last=c.execute("SELECT * FROM messages WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?) ORDER BY id DESC LIMIT 1",(me(),uid,uid,me())).fetchone()
                count=c.execute("SELECT COUNT(*) FROM messages WHERE recipient_id=? AND sender_id=? AND read_at IS NULL",(me(),uid)).fetchone()[0]
                output.append(public(c,u)|{"key":f"u{uid}","last":last["body"] or "Фото" if last else "Начни переписку","time":last["created_at"] if last else None,"unread":count})
            for g in c.execute("SELECT g.*,p.left_at,p.last_read FROM groups_chat g JOIN group_people p ON p.group_id=g.id WHERE p.user_id=?",(me(),)):
                last=c.execute("SELECT * FROM group_messages WHERE group_id=? AND (? IS NULL OR created_at<=?) ORDER BY id DESC LIMIT 1",(g["id"],g["left_at"],g["left_at"])).fetchone()
                count=c.execute("SELECT COUNT(*) FROM group_messages WHERE group_id=? AND user_id<>? AND id>? AND (? IS NULL OR created_at<=?)",(g["id"],me(),g["last_read"],g["left_at"],g["left_at"])).fetchone()[0]
                output.append({"key":f"g{g['id']}","name":g["name"],"last":last["body"] or "Фото" if last else "Групповой чат","time":last["created_at"] if last else None,"unread":count,"left":bool(g["left_at"])})
            return jsonify(sorted([r for r in output if q in r["name"].lower()],key=lambda r:r["time"] or "",reverse=True))
    @endpoint("/chats/direct/<int:uid>",("POST",))
    def create_direct(uid):
        if uid==me(): return err("Нельзя создать диалог с собой")
        with db() as c:
            if not privacy.allows(c,uid,me(),"messages"): return err("Пользователь ограничил личные сообщения",403)
            c.execute("INSERT OR IGNORE INTO direct_chats VALUES(?,?,?)",(*pair(uid),utc_now()))
        return jsonify(key=f"u{uid}")
    @endpoint("/groups",("POST",))
    def groups():
        d=data(); name=txt(d,"name",60)
        if not name: return err("Введи название группы")
        try: ids=set(map(int,d.get("members",[])))-{me()}
        except (TypeError,ValueError): return err("Некорректные участники")
        if not 1<=len(ids)<=49: return err("Выбери от 1 до 49 друзей")
        with db() as c:
            if any(not privacy.allows(c,i,me(),"groups") for i in ids): return err("Некоторые участники ограничили приглашения в группы",403)
            gid=c.execute("INSERT INTO groups_chat(name,owner_id,created_at) VALUES(?,?,?)",(name,me(),utc_now())).lastrowid
            for i in ids|{me()}:
                c.execute("INSERT INTO group_people(group_id,user_id,joined_at) VALUES(?,?,?)",(gid,i,utc_now()))
                notify(c,i,"Тебя добавили в группу "+name,f"/chat?open=g{gid}","groups")
        for i in ids: socketio.emit("social_refresh",{},room=f"user:{i}")
        return jsonify(key=f"g{gid}")
    def membership(c,gid):
        return c.execute("SELECT * FROM group_people WHERE group_id=? AND user_id=?",(gid,me())).fetchone()
    @endpoint("/chats/<key>",("GET","POST"))
    def conversation(key):
        if not re.fullmatch(r"[ug][1-9]\d*",key): return err("Чат не найден",404)
        uid=int(key[1:]); group=key[0]=="g"; now=utc_now(); recipients=[]
        with db() as c:
            if group:
                p=membership(c,uid)
                if not p: return err("Нет доступа к группе",403)
                g=c.execute("SELECT * FROM groups_chat WHERE id=?",(uid,)).fetchone()
                people=[public(c,r) for r in c.execute("SELECT u.* FROM group_people p JOIN users u ON u.id=p.user_id WHERE p.group_id=? AND p.left_at IS NULL",(uid,))]
                meta={"name":g["name"],"members":people,"owner":g["owner_id"],"left":bool(p["left_at"]),"can_send":not p["left_at"]}
            else:
                if not direct_access(c,uid): return err("Нет доступа к переписке",403)
                u=user(c,uid); meta=public(c,u)|{"can_send":privacy.allows(c,uid,me(),"messages",u),"can_call":privacy.allows(c,uid,me(),"calls",u),"left":False}
            if request.method=="POST":
                if not meta["can_send"]: return err("Переписка недоступна",403)
                body=txt(data(),"body",4000)
                try: f=media("media","message",images,12)
                except ValueError as ex: return err(str(ex))
                if not body and not f: return err("Добавь сообщение")
                if group:
                    c.execute("INSERT INTO group_messages(group_id,user_id,body,media,created_at) VALUES(?,?,?,?,?)",(uid,me(),body,f,now))
                    recipients=[u["id"] for u in meta["members"] if u["id"]!=me()]
                else:
                    c.execute("INSERT INTO messages(sender_id,recipient_id,body,media,created_at,delivered_at) VALUES(?,?,?,?,?,?)",(me(),uid,body,f,now,now if online.get(uid) else None))
                    c.execute("INSERT OR IGNORE INTO direct_chats VALUES(?,?,?)",(*pair(uid),now))
                    recipients=[uid]
                for i in recipients: notify(c,i,session["username"]+": "+(body[:100] or "Фото"),f"/chat?open={ 'g'+str(uid) if group else 'u'+str(me())}","messages")
            elif group:
                rows=c.execute("SELECT * FROM group_messages WHERE group_id=? AND (? IS NULL OR created_at<=?) ORDER BY id DESC LIMIT 300",(uid,p["left_at"],p["left_at"])).fetchall()
                if rows: c.execute("UPDATE group_people SET last_read=MAX(last_read,?) WHERE group_id=? AND user_id=?",(rows[0]["id"],uid,me()))
                return jsonify(meta=meta,messages=[dict(r)|{"sender_id":r["user_id"],"author":public(c,user(c,r["user_id"])),"media":fileurl(r["media"]),"read_count":c.execute("SELECT COUNT(*) FROM group_people WHERE group_id=? AND user_id<>? AND last_read>=?",(uid,r["user_id"],r["id"])).fetchone()[0]} for r in reversed(rows)])
            else:
                changed=c.execute("UPDATE messages SET read_at=?,delivered_at=COALESCE(delivered_at,?) WHERE sender_id=? AND recipient_id=? AND read_at IS NULL",(now,now,uid,me())).rowcount
                rows=c.execute("SELECT * FROM messages WHERE (sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?) ORDER BY id DESC LIMIT 300",(me(),uid,uid,me())).fetchall()
                if changed: socketio.emit("message_read",{"key":"u"+str(me())},room=f"user:{uid}")
                return jsonify(meta=meta,messages=[dict(r)|{"media":fileurl(r["media"]),"author":public(c,user(c,r["sender_id"]))} for r in reversed(rows)])
        for i in recipients+[me()]: socketio.emit("chat_update",{"key":"g"+str(uid) if group else "u"+str(uid if i==me() else me())},room=f"user:{i}")
        return jsonify(ok=True)
    @endpoint("/calls/<int:uid>")
    def history(uid):
        with db() as c:
            if not direct_access(c,uid): return err("История недоступна",403)
            return jsonify([dict(r) for r in c.execute("SELECT * FROM call_history WHERE (caller_id=? AND recipient_id=?) OR (caller_id=? AND recipient_id=?) ORDER BY created_at DESC LIMIT 100",(me(),uid,uid,me()))])
    @endpoint("/groups/<int:gid>",("PATCH","POST"))
    def group_settings(gid):
        d=data(); action=d.get("action")
        with db() as c:
            p=membership(c,gid)
            if not p or p["left_at"]: return err("Группа недоступна",403)
            g=c.execute("SELECT * FROM groups_chat WHERE id=?",(gid,)).fetchone()
            if action=="leave":
                if g["owner_id"]==me():
                    successor=c.execute("SELECT user_id FROM group_people WHERE group_id=? AND user_id<>? AND left_at IS NULL ORDER BY joined_at LIMIT 1",(gid,me())).fetchone()
                    if successor: c.execute("UPDATE groups_chat SET owner_id=? WHERE id=?",(successor[0],gid))
                c.execute("UPDATE group_people SET left_at=? WHERE group_id=? AND user_id=?",(utc_now(),gid,me()))
            elif g["owner_id"]!=me(): return err("Только администратор группы",403)
            elif action=="rename":
                name=txt(d,"name",60)
                if not name: return err("Введи название")
                c.execute("UPDATE groups_chat SET name=? WHERE id=?",(name,gid))
            elif action=="add":
                try: uid=int(d.get("user_id"))
                except (ValueError,TypeError): return err("Выбери друга")
                if not privacy.allows(c,uid,me(),"groups"): return err("Пользователь ограничил приглашения в группы",403)
                c.execute("INSERT INTO group_people(group_id,user_id,joined_at) VALUES(?,?,?) ON CONFLICT(group_id,user_id) DO UPDATE SET left_at=NULL",(gid,uid,utc_now()))
                notify(c,uid,"Тебя добавили в группу "+g["name"],f"/chat?open=g{gid}","groups")
            elif action=="remove":
                try: uid=int(d.get("user_id"))
                except (ValueError,TypeError): return err("Выбери участника")
                if uid==me(): return err("Используй выход из группы")
                c.execute("UPDATE group_people SET left_at=? WHERE group_id=? AND user_id=?",(utc_now(),gid,uid))
            else: return err("Неизвестное действие")
            recipients=[r[0] for r in c.execute("SELECT user_id FROM group_people WHERE group_id=?",(gid,))]
        for uid in recipients: socketio.emit("social_refresh",{},room=f"user:{uid}")
        return jsonify(ok=True)

    def comm_json(c,r):
        return dict(r)|{"avatar":fileurl(r["avatar"]),"cover":fileurl(r["cover"]),"joined":bool(c.execute("SELECT 1 FROM community_members WHERE community_id=? AND user_id=?",(r["id"],me())).fetchone()),"count":c.execute("SELECT COUNT(*) FROM community_members WHERE community_id=?",(r["id"],)).fetchone()[0]}
    @endpoint("/communities")
    def communities():
        q=request.args.get("q","").strip()[:80]
        with db() as c: return jsonify([comm_json(c,r) for r in c.execute("SELECT * FROM communities WHERE name LIKE ? COLLATE NOCASE ORDER BY id DESC LIMIT 100",(f"%{q}%",))])
    @endpoint("/communities",("POST",))
    def community_create():
        d=data(); name=txt(d,"name",60)
        if len(name)<3: return err("Название от 3 символов")
        try: a=media("avatar","community",images,5); cover=media("cover","community",images,8)
        except ValueError as ex: return err(str(ex))
        with db() as c:
            cid=c.execute("INSERT INTO communities(name,slug,description,owner_id,created_at,avatar,cover) VALUES(?,?,?,?,?,?,?)",(name,secrets.token_hex(8),txt(d,"description",500),me(),utc_now(),a,cover)).lastrowid
            c.execute("INSERT INTO community_members VALUES(?,?,'owner',?)",(cid,me(),utc_now()))
        return jsonify(id=cid)
    @endpoint("/communities/<int:cid>",("GET","POST","DELETE"))
    def community(cid):
        with db() as c:
            r=c.execute("SELECT * FROM communities WHERE id=?",(cid,)).fetchone()
            if not r: return err("Сообщество не найдено",404)
            if request.method=="GET":
                return jsonify(comm_json(c,r)|{"members":[public(c,u) for u in c.execute("SELECT u.* FROM community_members m JOIN users u ON u.id=m.user_id WHERE m.community_id=?",(cid,))]})
            if request.method=="DELETE":
                if r["owner_id"]!=me(): return err("Нет доступа",403)
                c.execute("DELETE FROM communities WHERE id=?",(cid,))
            else:
                d=data(); action=d.get("action")
                if action=="join": c.execute("INSERT OR IGNORE INTO community_members VALUES(?,?,'member',?)",(cid,me(),utc_now()))
                elif action=="leave":
                    if r["owner_id"]==me(): return err("Владелец может удалить сообщество")
                    c.execute("DELETE FROM community_members WHERE community_id=? AND user_id=?",(cid,me()))
                elif action=="edit" and r["owner_id"]==me():
                    name=txt(d,"name",60)
                    if len(name)<3: return err("Название от 3 символов")
                    try: av=media("avatar","community",images,5); cv=media("cover","community",images,8)
                    except ValueError as ex: return err(str(ex))
                    c.execute("UPDATE communities SET name=?,description=?,avatar=COALESCE(?,avatar),cover=COALESCE(?,cover) WHERE id=?",(name,txt(d,"description",500),av,cv,cid))
                else: return err("Нет доступа или неверное действие",403)
        return jsonify(ok=True)
    def tracks(c,uid):
        result=[dict(r)|{"kind":"catalog"} for r in c.execute("SELECT * FROM saved_tracks WHERE user_id=? ORDER BY id DESC",(uid,))]
        result += [music.record(r,me()) for r in c.execute("SELECT t.* FROM music_tracks t JOIN users u ON u.id=t.user_id WHERE u.is_banned=0 AND (t.user_id=? OR EXISTS(SELECT 1 FROM music_favorites f WHERE f.track_id=t.id AND f.user_id=?)) ORDER BY t.id DESC",(uid,uid))]
        return result
    @endpoint("/music")
    def library():
        with db() as c:
            return jsonify(tracks=tracks(c,me()),playlists=[dict(r)|{"items":[dict(i) for i in c.execute("SELECT kind,track_id FROM playlist_items WHERE playlist_id=?",(r["id"],))]} for r in c.execute("SELECT * FROM playlists WHERE user_id=?",(me(),))])
    @endpoint("/music/public")
    def public_music():
        q=request.args.get("q","").strip()[:100].casefold()
        try: before=max(0,int(request.args.get("before",0)))
        except ValueError:return err("Некорректная страница")
        with db() as c:
            c.create_function("nx_fold",1,lambda v:(v or "").casefold())
            rows=c.execute("""SELECT t.*,EXISTS(SELECT 1 FROM music_favorites f WHERE f.track_id=t.id AND f.user_id=?) AS saved
              FROM music_tracks t JOIN users u ON u.id=t.user_id WHERE u.is_banned=0 AND (?=0 OR t.id<?)
              AND instr(nx_fold(t.title||' '||t.artist),?)>0 ORDER BY t.id DESC LIMIT 51""",(me(),before,before,q)).fetchall()
            return jsonify(tracks=[music.record(r,me())|{"saved":bool(r["saved"])} for r in rows[:50]],next_before=rows[49]["id"] if len(rows)>50 else None)
    @endpoint("/music/public/<int:tid>/save",("POST","DELETE"))
    def public_save(tid):
        with db() as c:
            t=music.visible(c,tid)
            if not t:return err("Трек не найден",404)
            if request.method=="POST":
                if t["user_id"]!=me():c.execute("INSERT OR IGNORE INTO music_favorites(user_id,track_id) VALUES(?,?)",(me(),tid))
            else:
                c.execute("DELETE FROM music_favorites WHERE user_id=? AND track_id=?",(me(),tid))
                c.execute("DELETE FROM playlist_items WHERE kind='upload' AND track_id=? AND playlist_id IN (SELECT id FROM playlists WHERE user_id=?)",(tid,me()))
        return jsonify(ok=True)
    @endpoint("/music/save",("POST",))
    def save_track():
        d=data()
        def valid(url,hosts):
            try:
                p=urlparse(url); return p.scheme=="https" and any(p.hostname==h or p.hostname.endswith("."+h) for h in hosts)
            except (ValueError,AttributeError): return False
        audio=txt(d,"audio",2000); license=txt(d,"license",500); src=txt(d,"source_url",1000); cover=txt(d,"cover",1000)
        # Jamendo stream URLs and metadata only; no copying audio.
        if not valid(audio,["jamendo.com","jamen.do"]) or not valid(license,["creativecommons.org"]) or not valid(src,["jamendo.com","jamen.do"]): return err("Сохранять можно лицензированные треки Jamendo")
        if cover and not valid(cover,["jamendo.com","jamen.do"]): cover=""
        with db() as c:
            c.execute("INSERT OR IGNORE INTO saved_tracks(user_id,external_id,title,artist,cover,audio,license,source_url) VALUES(?,?,?,?,?,?,?,?)",(me(),txt(d,"id",80),txt(d,"title",120),txt(d,"artist",120),cover,audio,license,src))
        return jsonify(ok=True)
    @endpoint("/music/saved/<int:tid>",("DELETE",))
    def delete_track(tid):
        with db() as c:
            c.execute("DELETE FROM playlist_items WHERE kind='catalog' AND track_id=? AND playlist_id IN (SELECT id FROM playlists WHERE user_id=?)",(tid,me()))
            c.execute("DELETE FROM saved_tracks WHERE id=? AND user_id=?",(tid,me()))
        return jsonify(ok=True)
    @endpoint("/playlists",("POST",))
    def create_playlist():
        name=txt(data(),"name",60)
        if not name: return err("Введи название плейлиста")
        with db() as c: pid=c.execute("INSERT INTO playlists(user_id,name) VALUES(?,?)",(me(),name)).lastrowid
        return jsonify(id=pid)
    @endpoint("/playlists/<int:pid>",("PATCH","DELETE"))
    def playlist(pid):
        with db() as c:
            if not c.execute("SELECT 1 FROM playlists WHERE id=? AND user_id=?",(pid,me())).fetchone(): return err("Плейлист не найден",404)
            if request.method=="DELETE": c.execute("DELETE FROM playlists WHERE id=?",(pid,))
            else:
                d=data(); action=d.get("action")
                if action=="rename":
                    name=txt(d,"name",60)
                    if not name: return err("Введи название")
                    c.execute("UPDATE playlists SET name=? WHERE id=?",(name,pid))
                elif action in ("add","remove"):
                    kind=d.get("kind")
                    if kind not in ("catalog","upload"): return err("Тип трека")
                    try: tid=int(d.get("track_id"))
                    except (ValueError,TypeError): return err("Некорректный трек")
                    if action=="add":
                        if kind=="upload":
                            t=music.visible(c,tid)
                            if not t:return err("Трек не найден",404)
                            if t["user_id"]!=me():c.execute("INSERT OR IGNORE INTO music_favorites VALUES(?,?)",(me(),tid))
                        elif not c.execute("SELECT 1 FROM saved_tracks WHERE id=? AND user_id=?",(tid,me())).fetchone():return err("Трек не найден",404)
                        c.execute("INSERT OR IGNORE INTO playlist_items VALUES(?,?,?)",(pid,kind,tid))
                    else: c.execute("DELETE FROM playlist_items WHERE playlist_id=? AND kind=? AND track_id=?",(pid,kind,tid))
                else: return err("Неизвестное действие")
        return jsonify(ok=True)

    # Guard private chat media at the existing upload endpoint.
    @app.before_request
    def private_media():
        if request.endpoint!="uploaded_file" or not session.get("user_id"): return
        name=(request.view_args or {}).get("filename","")
        if name.startswith("cover_"):
            with db() as c:
                owner=c.execute("SELECT id FROM users WHERE cover=?",(name,)).fetchone()
                if not owner or not privacy.allows(c,owner[0],me(),"profile"):abort(403)
        if name.startswith(("message_","post_")):
            with db() as c:
                if name.startswith("message_"):
                    ok=c.execute("SELECT 1 FROM messages WHERE media=? AND (sender_id=? OR recipient_id=?)",(name,me(),me())).fetchone() or c.execute("SELECT 1 FROM group_messages m JOIN group_people p ON p.group_id=m.group_id WHERE m.media=? AND p.user_id=? AND (p.left_at IS NULL OR m.created_at<=p.left_at)",(name,me())).fetchone()
                else:
                    p=c.execute("SELECT * FROM posts WHERE media=?",(name,)).fetchone(); ok=can_post(c,p)
                if not ok: abort(403)

    from calls import install_calls
    install_calls(app,db,socketio,online,are_friends,utc_now)
