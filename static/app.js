
const socket = io();

let selected = null;
let users = [];
let pc = null;
let localStream = null;
let callTarget = null;
let callVideo = false;
let activeView = new URLSearchParams(location.search).get('view') || 'chats';

const $ = id => document.getElementById(id);

function esc(s) {
    return String(s).replace(/[&<>"']/g, c => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;'
    }[c]));
}

async function loadUsers() {
    try {
        const q = $('search').value.trim();
        const response = await fetch('/api/users' + (q ? '?q=' + encodeURIComponent(q) : ''));
        if (!response.ok) throw new Error('Ошибка загрузки');
        users = await response.json();
        renderUsers();
    } catch (e) {
        $('users').innerHTML = '<p class="muted pad">Не удалось загрузить пользователей</p>';
    }
}

function renderUsers() {
    const q = $('search').value.trim().toLowerCase();
    let visible = users.filter(u => {
        if (q) return u.username.toLowerCase().includes(q);
        if (activeView === 'chats' || activeView === 'friends') return u.relation === 'friend';
        if (activeView === 'requests') return u.relation === 'incoming' || u.relation === 'outgoing';
        return true;
    });
    if (activeView === 'chats') visible.sort((a,b) => Number(b.online)-Number(a.online));
    $('friends-count').textContent = users.filter(u => u.relation === 'friend').length;
    $('users').innerHTML = visible.map(u => {
        const active = selected && selected.id === u.id;
        let action = '';
        if (u.relation === 'none') action = `<button class="mini-action" data-action="add" data-id="${u.id}">Добавить</button>`;
        else if (u.relation === 'outgoing') action = '<small class="relation-note">Заявка отправлена</small>';
        else if (u.relation === 'incoming') action = '<small class="relation-note">Ответить в заявках</small>';
        const canOpen = u.relation === 'friend';
        return `<div class="user-row ${active ? 'selected' : ''}"><button class="user ${active ? 'active' : ''}" data-action="${canOpen ? 'open' : 'profile'}" data-id="${u.id}" ${canOpen ? '' : 'aria-label="Пользователь"'}><span class="avatar">${u.avatar ? `<img src="${esc(u.avatar)}" alt="">` : esc((u.display_name||u.username)[0].toUpperCase())}</span><span class="user-copy"><b>${esc(u.display_name||u.username)}</b><small>${u.relation === 'friend' ? (u.online ? 'В сети' : 'Не в сети') : u.relation === 'incoming' ? 'Входящая заявка' : u.relation === 'outgoing' ? 'Ожидает ответа' : 'Новый пользователь'}</small></span><i class="dot ${u.online ? 'on' : ''}"></i></button>${action}${q ? `<button class="mini-action report-user" data-report-user="${u.id}" title="Пожаловаться">⋯</button>` : ''}</div>`;
    }).join('') || `<div class="list-empty"><span>⌕</span><b>${q ? 'Ничего не найдено' : activeView === 'requests' ? 'Заявок пока нет' : 'Здесь пока пусто'}</b><small>${q ? 'Попробуй другое имя' : 'Найди пользователя через поиск'}</small></div>`;
    $('list-title').textContent = q ? 'Результаты поиска' : activeView === 'chats' ? 'Последние диалоги' : activeView === 'friends' ? 'Твои друзья' : activeView === 'requests' ? 'Заявки' : 'Пользователи';
    $('list-subtitle').textContent = q ? `${visible.length} найдено` : activeView === 'chats' ? 'Твои контакты' : activeView === 'friends' ? 'Все подтверждённые друзья' : 'Найди новых знакомых';
    document.querySelectorAll('.nav-item[data-view]').forEach(b => b.classList.toggle('active', b.dataset.view === activeView));
}
async function apiPost(url, data) {
    const response = await fetch(url, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || 'Не удалось выполнить действие');
    return result;
}

async function loadRequests() {
    try {
        const [friends, watches] = await Promise.all([
            fetch('/api/friends/requests').then(r => r.json()),
            fetch('/api/watch/requests').then(r => r.json())
        ]);
        $('requests-count').textContent = friends.length + watches.length;
        $('friend-requests').innerHTML = friends.map(r => `<div class="request-item"><b>${esc(r.username)}</b><div><button class="mini-action accept" data-request="${r.id}" data-kind="friend" data-answer="accept">Принять</button><button class="mini-action decline" data-request="${r.id}" data-kind="friend" data-answer="decline">Отклонить</button></div></div>`).join('') || '<p class="muted pad">Нет новых заявок</p>';
        $('watch-requests').innerHTML = watches.map(r => `<div class="request-item"><b>${esc(r.username)}</b><small>Зовёт смотреть вместе</small><div><button class="mini-action accept" data-request="${r.id}" data-kind="watch" data-answer="accept" data-room="${esc(r.room_code)}">Принять</button><button class="mini-action decline" data-request="${r.id}" data-kind="watch" data-answer="decline">Отказать</button></div></div>`).join('') || '<p class="muted pad">Нет предложений</p>';
    } catch(e) { console.error(e); }
}

