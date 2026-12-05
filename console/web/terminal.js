import {api, base, socket} from './endpoint.js';
import {startupLogs} from './startup_logs.js';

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
const startup = startupLogs(document.querySelector('#startup-log'), base + '/logs');
let connection, selected, retry, poll;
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
  if (connection?.readyState !== WebSocket.OPEN) return;
  const data = encoder.encode(text);
  for (let i = 0; i < data.length; i += 32000) connection.send(data.subarray(i, i + 32000));
});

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
  terminal.write('\x1bc');
  selected = session;
  renderTabs();
  let connected = false;
  const ws = connection = socket(session ? '/terminal?session=' + encodeURIComponent(session) : '/terminal');
  status.textContent = '接続中';
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    if (connection !== ws) return;
    connected = true;
    startup.hide();
    status.textContent = 'SSH 接続済み';
    fit.fit();
    sendSize();
    if (focus) terminal.focus();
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
