// Each page owns its display and input socket. An assistant session pins both,
// even if switching tabs later reuses the same canvas or xterm instance.
let selected;
export function registerSurface(read) {
  selected = read;
}

function snapshot(element) {
  const scale = Math.min(1, 1440 / Math.max(element.width, element.height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(element.width * scale));
  canvas.height = Math.max(1, Math.round(element.height * scale));
  canvas.getContext('2d', {alpha: false}).drawImage(element, 0, 0, canvas.width, canvas.height);
  for (const quality of [0.82, 0.6, 0.4]) {
    const image = canvas.toDataURL('image/jpeg', quality).split(',')[1];
    if (image && image.length <= 1572864) return {width: canvas.width, height: canvas.height, image};
  }
  throw Error('画面の画像が大きすぎます。');
}

// This comparison stays in the browser. Never encode/upload on a polling tick.
// Allow small codec fluctuations and isolated caret blinks, but take even
// small changes close to a proposed press or drop seriously.
function pixelsChanged(before, now, scale, targets) {
  const {data, width, height} = now;
  // Measure the equivalent of 60 fully changed *guest* pixels, so a 2x20
  // caret and a 16x16 icon are treated consistently from VGA to 4K.
  const threshold = 60 * 255 * scale * scale;
  let total = 0;
  for (let i = 0; i < data.length; i += 4) {
    const distance = Math.max(Math.abs(data[i] - before.data[i]),
      Math.abs(data[i + 1] - before.data[i + 1]), Math.abs(data[i + 2] - before.data[i + 2]));
    if (distance < 16) continue;
    total += distance;
    if (total >= threshold) return true;
    if (targets?.some(p => Math.abs((i / 4) % width - p.x * width) < 8 &&
        Math.abs(Math.floor(i / 4 / width) - p.y * height) < 8)) return true;
  }
  return false;
}

function stale(sent) {
  if (sent) return Object.assign(Error('操作中に画面が変わったため中断しました。結果を確認してください。'), {code: 'partial'});
  return Object.assign(Error('画面が変わりました。もう一度画面を確認してください。'), {code: 'stale'});
}

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
function chord(key) {
  const parts = key.split('+').map(k => k === 'Ctrl' ? 'Control' : k);
  if (!parts.at(-1) || new Set(parts).size !== parts.length ||
      parts.slice(0, -1).some(k => !['Control', 'Alt', 'Meta', 'Shift'].includes(k))) {
    throw Error('未対応のキー操作です。');
  }
  return parts;
}

export function currentSurface() {
  const device = selected?.();
  const {element, socket} = device || {};
  let captured, preview;

  function valid() {
    const active = selected?.();
    return Boolean(!document.hidden && element?.isConnected && !element.hidden && active?.ready &&
      element === active.element && socket === active.socket && socket?.readyState === WebSocket.OPEN);
  }
  function check() {
    if (!valid()) throw Error('表示中のコンソールに接続してから開始してください。');
  }
  check();

  function geometry() {
    return [element.width, element.height, selected().geometry].join('/');
  }

  function fingerprint() {
    check();
    if (device.terminal) return {geometry: geometry(), text: device.read().text};
    preview ??= document.createElement('canvas').getContext('2d', {alpha: false, willReadFrequently: true});
    const scale = Math.min(1, 384 / Math.max(element.width, element.height));
    const width = Math.round(element.width * scale) || 1;
    const height = Math.round(element.height * scale) || 1;
    if (preview.canvas.width !== width) preview.canvas.width = width;
    if (preview.canvas.height !== height) preview.canvas.height = height;
    preview.imageSmoothingQuality = 'medium';
    preview.drawImage(element, 0, 0, width, height);
    return {geometry: geometry(), scale, pixels: preview.getImageData(0, 0, width, height)};
  }

  function changed(before, now = fingerprint(), targets) {
    if (!before || before.geometry !== now.geometry) return true;
    return device.terminal ? before.text !== now.text : pixelsChanged(before.pixels, now.pixels, now.scale, targets);
  }

  function capture() {
    check();
    const frame = device.terminal ? device.read() : snapshot(element);
    const baseline = device.terminal ? {geometry: geometry(), text: frame.text} : fingerprint();
    captured = {baseline, width: frame.width, height: frame.height};
    return frame;
  }

  async function input(action, signal) {
    const view = captured;
    const device = selected();
    let sent = false;
    function send(data) {
      socket.send(JSON.stringify(data));
      sent = true;
    }
    function guard() {
      signal?.throwIfAborted();
      check();
      if (!view || view !== captured || geometry() !== view.baseline.geometry) throw stale(sent);
      if (selected().busy) throw Error('ユーザーの操作中は入力できません。');
      if (socket.bufferedAmount > 32768) throw Error('入力が混み合っています。');
    }
    // Compare content immediately before injecting new input. Do not interrupt
    // a drag or scroll on its own expected visual feedback.
    function requireFresh(targets) {
      if (changed(view.baseline, fingerprint(), targets)) throw stale(sent);
    }
    guard();
    const {kind, x, y, delta, text} = action;
    if (kind === 'type') {
      if (!text || typeof text !== 'string' || [...text].length > 1000 || /[\x00-\x1f\x7f-\x9f]/u.test(text)) {
        throw Error('1,000 文字以内の 1 行を指定し、改行は Enter キーで送ってください。');
      }
      requireFresh();
      return device.type(text, send);
    }
    if (kind === 'key') {
      requireFresh();
      return device.key(chord(action.key), send, guard);
    }
    if (!device.pointer || !['click', 'right_click', 'double_click', 'scroll', 'drag'].includes(kind) ||
        (device.touch && kind === 'right_click')) throw Error('この端末では使えない操作です。');
    function point(x, y) {
      if (!Number.isInteger(x) || !Number.isInteger(y) || x < 0 || x >= view.width || y < 0 || y >= view.height) {
        throw Error('表示中の画面内の座標を指定してください。');
      }
      return {x: x / view.width, y: y / view.height};
    }
    const start = point(x, y);
    let end;
    if (kind === 'drag') end = point(action.x2, action.y2);
    if (kind === 'scroll') {
      if (!Number.isInteger(delta) || !delta || Math.abs(delta) > 1440) throw Error('スクロール量を確認してください。');
      if (!device.touch) {
        requireFresh([start]);
        return device.scroll(start, delta, send, guard);
      }
      end = point(x, Math.min(view.height - 1, Math.max(0, y - delta)));
      if (end.y === start.y) throw Error('画面の中央付近からスクロールしてください。');
    }

    for (let count = 1; count <= (kind === 'double_click' ? 2 : 1); count++) {
      if (count > 1) await pause(60);
      guard();
      requireFresh(end ? [start, end] : [start]);
      let at = start;
      const dispatch = phase => send(device.pointer(phase, at, kind === 'right_click', count));
      let released = false;
      const release = () => {
        if (released || socket.readyState !== WebSocket.OPEN) return;
        released = true;
        dispatch('up');
      };
      dispatch('down');
      // Release synchronously on abort. The user's own pointerdown can be
      // the event cancelling this drag and must reach the guest second.
      signal?.addEventListener('abort', release, {once: true});
      try {
        signal?.throwIfAborted();
        if (end) {
          for (let i = 1; i <= 12; i++) {
            await pause(20);
            guard();
            at = {x: start.x + (end.x - start.x) * i / 12, y: start.y + (end.y - start.y) * i / 12};
            dispatch('move');
          }
        }
      } finally {
        signal?.removeEventListener('abort', release);
        release();
      }
    }
  }

  return {element, valid, capture, input, fingerprint, changed};
}
