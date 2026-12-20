const socket = io();
const $ = id => document.getElementById(id);
let roomCode = new URLSearchParams(location.search).get("room") || "";
let isOwner = false;
let sourceType = "youtube";
let player = null;
let vkPlayer = null;
let playerReady = false;
let duration = 0;
let applyingRemote = false;
let lastBroadcast = 0;
let lastKnownTime = 0;
let isPlaying = false;
let syncTimer = null;
let wakeLock = null;

function fmt(s){s=Math.max(0,Math.floor(Number(s)||0));return `${Math.floor(s/60)}:${String(s%60).padStart(2,"0")}`;}
function setStatus(t){$("sync-status").textContent=t;}
function showRoom(code, owner){
  roomCode=code;isOwner=!!owner;
  $("setup").classList.add("hidden");$("room").classList.remove("hidden");
  $("room-label").textContent=`Код: ${code}${isOwner?" · создатель":""}`;
  $("member-count").textContent="1";
  const u=new URL(location.href);u.searchParams.set("room",code);history.replaceState({}, "", u);
}
async function createRoom(){
  const r=await fetch("/api/cinema/rooms",{method:"POST"});
  const d=await r.json();if(!r.ok)throw new Error(d.error||"Не удалось создать комнату");
  showRoom(d.code,true);socket.emit("cinema_join",{code:d.code});setStatus("Кинозал создан");
}
async function joinRoom(code){
  code=String(code||"").trim().toUpperCase();
  if(!code){alert("Введи код комнаты");return;}
  const r=await fetch("/api/cinema/rooms/"+encodeURIComponent(code));
  const d=await r.json();if(!r.ok)throw new Error(d.error||"Кинозал не найден");
  showRoom(d.code,d.is_owner);socket.emit("cinema_join",{code:d.code});setStatus("Подключаемся...");
  if(d.source_url){sourceType=d.source_type;$("video-url").value=d.source_url;setActiveSource(sourceType);loadSource(d.source_type,d.source_url,d.state||{});}
}
$("create-room").onclick=()=>createRoom().catch(e=>alert(e.message));
$("join-room").onclick=()=>joinRoom($("room-code-input").value).catch(e=>alert(e.message));
$("copy-invite").onclick=async()=>{
  const url=location.origin+"/cinema?room="+encodeURIComponent(roomCode);
  try{await navigator.clipboard.writeText(url);$("copy-invite").textContent="Ссылка скопирована";}
  catch(e){prompt("Скопируй приглашение:",url);}
};
$("room-code-input").value=roomCode;

function setActiveSource(type){
  sourceType=type;
  document.querySelectorAll(".source-tab").forEach(b=>b.classList.toggle("active",b.dataset.source===type));
  $("source-hint").textContent=type==="youtube"
    ?"YouTube: публичные ролики, для которых разрешено встраивание."
    :"VK Видео: вставляй ссылку на vk.com/video или vk.com/video_ext.php. Управление зависит от доступности VK API.";
}
document.querySelectorAll(".source-tab").forEach(b=>b.onclick=()=>setActiveSource(b.dataset.source));

function parseYouTube(url){
  try{
    const u=new URL(url);let id="";
    if(u.hostname==="youtu.be")id=u.pathname.slice(1);
    else if(["youtube.com","www.youtube.com","m.youtube.com","youtube-nocookie.com","www.youtube-nocookie.com"].includes(u.hostname)){
      if(u.pathname==="/watch")id=u.searchParams.get("v")||"";
      else if(u.pathname.startsWith("/embed/")||u.pathname.startsWith("/shorts/"))id=u.pathname.split("/")[2]||"";
    }
    return /^[A-Za-z0-9_-]{11}$/.test(id)?id:null;
  }catch(e){return null;}
}
function normalizeVK(url){
  try{
    const u=new URL(url);
    if(!/(^|\.)vk\.com$|(^|\.)vkvideo\.ru$/.test(u.hostname))return null;
    if(u.hostname==="vk.com" && u.pathname==="/video_ext.php"){
      const oid=u.searchParams.get("oid"), id=u.searchParams.get("id"), hash=u.searchParams.get("hash");
      if(!oid||!id)return null;
      return `https://vk.com/video_ext.php?oid=${encodeURIComponent(oid)}&id=${encodeURIComponent(id)}${hash?"&hash="+encodeURIComponent(hash):""}&js_api=1`;
    }
    const match=u.pathname.match(/video(-?\d+)_(\d+)/);
    if(match)return `https://vk.com/video_ext.php?oid=${match[1]}&id=${match[2]}&js_api=1`;
    if(u.hostname==="vkvideo.ru" && u.pathname.includes("/video"))return url;
    return null;
  }catch(e){return null;}
}
$("load-video").onclick=()=>{
  if(!roomCode){alert("Сначала создай кинозал или войди по коду.");return;}
  if(!isOwner){alert("Заменить фильм может только создатель кинозала.");return;}
  const url=$("video-url").value.trim();
  let normalized=url;
  if(sourceType==="youtube"&&!parseYouTube(url)){alert("Не удалось распознать ссылку YouTube.");return;}
  if(sourceType==="vk"){normalized=normalizeVK(url);if(!normalized){alert("Не удалось распознать ссылку VK Видео. Попробуй ссылку вида vk.com/video-123_456 или video_ext.php.");return;}}
  socket.emit("cinema_source",{code:roomCode,source_type:sourceType,source_url:normalized});
};

