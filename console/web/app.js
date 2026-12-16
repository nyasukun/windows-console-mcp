import {followWalkthrough} from './walkthrough.js';
import {SpiceMainConn} from '/spice/main.js';
import {sessionAPI} from './session_controls.js';
import {startupLogs} from './startup_logs.js';
import {registerSurface} from './hermes_surface.js';

const $ = id => document.getElementById(id);
const surface = $('surface'), frame = $('frame'), stage = $('stage'), display = $('display');
followWalkthrough(frame)(new URL('walkthrough', location.href));
const ime = $('ime');
const heldKeys = new Set();
let pendingPrintable;
const sessionMenu = $('session-menu');
const trigger = $('menu-trigger');
let resumeGuestFocus = false, ignoreGuestComposition = false;
const iconPaths = {
  monitor: 'M3 4h18v13H3z M8 21h8 M12 17v4',
  type: 'M3 6h12 M9 6v13 M6 19h6 M15 13h6 M18 10v9',
  paste: 'M8 5H5v16h14V5h-3 M9 3h6v4H9z',
  copy: 'M8 8h12v13H8z M16 5V3H4v14h1',
  settings: 'M3 7h4 M11 7h10 M3 17h10 M17 17h4 M7 4v6h4V4z M13 14v6h4v-6z',
  fit: 'M3 9V4h5 M16 4h5v5 M21 15v5h-5 M8 20H3v-5 M7 8h10v8H7z',
  pointer: 'M4 3l15 10-7 1-3 7z',
  close: 'M6 6l12 12 M18 6L6 18',
  arrow: 'M4 12h15 M14 6l6 6-6 6'
};
for (const el of document.querySelectorAll('[data-icon]')) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 24 24');
  svg.setAttribute('aria-hidden','true');
  const line = document.createElementNS(svg.namespaceURI,'path');
  for (const [name,value] of Object.entries({d:iconPaths[el.dataset.icon],fill:'none',stroke:'currentColor','stroke-width':'1.7','stroke-linecap':'round','stroke-linejoin':'round'})) {
    line.setAttribute(name,value);
  }
  svg.append(line);
  el.append(svg);
}
new ResizeObserver(() => {
  sessionMenu.style.setProperty('--menu-top', (trigger.closest('header').getBoundingClientRect().bottom+5)+'px');
}).observe(trigger.closest('header'));
function returnToConsole() {
  sessionMenu.hidePopover();
  surface.focus({preventScroll:true});
}

function inHermes(node) {
  return node instanceof Element && node.closest('#hermes-widget, #hermes-screen, #hermes-screen-open');
}
function hermesHasFocus() {
  return inHermes(document.activeElement);
}
function suspendGuestForHermes(previous) {
  // Hovering the launcher leaves the guest IME active. An actual interaction
  // releases guest input before the browser can commit an old composition.
  if (surface.contains(previous)) {
    resumeGuestFocus = true;
    if (composing) ignoreGuestComposition = true;
    release();
  }
  if (document.pointerLockElement === surface) document.exitPointerLock();
}
document.addEventListener('pointerdown', e => {
  if (inHermes(e.target)) suspendGuestForHermes(document.activeElement);
}, true);
document.addEventListener('focusin', e => {
  if (inHermes(e.target)) suspendGuestForHermes(e.relatedTarget);
});
window.addEventListener('hermes:frame-focus', event => suspendGuestForHermes(event.detail));
window.addEventListener('hermes:close', () => queueMicrotask(() => {
  const panel = $('hermes-panel');
  if (!resumeGuestFocus || (panel && !panel.hidden) || $('hermes-screen')?.hidden === false) return;
  resumeGuestFocus = false;
  const focused = document.activeElement;
  if (focused === document.body || inHermes(focused)) ime.focus({preventScroll:true});
}));
document.addEventListener('keydown', e => {
  if (e.ctrlKey && e.altKey && e.code==='Home' && !$('editor').open && !hermesHasFocus() && !inHermes(e.target)) {
    e.preventDefault();
    e.stopPropagation();
    release();
    if (sessionMenu.matches(':popover-open')) returnToConsole();
    else { sessionMenu.showPopover(); $('fit').focus(); }
  }
},true);
const socketURL = path => {
  const url = new URL(path, location.href);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.href;
};
const startup = sessionAPI && startupLogs($('startup-log'), sessionAPI + '/logs');
startup?.show();
const input = new WebSocket(socketURL('input'));
let screen, canvas, ready = false, fit = true, received = 0, ack = 0, animation = 0;
let position = {x:16384,y:16384}, lastSent = '', noticeTimer, composing = false;
const pending = new Map();
function connectFrameDisplay(onerror) {
  const ws = new WebSocket(socketURL('display-frames'));
  const image = document.createElement('canvas');
  image.id = 'spice_surface_0';
  const ctx = image.getContext('2d');
  let queued, drawing = false, stopped = false, paint = 0;

  function schedulePaint() {
    if (!paint && !drawing && !stopped) paint = requestAnimationFrame(draw);
  }

  async function draw() {
    paint = 0;
    if (!queued || stopped) return;
    const frame = queued;
    queued = null;
    drawing = true;
    try {
      const bitmap = await createImageBitmap(frame);
      try {
        if (stopped) return;
        if (image.width !== bitmap.width) image.width = bitmap.width;
        if (image.height !== bitmap.height) image.height = bitmap.height;
        ctx.drawImage(bitmap, 0, 0);
        if (!image.isConnected) display.append(image);
      } finally {
        bitmap.close();
      }
    } catch {
      if (!stopped) onerror();
    } finally {
      drawing = false;
      if (queued) schedulePaint();
    }
  }

  ws.onmessage = event => {
    queued = event.data;
    schedulePaint();
  };
  ws.onclose = () => { if (!stopped) onerror(); };
  return {
    stop() {
      stopped = true;
      queued = null;
      cancelAnimationFrame(paint);
      ws.close();
    }
  };
}

