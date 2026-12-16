import {api, base, hermesHasFocus, shareHermesFocus, socket} from './endpoint.js';
import {installMedia} from './device_media.js';
import {frameSurface} from './frame_surface.js';
import {startupLogs} from './startup_logs.js';
import {bindTextInput} from './text_input.js';
import {followWalkthrough} from './walkthrough.js';
import {registerSurface} from './hermes_surface.js';

const tabs = document.querySelector('#tabs');
const status = document.querySelector('#status');
const address = document.querySelector('#address');
const navigationButtons = document.querySelectorAll('[data-navigation]');
const view = document.querySelector('#browser-view');
const frame = document.querySelector('#page-frame');
const followDemo = followWalkthrough(view, frame);
const startup = startupLogs(document.querySelector('#startup-log'), base + '/logs');
const surface = frameSurface(frame, startup.hide);
const input = document.querySelector('#page-input');
const importer = document.querySelector('#import-dialog');
const importForm = document.querySelector('#import-form');
const importData = document.querySelector('#import-data');
const importOrigin = document.querySelector('#import-origin');
const importError = document.querySelector('#import-error');
const importSubmit = document.querySelector('#import-submit');
const importResult = document.querySelector('#import-result');
let active, connection, tabSignature, moving, moveFrame;
let lastPointer;
let importTab;
let resizeTimer, lastViewport;
let historyControls = {}, navigationPending = false, historyRequest = 0;
const textInput = bindTextInput(input, sendText, keyboardInput);
shareHermesFocus(input, textInput.suspend, () => input.focus({preventScroll: true}));
const stopMediaInputs = installMedia(document.querySelector('#media-controls'), {guestTab() {
  if (!active || connection?.readyState !== WebSocket.OPEN || !/^https?:\/\//i.test(address.value)) {
    throw Error('対象のサイトをChromeタブで開いてください');
  }
  return {tab_id: active, site_origin: new URL(address.value).origin};
}});

function note(message) {
  status.textContent = message;
}

function send(event) {
  if (connection?.readyState === WebSocket.OPEN && connection.bufferedAmount < 32768) {
    connection.send(JSON.stringify(event));
  }
}

function viewport() {
  return {width: Math.min(view.clientWidth, 3840), height: Math.min(view.clientHeight, 2160)};
}

function syncViewport() {
  if (connection?.readyState !== WebSocket.OPEN) return;
  const {width, height} = viewport();
  const size = width + 'x' + height;
  if (!width || !height || size === lastViewport) return;
  connection.send(JSON.stringify({type: 'resize', width, height}));
  lastViewport = size;
}

new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(syncViewport, 100);
}).observe(view);

function selectTab(id) {
  if (id === active && connection?.readyState <= WebSocket.OPEN) return;
  stopMediaInputs();
  textInput.cancel();
  heldKeys.clear();
  active = id;
  if (id) document.body.dataset.tabId = id;
  else delete document.body.dataset.tabId;
  followDemo(id ? base + '/browser/tabs/' + id + '/walkthrough' : null);
  historyControls = {};
  paintNavigation();
  void refreshNavigation();
  if (moveFrame) cancelAnimationFrame(moveFrame);
  moveFrame = 0;
  moving = undefined;
  lastPointer = undefined;
  connection?.close();
  connection = undefined;
  lastViewport = undefined;
  surface.reset();
  if (!id) {
    note('タブなし');
    return;
  }
  note('接続中');
  const dimensions = viewport();
  const query = dimensions.width && dimensions.height ? '?' + new URLSearchParams(dimensions) : '';
  if (query) lastViewport = dimensions.width + 'x' + dimensions.height;
  const ws = connection = socket('/browser/display/' + id + query);
  ws.onopen = () => { if (ws === connection) syncViewport(); };
  ws.onmessage = event => {
    if (ws !== connection) return;
    if (typeof event.data === 'string') {
      const message = JSON.parse(event.data);
      if (message.permission === undefined) note(message.error);
      return;
    }
    surface.push(event.data);
    if (status.textContent === '接続中') note('接続済み');
  };
  ws.onclose = () => {
    if (ws === connection) {
      startup.show();
      note('Chromeへの接続を待っています…');
    }
  };
}

