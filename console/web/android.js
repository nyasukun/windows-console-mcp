import {openApkInstaller} from './apk_install.js';
import {base, shareHermesFocus, socket} from './endpoint.js';
import {frameSurface} from './frame_surface.js';
import {installMedia} from './device_media.js';
import {startupLogs} from './startup_logs.js';
import {bindTextInput} from './text_input.js';
import {followWalkthrough} from './walkthrough.js';
import {registerSurface} from './hermes_surface.js';

const canvas = document.querySelector('#android-frame');
const status = document.querySelector('#status');
const keys = document.querySelectorAll('[data-key]');
const wake = document.querySelector('#android-wake');
const sleep = document.querySelector('#android-sleep');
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
shareHermesFocus(input, textInput.suspend, () => {
  if (sleep.hidden && !canvas.hidden) input.focus({preventScroll: true});
});
const startup = startupLogs(document.querySelector('#startup-log'), base + '/logs');
const paint = frameSurface(canvas, () => {
  startup.hide();
  status.textContent = sleep.hidden ? '接続済み' : '消灯中';
  keys.forEach(key => { key.disabled = false; });
});
let connection, dimensions, pointer, pending, tick, lastTouch;
let powerTimer, wakeOnOpen, displayReady = false;
installMedia(document.querySelector('#media-controls'), {androidCamera: true});

function send(event) {
  if (connection.readyState === WebSocket.OPEN) connection.send(JSON.stringify(event));
}

// A sleeping emulator may still deliver the last frame. Only an interactive,
// visible tab checks Android's power state. Never keep the screen awake.
function checkDisplay(delay = 3000) {
  clearTimeout(powerTimer);
  if (document.hidden || connection.readyState !== WebSocket.OPEN) return;
  powerTimer = setTimeout(() => {
    if (pointer !== undefined) checkDisplay();
    else send({op: 'display_state'});
  }, delay);
}

function activate() {
  displayReady = false;
  wakeOnOpen = !document.hidden;
  checkDisplay(0);
}
document.addEventListener('visibilitychange', activate);

function wakeDisplay() {
  wakeOnOpen = false;
  send({key: 'WakeUp'});
  checkDisplay(350);
}
wake.onclick = sleep.onclick = wakeDisplay;

function displayState(awake) {
  if (document.hidden) return;
  displayReady = awake === true;
  if (awake == null) {
    checkDisplay();
    return;
  }
  sleep.hidden = awake;
  if (!awake) input.blur();
  status.textContent = awake ? (canvas.hidden ? '画面を待っています…' : '接続済み') : '消灯中';
  if (!awake && wakeOnOpen) wakeDisplay();
  else checkDisplay();
  wakeOnOpen = false;
}

function connect() {
  const ws = connection = socket('/android/display');
  ws.onopen = () => {
    wake.disabled = false;
    activate();
  };
  ws.onmessage = ({data}) => {
    if (typeof data === 'string') {
      const result = JSON.parse(data);
      if (result.error) status.textContent = result.error;
      else if ('awake' in result) displayState(result.awake);
      else {
        // The frame that follows this rotation message has the new geometry.
        if (dimensions) paint.reset();
        dimensions = result;
      }
    } else {
      paint.push(data);
    }
  };
  ws.onclose = () => {
    clearTimeout(powerTimer);
    wake.disabled = true;
    sleep.hidden = true;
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

for (const button of keys) button.onclick = () => {
  send({key: button.dataset.key});
  if (button.dataset.key === 'Power') {
    wakeOnOpen = false;
    checkDisplay(500);
  }
};
function coordinate(event, pressed) {
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height || !dimensions?.width || !dimensions?.height ||
      !Number.isFinite(event.clientX) || !Number.isFinite(event.clientY)) return;
  const clamp = n => Math.min(0.9999, Math.max(0, n));
  const horizontal = clamp((event.clientX - rect.left) / rect.width);
  const vertical = clamp((event.clientY - rect.top) / rect.height);
  return touchPoint(dimensions, horizontal, vertical, pressed);
}

function touchPoint({width, height, rotation}, horizontal, vertical, pressed) {
  const [x, y] = [
    [horizontal, vertical], [1 - vertical, horizontal], [1 - horizontal, 1 - vertical], [vertical, 1 - horizontal]
  ][rotation] || [horizontal, vertical];
  return {x: Math.min(width - 1, Math.floor(x * width)), y: Math.min(height - 1, Math.floor(y * height)), pressed};
}

registerSurface(() => {
  const size = dimensions;
  return {
    element: canvas, socket: connection, touch: true,
    ready: displayReady && !!size?.width && !!size.height,
    busy: pointer !== undefined || input.classList.contains('preedit'),
    geometry: [size?.width, size?.height, size?.rotation].join('/'),
    type: (text, send) => send({text}),
    key(keys, send) {
      const [key] = keys;
      if (keys.length !== 1 || !['GoBack', 'GoHome', 'AppSwitch', 'Escape', 'Enter', 'Backspace',
        'Delete', 'Tab', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(key)) {
        throw Error('未対応の Android キーです。');
      }
      send({key:key === 'Escape' ? 'GoBack' : key});
    },
    pointer: (phase, at) => touchPoint(size, at.x, at.y, phase !== 'up')
  };
});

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
  // A quick swipe can finish before the next animation frame. Android needs a
  // move while pressed; the release coordinates alone do not produce a move.
  const touch = event.type === 'pointerup' && coordinate(event, false);
  if (touch && (touch.x !== lastTouch.x || touch.y !== lastTouch.y)) {
    send({...touch, pressed: true});
  }
  pending = pointer = undefined;
  if (touch || lastTouch) send(touch || {...lastTouch, pressed: false});
  lastTouch = undefined;
};

document.querySelector('#apk-install').onclick = () => {
  const endpointId = base.split('/').at(-1);
  openApkInstaller(endpointId, document.querySelector('[data-session-name]').textContent);
};