function notify(text) {
  $('notice').textContent = text;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => $('notice').textContent = '', 6000);
}
function status() {
  const connected = ready && !!canvas;
  if (connected) startup?.hide();
  $('status').textContent = connected ? '接続済み' : '接続待ち';
  $('status').classList.toggle('online', connected);
}
function failed(text) {
  $('status').textContent = text;
  $('status').classList.remove('online');
  startup?.show();
}
function send(msg) {
  if (!ready || input.readyState !== WebSocket.OPEN) return false;
  input.send(JSON.stringify(msg));
  return true;
}
function release() {
  heldKeys.clear();
  pendingPrintable = null;
  cancelAnimationFrame(animation);
  animation = 0;
  lastSent = '';
  send({op:'release'});
}
function request(op, text) {
  return new Promise((resolve,reject) => {
    const id = crypto.randomUUID();
    if (!send({op,text,id})) return reject(Error('未接続です'));
    pending.set(id,{resolve,reject});
  });
}

function connectDisplay(mode) {
  const disconnected = () => { release(); input.close(); failed('映像切断'); };
  if (mode === 'frames') {
    screen = connectFrameDisplay(disconnected);
    return;
  }
  let switching = false;
  const useFrames = () => {
    if (switching) return;
    switching = true;
    queueMicrotask(() => {
      if (!ready) return;
      screen?.stop();
      display.replaceChildren();
      canvas = null;
      status();
      screen = connectFrameDisplay(disconnected);
    });
  };
  try {
    screen = new SpiceMainConn({uri: socketURL('display'), screen_id: 'display', onerror: useFrames});
  } catch {
    useFrames();
  }
}

input.onmessage = event => {
  const msg = JSON.parse(event.data);
  if (msg.ready) {
    ready = true;
    connectDisplay(msg.display);
    status();
  }
  if (msg.motion !== undefined) ack = msg.motion;
  if (msg.id && pending.has(msg.id)) {
    const p = pending.get(msg.id); pending.delete(msg.id);
    if (msg.error) p.reject(Error(msg.error)); else p.resolve(msg.result);
  } else if (msg.error) notify(msg.error);
};
input.onclose = () => {
  ready=false; screen?.stop();
  for (const p of pending.values()) p.reject(Error('切断されました'));
  pending.clear(); failed('接続が切れました');
};
let layoutFrame = 0;
let laidOutCanvas, laidOutWidth, laidOutHeight, laidOutScale;

function scheduleLayout() {
  if (!layoutFrame) layoutFrame = requestAnimationFrame(layout);
}

