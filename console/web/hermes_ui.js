import {target, hermesURL, selection} from './hermes_target.js';
import {enableLauncherDrag} from './hermes_motion.js';
import {requestWebapp} from './hermes_webapp.js';

// The same launcher is mounted independently of each console's input controller.
const response = await fetch('/ui/hermes_widget.html');
if (!response.ok) throw Error('Hermes を読み込めません。');
const markup = new DOMParser().parseFromString(await response.text(), 'text/html');
export const widget = markup.getElementById('hermes-widget');
document.body.append(widget);

export function connectHermes(mode) {
  const url = hermesURL(mode);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return new WebSocket(url);
}

export const get = id => document.getElementById('hermes-' + id);
const launcher = get('launcher');
const panel = get('panel');
const frame = get('frame');
const expand = get('expand');
const retry = get('retry');
const error = get('webapp-error');
const loading = get('loading');
let timer;
let pinned = false;
let opening = false;
let activateAfterPreload = false;
let instance;

// Keep the native document mounted while minimized so a draft or an active
// WebRTC conversation survives when the user returns to the guest.
async function openHere({reload = false, preload = false} = {}) {
  if (get('embed').hidden) return;
  if (opening) {
    if (!preload) activateAfterPreload = true;
    return;
  }
  opening = true;
  error.hidden = retry.hidden = true;
  if (frame.hidden) loading.hidden = false;
  try {
    const result = await requestWebapp(reload ? null : instance, preload);
    if (!result) return;
    const {url} = result;
    if (!frame.hidden && !reload && !result.instance && new URL(frame.src).origin === url.origin) return;
    instance = result.instance;
    frame.allow = 'microphone ' + url.origin + '; autoplay ' + url.origin;
    frame.src = url.href;
    frame.hidden = false;
  } catch (reason) {
    error.textContent = reason.message;
    error.hidden = retry.hidden = false;
  } finally {
    loading.hidden = true;
    opening = false;
    const activate = activateAfterPreload;
    activateAfterPreload = false;
    if (activate && !panel.hidden && error.hidden) void openHere();
  }
}
retry.onclick = () => openHere({reload: true});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) void openHere({preload: panel.hidden});
});
window.addEventListener('online', () => openHere({preload: panel.hidden}));
// Fetch the native app during console startup. Leave the panel minimized,
// with focus and the microphone untouched until the user interacts.
void openHere({preload: true});

if (target) {
  widget.classList.add('in-session');
  // Static assets may update before the running server exposes the socket.
  import('./session_controls.js').then(async ({sessionTarget}) => {
    if (!(await sessionTarget)?.hermes_screen) return;
    document.body.append(markup.getElementById('hermes-screen-template').content);
    await import('./hermes_screen.js');
  });
  const name = document.querySelector('[data-session-name]');
  const updateContext = () => {
    const {tmux_session, tab_id} = selection();
    const label = [name.textContent, tmux_session || tab_id?.slice(0, 6)].filter(Boolean).join(' · ');
    get('context').textContent = label;
    get('context').title = label;
  };
  new MutationObserver(updateContext).observe(name, {childList: true});
  new MutationObserver(updateContext).observe(document.body, {attributeFilter: ['data-tab-id', 'data-tmux-session']});
  updateContext();
}

function reveal(focus) {
  clearTimeout(timer);
  const wasHidden = panel.hidden;
  panel.hidden = false;
  motion.layoutPanel();
  launcher.setAttribute('aria-expanded', 'true');
  if (focus) {
    pinned = true;
    launcher.focus({preventScroll: true});
    if (panel.offsetHeight < 330 && !get('embed').hidden) setExpanded(true);
  }
  if (wasHidden) void openHere();
}

export function minimize() {
  clearTimeout(timer);
  pinned = false;
  if (panel.contains(document.activeElement)) launcher.focus({preventScroll: true});
  panel.hidden = true;
  setExpanded(false);
  launcher.setAttribute('aria-expanded', 'false');
  window.dispatchEvent(new Event('hermes:close'));
}

const motion = enableLauncherDrag(widget, launcher, panel, minimize);
function setExpanded(active) {
  panel.classList.toggle('expanded', active);
  expand.setAttribute('aria-pressed', String(active));
  expand.title = active ? '元の大きさに戻す' : 'この画面内で拡大';
  motion.layoutPanel();
}
expand.onclick = () => setExpanded(!panel.classList.contains('expanded'));
launcher.addEventListener('pointerdown', () => clearTimeout(timer));

// Hover previews the active device without taking keyboard focus from the guest.
widget.onpointerenter = event => {
  clearTimeout(timer);
  if (!motion.moving && panel.hidden && event.pointerType === 'mouse') timer = setTimeout(() => reveal(false), 180);
};
widget.onpointerleave = () => {
  clearTimeout(timer);
  if (!pinned) timer = setTimeout(minimize, 420);
};

export function showReview() {
  reveal(true);
}

launcher.onclick = event => {
  if (motion.dragged && event.detail) return;
  if (pinned) minimize();
  else reveal(true);
};

const call = get('call');
if (call) {
  call.disabled = false;
  call.onclick = () => reveal(true);
}

panel.onfocusin = panel.onpointerdown = () => {
  clearTimeout(timer);
  pinned = true;
};
get('minimize').onclick = minimize;
// A click inside another origin doesn't bubble to the console. Remember
// which guest input owned focus before the browser switched documents.
let previousFocus = document.activeElement;
document.addEventListener('focusin', event => { previousFocus = event.target; });
window.addEventListener('blur', () => {
  if (!panel.hidden && document.activeElement === frame) {
    pinned = true;
    clearTimeout(timer);
    window.dispatchEvent(new CustomEvent('hermes:frame-focus', {detail: previousFocus}));
  }
});
widget.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.isComposing && !panel.hidden) {
    event.preventDefault();
    minimize();
  }
});
document.addEventListener('pointerdown', event => {
  if (!panel.hidden && !widget.contains(event.target)) minimize();
}, true);
widget.addEventListener('focusout', event => {
  if (event.relatedTarget && !widget.contains(event.relatedTarget)) minimize();
});

window.addEventListener('hermes:launch-error', () => reveal(true));
