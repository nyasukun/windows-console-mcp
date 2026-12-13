import {clearVmDraft, showVmDraft} from './hermes_vm.js';

const dialog = document.getElementById('hermes-dialog');
const status = document.getElementById('hermes-call-status');
const models = document.getElementById('hermes-call-models');
const conversation = document.getElementById('hermes-conversation');
const start = document.getElementById('hermes-talk');
const hangup = document.getElementById('hermes-hangup');
const audio = document.getElementById('hermes-audio');
let call;

function stopMicrophone(session) {
  session.microphone?.getTracks().forEach(track => track.stop());
}

function reset(session) {
  if (call !== session) return;
  call = undefined;
  clearTimeout(session.timeout);
  clearTimeout(session.delegationTimer);
  session.confirmation?.reject(Error('通話が切断されました。'));
  clearVmDraft();
  stopMicrophone(session);
  session.socket.close();
  session.peer?.close();
  audio.srcObject = null;
  audio.hidden = true;
  hangup.textContent = '閉じる';
  hangup.disabled = false;
  start.disabled = false;
}

function decide(session, draftId, decision) {
  if (call !== session || session.closing || session.socket.readyState !== WebSocket.OPEN) return;
  session.socket.send(JSON.stringify({type: 'decision', draft_id: draftId, ...decision}));
  if (decision.status === 'create') {
    return new Promise((resolve, reject) => {
      session.confirmation = {draftId, resolve, reject};
    });
  }
}

function fail(session, message) {
  if (call !== session) return;
  status.textContent = message;
  reset(session);
}

function hangUp(session) {
  if (!session || session.closing) return;
  session.closing = true;
  clearVmDraft();
  stopMicrophone(session);
  session.socket.close();
  clearTimeout(session.timeout);
  if (!session.started || session.events?.readyState !== 'open') {
    fail(session, '通話をキャンセルしました。');
    return;
  }
  try {
    session.events.send(JSON.stringify({type: 'session.close'}));
  } catch {
    fail(session, 'GPT Live の通話が切断されました。');
    return;
  }
  status.textContent = 'GPT Live の通話を終了しています…';
  hangup.disabled = true;
  session.timeout = setTimeout(() => fail(session, '通話は切断されました。GPT Live の終了確認は受信できませんでした。'), 8000);
}

function addTranscript(session, event, speaker) {
  if (typeof event.delta !== 'string') return;
  const last = session.lastLine;
  if (last?.speaker !== speaker || event.start_ms > last.end + 1500) {
    const line = document.createElement('p');
    line.textContent = speaker + '　';
    conversation.append(line);
    if (conversation.childElementCount > 100) conversation.firstChild.remove();
    session.lastLine = {speaker, line};
  }
  const line = session.lastLine.line;
  line.textContent = (line.textContent + event.delta).slice(-6000);
  session.lastLine.end = event.end_ms;
  conversation.scrollTop = conversation.scrollHeight;
}

// A delegation can precede its transcript. Keep speaker buffers separate so a
// spoken acknowledgment cannot replace or split the caller's instructions.
function queueDelegation(session, id, offset) {
  if (session.seen.has(id)) return;
  session.seen.add(id);
  if (session.seen.size > 64) session.seen.delete(session.seen.values().next().value);
  clearTimeout(session.delegationTimer);
  const created = performance.now();
  function send() {
    if (call !== session || session.closing || session.socket.readyState !== WebSocket.OPEN) return;
    const now = performance.now();
    const input = session.input;
    const waiting = !input || (Number.isFinite(offset) && Number.isFinite(input.end)
      && offset - input.end > 1500 && now - created < 3000);
    if (waiting || now - Math.max(created, input.received) < 1500) {
      if (now - created < 10000 || input) {
        session.delegationTimer = setTimeout(send, 150);
      } else {
        status.textContent = 'GPT Live に接続中';
      }
      return;
    }
    session.input = null;
    session.socket.send(JSON.stringify({
      type: 'delegate', id, transcript: input.text, previous_reply: input.previous
    }));
  }
  send();
}

function onLiveEvent(session, event) {
  if (call !== session) return;
  if (event.type === 'session.closed') {
    status.textContent = 'GPT Live の通話を終了しました。';
    reset(session);
    return;
  }
  if (session.closing) return;
  switch (event.type) {
  case 'session.started':
    session.started = true;
    clearTimeout(session.timeout);
    status.textContent = 'GPT Live に接続しました。マイクでお話しください。';
    break;
  case 'session.input_transcript.delta':
    if (typeof event.delta === 'string' && (session.input || event.delta.trim())) {
      const input = session.input ??= {text: '', previous: session.output};
      input.text = (input.text + event.delta).slice(-6000);
      input.received = performance.now();
      input.end = event.end_ms;
      session.output = '';
    }
    addTranscript(session, event, 'あなた');
    break;
  case 'session.output_transcript.delta':
    if (typeof event.delta === 'string') session.output = (session.output + event.delta).slice(-1000);
    addTranscript(session, event, 'GPT Live');
    break;
  case 'session.delegation.created': {
    if (event.delegation?.target !== 'client' || !event.delegation.id) return;
    status.textContent = 'Hermes に問い合わせています…';
    queueDelegation(session, event.delegation.id, event.offset_ms);
    break;
  }
  case 'error':
    status.textContent = 'GPT Live が通話イベントを処理できませんでした。';
    break;
  }
}

