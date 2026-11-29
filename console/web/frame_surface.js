// Keep one pending frame and schedule at most one decode per display refresh.
export function frameSurface(canvas, onReady) {
  const context = canvas.getContext('2d', {alpha: false});
  let latest, decoding = false, frame = 0, generation = 0;

  function draw() {
    if (decoding || frame || !latest || document.hidden) return;
    frame = requestAnimationFrame(async () => {
      frame = 0;
      if (!latest || document.hidden) return;
      const source = latest;
      const version = generation;
      latest = undefined;
      decoding = true;
      try {
        const image = await createImageBitmap(source);
        try {
          if (version !== generation) return;
          if (document.hidden) {
            latest ??= source;
            return;
          }
          if (canvas.width !== image.width || canvas.height !== image.height) {
            canvas.width = image.width;
            canvas.height = image.height;
          }
          context.drawImage(image, 0, 0);
          if (canvas.hidden) {
            canvas.hidden = false;
            onReady?.();
          }
        } finally {
          image.close();
        }
      } catch {
        // A transport interruption can leave an undecodable frame.
      } finally {
        decoding = false;
        draw();
      }
    });
  }

  document.addEventListener('visibilitychange', draw);
  return {
    push(blob) {
      latest = blob;
      draw();
    },
    reset() {
      generation += 1;
      latest = undefined;
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      canvas.hidden = true;
    }
  };
}
