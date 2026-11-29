import {api, socket} from './endpoint.js';

const labels = {speaker: 'スピーカー', microphone: 'マイク', camera: 'カメラ'};

function playPcm(ws, context) {
  let next = 0;
  ws.onmessage = ({data}) => {
    if (!(data instanceof ArrayBuffer)) return;
    const pcm = new DataView(data);
    const audio = context.createBuffer(1, data.byteLength / 2, 48000);
    const samples = audio.getChannelData(0);
    for (let i = 0; i < samples.length; i++) samples[i] = pcm.getInt16(i * 2, true) / 32768;
    const now = context.currentTime;
    if (next < now) next = now + .035;
    if (next - now > .24) return;
    const source = context.createBufferSource();
    source.buffer = audio;
    source.connect(context.destination);
    source.start(next);
    next += audio.duration;
  };
}

async function streamMic(ws, context, media) {
  await context.audioWorklet.addModule('/ui/media_pcm.js');
  const source = context.createMediaStreamSource(media);
  const pcm = new AudioWorkletNode(context, 'microphone-pcm', {channelCount: 1, channelCountMode: 'explicit'});
  pcm.port.onmessage = ({data}) => {
    if (ws.readyState === WebSocket.OPEN && ws.bufferedAmount < 8192) ws.send(data);
  };
  const silent = context.createGain();
  silent.gain.value = 0;
  source.connect(pcm).connect(silent).connect(context.destination);
}

async function streamCamera(ws, media, preview) {
  const video = document.createElement('video');
  video.srcObject = media;
  video.muted = video.playsInline = true;
  await video.play();
  const canvas = document.createElement('canvas');
  canvas.width = 640;
  canvas.height = 480;
  canvas.className = 'camera-preview';
  canvas.setAttribute('aria-label', '送信中のカメラ映像');
  preview.append(canvas);
  const context = canvas.getContext('2d', {alpha: false});
  let encoding = false;
  const timer = setInterval(() => {
    if (encoding || !video.videoWidth || ws.readyState !== WebSocket.OPEN || ws.bufferedAmount > 65536) return;
    const ratio = canvas.width / canvas.height;
    const width = Math.min(video.videoWidth, video.videoHeight * ratio);
    const height = width / ratio;
    context.drawImage(video, (video.videoWidth - width) / 2, (video.videoHeight - height) / 2,
      width, height, 0, 0, canvas.width, canvas.height);
    encoding = true;
    canvas.toBlob(frame => {
      if (frame && ws.readyState === WebSocket.OPEN) ws.send(frame);
      encoding = false;
    }, 'image/jpeg', .72);
  }, 1000 / 15);
  return () => {
    clearInterval(timer);
    video.srcObject = null;
    canvas.remove();
  };
}

export function installMedia(root, {guestTab, androidCamera = false} = {}) {
  const details = document.createElement('details');
  const summary = document.createElement('summary');
  summary.textContent = '音声・カメラ';
  const controls = document.createElement('div');
  controls.className = 'button-group';
  const status = document.createElement('div');
  status.className = 'media-status';
  status.setAttribute('role', 'status');
  const destination = androidCamera ? document.createElement('select') : null;
  const faces = {front: '前面', back: '背面', both: '両方'};
  if (destination) {
    const label = document.createElement('label');
    label.className = 'camera-destination';
    label.textContent = 'カメラの送信先';
    for (const [face, name] of Object.entries(faces)) destination.add(new Option(name, face));
    destination.value = 'both';
    label.append(destination);
    details.append(summary, label);
    details.ontoggle = async () => {
      if (!details.open) return;
      try {
        updateDestinations((await api('/media')).channels.camera.targets);
      } catch {}
    };
  } else details.append(summary);
  const preview = document.createElement('div');
  details.append(controls, status, preview);
  root.append(details);
  const stopInputs = [];

  function updateDestinations(targets = []) {
    if (!destination) return;
    for (const option of destination.options) option.disabled = !targets.includes(option.value);
    if (!targets.includes(destination.value) && targets.length) destination.value = targets[0];
  }

  for (const [channel, label] of Object.entries(labels)) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.setAttribute('aria-pressed', 'false');
    controls.append(button);
    let active, starting = false;

    function shutdown() {
      if (!active) return;
      const {ws, context, tracks, camera} = active;
      active = undefined;
      camera?.();
      tracks?.forEach(track => track.stop());
      if (context?.state !== 'closed') void context?.close();
      ws?.close();
      button.setAttribute('aria-pressed', 'false');
      if (channel === 'camera' && destination) destination.disabled = false;
    }

    window.addEventListener('pagehide', shutdown);
    if (channel !== 'speaker') stopInputs.push(shutdown);
    button.onclick = async () => {
      if (active) {
        shutdown();
        status.textContent = label + 'を停止しました';
        return;
      }
      if (starting) return;
      starting = true;
      button.disabled = true;
      const session = active = {};
      try {
        // AudioContext resumes within the click that enabled this channel.
        if (channel !== 'camera') {
          session.context = new AudioContext({sampleRate: 48000});
          await session.context.resume();
        }
        const {channels} = await api('/media');
        if (channel === 'camera') updateDestinations(channels.camera.targets);
        if (!channels[channel].available) {
          throw Error(channels[channel].reason || '端末のメディア設定または起動状態を確認してください');
        }
        const tab = channel === 'speaker' ? undefined : guestTab?.();
        let local;
        if (channel !== 'speaker') {
          if (!navigator.mediaDevices?.getUserMedia) throw Error('HTTPSまたはlocalhostから接続してください');
          local = await navigator.mediaDevices.getUserMedia(channel === 'camera'
            ? {video: {width: {ideal: 640}, height: {ideal: 480}, frameRate: {ideal: 15, max: 15}}}
            : {audio: {channelCount: 1, echoCancellation: true}});
          session.tracks = local.getTracks();
          if (session !== active) {
            session.tracks.forEach(track => track.stop());
            return;
          }
          session.tracks.forEach(track => track.onended = shutdown);
        }
        if (session !== active) return;
        const face = channel === 'camera' && destination?.value;
        if (face) destination.disabled = true;
        const query = new URLSearchParams(tab);
        if (face) query.set('facing', face);
        const ws = session.ws = socket('/media/' + channel + (query.size ? '?' + query : ''));
        ws.binaryType = 'arraybuffer';
        ws.onclose = () => {
          if (active !== session) return;
          shutdown();
          status.textContent = label + 'の接続が切れました';
        };
        await new Promise((resolve, reject) => {
          ws.addEventListener('open', resolve, {once: true});
          ws.addEventListener('error', () => reject(Error('接続できません')), {once: true});
          ws.addEventListener('close', () => reject(Error('接続できません')), {once: true});
        });
        if (channel === 'speaker') playPcm(ws, session.context);
        else if (channel === 'microphone') await streamMic(ws, session.context, local);
        else {
          session.camera = await streamCamera(ws, local, preview);
          if (session !== active) session.camera();
        }
        if (session === active) {
          button.setAttribute('aria-pressed', 'true');
          status.textContent = face ? 'カメラを' + faces[face] + 'に送信中' : label + 'を接続しました';
        }
      } catch (error) {
        if (session === active) shutdown();
        status.textContent = label + ' · ' + error.message;
      } finally {
        starting = false;
        button.disabled = false;
      }
    };
  }
  return () => {
    for (const stop of stopInputs) stop();
  };
}