function layout() {
  layoutFrame = 0;
  canvas = display.firstElementChild?.id === 'spice_surface_0' ? display.firstElementChild :
    display.querySelector('#spice_surface_0');
  if (!canvas || !canvas.width || !canvas.height) return;
  const scale = fit ? Math.min(stage.clientWidth / canvas.width, stage.clientHeight / canvas.height) : 1;
  const width = canvas.width * scale;
  const height = canvas.height * scale;
  if (laidOutCanvas === canvas && laidOutWidth === width && laidOutHeight === height && laidOutScale === scale) return;
  laidOutCanvas = canvas;
  laidOutWidth = width;
  laidOutHeight = height;
  laidOutScale = scale;
  display.style.transform = 'scale(' + scale + ')';
  frame.style.width = width + 'px';
  frame.style.height = height + 'px';
  if (ready) status();
}

new MutationObserver(scheduleLayout).observe(display, {
  childList: true, subtree: true, attributes: true, attributeFilter: ['width', 'height']
});
new ResizeObserver(scheduleLayout).observe(stage);
$('fit').onclick = () => { fit = !fit; $('fit').setAttribute('aria-pressed', fit); scheduleLayout(); };
function coords(e) {
  const r = surface.getBoundingClientRect();
  const clamp = v => Math.min(32767,Math.max(0,Math.round(v)));
  if (document.pointerLockElement === surface) {
    return {x:clamp(position.x + e.movementX*32767/r.width),y:clamp(position.y + e.movementY*32767/r.height)};
  }
  return {x:clamp((e.clientX-r.left)*32767/r.width),y:clamp((e.clientY-r.top)*32767/r.height)};
}
function flush() {
  animation=0;
  const stamp=position.x+','+position.y;
  if (lastSent!==stamp && send({op:'move',...position,seq:received})) lastSent=stamp;
}
function motion(e) {
  if (hermesHasFocus()) return;
  position=coords(e); received++;
  $('marker').style.left=position.x/327.67+'%'; $('marker').style.top=position.y/327.67+'%';
  if (!animation) animation=requestAnimationFrame(flush);
}
surface.onpointermove=e=>{if(document.pointerLockElement!==surface) motion(e);};
surface.onmousemove=e=>{
  if (document.pointerLockElement===surface) { motion(e); return; }
  const p=coords(e);
  if (p.x!==position.x || p.y!==position.y) motion(e);
};
function button(e,down) {
  if (e.button<0 || e.button>4 || (!down && hermesHasFocus())) return;
  e.preventDefault();
  if (down && composing) ime.blur();
  ime.focus({preventScroll:true});
  if (down) surface.setPointerCapture(e.pointerId);
  if (!document.pointerLockElement) position=coords(e);
  if (down && e.button===0) {
    ime.style.setProperty('--anchor-x', position.x/327.67+'%');
    ime.style.setProperty('--anchor-y', position.y/327.67+'%');
    placeIME();
  }
  send({op:'button',...position,button:e.button,down});
}
surface.onpointerdown=e=>button(e,true);
surface.onpointerup=e=>button(e,false);
surface.onpointercancel=release;
surface.oncontextmenu=e=>e.preventDefault();
surface.addEventListener('wheel',e=>{
  if (hermesHasFocus()) return;
  e.preventDefault(); if(e.deltaY)send({op:'wheel',delta:e.deltaY});
},{passive:false});
$('lock').onclick=async()=>{
  try {
    if (document.pointerLockElement) document.exitPointerLock();
    else {returnToConsole(); await surface.requestPointerLock();}
  } catch(e){notify(e.message);}
};
document.onpointerlockchange=()=>{
  const locked=document.pointerLockElement===surface;
  $('marker').hidden=!locked;
  $('lock').setAttribute('aria-pressed',locked);
  if (!locked) release();
};
setInterval(()=>{$('metrics').textContent='移動 '+received+'  /  QEMU '+ack;},300);

