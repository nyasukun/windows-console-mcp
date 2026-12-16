import {api, base, hermesHasFocus, shareHermesFocus, socket} from './endpoint.js';
import {startupLogs} from './startup_logs.js';
import {registerSurface} from './hermes_surface.js';

const element = document.querySelector('#terminal');
const status = document.querySelector('#status');
const tabs = document.querySelector('#tabs');
const addSession = document.querySelector('#new-session');
const error = document.querySelector('#session-error');
const terminal = new Terminal({cursorBlink: true, fontSize: 15, scrollback: 5000,
  theme: {background: '#0c111a', foreground: '#e6edf6', cursor: '#a9caff'}});
const fit = new FitAddon.FitAddon();
terminal.loadAddon(fit);
terminal.open(element);
let composing = false, suspended;
terminal.textarea.addEventListener('compositionstart', () => { composing = true; });
terminal.textarea.addEventListener('compositionend', () => { composing = false; });
shareHermesFocus(terminal.textarea, () => {
  // xterm's deferred compositionend can see the *next* preedit if the user
  // resumes typing immediately. Discard that stale read until its timer runs.
  terminal.blur();
  terminal.textarea.value = '';
  clearTimeout(suspended);
  suspended = setTimeout(() => { suspended = undefined; }, 0);
}, () => terminal.focus());
const startup = startupLogs(document.querySelector('#startup-log'), base + '/logs');
let connection, selected, retry, poll;
let resetDone = false;
let sessions = [];
let refreshId = 0;

function sendSize() {
  if (connection?.readyState === WebSocket.OPEN) {
    connection.send(JSON.stringify({cols: terminal.cols, rows: terminal.rows}));
  }
}

new ResizeObserver(() => { fit.fit(); sendSize(); }).observe(element);
const encoder = new TextEncoder();
terminal.onData(text => {
  if (suspended && composing && text === terminal.textarea.value) return;
  if (connection?.readyState !== WebSocket.OPEN) return;
  const data = encoder.encode(text);
  for (let i = 0; i < data.length; i += 32000) connection.send(data.subarray(i, i + 32000));
});

const terminalKeys = {Enter:'\r', Escape:'\x1b', Tab:'\t', Backspace:'\x7f', Delete:'\x1b[3~',
  ArrowUp:'\x1b[A', ArrowDown:'\x1b[B', ArrowRight:'\x1b[C', ArrowLeft:'\x1b[D',
  Home:'\x1b[H', End:'\x1b[F', PageUp:'\x1b[5~', PageDown:'\x1b[6~', Space:' '};

function visibleRows() {
  // translateToString() also returns characters concealed by ANSI SGR 8.
  // Read the viewport cell by cell so those characters stay concealed.
  const {cols: width, rows: height} = terminal;
  const buffer = terminal.buffer.active;
  const cell = buffer.getNullCell();
  const lines = Array.from({length: height}, (_, i) => {
    const line = buffer.getLine(buffer.viewportY + i);
    let row = '';
    for (let j = 0; j < width && line?.getCell(j, cell); j++) {
      if (cell.getWidth()) row += cell.isInvisible() ? ' '.repeat(cell.getWidth()) : cell.getChars() || ' ';
    }
    return row.trimEnd();
  });
  const text = lines.join('\n').slice(0, 60000).replace(/[\uD800-\uDBFF]$/, '');
  return {width, height, text};
}

function viewport() {
  const {type, viewportY, baseY, cursorX, cursorY} = terminal.buffer.active;
  return [terminal.cols, terminal.rows, type, viewportY, baseY, cursorX, cursorY].join('/');
}