function tabButton(item) {
  const pair = document.createElement('div');
  pair.className = 'tab-pair' + (item.id === active ? ' active' : '');
  const open = document.createElement('button');
  const title = item.title || item.url || '新しいタブ';
  open.type = 'button';
  open.textContent = open.title = title;
  open.setAttribute('role', 'tab');
  open.setAttribute('aria-selected', String(item.id === active));
  open.onclick = () => {
    address.value = item.url;
    selectTab(item.id);
    refreshTabs();
  };
  const close = document.createElement('button');
  close.type = 'button';
  close.textContent = '×';
  close.setAttribute('aria-label', title + ' を閉じる');
  close.onclick = () => api('/browser/tabs/' + item.id, 'DELETE').then(refreshTabs)
    .catch(error => note(error.message));
  pair.append(open, close);
  return pair;
}

async function refreshTabs() {
  try {
    const items = await api('/browser/tabs');
    let current = items.find(item => item.id === active);
    if (!current) {
      current = items[0];
      selectTab(current?.id);
    } else if (connection?.readyState === WebSocket.CLOSED) {
      selectTab(current.id);
    }
    if (!items.length) startup.hide();
    if (document.activeElement !== address) address.value = current?.url || '';
    const signature = JSON.stringify([active, items]);
    if (signature !== tabSignature) {
      tabs.replaceChildren(...items.map(tabButton));
      tabSignature = signature;
    }
  } catch (error) {
    if (frame.hidden || connection?.readyState !== WebSocket.OPEN) startup.show();
    note(error.message);
  }
}

function paintNavigation() {
  for (const button of navigationButtons) {
    const action = button.dataset.navigation;
    button.disabled = !active || navigationPending || (action !== 'reload' && !historyControls[action]);
  }
}

async function refreshNavigation() {
  if (!active) return;
  const id = active;
  const request = ++historyRequest;
  const controls = await api('/browser/tabs/' + id + '/history').catch(() => ({}));
  if (id !== active || request !== historyRequest) return;
  historyControls = controls;
  paintNavigation();
}

for (const button of navigationButtons) {
  button.onclick = async () => {
    if (!active || navigationPending) return;
    navigationPending = true;
    paintNavigation();
    try {
      await api('/browser/tabs/' + active + '/history', 'POST', {action: button.dataset.navigation});
      await refreshTabs();
      await refreshNavigation();
    } catch (error) {
      note(error.message);
    } finally {
      navigationPending = false;
      paintNavigation();
    }
  };
}

document.querySelector('#new-tab').onclick = async () => {
  try {
    const item = await api('/browser/tabs', 'POST');
    selectTab(item.id);
    address.value = '';
    if (!hermesHasFocus()) address.focus();
    await refreshTabs();
  } catch (error) { note(error.message); }
};

document.querySelector('#address-form').onsubmit = async event => {
  event.preventDefault();
  const entered = address.value.trim();
  if (!entered) return;
  const url = entered === 'about:blank' || entered.includes('://') ? entered : 'http://' + entered;
  try {
    if (active) await api('/browser/tabs/' + active, 'PUT', {url});
    else selectTab((await api('/browser/tabs', 'POST', {url})).id);
    if (!hermesHasFocus()) input.focus({preventScroll: true});
    await refreshTabs();
  } catch (error) { note(error.message); }
};

const copyDialog = document.querySelector('#copy-dialog');
const copyText = document.querySelector('#copy-text');
async function copySelection() {
  if (!active) return;
  const selection = api('/browser/tabs/' + active + '/selection').then(({text}) => text);
  try {
    if (navigator.clipboard?.write && typeof ClipboardItem !== 'undefined') {
      try {
        await navigator.clipboard.write([new ClipboardItem({'text/plain': selection.then(text => {
          if (!text) throw Error('テキストを選択してください');
          return new Blob([text], {type: 'text/plain'});
        })})]);
        note('選択テキストをコピーしました');
        return;
      } catch { /* Show the selection for manual copy when clipboard access is blocked. */ }
    }
    const text = await selection;
    if (!text) {
      note('テキストを選択してください');
      return;
    }
    copyText.value = text;
    copyDialog.showModal();
    copyText.select();
  } catch (error) { note(error.message); }
}
document.querySelector('#copy-selection').onclick = copySelection;
copyDialog.onclose = () => { copyText.value = ''; };

