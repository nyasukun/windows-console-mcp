export function startupLogs(root, path, {fresh = false} = {}) {
  const output = document.createElement('pre');
  output.className = 'startup-log-output';
  output.tabIndex = 0;
  output.setAttribute('aria-label', 'コンテナログ');
  output.textContent = 'ログを待っています…';
  root.append(output);
  let connection, log = '', pending = 0;

  function stop() {
    connection?.close();
    connection = undefined;
  }

  return {
    show() {
      root.hidden = false;
      if (connection) return;
      const url = new URL(path, location.href);
      url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      if (fresh) url.searchParams.set('fresh', '1');
      const ws = connection = new WebSocket(url);
      const decoder = new TextDecoder();
      ws.binaryType = 'arraybuffer';
      ws.onclose = () => {
        if (connection !== ws) return;
        connection = undefined;
        if (!log) output.textContent = 'ログへの接続が切れました';
      };
      ws.onmessage = ({data}) => {
        if (connection !== ws) return;
        if (typeof data === 'string') {
          if (JSON.parse(data).reset) {
            decoder.decode();
            log = '';
          }
        } else {
          log = (log + decoder.decode(data, {stream: true})).slice(-128 * 1024);
        }
        if (pending) return;
        pending = requestAnimationFrame(() => {
          pending = 0;
          const following = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
          output.textContent = log || 'ログを待っています…';
          if (following) output.scrollTop = output.scrollHeight;
        });
      };
    },
    hide() {
      root.hidden = true;
      stop();
    },
    stop
  };
}
