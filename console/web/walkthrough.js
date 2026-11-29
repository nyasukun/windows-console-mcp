function walkthrough(layer, frame) {
  const caption = layer.querySelector('#demo-caption');
  const text = layer.querySelector('#demo-text');
  const pointer = layer.querySelector('#demo-pointer');
  const bar = layer.querySelector('#demo-time');
  let step, timer, animation, deadline, feed;

  function placeCaption() {
    if (!step || caption.hidden) return;
    const w = layer.clientWidth, h = layer.clientHeight;
    caption.style.left = Math.max(0, Math.min(w - caption.offsetWidth, w * step.x / 32767)) + 'px';
    caption.style.top = Math.max(0, Math.min(h - caption.offsetHeight, h * step.y / 32767)) + 'px';
  }

  function placePointer() {
    if (!step) return;
    const [x, y] = step.pointer;
    pointer.style.left = (100 * x / 32767) + '%';
    pointer.style.top = (100 * y / 32767) + '%';
    pointer.style.setProperty('--face-x', (1 - x/32767) * layer.clientWidth < 16 ? -1 : 1);
    pointer.style.setProperty('--face-y', (1 - y/32767) * layer.clientHeight < 21 ? -1 : 1);
  }

  function dismiss() {
    clearTimeout(timer);
    animation?.cancel();
    animation = null;
    step = null;
    layer.hidden = true;
    text.textContent = '';
  }

  function show(next) {
    dismiss();
    if (!next || next.remaining_ms <= 0) return;
    step = next;
    const remaining = Math.min(step.remaining_ms, step.duration_ms);
    layer.hidden = false;
    caption.hidden = !step.text;
    text.textContent = step.text;
    layout();
    if (!caption.hidden) {
      animation = bar.animate([
        {transform: 'scaleX(' + remaining / step.duration_ms + ')'},
        {transform: 'scaleX(0)'}
      ], {duration: remaining, easing: 'linear', fill: 'forwards'});
    }
    deadline = performance.now() + remaining;
    checkExpiry();
  }

  function checkExpiry() {
    if (!step) return;
    clearTimeout(timer);
    const remaining = deadline - performance.now();
    if (remaining <= 0) dismiss();
    else timer = setTimeout(checkExpiry, Math.min(remaining, 2147483647));
  }

  document.addEventListener('visibilitychange', checkExpiry);

  function layout() {
    if (!step) return;
    if (frame) {
      layer.hidden = frame.hidden;
      if (layer.hidden) return;
      const rect = frame.getBoundingClientRect();
      const parent = layer.parentElement.getBoundingClientRect();
      layer.style.inset = 'auto';
      Object.assign(layer.style, {left: (rect.left - parent.left) + 'px', top: (rect.top - parent.top) + 'px',
        width: rect.width + 'px', height: rect.height + 'px'});
    }
    placeCaption();
    placePointer();
  }

  const resize = new ResizeObserver(layout);
  resize.observe(frame || layer);
  resize.observe(caption);
  if (frame) {
    resize.observe(layer.parentElement);
    new MutationObserver(layout).observe(frame, {attributes: true, attributeFilter: ['hidden']});
  }

  return path => {
    feed?.close();
    dismiss();
    if (!path) return;
    const stream = feed = new EventSource(path);
    stream.addEventListener('step', event => {
      if (feed === stream) show(JSON.parse(event.data));
    });
    stream.addEventListener('pointer', event => {
      if (feed !== stream || !step) return;
      step.pointer = JSON.parse(event.data);
      placePointer();
    });
  };
}

export function followWalkthrough(parent, frame) {
  parent.insertAdjacentHTML('beforeend', `
    <div id="walkthrough" hidden>
      <div id="demo-caption" hidden><span id="demo-text" role="status" aria-atomic="true"></span><span class="demo-track" aria-hidden="true"><i id="demo-time"></i></span></div>
      <span id="demo-pointer" aria-hidden="true"></span>
    </div>`);
  return walkthrough(parent.querySelector('#walkthrough'), frame);
}
