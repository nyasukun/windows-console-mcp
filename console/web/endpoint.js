export const base = '/api' + location.pathname.replace(/\/console\/$/, '');
const hermesControls = '#hermes-widget, #hermes-screen, #hermes-screen-open';

export function hermesHasFocus() {
  return Boolean(document.activeElement?.closest(hermesControls));
}

// Hover keeps the guest active. Capture a real interaction before blur can commit
// an unfinished IME composition, and restore focus only if the user stayed in Hermes.
export function shareHermesFocus(input, suspend, resume) {
  let restore = false;
  function pause(previous) {
    // The screen assistant stays open when the user returns to the guest.
    // Suspend each new composition, including subsequent trips back to it.
    if (previous !== input) return;
    restore = true;
    suspend();
  }
  document.addEventListener('pointerdown', event => {
    if (event.target.closest(hermesControls)) pause(document.activeElement);
  }, true);
  document.addEventListener('focusin', event => {
    if (event.target.closest(hermesControls)) pause(event.relatedTarget);
  });
  window.addEventListener('hermes:frame-focus', event => pause(event.detail));
  window.addEventListener('hermes:close', () => queueMicrotask(() => {
    if (!restore || document.getElementById('hermes-panel')?.hidden === false ||
        document.getElementById('hermes-screen')?.hidden === false) return;
    restore = false;
    if (document.activeElement === document.body || hermesHasFocus()) resume();
  }));
}

export function socket(path) {
  const url = new URL(base + path, location.href);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return new WebSocket(url);
}

export async function api(path, method = 'GET', data = {}) {
  const response = await fetch(base + path, method === 'GET' ? {} : {
    method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '操作に失敗しました');
  return result;
}
