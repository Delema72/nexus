"""Authenticated, one-to-one call signaling; media travels via WebRTC."""
import secrets
import time
import math
import re
import privacy
from threading import RLock
from urllib.parse import urlparse, parse_qs, urlencode
from flask import session, request

def install_calls(app, db, sio, online, are_friends, now):
    lock=RLock()
    calls={}
    by_user={}
    def tell(sid,event,payload):
        if sid: sio.emit(event,payload,to=sid)
    def both(call,event,payload):
        for sid in call["sids"].values(): tell(sid,event,payload)
    def finish(call,reason):
        with db() as c:
            c.execute("UPDATE call_history SET ended_at=?,status=? WHERE id=?",(now(),"completed" if len(call["connected"])==2 else "missed",call["id"]))
        both(call,"nx_end",{"id":call["id"],"reason":reason})
        for uid in call["users"]:
            by_user.pop(uid,None)
            sio.emit("nx_ring_clear",{"id":call["id"]},room=f"user:{uid}")
        calls.pop(call["id"],None)
    def get(d,ring=False):
        if not isinstance(d,dict): return None
        call=calls.get(d.get("id",""))
        uid=session.get("user_id")
        if not call or uid not in call["users"]: return None
        with db() as c:
            if not privacy.authorized(c,uid,session.get("auth_epoch",0)) or privacy.blocked(c,*call["users"]):return None
        if call["sids"].get(uid)!=request.sid and not (ring and uid==call["users"][1] and call["state"]=="ringing"): return None
        return call
    def other(call):
        return next(u for u in call["users"] if u!=session["user_id"])
    def peer(call,event,payload):
        tell(call["sids"].get(other(call)),event,{"id":call["id"]}|payload)
    @sio.on("nx_start")
    def start(d):
        uid=session.get("user_id")
        if not uid or not isinstance(d,dict): return {"error":"Войди в аккаунт"}
        try: target=int(d.get("target"))
        except (ValueError,TypeError): return {"error":"Выбери собеседника"}
        with db() as c:
            u=c.execute("SELECT id,username,display_name,avatar,is_banned FROM users WHERE id=?",(uid,)).fetchone()
            friend=c.execute("SELECT id,username,display_name,avatar,is_banned FROM users WHERE id=?",(target,)).fetchone()
            if not u or not friend or uid==target or not privacy.authorized(c,uid,session.get("auth_epoch",0)) or not privacy.allows(c,target,uid,"calls"): return {"error":"Пользователь ограничил входящие звонки"}
        with lock:
            for c in list(calls.values()):
                if c["state"]=="ringing" and time.monotonic()-c["created"]>50: finish(c,"Нет ответа")
            if not online.get(target): return {"error":"Собеседник не в сети"}
            if target in by_user or uid in by_user: return {"error":"Участник уже разговаривает"}
            cid=secrets.token_urlsafe(16)
            call={"id":cid,"users":(uid,target),"sids":{uid:request.sid},"state":"ringing","created":time.monotonic(),"connected":set(),"watch":False,"watch_request":None,"video_request":None,"video":bool(d.get("video")),"watch_state":None}
            calls[cid]=call
            with db() as c:
                c.execute("INSERT INTO call_history(id,caller_id,recipient_id,video,created_at,status) VALUES(?,?,?,?,?,'ringing')",(cid,uid,target,int(call["video"]),now()))
                privacy.notify(c,target,uid,(u["display_name"] or u["username"])+" звонит тебе",f"/chat?open=u{uid}","calls",now())
            by_user[uid]=by_user[target]=cid
            sio.emit("nx_incoming",{"id":cid,"from":uid,"name":u["display_name"] or u["username"],"avatar":"/uploads/"+u["avatar"] if u["avatar"] else None,"video":call["video"]},room=f"user:{target}")
            return {"id":cid}
    @sio.on("nx_accept")
    def accept(d):
        with lock:
            call=get(d,True)
            if not call or session.get("user_id")!=call["users"][1] or call["state"]!="ringing": return {"error":"Вызов уже завершён"}
            call["sids"][session["user_id"]]=request.sid; call["state"]="accepted"
            sio.emit("nx_ring_clear",{"id":call["id"]},room=f"user:{session['user_id']}")
            peer(call,"nx_accepted",{})
            return {"ok":True}
    @sio.on("nx_end")
    def end(d):
        with lock:
            call=get(d,True)
            if call: finish(call,"Звонок завершён")
    @sio.on("nx_signal")
    def signal(d):
        with lock:
            call=get(d)
            if not call or call["state"]!="accepted": return
            payload=d.get("payload")
            if not isinstance(payload,dict) or len(str(payload))>150000: return
            peer(call,"nx_signal",{"payload":payload})
    @sio.on("nx_connected")
    def connected(d):
        with lock:
            call=get(d)
            if not call or call["state"]!="accepted": return
            call["connected"].add(session["user_id"])
            if len(call["connected"])==2:
                with db() as c: c.execute("UPDATE call_history SET connected_at=COALESCE(connected_at,?),status='connected' WHERE id=?",(now(),call["id"]))
                both(call,"nx_live",{"id":call["id"]})
    @sio.on("nx_video_request")
    def video_request(d):
        with lock:
            call=get(d)
            if not call or len(call["connected"])!=2 or call["video"] or call["video_request"]: return
            call["video_request"]=session["user_id"]
            peer(call,"nx_video_request",{})
    @sio.on("nx_video_response")
    def video_response(d):
        with lock:
            call=get(d)
            if not call or call["video_request"]!=other(call): return
            yes=bool(d.get("accept"))
            call["video_request"]=None; call["video"]=yes
            both(call,"nx_video_response",{"id":call["id"],"accept":yes,"initiator":other(call)})
    @sio.on("nx_watch_request")
    def watch_request(d):
        with lock:
            call=get(d)
            if not call or len(call["connected"])!=2 or call["watch"] or call["watch_request"]: return
            call["watch_request"]=session["user_id"]
            with db() as c:
                privacy.notify(c,other(call),session["user_id"],session.get("username","Друг")+" приглашает смотреть вместе",f"/chat?open=u{session['user_id']}","calls",now())
            peer(call,"nx_watch_request",{})
    @sio.on("nx_watch_response")
    def watch_response(d):
        with lock:
            call=get(d)
            if not call or call["watch_request"]!=other(call): return
            call["watch_request"]=None; call["watch"]=bool(d.get("accept"))
            if call["watch"]: call["watch_state"]={"kind":"","url":"","position":0,"playing":False,"stamp":time.time()}
            both(call,"nx_watch_response",{"id":call["id"],"accept":call["watch"]})
    @sio.on("nx_watch_source")
    def source(d):
        with lock:
            call=get(d)
            if not call or not call["watch"]: return
            url=str(d.get("url","")).strip()[:2000]
            try:
                p=urlparse(url); host=p.hostname or ""
                if p.scheme!="https" or p.username or p.password: raise ValueError()
                if host in ("youtube.com","www.youtube.com","m.youtube.com","youtu.be"):
                    vid=p.path.strip("/").split("/")[-1] if host=="youtu.be" or p.path.startswith(("/shorts/","/embed/")) else parse_qs(p.query).get("v",[""])[0]
                    if not re.fullmatch(r"[A-Za-z0-9_-]{11}",vid): raise ValueError()
                    kind="youtube"; url=vid
                elif host in ("vk.com","www.vk.com","vkvideo.ru","www.vkvideo.ru"):
                    params=parse_qs(p.query); match=re.search(r"video(-?\d+)_(\d+)",p.path)
                    oid,vid=match.groups() if match else (params.get("oid",[""])[0],params.get("id",[""])[0])
                    if not re.fullmatch(r"-?\d+",oid) or not re.fullmatch(r"\d+",vid): raise ValueError()
                    values={"oid":oid,"id":vid,"js_api":"1"}
                    if params.get("hash"): values["hash"]=params["hash"][0][:150]
                    kind="vk";url="https://vk.com/video_ext.php?"+urlencode(values)
                elif p.path.lower().endswith((".mp4",".webm",".mov")): kind="direct"
                else: raise ValueError()
            except ValueError: return {"error":"Нужна HTTPS-ссылка конкретного видео YouTube, VK или прямой MP4/WebM."}
            call["watch_state"]={"kind":kind,"url":url,"position":0,"playing":False,"stamp":time.time()}
            both(call,"nx_watch_state",{"id":call["id"],"state":call["watch_state"]})
            return {"ok":True}
    @sio.on("nx_watch_control")
    def control(d):
        with lock:
            call=get(d)
            if not call or not call["watch"] or not call["watch_state"]["kind"]: return
            try:
                pos=float(d.get("position",0))
                if not math.isfinite(pos): return
            except (TypeError,ValueError): return
            state=call["watch_state"]
            # Ignore a stale control from a previous source.
            if d.get("source")!=state["url"]: return
            state.update(position=max(0,min(pos,86400)),playing=bool(d.get("playing")),stamp=time.time())
            peer(call,"nx_watch_state",{"state":state})
    @sio.on("nx_watch_snapshot")
    def snapshot(d):
        with lock:
            call=get(d)
            if call and call["watch"] and call["watch_state"]:
                tell(request.sid,"nx_watch_state",{"id":call["id"],"state":call["watch_state"]})
    @sio.on("nx_watch_close")
    def close_watch(d):
        with lock:
            call=get(d)
            if call:
                call["watch"]=False;call["watch_request"]=None
                both(call,"nx_watch_closed",{"id":call["id"]})
    def cleanup(uid,sid):
        with lock:
            call=calls.get(by_user.get(uid))
            if call and call["sids"].get(uid)==sid: finish(call,"Соединение потеряно")
    app.extensions["nexus_call_cleanup"]=cleanup
    def block_pair(a,b):
        with lock:
            call=calls.get(by_user.get(a))
            if call and b in call["users"]:finish(call,"Общение ограничено")
    app.extensions["nexus_block_pair"]=block_pair
