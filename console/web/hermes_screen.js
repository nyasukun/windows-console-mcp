import {connectHermes, minimize} from './hermes_ui.js';
import {selection} from './hermes_target.js';
import {threadId} from './hermes_history.js';
import {currentSurface} from './hermes_surface.js';
import {annotations} from './hermes_annotations.js';
import {startVoice, stopCommand} from './hermes_screen_voice.js';

const bar = document.getElementById('hermes-screen');
const get = name => document.getElementById('hermes-screen-' + name);
const query = get('query'), state = get('state'), answer = get('answer'), spoken = get('spoken');
const control = get('control'), mic = get('mic'), stop = get('stop');
const toggle = document.createElement('button');
toggle.type = 'button';
toggle.id = 'hermes-screen-open';
toggle.textContent = 'Hermes と画面共有';
toggle.setAttribute('aria-expanded', 'false');
toggle.setAttribute('aria-controls', bar.id);
document.querySelector('[data-session-controls]').append(toggle);

const notice = '依頼中は画面を AI と共有します。回答は画面上に文字で表示します。';
let session, turn, voice, call, speaking = false;
function send(event) {
  if (session?.socket.readyState === WebSocket.OPEN) session.socket.send(JSON.stringify(event));
}

function cancel(correcting = false) {
  turn?.abort.abort();
  if (session?.ready) send({type: 'stop', correcting});
  turn = undefined;
  clearOverlay();
  stop.disabled = !call;
  query.placeholder = 'この画面について聞く…';
}

function halt() {
  speaking = false;
  voice?.interrupt();
  cancel();
  control.checked = false;
  state.textContent = '処理を停止しました。操作の許可を解除しました。';
}

function endCall() {
  call?.abort();
  voice?.close();
  call = voice = undefined;
  speaking = false;
  mic.setAttribute('aria-pressed', 'false');
  mic.querySelector('span').textContent = 'マイク';
  mic.title = '音声で話す';
  spoken.textContent = '';
  stop.disabled = !turn;
}

function close(message = '') {
  endCall();
  cancel();
  if (session) {
    session.guides.close();
    clearInterval(session.watch);
    session.socket.close();
    session = undefined;
  }
  query.value = state.textContent = answer.textContent = '';
  control.checked = false;
  toggle.setAttribute('aria-expanded', 'false');
  bar.hidden = !message;
  if (message) {
    get('connection').textContent = '未接続';
    state.textContent = message;
    query.disabled = get('send').disabled = mic.disabled = control.disabled = true;
  } else {
    window.dispatchEvent(new Event('hermes:close'));
  }
}

function clearOverlay() {
  session?.guides.clear();
  answer.parentElement.hidden = true;
  answer.parentElement.open = false;
  answer.textContent = '';
}

function submit(text, fromVoice = false, early = false) {
  if (!text.trim() || !session) return;
  if (!document.hasFocus()) return halt();
  if (stopCommand(text)) return halt();
  speaking = false;
  if (!fromVoice) voice?.interrupt();
  if (turn) cancel(true);
  clearOverlay();
  spoken.textContent = text;
  turn = {text, early, control: control.checked, abort: new AbortController(), refreshes: 0};
  stop.disabled = false;
  query.placeholder = '続けて送信して指示を修正…';
  if (session.ready) dispatch();
  else state.textContent = '接続後に表示中の画面を共有します…';
}

function capture() {
  const frame = session.surface.capture();
  session.baseline = session.surface.fingerprint();
  session.changedAt = 0;
  return frame;
}

function dispatch() {
  try {
    turn.id = crypto.randomUUID();
    turn.review = !!turn.sent;
    turn.frame = capture();
    send({type: 'turn', id: turn.id, text: turn.text, control: turn.control,
      review: turn.review, early: turn.early, frame: turn.frame});
    state.textContent = turn.early ? '指示を認識 · 画面を確認中…' : 'Hermes が画面を確認中…';
  } catch (error) { close(error.message); }
}

