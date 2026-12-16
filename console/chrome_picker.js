(() => {
  if (globalThis.pickersInstalled || !CSS.supports('appearance', 'base-select')) return;
  globalThis.pickersInstalled = true;

  function preparePicker(event) {
    if (!event.isTrusted) return;
    const select = event.composedPath()[0];
    if (!(select instanceof HTMLSelectElement) || select.multiple || select.size > 1 ||
        select.matches(':disabled, :open') || getComputedStyle(select).appearance === 'base-select') return;

    // Chrome renders a native popup outside Page.startScreencast. Use its in-page
    // picker, keeping the control at its original size even for auto-width selects.
    const root = select.getRootNode();
    const sheet = new CSSStyleSheet();
    const target = event.type === 'pointerdown' ? 'select:is(:active, :open)' : 'select:is(:focus, :open)';
    sheet.replaceSync(`
      ${target}, ${target}::picker(select) { appearance: base-select !important; }
      ${target} {
        box-sizing: border-box !important;
        width: ${select.offsetWidth}px !important;
        height: ${select.offsetHeight}px !important;
        min-height: 0 !important;
      }
    `);
    root.adoptedStyleSheets.push(sheet);
    // The picker lives in Chrome's shadow tree. Its toggle event doesn't
    // reach the select. :open also covers Escape and clicks outside the menu.
    requestAnimationFrame(function restoreWhenClosed() {
      if (select.isConnected && select.matches(':open')) {
        requestAnimationFrame(restoreWhenClosed);
        return;
      }
      const index = root.adoptedStyleSheets.indexOf(sheet);
      if (index !== -1) root.adoptedStyleSheets.splice(index, 1);
    });
  }
  addEventListener('pointerdown', event => {
    if (event.button === 0) preparePicker(event);
  }, true);
  addEventListener('keydown', event => {
    if (event.key === 'F4' || event.key === ' ' || event.key === 'Enter' ||
        (event.altKey && ['ArrowDown', 'ArrowUp'].includes(event.key))) preparePicker(event);
  }, true);
})();
