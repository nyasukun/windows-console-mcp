const imeKeys = new Set(['Process', 'Dead', 'Convert', 'NonConvert', 'KanaMode', 'KanjiMode',
  'Hiragana', 'Katakana', 'HiraganaKatakana', 'Eisu', 'ZenkakuHankaku']);

export function bindTextInput(input, sendText, sendKey) {
  let composing = false;
  let committedText, clearInputTimer;

  function keyboardInput(event, type) {
    if (composing || event.isComposing || event.keyCode === 229 || imeKeys.has(event.key)) return;
    sendKey(event, type);
  }

  input.onkeydown = event => keyboardInput(event, 'rawKeyDown');
  input.onkeyup = event => keyboardInput(event, 'keyUp');
  input.addEventListener('compositionstart', () => {
    composing = true;
    clearTimeout(clearInputTimer);
    committedText = undefined;
    input.classList.add('preedit');
  });
  input.addEventListener('compositionupdate', event => {
    input.style.setProperty('--ime-width', Math.max(4, Math.min(26, Array.from(event.data).length + 1)) + 'em');
  });
  input.addEventListener('compositionend', event => {
    if (!composing) return;
    composing = false;
    input.classList.remove('preedit');
    committedText = event.data;
    if (committedText) sendText(committedText);
    // Some clients apply the final input event after compositionend.
    clearInputTimer = setTimeout(() => {
      committedText = undefined;
      input.value = '';
    }, 0);
  });
  input.oninput = event => {
    if (document.activeElement !== input) {
      input.value = '';
      return;
    }
    if (composing || event.isComposing || event.inputType === 'insertCompositionText') return;
    const text = event.data ?? input.value;
    if (text && event.inputType?.startsWith('insert') && text !== committedText) sendText(text);
    input.value = '';
  };
  input.onpaste = event => {
    event.preventDefault();
    const text = event.clipboardData.getData('text/plain');
    if (text) sendText(text);
  };

  function cancel() {
    if (composing) input.blur();
  }
  return {
    cancel,
    suspend() {
      composing = false;
      input.classList.remove('preedit');
      input.blur();
      input.value = '';
    },
    focus(view, event) {
      cancel();
      const bounds = view.getBoundingClientRect();
      input.style.setProperty('--ime-x', (event.clientX - bounds.left) + 'px');
      input.style.setProperty('--ime-y', (event.clientY - bounds.top) + 'px');
      input.focus({preventScroll: true});
    }
  };
}
