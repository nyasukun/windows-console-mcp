// GPT Live is only the transcription transport. Only the scoped Hermes turn
// can see the guest, send input, or give the user an answer.
const SETTLE_MS = 1500; // Same quiet interval as Hermes' LiveUtteranceHold.
const CONFIDENCE_MS = 220; // Let the next few tokens qualify or negate a request.

export function stopCommand(text) {
  // Check the final clause too, e.g. "左をクリック。やっぱり止めて。"
  // Avoid swallowing requests such as "stop the video".
  const words = text.normalize('NFKC').toLowerCase().replace(/[\p{P}\s]+$/gu, '')
    .split(/[。.!?、,]/).at(-1).replace(/[\p{P}\s]+/gu, '')
    .replace(/^(?:hermes|ヘルメス)?(?:やっぱり|一旦|いったん|ちょっと|please)?(?:操作を)?/, '');
  return /^(?:止めて|とめて|停めて|やめて|待って|まって|停止|中止|ストップ|キャンセル|stop|stopthat|cancel|cancelthat|wait)(?:ください|please)?$/.test(words);
}

// Only accelerate short, complete requests. The model still checks the live
// frame for ambiguity. Other utterances go through normal end-of-speech handling.
function clearRequest(text) {
  const words = text.normalize('NFKC').toLowerCase().replace(/[。.!?]+$/, '')
    .replace(/^(?:please|can you|could you)\s+/, '').trim();
  if (/^(?:describe (?:this|the) screen|what (?:do you see|is) on (?:the |my )?screen)$/.test(words)) return true;
  if (/^press (?:the )?(?:tab|(?:up|down|left|right) arrow)(?: key)?$/.test(words)) return true;
  const en = words.match(/^(click|tap|show me|point (?:at|to)|highlight|circle|where is) (?:the )?(.+)$/);
  if (en) {
    const target = en[2].replace(/\s+once$/, '');
    if (/^(?:click|tap)$/.test(en[1])) {
      return /^(?:(?:blue|green|left|right) )?(?:next|back|settings|search|help|blue|green|left|right) (?:button|icon|tab)$/.test(target);
    }
    return /^(?:center|centre|middle) of (?:the )?screen$/.test(target) ||
      /^(?!this |that |a |the |some |either )[\w-]+(?: [\w-]+)? (?:button|icon|tab|menu)$/.test(target);
  }
  const ja = words.replace(/\s+/g, '').replace(/(?:ください|下さい|ね)$/, '');
  if (/^(?:この|今の)?画面を説明して$/.test(ja)) return true;
  if (/^(?:tab|タブ|[上下左右]矢印)キーを押して$/.test(ja)) return true;
  const action = ja.match(/^(.+)(?:ボタン|アイコン|タブ)を(?:(?:一|1)(?:度|回)(?:だけ)?)?(?:押して|クリックして|タップして)$/);
  if (action) {
    return /^(?:青い|緑の|[左右]側?の)$/.test(action[1]) ||
      /^(?:青い|緑の|[左右]側?の)?(?:次へ|戻る|設定|検索|ヘルプ)の?$/.test(action[1]);
  }
  const question = ja.match(/^(.+)(?:はどこ(?:ですか)?|を(?:指して|示して|教えて|見せて|丸で囲んで))$/);
  if (!question) return false;
  if (/^(?:この)?画面の?(?:中央|真ん中|右上|左上|右下|左下)$/.test(question[1])) return true;
  return !/^(?:その|この|あの|どの|もし|多分|たぶん|できれば)/.test(ja) &&
    /^[\p{L}\p{N}ー]{1,12}(?:ボタン|アイコン|タブ|メニュー)$/u.test(question[1]);
}