function destroyPlayer(){
  if(player&&player.destroy){try{player.destroy();}catch(e){}}
  player=null;vkPlayer=null;playerReady=false;duration=0;
  $("player-host").innerHTML="";
  $("player-placeholder").classList.remove("hidden");
  $("play-pause").disabled=true;$("timeline").disabled=true;
}
function loadSource(type,url,state={}){
  destroyPlayer();
  $("player-placeholder").classList.add("hidden");
  $("player-overlay").classList.remove("hidden");
  $("player-message").textContent="Загружаем видео...";
  sourceType=type;setActiveSource(type);
  if(type==="youtube"){
    const id=parseYouTube(url);if(!id){$("player-message").textContent="Некорректная ссылка YouTube";return;}
    const mount=document.createElement("div");mount.id="yt-player";$("player-host").appendChild(mount);
    createYTPlayer(id,state);
  }else{
    const embed=normalizeVK(url)||url;
    const iframe=document.createElement("iframe");
    iframe.id="vk-player-frame";iframe.src=embed;iframe.allow="autoplay; encrypted-media; fullscreen; picture-in-picture";iframe.allowFullscreen=true;
    $("player-host").appendChild(iframe);
    const startVK=()=>{
      if(!window.VK||!VK.VideoPlayer)return false;
      try{
        vkPlayer=VK.VideoPlayer(iframe);
        playerReady=true;$("player-overlay").classList.add("hidden");
        $("play-pause").disabled=false;$("timeline").disabled=false;
        if(state.currentTime>0)vkPlayer.seek(state.currentTime);
        if(state.playing)vkPlayer.play();
        setStatus("VK-плеер подключён · синхронизация best effort");
        return true;
      }catch(e){return false;}
    };
    let tries=0;const timer=setInterval(()=>{tries++;if(startVK()||tries>30){clearInterval(timer);if(tries>30){$("player-overlay").classList.add("hidden");setStatus("VK открыт. Управление может быть ограничено платформой.");$("play-pause").disabled=false;}}},250);
  }
}
function createYTPlayer(id,state){
  const init=()=>{
    if(!window.YT||!YT.Player){setTimeout(init,250);return;}
    player=new YT.Player("yt-player",{
      width:"100%",height:"100%",videoId:id,
      playerVars:{autoplay:0,controls:0,rel:0,playsinline:1,enablejsapi:1,origin:location.origin},
      events:{
        onReady:()=>{
          playerReady=true;duration=player.getDuration()||0;
          $("player-overlay").classList.add("hidden");
          $("play-pause").disabled=false;$("timeline").disabled=false;
          if(state.currentTime>0)player.seekTo(state.currentTime,true);
          if(state.playing)player.playVideo();
          setStatus("YouTube подключён · синхронизация активна");
        },
        onStateChange:e=>{
          if(applyingRemote)return;
          if(e.data===YT.PlayerState.PLAYING)sendControl("play");
          if(e.data===YT.PlayerState.PAUSED)sendControl("pause");
        },
        onError:e=>{$("player-message").textContent="YouTube не разрешает воспроизведение этого видео (код "+e.data+").";$("player-overlay").classList.remove("hidden");}
      }
    });
  };init();
}
window.onYouTubeIframeAPIReady=()=>{};

