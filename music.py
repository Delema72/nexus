"""Public NEXUS music catalogue; VK share links and rights-cleared uploads."""
import re
from urllib.parse import urlsplit
from flask import url_for

def migrate(db):
    with db() as c:
        cols={r[1] for r in c.execute("PRAGMA table_info(music_tracks)")}
        for name,spec in {"source":"TEXT NOT NULL DEFAULT 'upload'","source_url":"TEXT","vk_kind":"TEXT","vk_owner":"TEXT","vk_item":"TEXT","vk_key":"TEXT"}.items():
            if name not in cols:c.execute(f"ALTER TABLE music_tracks ADD COLUMN {name} {spec}")
        c.execute("""CREATE TABLE IF NOT EXISTS music_favorites(
          user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          track_id INTEGER REFERENCES music_tracks(id) ON DELETE CASCADE,
          PRIMARY KEY(user_id,track_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS music_source_index ON music_tracks(source,id DESC)")
        c.execute("""CREATE TRIGGER IF NOT EXISTS clean_shared_music_playlist AFTER DELETE ON music_tracks
                     BEGIN DELETE FROM playlist_items WHERE kind='upload' AND track_id=OLD.id; END""")

def vk_link(value):
    """Only accept recognized VK share URLs, never cookies, tokens, arbitrary URLs or HTML."""
    try: p=urlsplit(value.strip())
    except (ValueError,AttributeError): raise ValueError("Вставь ссылку на трек, альбом или плейлист ВК")
    try:
        if p.scheme!="https" or p.hostname not in ("vk.com","www.vk.com","m.vk.com","vk.ru","www.vk.ru","m.vk.ru") or p.username or p.password or p.port not in (None,443):raise ValueError()
    except ValueError: raise ValueError("Нужна HTTPS-ссылка с vk.com или vk.ru")
    path=p.path.strip("/")
    match=re.fullmatch(r"(?:music/(playlist|album|track)/|(audio_playlist|audio))(-?\d{1,15})_(\d{1,15})(?:_([a-zA-Z0-9]{1,80}))?",path)
    if not match:raise ValueError("Используй ссылку «Поделиться» на трек, альбом или плейлист ВК")
    category,old,owner,item,key=match.groups()
    kind="playlist" if (category in ("playlist","album") or old=="audio_playlist") else "track"
    key=key or ""
    # Do not keep query strings/fragments: they may contain unrelated account data.
    suffix=owner+"_"+item+("_"+key if key else "")
    source="https://vk.com/"+("music/playlist/" if kind=="playlist" else "audio")+suffix
    return dict(source_url=source,vk_kind=kind,vk_owner=owner,vk_item=item,vk_key=key)

def audio_valid(ext,raw):
    if not raw:return False
    if ext==".mp3":return raw.startswith(b"ID3") or len(raw)>2 and raw[0]==255 and raw[1]&224==224
    if ext in (".ogg",".opus"):return raw.startswith(b"OggS")
    if ext==".wav":return raw[:4]==b"RIFF" and raw[8:12]==b"WAVE"
    if ext==".m4a":return raw[4:8]==b"ftyp"
    if ext==".aac":return len(raw)>2 and raw[0]==255 and raw[1]&246==240
    if ext==".flac":return raw.startswith(b"fLaC")
    return False

def record(row,viewer):
    item={k:row[k] for k in ("id","user_id","title","artist","created_at","source","source_url","vk_kind","vk_owner","vk_item","vk_key")}
    return item|{"kind":"upload","audio":url_for("uploaded_file",filename=row["filename"]) if row["filename"] else None,
                 "owner":row["user_id"]==viewer,"public":True}

def visible(c,uid):
    return c.execute("SELECT t.* FROM music_tracks t JOIN users u ON u.id=t.user_id WHERE t.id=? AND u.is_banned=0",(uid,)).fetchone()