// A correction after an early dispatch must interrupt work before waiting for
// the replacement phrase. Never re-send the already dispatched action.
function revises(tail) {
  // "Only if ..." qualifies a command. "Tell me if it worked" is a follow-up.
  return /やっぱり|やめて|違う|違います|ちがう|いや、|いいえ|じゃなく|ではなく|しないで|ほしくない|欲しくない|訂正|もし|ただし/.test(tail) ||
    /\b(?:no|not|actually|instead|sorry|i meant|don['’]t|but|unless)\b/i.test(tail) ||
    /^[\p{P}\s]*(?:and\s+)?(?:if|until|only|before|after|when)\b/iu.test(tail);
}

function firstClause(input) {
  return input.trim().split(/(?<=[。！？.!?])|[、,]|\s+(?=and\b|then\b)/i, 1)[0];
}

function transcripts({onSpeech, onText, onTurn, onFollowup, onStop}) {
  let input = '', committed = '', discard = false;
  let lastEnd = -1, quietTimer, earlyTimer;
  const seen = new Set();

  function reset() {
    clearTimeout(quietTimer);
    clearTimeout(earlyTimer);
    earlyTimer = quietTimer = undefined;
    input = committed = '';
    discard = false;
  }

  function settle() {
    let tail = input.trim().slice(committed.length);
    if (/\btab$/i.test(committed)) tail = tail.replace(/^\s+key\b/i, '');
    tail = tail.replace(/^[\s。、,.!?！？]+/, '');
    // A late 'once' qualifies the already executed click. It is not a
    // second request, even when it precedes another instruction.
    if (/^(?:(?:please|can you|could you)\s+)?(?:click|tap)\b/i.test(committed)) {
      tail = tail.replace(/^once\b[\s,.!?]*/i, '');
    }
    const early = !!committed;
    reset();
    if (!tail) return;
    if (!early) return onTurn(null, tail, false);
    if (/^(?:ください|下さい|ね|お願いします|please|thanks|thank you)[\p{P}\s]*$/iu.test(tail)) return;
    // Queue behind the early action. Starting a new turn here would cancel it.
    onFollowup(tail);
  }

  function hold() {
    clearTimeout(quietTimer);
    quietTimer = setTimeout(settle, SETTLE_MS);
  }

  function interrupt() {
    // Drop the tail of a manually interrupted instruction.
    if (quietTimer === undefined && !input) return;
    reset();
    discard = true;
    hold();
  }

  function considerEarly() {
    if (earlyTimer !== undefined || committed) return;
    if (!clearRequest(firstClause(input))) return;
    earlyTimer = setTimeout(() => {
      earlyTimer = undefined;
      // Re-read after the delay so e.g. "押して" + "ほしくない" isn't a press.
      const first = firstClause(input);
      if (!clearRequest(first) || revises(input.trim().slice(first.length))) return;
      committed = first;
      onTurn(null, first, true);
    }, CONFIDENCE_MS);
  }

  function receive({type, delta, end_ms: end, event_id: key}) {
    // A delegation can arrive first. Keep the window interruptible without
    // letting it start a turn, speak a reply, or replay an old instruction.
    if (type === 'session.delegation.created' && !input && !discard) return hold();
    if (type !== 'session.input_transcript.delta' || typeof delta !== 'string' || !delta) return;
    if (!input && !/[\p{L}\p{N}]/u.test(delta)) return;
    if (key) {
      if (seen.has(key)) return;
      seen.add(key);
      if (seen.size > 512) seen.delete(seen.values().next().value);
    }
    if (Number.isFinite(end) && end > 0) {
      if (end < lastEnd || (!input && end === lastEnd)) return;
      lastEnd = end;
    }
    if (discard) return hold();
    // GPT Live has no speech-start event. Halt work on the first words.
    if (!input) onSpeech();
    input += delta;
    const rest = input.trim().slice(committed.length).trim();
    if (input.length > 6000 || stopCommand(rest) || (committed && stopCommand(delta))) {
      interrupt();
      onStop();
      return;
    }
    if (committed && revises(rest)) {
      onSpeech();
      committed = '';
      input = rest;
    }
    onText(input);
    hold();
    considerEarly();
  }
  return {receive, interrupt, reset};
}

async function gatherIce(peer) {
  if (peer.iceGatheringState === 'complete') return;
  await new Promise(resolve => {
    const timer = setTimeout(finish, 400);
    function finish() {
      clearTimeout(timer);
      peer.onicegatheringstatechange = null;
      resolve();
    }
    peer.onicegatheringstatechange = () => {
      if (peer.iceGatheringState === 'complete') finish();
    };
  });
}

export async function startVoice(options) {
  const {signal, offer, onError} = options;
  signal.throwIfAborted();
  if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) {
    throw Error('マイクと WebRTC に対応したブラウザーで開いてください。');
  }
  const peer = new RTCPeerConnection();
  const events = peer.createDataChannel('oai-events');
  const speech = transcripts(options);
  let mic, started = false, closed = false;
  let ready, reject;
  const connected = new Promise((resolve, fail) => { ready = resolve; reject = fail; });
  const timeout = setTimeout(() => fail('GPT Live に接続できませんでした。'), 45000);

  function close() {
    if (closed) return;
    closed = true;
    clearTimeout(timeout);
    signal.removeEventListener('abort', close);
    speech.reset();
    mic?.getTracks().forEach(track => track.stop());
    if (events.readyState === 'open') {
      try { events.send(JSON.stringify({type: 'session.close'})); } catch {}
    }
    peer.close();
    if (signal.aborted) reject(signal.reason);
  }

  function fail(message) {
    if (closed) return;
    close();
    if (started) onError(message);
    else reject(Error(message));
  }

  signal.addEventListener('abort', close, {once: true});
  // Keep GPT Live's negotiated audio offer but never attach a playback sink.
  peer.ontrack = ({track}) => track.stop();
  peer.onconnectionstatechange = () => {
    if (['failed', 'disconnected'].includes(peer.connectionState)) fail('音声接続が切れました。');
  };
  events.onclose = () => fail('GPT Live との接続が切れました。');
  events.onmessage = ({data}) => {
    if (closed) return;
    let event;
    try { event = JSON.parse(data); } catch { return; }
    if (event?.type === 'session.started') {
      clearTimeout(timeout);
      started = true;
      ready({close, interrupt: speech.interrupt});
    } else if (event?.type === 'session.closed') {
      fail('GPT Live の通話が終了しました。');
    } else if (event?.type === 'error') {
      fail('GPT Live が通話イベントを処理できませんでした。');
    } else if (started && event) speech.receive(event);
  };

  async function connect() {
    mic = await navigator.mediaDevices.getUserMedia({
      audio: {echoCancellation: true, noiseSuppression: true, autoGainControl: true}
    });
    // The user can stop sharing or change targets during the permission prompt.
    if (closed) return mic.getTracks().forEach(track => track.stop());
    for (const track of mic.getAudioTracks()) {
      track.onended = () => fail('マイクが切断されました。');
      peer.addTrack(track, mic);
    }
    await peer.setLocalDescription(await peer.createOffer());
    await gatherIce(peer);
    if (closed) return;
    const sdp = await offer(peer.localDescription.sdp);
    if (!closed) await peer.setRemoteDescription({type: 'answer', sdp});
  }
  connect().catch(error => fail(error.name === 'NotAllowedError' ?
    'ブラウザーでマイクの使用を許可してください。' : error.message));
  return connected;
}
