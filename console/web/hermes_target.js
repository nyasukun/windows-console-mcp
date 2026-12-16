export const target = location.pathname.match(/^\/(vms|endpoints)\/([a-f0-9]{12})\/console\/$/);
export const endpoint = target?.[1] === 'endpoints';

export function hermesURL(mode) {
  const url = new URL('/api/hermes/' + mode, location.origin);
  if (target) url.searchParams.set(endpoint ? 'endpoint_id' : 'vm_id', target[2]);
  return url;
}

// A Chrome tab or tmux session can change without reopening the socket.
export function selection() {
  if (!endpoint) return {};
  const {endpointKind, tabId, tmuxSession} = document.body.dataset;
  return {endpoint_kind: endpointKind, tab_id: tabId, tmux_session: tmuxSession};
}