const extensionDialog = document.querySelector('#extensions-dialog');
const extensionList = document.querySelector('#extension-list');
const extensionZip = document.querySelector('#extension-zip');
const extensionStatus = document.querySelector('#extension-status');
const extensionSubmit = document.querySelector('#extension-submit');
function extensionNote(message) {
  extensionStatus.textContent = message;
  extensionStatus.hidden = !message;
}
async function refreshExtensions() {
  const entries = await api('/browser/extensions');
  extensionList.replaceChildren(...entries.map(entry => {
    const row = document.createElement('li');
    const name = document.createElement('strong');
    name.textContent = entry.name;
    row.append(name, ' ' + entry.version + (entry.enabled ? '' : ' · 無効'));
    if (entry.popup_url) {
      const open = document.createElement('button');
      open.type = 'button';
      open.textContent = '拡張機能を開く';
      open.onclick = () => openExtensionPage(entry.popup_url);
      row.append(' ', open);
    }
    return row;
  }));
}
document.querySelector('#extensions').onclick = async () => {
  extensionDialog.showModal();
  extensionNote('');
  try { await refreshExtensions(); }
  catch (error) { extensionNote(error.message); }
};
document.querySelector('#extension-close').onclick = () => extensionDialog.close();
async function openExtensionPage(url) {
  try {
    const item = await api('/browser/tabs', 'POST', {url});
    extensionDialog.close();
    selectTab(item.id);
    await refreshTabs();
  } catch (error) { extensionNote(error.message); }
}
document.querySelector('#extension-manager').onclick = () => openExtensionPage('chrome://extensions/');
document.querySelector('#extension-install').onsubmit = async event => {
  event.preventDefault();
  const file = extensionZip.files[0];
  if (!file || extensionSubmit.disabled) return;
  extensionSubmit.disabled = true;
  try {
    const response = await fetch(base + '/browser/extensions', {
      method: 'POST', headers: {'Content-Type': 'application/zip'}, body: file
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error);
    extensionZip.value = '';
    await refreshExtensions();
    extensionNote('インストールしました');
  } catch (error) { extensionNote(error.message); }
  finally { extensionSubmit.disabled = false; }
};

document.querySelector('#session-import').onclick = async () => {
  if (!active) {
    note('先に取り込み先のページを開いてください');
    return;
  }
  try {
    const tabId = active;
    const items = await api('/browser/tabs');
    const current = items.find(item => item.id === tabId);
    const url = new URL(current?.url);
    if (!['https:', 'http:'].includes(url.protocol)) throw Error();
    importOrigin.value = url.origin;
    importTab = tabId;
    importError.hidden = true;
    importResult.hidden = true;
    importer.showModal();
    importData.focus();
  } catch {
    note('先に取り込み先のHTTP(S)ページを開いてください');
  }
};

importForm.onsubmit = async event => {
  event.preventDefault();
  if (importSubmit.disabled) return;
  importSubmit.disabled = true;
  importError.hidden = true;
  try {
    let data;
    try { data = JSON.parse(importData.value); }
    catch { throw Error('セッションデータをJSONで入力してください'); }
    await api('/browser/tabs/' + importTab + '/session', 'POST', {origin: importOrigin.value, data});
    importer.close();
    importResult.textContent = '取り込み完了';
    importResult.hidden = false;
  } catch (error) {
    importError.textContent = error.message;
    importError.hidden = false;
  } finally {
    importSubmit.disabled = false;
  }
};
document.querySelector('#import-cancel').onclick = () => importer.close();
importer.onclose = () => { importData.value = ''; };

const modifiers = event => Number(event.altKey) + 2 * event.ctrlKey + 4 * event.metaKey + 8 * event.shiftKey;
const buttonMask = {left: 1, right: 2, middle: 4};
function pointer(event, type) {
  const rect = frame.getBoundingClientRect();
  if (!rect.width || frame.hidden) return;
  const button = type === 'mouseMoved'
    ? (event.buttons & 1 ? 'left' : event.buttons & 2 ? 'right' : event.buttons & 4 ? 'middle' : 'none')
    : (['left', 'middle', 'right'][event.button] || 'none');
  return {type, x: (event.clientX - rect.left) * frame.width / rect.width,
    y: (event.clientY - rect.top) * frame.height / rect.height,
    button, buttons: event.buttons & 7,
    modifiers: modifiers(event), clickCount: Math.min(3, event.detail || 1)};
}

frame.onpointermove = event => {
  moving = pointer(event, 'mouseMoved');
  if (!moveFrame) moveFrame = requestAnimationFrame(flushPointerMove);
};
function flushPointerMove() {
  if (moveFrame) cancelAnimationFrame(moveFrame);
  moveFrame = 0;
  if (moving) {
    send(moving);
    lastPointer = moving;
  }
  moving = undefined;
}
function pressPointer(event) {
  event.preventDefault();
  flushPointerMove();
  textInput.focus(view, event);
  const data = pointer(event, 'mousePressed');
  if (data) {
    send(data);
    lastPointer = data;
  }
}
function releasePointer(event) {
  flushPointerMove();
  const data = pointer(event, 'mouseReleased');
  if (!data) return;
  const held = buttonMask[data.button];
  // A coalesced move can be skipped before mouseup. Finish the drag at its release point.
  if ((lastPointer?.buttons & held) && (lastPointer.x !== data.x || lastPointer.y !== data.y)) {
    send({...data, type: 'mouseMoved', buttons: data.buttons | held});
  }
  send(data);
  lastPointer = data;
}
// MouseEvent.detail carries the click count. PointerEvent.detail is zero.
frame.onmousedown = pressPointer;
frame.onmouseup = releasePointer;
frame.onpointerdown = event => {
  frame.setPointerCapture(event.pointerId);
  if (event.pointerType !== 'mouse') pressPointer(event);
};
frame.onpointerup = event => {
  if (event.pointerType !== 'mouse') releasePointer(event);
};
frame.oncontextmenu = event => event.preventDefault();
frame.onwheel = event => {
  event.preventDefault();
  const data = pointer(event, 'mouseWheel');
  if (data) {
    const scale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? frame.clientHeight : 1;
    send({...data, deltaX: event.deltaX * scale, deltaY: event.deltaY * scale});
  }
};

const physical = event => event.key.length !== 1 || event.ctrlKey || event.altKey || event.metaKey;
const heldKeys = new Map();
input.addEventListener('blur', () => {
  for (const key of heldKeys.values()) send({...key, type: 'keyUp', modifiers: 0});
  heldKeys.clear();
});
function key(event, type) {
  // A key that closed Hermes (e.g. Escape) may be released over the guest.
  if (type === 'keyUp') {
    if (!heldKeys.delete(event.code)) return;
  } else if (!physical(event) || ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'v')) return;
  event.preventDefault();
  const data = {type, key: event.key, code: event.code, keyCode: event.keyCode, modifiers: modifiers(event)};
  if (type === 'rawKeyDown') heldKeys.set(event.code, data);
  send(data);
}
function keyboardInput(event, type) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'c') {
    event.preventDefault();
    if (type === 'rawKeyDown' && !event.repeat) copySelection();
    return;
  }
  key(event, type);
}
function sendText(text) {
  for (const chunk of text.match(/[\s\S]{1,2000}/gu) || []) send({type: 'text', text: chunk});
}