function currentTime(){
  try{
    if(sourceType==="youtube"&&player&&player.getCurrentTime)return player.getCurrentTime();
    if(sourceType==="vk"&&vkPlayer&&vkPlayer.getCurrentTime)return vkPlayer.getCurrentTime();
  }catch(e){}
  return lastKnownTime;
}
function doAction(action,time){
  applyingRemote=true;
  try{
    if(sourceType==="youtube"&&player){
      if(action==="play")player.playVideo();
      if(action==="pause")player.pauseVideo();
      if(action==="seek")player.seekTo(time,true);
    }else if(sourceType==="vk"&&vkPlayer){
      if(action==="play")vkPlayer.play();
      if(action==="pause")vkPlayer.pause();
      if(action==="seek")vkPlayer.seek(time);
    }
  }catch(e){}
  setTimeout(()=>applyingRemote=false,500);
}
function sendControl(action,time){
  if(!roomCode||applyingRemote)return;
  const t=Number.isFinite(time)?time:currentTime();
  lastKnownTime=t;
  socket.emit("cinema_control",{code:roomCode,action,currentTime:t});
}
$("play-pause").onclick=()=>{
  if(!playerReady&& !vkPlayer)return;
  if(isPlaying){doAction("pause",currentTime());isPlaying=false;sendControl("pause");$("play-pause").textContent="▶";}
  else{doAction("play",currentTime());isPlaying=true;sendControl("play");$("play-pause").textContent="Ⅱ";}
};
$("timeline").addEventListener("change",()=>{
  const t=Number($("timeline").value)/1000*(duration||0);
  doAction("seek",t);sendControl("seek",t);
});
$("mute-toggle").onclick=()=>{
  try{
    if(sourceType==="youtube"&&player){if(player.isMuted())player.unMute();else player.mute();}
    else if(vkPlayer&&vkPlayer.setVolume){vkPlayer.setVolume(0);}
  }catch(e){}
};
$("fullscreen").onclick=()=>{
  const frame=$("player-host");
  if(frame.requestFullscreen)frame.requestFullscreen();
  else if(frame.webkitRequestFullscreen)frame.webkitRequestFullscreen();
};
socket.on("cinema_snapshot",d=>{
  if(d.code!==roomCode)return;
  isOwner=d.owner_id===window.NEXUS_USER_ID;
  $("room-label").textContent=`Код: ${roomCode}${isOwner?" · создатель":""}`;
  if(d.source_url){$("video-url").value=d.source_url;setActiveSource(d.source_type);loadSource(d.source_type,d.source_url,d.state||{});}
  setStatus("Синхронизация подключена");
});
socket.on("cinema_source_changed",d=>{
  $("video-url").value=d.source_url;loadSource(d.source_type,d.source_url,d.state||{});
});
socket.on("cinema_remote_control",d=>{
  if(d.from_id===window.NEXUS_USER_ID)return;
  lastKnownTime=d.currentTime||0;isPlaying=!!d.playing;
  doAction(d.action,d.currentTime||0);
  $("play-pause").textContent=isPlaying?"Ⅱ":"▶";
  setStatus("Собеседник управляет просмотром");
});
socket.on("cinema_error",d=>alert(d.message||"Ошибка кинозала"));
socket.on("connect",()=>{
  if(roomCode){fetch("/api/cinema/rooms/"+encodeURIComponent(roomCode)).then(r=>r.json()).then(d=>{
    if(d.code){showRoom(d.code,d.is_owner);socket.emit("cinema_join",{code:roomCode});}
  }).catch(()=>{});}
});
document.addEventListener("visibilitychange",()=>{
  if(document.hidden){lastKnownTime=currentTime();return;}
  if(roomCode){
    fetch("/api/cinema/rooms/"+encodeURIComponent(roomCode)).then(r=>r.json()).then(d=>{
      if(d.state){const drift=Math.abs(currentTime()-(d.state.currentTime||0));if(drift>2){doAction("seek",d.state.currentTime||0);}}
    }).catch(()=>{});
  }
});
async function requestWakeLock(){
  try{if("wakeLock"in navigator&&!document.hidden)wakeLock=await navigator.wakeLock.request("screen");}catch(e){}
}
document.addEventListener("visibilitychange",()=>{if(!document.hidden)requestWakeLock();});
requestWakeLock();
setInterval(()=>{
  if(!playerReady)return;
  const t=currentTime();lastKnownTime=t;
  if(sourceType==="youtube"&&player){duration=player.getDuration()||duration;isPlaying=player.getPlayerState()===1;}
  $("time-current").textContent=fmt(t);$("time-total").textContent=fmt(duration);
  if(duration>0&&!$("timeline").matches(":active"))$("timeline").value=String(Math.round(t/duration*1000));
  $("play-pause").textContent=isPlaying?"Ⅱ":"▶";
},500);
if(roomCode){joinRoom(roomCode).catch(e=>{history.replaceState({}, "", "/cinema");roomCode="";});}