const names={Backspace:'backspace',Tab:'tab',Enter:'ret',Escape:'esc',Space:'spc',
  ArrowLeft:'left',ArrowRight:'right',ArrowUp:'up',ArrowDown:'down',Home:'home',End:'end',
  PageUp:'pgup',PageDown:'pgdn',Delete:'delete',Insert:'insert',ShiftLeft:'shift',ShiftRight:'shift_r',
  ControlLeft:'ctrl',ControlRight:'ctrl_r',AltLeft:'alt',AltRight:'alt_r',CapsLock:'caps_lock',
  Minus:'minus',Equal:'equal',BracketLeft:'bracket_left',BracketRight:'bracket_right',Backslash:'backslash',
  Semicolon:'semicolon',Quote:'apostrophe',Backquote:'grave',Comma:'comma',Period:'dot',Slash:'slash',
  IntlYen:'yen',IntlRo:'ro',Convert:'henkan',NonConvert:'muhenkan',KanaMode:'katakanahiragana',
  NumpadEnter:'kp_enter',NumpadAdd:'kp_add',NumpadSubtract:'kp_subtract',NumpadMultiply:'kp_multiply',
  NumpadDivide:'kp_divide',NumpadDecimal:'kp_decimal',NumLock:'num_lock',ContextMenu:'menu'};
function qcode(code){
  if (/^Key[A-Z]$/.test(code)) return code[3].toLowerCase();
  if (/^Digit\d$/.test(code)) return code[5];
  if (/^Numpad\d$/.test(code)) return 'kp_'+code[6];
  if (/^F([1-9]|1[0-2])$/.test(code)) return code.toLowerCase();
  return names[code];
}

function assistantKey(key) {
  if (/^[a-z0-9]$/i.test(key)) return key.toLowerCase();
  if (key === 'Meta') return 'meta_l';
  if (['Alt', 'Shift', 'Control'].includes(key)) key += 'Left';
  const value = qcode(key);
  if (typeof value !== 'string') throw Error('未対応のキーです。');
  return value;
}
const tablet = ({x, y}) => ({x: Math.round(x * 32767), y: Math.round(y * 32767)});
registerSurface(() => ({
  element: canvas, socket: input, ready: ready && !!canvas?.width && !!canvas.height,
  busy: composing || heldKeys.size || surface.matches(':active'),
  type: text => request('type', text),
  key(chord, send, guard) {
    const keys = chord.map(assistantKey);
    const pressed = [];
    try {
      for (const key of keys) {
        guard();
        send({op:'key', key, down:true});
        pressed.push(key);
      }
    } finally {
      for (const key of pressed.reverse()) send({op:'key', key, down:false});
    }
  },
  pointer(phase, at, right) {
    if (phase === 'move') return {op:'move', ...tablet(at), seq:received};
    return {op:'button', ...tablet(at), button:right ? 2 : 0, down:phase === 'down'};
  },
  async scroll(at, delta, send, guard) {
    send({op:'move', ...tablet(at), seq:received});
    // The QEMU bridge handles each wheel message as one detent.
    const count = Math.max(1, Math.round(Math.abs(delta) / 100));
    for (let i = 0; i < count; i++) {
      if (i) await new Promise(resolve => setTimeout(resolve, 30));
      guard();
      send({op:'wheel', delta});
    }
  }
}));