$('users').addEventListener('click', async e => {
    const button = e.target.closest('button[data-action]');
    if (!button) return;
    const id = Number(button.dataset.id);
    if (button.dataset.action === 'open') return selectUser(id);
    if (button.dataset.action === 'profile') return; 
    try {
        await apiPost('/api/friends/request', {user_id:id});
        button.textContent = 'Отправлено'; button.disabled = true;
        await loadUsers();
    } catch(err) { alert(err.message); }
});

$('users').addEventListener('click', async e => {
    const report = e.target.closest('[data-report-user]');
    if (!report) return;
    const reason = prompt('Причина жалобы:');
    if (!reason || !reason.trim()) return;
    try { await apiPost('/api/moderation/report', {target_type:'user', target_id:Number(report.dataset.reportUser), reason:reason.trim()}); alert('Жалоба отправлена модерации.'); }
    catch(err) { alert(err.message); }
});

$('friend-requests').addEventListener('click', async e => {
    const b=e.target.closest('button[data-request]'); if(!b)return;
    try { await apiPost('/api/friends/respond',{request_id:Number(b.dataset.request),action:b.dataset.answer}); await loadRequests(); await loadUsers(); }
    catch(err){alert(err.message);}
});

$('watch-requests').addEventListener('click', async e => {
    const b=e.target.closest('button[data-request]'); if(!b)return;
    try {
        const result=await apiPost('/api/watch/respond',{request_id:Number(b.dataset.request),action:b.dataset.answer});
        await loadRequests();
        if(result.room_url) location.href=result.room_url;
    } catch(err){alert(err.message);}
});

$('watch-invite').addEventListener('click', async () => {
    if (!selected || selected.relation !== 'friend') return;
    const button=$('watch-invite'); button.disabled=true;
    try {
        const room=await apiPost('/api/cinema/rooms',{});
        await apiPost('/api/watch/request',{user_id:selected.id,room_code:room.code});
        location.href=room.url;
    } catch(err) { alert(err.message); button.disabled=false; }
});

async function selectUser(id) {
    selected = users.find(u => u.id === id);
    if (!selected || selected.relation !== 'friend') return;

    document.body.classList.add('chat-open');
    $('chat-avatar').textContent = selected.username[0].toUpperCase();
    $('chat-title').textContent = selected.username;
    $('chat-status').textContent = selected.online ? 'В сети' : 'Не в сети';

    $('message').disabled = false;
    $('send').disabled = false;
    $('voice').disabled = false;
    $('video').disabled = false;
    $('watch-invite').disabled = false;

    $('empty').classList.add('hidden');
    $('messages').innerHTML = '';

    renderUsers();

    try {
        const response = await fetch('/api/messages/' + id);
        if (!response.ok) throw new Error('Не удалось загрузить сообщения');

        const rows = await response.json();
        rows.forEach(addMessage);
    } catch (e) {
        console.error(e);
    }
}

function addMessage(m) {
    if (!selected ||
        ![m.sender_id, m.recipient_id].includes(selected.id)) return;

    const mine = m.sender_id === window.NEXUS_USER_ID;

    const el = document.createElement('div');
    el.className = 'bubble' + (mine ? ' mine' : '');
    el.innerHTML = esc(m.body) + '<time>' + esc(m.time) + '</time>';

    $('messages').appendChild(el);
    $('messages').scrollTop = $('messages').scrollHeight;
}

let searchTimer;
$('search').addEventListener('input', () => { clearTimeout(searchTimer); if ($('search').value.trim()) activeView = 'search'; searchTimer=setTimeout(loadUsers,180); });
document.querySelectorAll('.nav-item[data-view]').forEach(button => button.addEventListener('click', () => { activeView = button.dataset.view; if (activeView !== 'search') $('search').value = ''; renderUsers(); if (activeView === 'requests') $('friend-request-section').scrollIntoView({behavior:'smooth',block:'nearest'}); }));
$('new-chat').addEventListener('click', () => { activeView = 'search'; $('search').focus(); renderUsers(); });
$('empty-find').addEventListener('click', () => { activeView = 'search'; $('search').focus(); renderUsers(); });
$('mobile-back').addEventListener('click', () => document.body.classList.remove('chat-open'));