const keyCodes = {Backspace:8, Tab:9, Enter:13, Escape:27, Space:32, PageUp:33, PageDown:34,
  End:35, Home:36, ArrowLeft:37, ArrowUp:38, ArrowRight:39, ArrowDown:40, Insert:45, Delete:46};
const modifierBits = {Alt:1, Control:2, Meta:4, Shift:8};
const pixels = ({x, y}) => ({x:x * frame.width, y:y * frame.height});
registerSurface(() => ({
  socket: connection, element: frame, ready: Boolean(active), geometry: lastViewport,
  busy: heldKeys.size || frame.matches(':active') || input.classList.contains('preedit'),
  type: (text, send) => send({type:'text', text}),
  key(chord, send) {
    const key = chord.pop();
    const modifiers = chord.reduce((bits, name) => bits | modifierBits[name], 0);
    let keyCode = keyCodes[key], code = key;
    if (/^[a-z0-9]$/i.test(key)) {
      if (!modifiers) return send({type:'text', text:key});
      keyCode = key.toUpperCase().charCodeAt(0);
      code = (/\d/.test(key) ? 'Digit' : 'Key') + key.toUpperCase();
    } else if (/^F([1-9]|1[0-2])$/.test(key)) keyCode = 111 + Number(key.slice(1));
    if (!Number.isInteger(keyCode)) throw Error('未対応のキーです。');
    const event = {code, key:key === 'Space' ? ' ' : key, keyCode, modifiers};
    send({...event, type:'rawKeyDown'});
    send({...event, type:'keyUp'});
  },
  pointer(phase, at, right, clickCount) {
    const type = {down:'mousePressed', move:'mouseMoved', up:'mouseReleased'}[phase];
    const button = right ? 'right' : 'left';
    return {...pixels(at), type, button, clickCount, buttons:phase === 'up' ? 0 : buttonMask[button]};
  },
  scroll(at, delta, send) {
    send({...pixels(at), type:'mouseWheel', deltaX:0, deltaY:delta});
  }
}));

async function pollTabs() {
  await refreshTabs();
  await refreshNavigation();
  setTimeout(pollTabs, 1800);
}
startup.show();
pollTabs();
