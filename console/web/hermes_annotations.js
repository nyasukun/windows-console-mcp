// Keep guides in this tab, outside the captured pixels and the guest input path.
export function annotations(element) {
  const layer = document.createElement('div');
  layer.id = 'hermes-annotations';
  layer.hidden = true;
  document.body.append(layer);
  const viewport = element.closest('main, #android-view');
  const hud = document.getElementById('hermes-screen');
  const captions = new Map();
  let expiry, anchor, reply;

  function layout({newMark} = {}) {
    if (layer.hidden) return;
    let rect = element.getBoundingClientRect();
    // A contained browser canvas may have bars inside its CSS box.
    if (element instanceof HTMLCanvasElement && element.width && element.height &&
        getComputedStyle(element).objectFit === 'contain') {
      const scale = Math.min(rect.width / element.width, rect.height / element.height);
      const w = element.width * scale, h = element.height * scale;
      rect = new DOMRect(rect.left + (rect.width - w) / 2, rect.top + (rect.height - h) / 2, w, h);
    }
    const clip = viewport?.getBoundingClientRect() || rect;
    const left = Math.max(rect.left, clip.left, 0), top = Math.max(rect.top, clip.top, 0);
    const right = Math.min(rect.right, clip.right, innerWidth);
    const bottom = Math.min(rect.bottom, clip.bottom, innerHeight);
    Object.assign(layer.style, {
      left: rect.left + 'px', top: rect.top + 'px', width: rect.width + 'px', height: rect.height + 'px',
      clipPath: 'inset(' + [top - rect.top, rect.right - right,
        rect.bottom - bottom, left - rect.left].map(n => n + 'px').join(' ') + ')'
    });
    layer.style.setProperty('--visible-width', Math.max(0, right - left - 16) + 'px');

    // Only a fresh mark may move the dock. Layout/answer updates respect ↕.
    if (newMark && hud && !hud.hidden) {
      const pad = anchor.pointer ? 18 : 2;
      const x = rect.left + anchor.x * rect.width;
      const half = anchor.halfWidth * rect.width + pad;
      const x1 = Math.max(left, x - half), x2 = Math.min(right, x + half);
      const y1 = Math.max(top, rect.top + anchor.y * rect.height - pad);
      const y2 = Math.min(bottom, rect.top + anchor.bottom * rect.height + pad);
      const covers = dock => dock.left < x2 && dock.right > x1 && dock.top < y2 && dock.bottom > y1;
      if (x1 < x2 && y1 < y2 && covers(hud.getBoundingClientRect())) {
        // Measure both positions before paint to include safe-area insets.
        hud.classList.toggle('at-top');
        if (covers(hud.getBoundingClientRect())) hud.classList.toggle('at-top');
      }
    }

    // Keep the reply by its mark if possible. Only text moves to avoid the
    // console controls and other labels. The marks stay on the exact pixels.
    const occupied = hud && !hud.hidden ? [hud.getBoundingClientRect()] : [];
    for (const [text, target] of captions) {
      let x = (left + right) / 2, y = top, end = top, gap = 8;
      if (target) {
        const center = rect.left + target.x * rect.width;
        const start = rect.top + target.y * rect.height;
        const last = rect.top + target.bottom * rect.height;
        if (center >= left && center <= right && start <= bottom && last >= top) {
          x = center;
          y = start;
          end = last;
          if (target.pointer) gap = 23;
        } else if (text !== reply) {
          // A scrolled-out label shouldn't appear to point at another control.
          text.style.visibility = 'hidden';
          continue;
        }
      }
      text.style.visibility = '';
      const w = text.offsetWidth, h = text.offsetHeight;
      const px = Math.max(left + 8, Math.min(x - w / 2, right - w - 8));
      const positions = [[px, y - h - gap], [px, end + gap]];
      // Keep an unanchored reply near the free edge instead of covering
      // a heading immediately under the top controls.
      if (!target && hud?.classList.contains('at-top')) positions.unshift([px, bottom - h - gap]);
      for (const other of occupied) {
        positions.push([px, other.bottom + 8], [px, other.top - h - 8],
          [other.left - w - 8, other.top], [other.right + 8, other.top]);
      }
      const [cx, cy] = positions.find(([a, b]) => a >= left && a + w <= right && b >= top && b + h <= bottom &&
        !occupied.some(other => a < other.right && a + w > other.left &&
          b < other.bottom && b + h > other.top)) || [px, Math.max(top, Math.min(y - h - gap, bottom - h))];
      const box = new DOMRect(cx, cy, w, h);
      text.style.left = (box.left - rect.left) + 'px';
      text.style.top = (box.top - rect.top) + 'px';
      occupied.push(box);
    }
  }

  const resize = new ResizeObserver(layout);
  resize.observe(element);
  // Windows scales #display with a CSS transform; only its outer frame resizes.
  const frame = element.closest('#frame, #browser-view, #android-view, #terminal');
  if (frame) resize.observe(frame);
  if (viewport) resize.observe(viewport);
  resize.observe(document.body);
  const moved = new MutationObserver(layout);
  if (hud) {
    resize.observe(hud);
    moved.observe(hud, {attributes: true, attributeFilter: ['class', 'hidden']});
  }
  window.addEventListener('scroll', layout, true);
  window.addEventListener('resize', layout);

  function clear() {
    clearTimeout(expiry);
    layer.hidden = true;
    layer.replaceChildren();
    captions.clear();
    anchor = reply = undefined;
  }

  function refresh(options) {
    layer.hidden = false;
    layout(options);
    clearTimeout(expiry);
    expiry = setTimeout(clear, 25000);
  }

  function caption(name, value) {
    const text = document.createElement('span');
    text.className = name;
    const lines = document.createElement('span');
    lines.textContent = value;
    text.append(lines);
    captions.set(text, anchor);
    layer.append(text);
    return text;
  }

  function answer(value) {
    if (reply) {
      reply.remove();
      captions.delete(reply);
    }
    reply = value ? caption('screen-answer', value) : undefined;
    refresh();
  }

  function show(mark, {width, height}) {
    if (layer.childElementCount >= 24) clear();
    const {kind, x, y, x2, y2, label} = mark;
    const area = kind === 'box' || kind === 'circle';
    const line = kind === 'arrow' || kind === 'line';
    const start = (line ? y2 : y) / height;
    anchor = area
      ? {x: (x + x2) / (2 * width), halfWidth: Math.abs(x2 - x) / (2 * width),
        y: Math.min(y, y2) / height, bottom: Math.max(y, y2) / height}
      : {x: (line ? x2 : x) / width, halfWidth: 0, y: start, bottom: start, pointer: kind === 'pointer'};
    if (area || line) {
      const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
      svg.setAttribute('preserveAspectRatio', 'none');
      svg.setAttribute('aria-hidden', 'true');
      const tag = kind === 'circle' ? 'ellipse' : kind === 'line' ? 'line' : 'path';
      const shape = document.createElementNS(svg.namespaceURI, tag);
      if (kind === 'circle') {
        shape.setAttribute('cx', (x + x2) / 2);
        shape.setAttribute('cy', (y + y2) / 2);
        shape.setAttribute('rx', Math.abs(x2 - x) / 2);
        shape.setAttribute('ry', Math.abs(y2 - y) / 2);
      } else if (kind === 'line') {
        shape.setAttribute('x1', x);
        shape.setAttribute('y1', y);
        shape.setAttribute('x2', x2);
        shape.setAttribute('y2', y2);
      } else if (kind === 'box') {
        shape.setAttribute('d', 'M' + x + ' ' + y + 'H' + x2 + 'V' + y2 + 'H' + x + 'Z');
      } else {
        const angle = Math.atan2(y2 - y, x2 - x);
        const size = Math.max(width, height) * .022;
        const head = a => [x2 - Math.cos(a) * size, y2 - Math.sin(a) * size].join(' ');
        const end = [x2, y2].join(' ');
        shape.setAttribute('d', 'M' + x + ' ' + y + 'L' + end +
          'M' + head(angle - .55) + 'L' + end + 'L' + head(angle + .55));
      }
      shape.setAttribute('fill', area ? '#52e5d11c' : 'none');
      shape.setAttribute('vector-effect', 'non-scaling-stroke');
      svg.append(shape);
      layer.append(svg);
    }
    if (kind === 'pointer') {
      const dot = document.createElement('i');
      dot.className = 'screen-pointer';
      dot.style.left = (x / width * 100) + '%';
      dot.style.top = (y / height * 100) + '%';
      layer.append(dot);
    }
    if (label) caption('screen-label', label);
    refresh({newMark: true});
  }

  function close() {
    clear();
    resize.disconnect();
    moved.disconnect();
    window.removeEventListener('scroll', layout, true);
    window.removeEventListener('resize', layout);
    layer.remove();
  }
  return {show, answer, clear, close};
}