$('send-form').addEventListener('submit', e => {
    e.preventDefault();

    const body = $('message').value.trim();

    if (!body || !selected) return;

    socket.emit('send_message', {
        recipient_id: selected.id,
        body: body
    });

    $('message').value = '';
});

socket.on('new_message', m => {
    if (selected &&
        [m.sender_id, m.recipient_id].includes(selected.id)) {
        addMessage(m);
    }
});

socket.on('presence', p => {
    const u = users.find(x => x.id === p.user_id);

    if (u) {
        u.online = p.online;
        renderUsers();

        if (selected && selected.id === u.id) {
            $('chat-status').textContent =
                p.online ? 'В сети' : 'Не в сети';
        }
    } else {
        loadUsers();
    }
});

socket.on('connect', () => { loadUsers(); loadRequests(); });
socket.on('friend_request_received', d => { loadRequests(); alert(`${d.sender_name} отправил заявку в друзья`); });
socket.on('friend_list_changed', () => { loadUsers(); loadRequests(); });
socket.on('watch_request_received', d => { loadRequests(); alert(`${d.sender_name} предлагает совместный просмотр`); });
socket.on('watch_request_updated', d => { loadRequests(); if (d.status === 'accepted') alert('Друг принял предложение о совместном просмотре.'); else if (d.status === 'declined') alert('Друг отклонил предложение о просмотре.'); });
socket.on('message_error', d => alert(d.message || 'Сообщение не отправлено'));
loadUsers(); loadRequests();

function showCall(label) {
    $('call-panel').classList.remove('hidden');
    $('call-label').textContent = label;
}

async function makePeer(target) {
    pc = new RTCPeerConnection({
        iceServers: [
            { urls: 'stun:stun.l.google.com:19302' }
        ]
    });

    pc.onicecandidate = e => {
        if (e.candidate) {
            socket.emit('ice_candidate', {
                target_id: target,
                candidate: e.candidate
            });
        }
    };

    pc.ontrack = e => {
        $('remote-video').srcObject = e.streams[0];
    };

    if (localStream) {
        localStream.getTracks().forEach(track => {
            pc.addTrack(track, localStream);
        });
    }

    return pc;
}

async function startCall(video) {
    if (!selected) return;

    try {
        callTarget = selected.id;
        callVideo = video;

        localStream = await navigator.mediaDevices.getUserMedia({
            audio: true,
            video: video
        });

        $('local-video').srcObject = localStream;

        await makePeer(callTarget);

        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);

        socket.emit('call_offer', {
            target_id: callTarget,
            offer: offer,
            video: video
        });

        showCall('Звоним: ' + selected.username);

    } catch (e) {
        alert('Не удалось начать звонок: ' + e.message);
        endCall(false);
    }
}

$('voice').onclick = () => startCall(false);
$('video').onclick = () => startCall(true);

socket.on('incoming_call', async d => {
    callTarget = d.from_id;
    callVideo = !!d.video;
    window.pendingOffer = d.offer;

    $('call-label').textContent = 'Входящий звонок: ' + d.from_name;
    $('accept-call').classList.remove('hidden');

    showCall('Входящий звонок: ' + d.from_name);
});

$('accept-call').onclick = async () => {
    try {
        localStream = await navigator.mediaDevices.getUserMedia({
            audio: true,
            video: callVideo
        });

        $('local-video').srcObject = localStream;

        await makePeer(callTarget);

        await pc.setRemoteDescription(
            new RTCSessionDescription(window.pendingOffer)
        );

        const answer = await pc.createAnswer();
        await pc.setLocalDescription(answer);

        socket.emit('call_answer', {
            target_id: callTarget,
            answer: answer
        });

        $('accept-call').classList.add('hidden');

    } catch (e) {
        alert('Не удалось принять звонок: ' + e.message);
        endCall();
    }
};

socket.on('call_answered', async d => {
    if (pc && d.answer) {
        await pc.setRemoteDescription(
            new RTCSessionDescription(d.answer)
        );
    }
});

socket.on('ice_candidate', async d => {
    if (pc && d.candidate) {
        try {
            await pc.addIceCandidate(
                new RTCIceCandidate(d.candidate)
            );
        } catch (e) {}
    }
});

socket.on('call_ended', () => endCall(false));

function endCall(notify = true) {
    if (notify && callTarget) {
        socket.emit('call_end', {
            target_id: callTarget
        });
    }

    if (pc) {
        pc.close();
        pc = null;
    }

    if (localStream) {
        localStream.getTracks().forEach(track => track.stop());
        localStream = null;
    }

    $('local-video').srcObject = null;
    $('remote-video').srcObject = null;

    $('call-panel').classList.add('hidden');
    $('accept-call').classList.add('hidden');

    callTarget = null;
}

$('hangup').onclick = () => endCall();
