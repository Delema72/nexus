
const socket = io();

let selected = null;
let users = [];
let pc = null;
let localStream = null;
let callTarget = null;
let callVideo = false;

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
        const response = await fetch('/api/users');
        if (!response.ok) throw new Error('Ошибка загрузки');

        users = await response.json();
        renderUsers();
    } catch (e) {
        $('users').innerHTML =
            '<p class="muted pad">Не удалось загрузить пользователей</p>';
    }
}

function renderUsers() {
    const q = $('search').value.toLowerCase();

    $('users').innerHTML = users
        .filter(u => u.username.toLowerCase().includes(q))
        .map(u => `
            <button class="user ${selected && selected.id === u.id ? 'active' : ''}"
                    data-id="${u.id}">
                <span class="avatar">${esc(u.username[0].toUpperCase())}</span>
                <span>
                    ${esc(u.username)}
                    <small>${u.online ? 'В сети' : 'Не в сети'}</small>
                </span>
                <i class="dot ${u.online ? 'on' : ''}"></i>
            </button>
        `).join('') ||
        '<p class="muted pad">Пока никого нет. Зарегистрируй второй аккаунт.</p>';

    document.querySelectorAll('.user').forEach(button => {
        button.onclick = () => selectUser(Number(button.dataset.id));
    });
}

async function selectUser(id) {
    selected = users.find(u => u.id === id);
    if (!selected) return;

    $('chat-title').textContent = selected.username;
    $('chat-status').textContent = selected.online ? 'В сети' : 'Не в сети';

    $('message').disabled = false;
    $('send').disabled = false;
    $('voice').disabled = false;
    $('video').disabled = false;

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

$('search').addEventListener('input', renderUsers);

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

socket.on('connect', loadUsers);
loadUsers();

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
