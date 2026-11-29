import {openApkInstaller} from './apk_install.js';
import {base, socket} from './endpoint.js';
import {frameSurface} from './frame_surface.js';
import {installMedia} from './device_media.js';
import {startupLogs} from './startup_logs.js';
import {bindTextInput} from './text_input.js';
import {followWalkthrough} from './walkthrough.js';

const canvas = document.querySelector('#android-frame');
const status = document.querySelector('#status');
const keys = document.querySelectorAll('[data-key]');
const input = document.querySelector('#android-input');
const view = document.querySelector('#android-view');
followWalkthrough(view, canvas)(base + '/walkthrough');
const textInput = bindTextInput(input, text => {
  for (const chunk of text.match(/[\s\S]{1,2000}/gu)) send({text: chunk});
}, (event, type) => {
  if (type !== 'rawKeyDown' || event.key.length === 1 || event.ctrlKey || event.metaKey ||
      event.altKey || event.key === 'Tab') return;
  event.preventDefault();
  send({key: event.key === 'Escape' ? 'GoBack' : event.key});
});
const startup = startupLogs(document.querySelector('#startup-log'), base + '/logs');
const paint = frameSurface(canvas, () => {
  startup.hide();
  status.textContent = '接続済み';
  keys.forEach(key => { key.disabled = false; });
});
let connection, dimensions, pointer, pending, tick, lastTouch;
installMedia(document.querySelector('#media-controls'), {androidCamera: true});

function send(event) {
  if (connection.readyState === WebSocket.OPEN) connection.send(JSON.stringify(event));
}

function connect() {
  const ws = connection = socket('/android/display');
  ws.onmessage = ({data}) => {
    if (typeof data === 'string') {
      const result = JSON.parse(data);
      if (result.error) status.textContent = result.error;
      else dimensions = result;
    } else {
      paint.push(data);
    }
  };
  ws.onclose = () => {
    paint.reset();
    dimensions = pointer = pending = lastTouch = undefined;
    keys.forEach(key => { key.disabled = true; });
    status.textContent = 'Androidへの接続を待っています…';
    startup.show();
    setTimeout(connect, 1500);
  };
}
startup.show();
connect();

for (const button of keys) button.onclick = () => send({key: button.dataset.key});
function coordinate(event, pressed) {
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height || !dimensions?.width || !dimensions?.height ||
      !Number.isFinite(event.clientX) || !Number.isFinite(event.clientY)) return;
  const clamp = n => Math.min(0.9999, Math.max(0, n));
  const horizontal = clamp((event.clientX - rect.left) / rect.width);
  const vertical = clamp((event.clientY - rect.top) / rect.height);
  const {width, height, rotation} = dimensions;
  const [x, y] = [
    [horizontal, vertical], [1 - vertical, horizontal], [1 - horizontal, 1 - vertical], [vertical, 1 - horizontal]
  ][rotation] || [horizontal, vertical];
  return {x: Math.min(width - 1, Math.floor(x * width)), y: Math.min(height - 1, Math.floor(y * height)), pressed};
}

canvas.onpointerdown = event => {
  if (pointer !== undefined || event.button !== 0) return;
  const touch = coordinate(event, true);
  if (!touch) return;
  // The browser's mouse default would move focus away from the IME textarea.
  event.preventDefault();
  pointer = event.pointerId;
  canvas.setPointerCapture(pointer);
  textInput.focus(view, event);
  send(lastTouch = touch);
};
canvas.onpointermove = event => {
  if (pointer !== event.pointerId) return;
  pending = coordinate(event, true);
  if (!tick) tick = requestAnimationFrame(() => {
    tick = undefined;
    if (pending && connection.bufferedAmount < 4096) send(lastTouch = pending);
    pending = undefined;
  });
};
canvas.onpointerup = canvas.onpointercancel = canvas.onlostpointercapture = event => {
  if (pointer !== event.pointerId) return;
  pending = pointer = undefined;
  const touch = event.type === 'pointerup' && coordinate(event, false);
  if (touch || lastTouch) send(touch || {...lastTouch, pressed: false});
  lastTouch = undefined;
};

document.querySelector('#apk-install').onclick = () => {
  const endpointId = base.split('/').at(-1);
  openApkInstaller(endpointId, document.querySelector('[data-session-name]').textContent);
};