// Compare the visible guest, never the overlay. Invalidate both annotations
// and pending answers on a change. A new request gets a new tool capability.
// If an input went through, refresh in view-only mode to prevent replay.
function observe() {
  const {surface} = session;
  if (!surface.valid()) return close();
  if (turn?.busy || !session.baseline) return;
  const now = performance.now();
  const current = surface.fingerprint();
  if (surface.changed(session.baseline, current)) {
    clearOverlay();
    session.baseline = current;
    session.changedAt = now;
    if (turn?.frame) {
      turn.dirtySince ??= now;
      state.textContent = '画面の変化を確認中…';
    }
  }
  if (!turn?.dirtySince) return;
  if (turn.refreshes >= 2 || now - turn.dirtySince > 3000) {
    halt();
    state.textContent = '画面が変化し続けたため停止しました。落ち着いてからもう一度指示してください。';
  } else if (now - session.changedAt >= 400) {
    turn.refreshes++;
    turn.dirtySince = undefined;
    turn.early = false;
    dispatch();
  }
}

// Guest display and input are independent sockets. Wait for changed pixels
// and a quiet interval, with a deadline for static or animated screens.
async function settle(surface, before, signal, kind) {
  // A button can highlight or a dialog can go blank before the next page
  // appears. Windows Setup in particular takes multiple SPICE repaints.
  const navigating = ['click', 'double_click'].includes(kind);
  const minimum = navigating ? 900 : 300;
  const start = performance.now();
  let last = before, changedAt;
  do {
    await new Promise(resolve => setTimeout(resolve, 75));
    signal.throwIfAborted();
    const current = surface.fingerprint();
    if (surface.changed(last, current)) {
      last = current;
      changedAt = performance.now();
    } else if (changedAt && performance.now() - start >= minimum && performance.now() - changedAt >= 225) break;
  } while (performance.now() - start < 1500);
  return surface.changed(before, last);
}

async function tool(event, active) {
  const {surface, guides} = session;
  const {signal} = active.abort;
  active.busy = true;
  try {
    let stale = false, changed = false;
    if (event.type === 'input') {
      if (!active.control || !control.checked || active.review) throw Error('操作は許可されていません。');
      state.textContent = 'Hermes が操作中 · Esc で停止';
      const action = event.action;
      clearOverlay();
      if (action.x !== undefined) guides.show({...action, kind: 'pointer'}, active.frame);
      try {
        await surface.input(action, signal);
        active.sent = true;
        changed = await settle(surface, session.baseline, signal, action.kind);
      } catch (error) {
        if (error.code !== 'stale') throw error;
        stale = true;
      }
    }
    if (turn !== active || signal.aborted) return;
    if (stale || changed || surface.changed(session.baseline)) clearOverlay();
    active.frame = capture();
    if (event.action?.kind === 'key' && !stale) guides.answer(event.action.key + ' を送信しました');
    send({type: 'feedback', id: active.id, request: event.request, frame: active.frame, stale, changed});
    state.textContent = stale ? '操作前に画面が変わったため再確認中…' : 'Hermes が画面を確認中…';
  } catch (error) {
    if (turn !== active || signal.aborted) return;
    halt();
    state.textContent = error.message;
  } finally {
    active.busy = false;
  }
}

function receive(event) {
  if (event.type === 'error' && !event.id) return close(event.message);
  if (!session.surface.valid()) return close();
  if (event.type === 'ready') {
    session.ready = true;
    get('connection').textContent = '共有中';
    if (turn) {
      // Do not accelerate a phrase that sat in the connection queue.
      turn.early = false;
      dispatch();
    } else if (!call) state.textContent = notice;
    return;
  }
  if (!turn || event.id !== turn.id || turn.busy) return;
  // Never draw an old label or act between a repaint and the next timer tick.
  observe();
  if (!turn || event.id !== turn.id || turn.dirtySince) return;
  if (event.type === 'mark') session.guides.show(event.mark, turn.frame);
  if (['input', 'view'].includes(event.type)) void tool(event, turn);
  if (['result', 'error'].includes(event.type)) {
    const {followup, abort} = turn;
    abort.abort();
    turn = undefined;
    query.placeholder = 'この画面について聞く…';
    stop.disabled = !call;
    if (event.type === 'error') {
      halt();
      state.textContent = event.message;
      return;
    }
    answer.textContent = event.content;
    answer.parentElement.hidden = false;
    state.textContent = voice ? '音声入力中 · 続けて話せます' : '';
    session.guides.answer(event.content);
    send({type: 'displayed', id: event.id});
    if (followup) submit(followup, true);
  }
}