async function paste(text){if(text && !hermesHasFocus()) await request('paste',text);}
async function copy(){
  const result=request('copy').then(text=>text.replaceAll('\r\n','\n'));
  // Start the clipboard write while the click/shortcut still grants user activation.
  try { await navigator.clipboard.write([new ClipboardItem({'text/plain':result.then(s=>new Blob([s],{type:'text/plain'}))})]);
  } catch (error) {
    const text=await result;
    if (hermesHasFocus()) return;
    $('compose').click(); $('draft').value=text; $('draft').select();
    notify('ブラウザで選択したテキストをコピーしてください'); return;
  }
  notify('選択したテキストをコピーしました');
}
function report(p){p.catch(e=>notify(e.message));}
surface.onkeydown=e=>{
  if (hermesHasFocus() || composing || e.isComposing || e.keyCode===229 || e.key==='Process' || e.key==='Dead') return;
  if (e.code==='Escape' && document.pointerLockElement===surface) {
    e.preventDefault();
    document.exitPointerLock();
    return;
  }
  pendingPrintable=null;
  // Let Chrome decide whether a printable key starts a host IME composition.
  if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.length===1) {
    pendingPrintable={code:e.code, text:e.key};
    return;
  }
  if((e.metaKey || e.ctrlKey) && !e.altKey && ['KeyC','KeyV'].includes(e.code)){
    e.preventDefault(); release();
    if (e.code === 'KeyC') { if (!e.repeat) report(copy()); }
    else if (!e.repeat) report(navigator.clipboard.readText().then(paste).catch(err=>{
      if (!hermesHasFocus()) $('compose').click();
      throw Error('入力欄に貼り付けて「Windows に送信」を押してください。');
    }));
    return;
  }
  const key=qcode(e.code);
  if (e.metaKey && e.repeat) { e.preventDefault(); return; }
  if (e.metaKey && key && !e.repeat) {
    e.preventDefault();
    for (const [k, down] of [['ctrl',true],[key,true],[key,false],['ctrl',false]]) send({op:'key',key:k,down});
    return;
  }
  if(key){e.preventDefault();heldKeys.add(key);send({op:'key',key,down:true});}
};
surface.onkeyup=e=>{
  pendingPrintable=null;
  const key=qcode(e.code);
  if (heldKeys.delete(key)) {e.preventDefault();send({op:'key',key,down:false});}
};
function placeIME() {
  ime.style.left='clamp(0px, var(--anchor-x, 50%), max(0px, 100% - '+ime.offsetWidth+'px))';
  ime.style.top='clamp(0px, var(--anchor-y, 50%), max(0px, 100% - '+ime.offsetHeight+'px))';
}
ime.addEventListener('compositionstart',()=>{
  ignoreGuestComposition=false;
  composing=true;release();ime.classList.add('preedit');placeIME();
});
ime.addEventListener('compositionupdate',e=>{
  ime.style.setProperty('--ime-width',Math.max(4,Math.min(32,Array.from(e.data).length+1))+'em');
  placeIME();
});
ime.addEventListener('compositionend',e=>{
  composing=false;
  ime.classList.remove('preedit');
  if (e.data && !ignoreGuestComposition && !hermesHasFocus()) report(request('type',e.data));
  ignoreGuestComposition=false;
  // Chrome may finish the editable element's own update after compositionend.
  setTimeout(()=>{if(!composing) ime.value='';},0);
});
ime.onbeforeinput=e=>{
  if (hermesHasFocus()) { e.preventDefault(); return; }
  if (composing || e.isComposing || e.inputType!=='insertText' || !e.data) return;
  e.preventDefault();
  const key=pendingPrintable && qcode(pendingPrintable.code);
  if (key && pendingPrintable.text===e.data && /^[ -~]$/.test(e.data)) {
    heldKeys.add(key);send({op:'key',key,down:true});
  } else {
    report(request('type',e.data));
  }
  pendingPrintable=null;
};
surface.onfocus=()=>ime.focus({preventScroll:true});
surface.onpaste=e=>{e.preventDefault();report(paste(e.clipboardData.getData('text/plain')));};
window.addEventListener('blur',release);ime.onblur=release;
document.addEventListener('visibilitychange',()=>{if(document.hidden)release();});
for (const button of sessionMenu.querySelectorAll('[data-shortcut]')) {
  button.onclick = () => {
    const keys = {run:['meta_l','r'],switch:['alt','tab'],secure:['ctrl','alt','delete']}[button.dataset.shortcut];
    returnToConsole();
    release();
    for (const key of keys) send({op:'key',key,down:true});
    for (const key of keys.reverse()) send({op:'key',key,down:false});
  };
}
$('win').onclick=()=>{returnToConsole();send({op:'key',key:'meta_l',down:true});send({op:'key',key:'meta_l',down:false});};
$('paste').onclick=()=>{surface.focus();report(navigator.clipboard.readText().then(paste));};
$('copy').onclick=()=>{surface.focus();report(copy());};
$('compose').onclick=()=>{$('editor').showModal();$('draft').focus();};
$('editor').onclose=()=>{ $('editor-error').textContent=''; surface.focus(); };
$('send').onclick=async()=>{
  $('send').disabled=true;
  $('editor-error').textContent='';
  try {await paste($('draft').value);$('draft').value='';$('editor').close();}
  catch(e){$('editor-error').textContent=e.message;}finally{$('send').disabled=false;}
};
$('draft').onkeydown=e=>{if(!e.isComposing && e.key==='Enter' && (e.ctrlKey||e.metaKey)){e.preventDefault();$('send').click();}};
