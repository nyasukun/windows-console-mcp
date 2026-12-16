// Position the launcher in viewport coordinates. Only the launcher moves during a drag.
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

function viewport() {
  const view = window.visualViewport;
  const left = view?.offsetLeft ?? 0, top = view?.offsetTop ?? 0;
  const width = view?.width ?? document.documentElement.clientWidth;
  const height = view?.height ?? innerHeight;
  return {left: left + 10, top: top + 10, right: left + width - 10, bottom: top + height - 10};
}

export function enableLauncherDrag(widget, launcher, panel, minimize) {
  let drag, moved, frame, position;
  let bounds = viewport();

  function place(x, y, remember = true) {
    const point = {
      x: clamp(x, bounds.left, bounds.right - launcher.offsetWidth),
      y: clamp(y, bounds.top, bounds.bottom - launcher.offsetHeight),
    };
    if (remember) position = point;
    widget.style.translate = point.x + 'px ' + point.y + 'px';
  }

  function stop() {
    cancelAnimationFrame(frame);
    frame = undefined;
  }

  function layoutPanel() {
    if (panel.hidden) return;
    stop();
    const box = launcher.getBoundingClientRect();
    const above = box.top - bounds.top, below = bounds.bottom - box.bottom;
    const space = Math.max(above, below);
    const west = box.left - bounds.left, east = bounds.right - box.right;
    if (panel.classList.contains('expanded')) {
      const width = Math.min(1040, bounds.right - bounds.left);
      const height = Math.min(900, bounds.bottom - bounds.top);
      panel.style.left = (bounds.left + bounds.right - width) / 2 - box.left + 'px';
      panel.style.setProperty('--side-top', (bounds.top + bounds.bottom - height) / 2 - box.top + 'px');
      panel.style.setProperty('--side-width', width + 'px');
      panel.style.maxWidth = width + 'px';
      panel.style.maxHeight = height + 'px';
      return;
    }
    // Leave room for the panel and a gap next to the launcher.
    const beside = space < 430 && Math.max(west, east) >= 344;
    panel.classList.toggle('opens-below', !beside && below > above);
    panel.classList.toggle('beside', beside);
    panel.classList.toggle('compact', !beside && space < 220);
    panel.style.maxWidth = bounds.right - bounds.left + 'px';
    if (beside) {
      const center = box.top + box.height / 2;
      const height = Math.min(704, bounds.bottom - bounds.top);
      const top = clamp(center - height / 2, bounds.top, bounds.bottom - height);
      const width = Math.min(480, Math.max(west, east) - 8);
      panel.classList.toggle('opens-right', east > west);
      panel.style.setProperty('--side-width', width + 'px');
      panel.style.setProperty('--side-top', top - box.top + 'px');
      panel.style.setProperty('--anchor', center - top + 'px');
      panel.style.left = (east > west ? box.width + 8 : -width - 8) + 'px';
      panel.style.maxHeight = height + 'px';
      return;
    }
    const center = box.left + box.width / 2;
    const width = panel.offsetWidth;
    const left = clamp(center - width / 2, bounds.left, bounds.right - width);
    panel.style.left = left - box.left + 'px';
    panel.style.setProperty('--anchor', center - left + 'px');
    // Overlap only if even a compact header and one line cannot fit.
    const gap = Math.min(8, space - Math.min(116, bounds.bottom - bounds.top));
    panel.style.setProperty('--gap', gap + 'px');
    panel.style.maxHeight = Math.min(704, space - gap) + 'px';
  }

  function resize() {
    stop();
    bounds = viewport();
    widget.style.setProperty('--lift', Math.max(0, innerHeight - bounds.bottom - 10) + 'px');
    // Restore the user's placement when the on-screen keyboard closes.
    if (position) place(position.x, position.y, false);
    layoutPanel();
  }
  window.addEventListener('resize', resize);
  window.visualViewport?.addEventListener('resize', resize);
  window.visualViewport?.addEventListener('scroll', resize);
  resize();

  function glide(samples) {
    if (reducedMotion.matches || samples.length < 2) return;
    const start = samples[0], end = samples.at(-1);
    const elapsed = Math.max(16, end.time - start.time);
    const vx = (end.x - start.x) / elapsed, vy = (end.y - start.y) / elapsed;
    const speed = Math.hypot(vx, vy);
    if (speed < .08) return;
    // Cubic ease-out starts at the release speed. Limit travel even on a fast flick.
    const duration = 220;
    const distance = Math.min(60, speed * duration / 3);
    const released = performance.now();
    function step(now) {
      const t = clamp((now - released) / duration, 0, 1);
      const offset = distance * (1 - (1 - t) ** 3) / speed;
      place(end.x + vx * offset, end.y + vy * offset);
      frame = t < 1 ? requestAnimationFrame(step) : undefined;
    }
    frame = requestAnimationFrame(step);
  }

  launcher.onpointerdown = event => {
    if (drag || !event.isPrimary || event.button !== 0) return;
    // Moving off a draggable VM row can otherwise start a native drag underneath.
    event.preventDefault();
    stop();
    moved = false;
    const {left, top} = launcher.getBoundingClientRect();
    drag = {id: event.pointerId, left, top, x: event.clientX, y: event.clientY,
            samples: [{x: left, y: top, time: event.timeStamp}]};
    launcher.setPointerCapture(event.pointerId);
  };

  function move(event) {
    if (event.pointerId !== drag?.id) return;
    const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
    if (!moved) {
      if (Math.hypot(dx, dy) < 6) return;
      moved = true;
      minimize();
      widget.classList.add('positioned', 'dragging');
    }
    place(drag.left + dx, drag.top + dy);
    drag.samples.push({...position, time: event.timeStamp});
    while (drag.samples[0].time < event.timeStamp - 90) drag.samples.shift();
  }
  launcher.onpointermove = move;

  launcher.onpointerup = launcher.onpointercancel = launcher.onlostpointercapture = event => {
    if (event.pointerId !== drag?.id) return;
    const released = event.type === 'pointerup';
    if (released && moved) move(event);
    const {samples} = drag;
    drag = undefined;
    widget.classList.remove('dragging');
    if (moved && released) glide(samples);
    if (moved || !released) window.dispatchEvent(new Event('hermes:close'));
  };

  return {
    layoutPanel,
    get moving() { return Boolean(drag || frame !== undefined); },
    get dragged() { return moved; },
  };
}