function gatherIce(peer) {
  if (peer.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      peer.removeEventListener('icegatheringstatechange', check);
      reject(Error('通話の接続情報を取得できませんでした。'));
    }, 5000);
    function check() {
      if (peer.iceGatheringState !== 'complete') return;
      clearTimeout(timeout);
      peer.removeEventListener('icegatheringstatechange', check);
      resolve();
    }
    peer.addEventListener('icegatheringstatechange', check);
  });
}

async function openMedia(session) {
  status.textContent = 'マイクを開いています…';
  const microphone = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true}});
  session.microphone = microphone;
  if (call !== session || session.closing) {
    stopMicrophone(session);
    return;
  }
  const peer = new RTCPeerConnection();
  session.peer = peer;
  for (const track of microphone.getAudioTracks()) peer.addTrack(track, microphone);
  peer.ontrack = ({track, streams}) => {
    if (call !== session || session.closing) return;
    audio.srcObject = streams[0] || new MediaStream([track]);
    void audio.play().catch(() => {
      if (call === session) audio.hidden = false;
    });
  };
  peer.onconnectionstatechange = () => {
    if (peer.connectionState === 'failed') fail(session, 'GPT Live の音声接続が切れました。');
  };
  const events = peer.createDataChannel('oai-events');
  session.events = events;
  events.onmessage = ({data}) => {
    try {
      onLiveEvent(session, JSON.parse(data));
    } catch {
      fail(session, 'GPT Live の通話イベントを読み取れませんでした。');
    }
  };
  events.onclose = () => fail(session, 'GPT Live の通話が切断されました。');
  status.textContent = 'GPT Live に接続しています…';
  session.timeout = setTimeout(() => fail(session, 'GPT Live に接続できませんでした。'), 40000);
  await peer.setLocalDescription(await peer.createOffer());
  await gatherIce(peer);
  if (call === session && !session.closing) {
    session.socket.send(JSON.stringify({type: 'offer', sdp: peer.localDescription.sdp}));
  }
}

start.onclick = () => {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = new WebSocket(protocol + '//' + location.host + '/api/hermes/call');
  conversation.replaceChildren();
  models.textContent = '';
  const session = {socket, seen: new Set(), output: ''};
  call = session;
  start.disabled = true;
  hangup.textContent = '通話を終了';
  status.textContent = '通話設定を確認しています…';
  socket.onmessage = async ({data}) => {
    if (call !== session || session.closing) return;
    try {
      const event = JSON.parse(data);
      switch (event.type) {
      case 'ready':
        models.textContent = '音声 ' + event.live_model + ' ／ 推論 ' + event.inference_model;
        await openMedia(session);
        break;
      case 'answer':
        await session.peer.setRemoteDescription({type: 'answer', sdp: event.sdp});
        break;
      case 'decision_error':
        if (session.confirmation?.draftId === event.draft_id) {
          session.confirmation.reject(Object.assign(Error(event.message), {status: event.status}));
          session.confirmation = undefined;
        }
        break;
      case 'notice':
      case 'result':
        if (event.vm && session.confirmation?.draftId === event.draft_id) {
          session.confirmation.resolve(event.vm);
          session.confirmation = undefined;
        }
        if (event.draft) {
          showVmDraft(event.draft, decision => decide(session, event.draft_id, decision));
        }
        if (session.events?.readyState === 'open') {
          session.events.send(JSON.stringify({
            type: 'session.commentary.append', delegation_id: event.id ?? null, content: event.content
          }));
          status.textContent = event.type === 'notice' ? event.content : 'GPT Live に接続中';
        }
        break;
      case 'error':
        fail(session, event.message);
        break;
      }
    } catch (error) {
      fail(session, error.name === 'NotAllowedError' ? 'ブラウザーでマイクの使用を許可してください。' : error.message);
    }
  };
  socket.onclose = () => {
    if (!session.closing) fail(session, 'Windows Console との接続が切れました。');
  };
};

document.getElementById('hermes-call').onclick = () => {
  conversation.replaceChildren();
  models.textContent = '';
  const supported = navigator.mediaDevices?.getUserMedia && window.RTCPeerConnection;
  status.textContent = supported ? '通話中は公開 MCP を使って VM やコンテナを操作できます。音声は GPT Live に、発話とツールの結果は Hermes の推論先に送信されます。' :
    'マイクと WebRTC に対応したブラウザーで開いてください。';
  start.disabled = !supported;
  dialog.showModal();
};
hangup.onclick = () => call ? hangUp(call) : dialog.close();
dialog.oncancel = event => {
  if (!call) return;
  event.preventDefault();
  hangUp(call);
};
dialog.onclose = () => {
  if (call) hangUp(call);
};
window.addEventListener('pagehide', () => {
  if (call) hangUp(call);
});