registerSurface(() => ({
  element: element.querySelector('.xterm-screen'), socket: connection, ready: resetDone,
  terminal: true, geometry: viewport(),
  busy: composing || terminal.buffer.active.baseY !== terminal.buffer.active.viewportY,
  read: visibleRows,
  type: text => terminal.paste(text),
  key(chord) {
    const key = chord.pop();
    if (chord.length === 1 && chord[0] === 'Control' && /^[a-z]$/i.test(key)) {
      return terminal.input(String.fromCharCode(key.toUpperCase().charCodeAt(0) - 64));
    }
    const sequence = key.length === 1 ? key : terminalKeys[key];
    if (chord.length || typeof sequence !== 'string' || /[\x00-\x1f\x7f-\x9f]/.test(key)) {
      throw Error('未対応の端末キーです。');
    }
    terminal.input(sequence);
  }
}));

function renderTabs() {
  tabs.replaceChildren(...sessions.map((session, index) => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', 'terminal');
    tab.setAttribute('aria-selected', String(session === selected));
    tab.tabIndex = session === selected ? 0 : -1;
    tab.textContent = session;
    tab.onclick = () => connect(session);
    tab.onkeydown = event => {
      const keys = {ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: sessions.length - 1};
      const next = keys[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const position = (next + sessions.length) % sessions.length;
      connect(sessions[position], false);
      tabs.children[position].focus();
    };
    return tab;
  }));
}

function connect(session, focus = true) {
  clearTimeout(retry);
  if (selected === session && connection?.readyState <= WebSocket.OPEN) return;
  connection?.close();
  resetDone = false;
  selected = session;
  if (session) document.body.dataset.tmuxSession = session;
  else delete document.body.dataset.tmuxSession;
  renderTabs();
  let connected = false;
  const ws = connection = socket(session ? '/terminal?session=' + encodeURIComponent(session) : '/terminal');
  terminal.write('\x1bc', () => { if (ws === connection) resetDone = true; });
  status.textContent = '接続中';
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    if (connection !== ws) return;
    connected = true;
    startup.hide();
    status.textContent = 'SSH 接続済み';
    fit.fit();
    sendSize();
    if (focus && !hermesHasFocus()) terminal.focus();
  };
  ws.onmessage = event => {
    if (connection === ws) terminal.write(new Uint8Array(event.data));
  };
  ws.onclose = () => {
    if (connection !== ws) return;
    if (connected) {
      status.textContent = 'SSH 接続が切れました';
      if (session) refresh();
      return;
    }
    startup.show();
    status.textContent = 'SSHへの接続を待っています…';
    retry = setTimeout(() => refresh(selected, true), 1500);
  };
}

async function refresh(preferred, reattach = false) {
  clearTimeout(poll);
  const id = ++refreshId;
  try {
    const result = await api('/terminal/sessions', 'PUT');
    if (id !== refreshId) return;
    if (sessions.join('\n') !== result.sessions.join('\n')) {
      sessions = result.sessions;
      renderTabs();
    }
    document.querySelector('#terminal-tabs').hidden = !result.available;
    const desired = preferred ?? selected;
    const session = result.available ? (sessions.includes(desired) ? desired : 'default') : null;
    if (session !== selected || !connection || reattach) connect(session);
    if (result.available) poll = setTimeout(refreshVisible, 8000);
  } catch {
    if (id !== refreshId) return;
    if (!connection || connection.readyState === WebSocket.CLOSED) {
      status.textContent = 'SSHへの接続を待っています…';
      retry = setTimeout(() => refresh(preferred, reattach), 1500);
    } else {
      poll = setTimeout(refreshVisible, 8000);
    }
  }
}

function refreshVisible() {
  if (!document.hidden) refresh();
}

document.addEventListener('visibilitychange', refreshVisible);
addSession.onclick = async () => {
  addSession.disabled = true;
  error.textContent = '';
  try {
    let number = 1;
    while (sessions.includes('session-' + number)) number++;
    const {session} = await api('/terminal/sessions', 'POST', {session: 'session-' + number});
    await refresh(session);
  } catch (failure) {
    error.textContent = failure.message;
    refresh();
  } finally {
    addSession.disabled = false;
  }
};

startup.show();
refresh();