function open() {
  minimize();
  let surface;
  try {
    surface = currentSurface();
  } catch (error) { return close(error.message); }
  const socket = connectHermes('screen');
  const target = selection();
  const guides = annotations(surface.element);
  const watch = setInterval(observe, 150);
  session = {surface, socket, guides, watch, baseline: surface.fingerprint()};
  get('connection').textContent = '接続中';
  get('device').textContent = [document.querySelector('[data-session-name]').textContent,
    target.tmux_session || target.tab_id?.slice(0, 6)].filter(Boolean).join(' · ');
  get('device').title = get('device').textContent;
  bar.hidden = false;
  toggle.setAttribute('aria-expanded', 'true');
  query.disabled = get('send').disabled = mic.disabled = control.disabled = false;
  state.textContent = notice;
  query.focus({preventScroll: true});
  socket.onopen = () => {
    if (session?.socket === socket) send({type: 'start', thread_id: threadId, ...target});
  };
  socket.onmessage = ({data}) => {
    if (session?.socket === socket) receive(JSON.parse(data));
  };
  socket.onclose = () => {
    if (session?.socket === socket) close('画面共有が切れました。上部の「Hermes と画面共有」で再接続できます。');
  };
}

mic.onclick = async () => {
  if (call) {
    endCall();
    halt();
    state.textContent = '音声入力を終了しました。';
    return;
  }
  const {signal} = call = new AbortController();
  mic.setAttribute('aria-pressed', 'true');
  mic.title = '音声入力を終了';
  mic.querySelector('span').textContent = '音声オフ';
  stop.disabled = false;
  state.textContent = 'GPT Live に接続中…';
  function fail(message) {
    if (signal.aborted) return;
    endCall();
    halt();
    state.textContent = message;
  }
  try {
    const connected = await startVoice({
      signal,
      async offer(sdp) {
        const reply = await fetch('/api/hermes/screen/offer', {method: 'POST', signal,
          headers: {'Content-Type': 'application/json'}, body: JSON.stringify({sdp})});
        const result = await reply.json();
        if (!reply.ok) throw Error(result.error);
        return result.sdp;
      },
      onSpeech() {
        speaking = true;
        cancel(true);
        state.textContent = '聞いています…';
      },
      onText(text) { spoken.textContent = text; },
      onTurn(_, text, early) { submit(text, true, early); },
      onFollowup(text) {
        if (turn) turn.followup = text;
        else submit(text, true);
      },
      onStop: halt,
      onError: fail
    });
    if (signal.aborted) return connected.close();
    voice = connected;
    state.textContent = '音声入力中 · 話しかけてください';
  } catch (error) { fail(error.message); }
};

toggle.onclick = () => session ? close() : open();
get('close').onclick = () => close();
get('dock').onclick = () => bar.classList.toggle('at-top');
stop.onclick = halt;
control.onchange = () => {
  if (!control.checked && turn) halt();
  else state.textContent = control.checked ? 'この画面の操作を許可しました。Esc で停止できます。' : notice;
};
bar.querySelector('form').onsubmit = event => {
  event.preventDefault();
  submit(query.value.trim());
  query.value = '';
};

document.addEventListener('keydown', event => {
  if (!session || event.isComposing) return;
  if (event.key === 'Escape' && (turn || call || bar.contains(event.target))) {
    event.preventDefault();
    event.stopImmediatePropagation();
    if (turn || call) halt();
    else close();
  } else if (!bar.contains(event.target)) {
    if (turn || speaking) halt();
    else voice?.interrupt();
  }
}, true);
// Typing a correction takes priority as soon as editing begins.
query.addEventListener('beforeinput', () => {
  voice?.interrupt();
  if (turn || speaking) {
    cancel(true);
    speaking = false;
    state.textContent = '中断しました。修正した指示を送信してください。';
  }
});
for (const type of ['pointerdown', 'pointermove', 'wheel', 'beforeinput', 'compositionstart', 'paste']) {
  document.addEventListener(type, event => {
    if (!session || bar.contains(event.target)) return;
    if (type === 'pointermove' && (!event.target.closest('main, #android-view') ||
        (!event.movementX && !event.movementY))) return;
    if (turn || speaking) halt();
    else voice?.interrupt();
  }, {capture: true, passive: true});
}
window.addEventListener('blur', () => {
  if (!session || (!turn && !call && !control.checked)) return;
  if (voice) endCall();
  halt();
});
new MutationObserver(() => { if (session) close(); }).observe(document.body, {
  attributeFilter: ['data-tab-id', 'data-tmux-session', 'data-endpoint-kind']
});
document.addEventListener('visibilitychange', () => { if (document.hidden && session) close(); });
window.addEventListener('pagehide', () => close());
