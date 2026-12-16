import {sessionAPI, sessionTarget} from './session_controls.js';

const stage = document.getElementById('stage');
const get = id => document.getElementById('windows-files-' + id);
const open = get('open');
const input = get('input');
const drop = get('drop');
const panel = get('panel');
const list = get('list');
const close = get('close');
const canSend = sessionAPI?.startsWith('/api/vms/');
const queue = [];
let sending = false;

function destination(name) {
  for (const target of document.querySelectorAll('[data-windows-destination]')) {
    target.textContent = name + ' › ダウンロード (Downloads)';
  }
}

if (canSend) {
  destination(sessionAPI.split('/').at(-1));
  sessionTarget.then(vm => { if (vm) destination(vm.name); });
}

function fileSize(bytes) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return bytes.toLocaleString('ja-JP', {maximumFractionDigits: 1}) + ' ' + units[unit];
}

function upload(file, progress, update) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open('POST', sessionAPI + '/files?filename=' + encodeURIComponent(file.name));
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    request.responseType = 'json';
    request.upload.onprogress = event => {
      if (event.lengthComputable && event.total) progress.value = event.loaded / event.total;
    };
    request.upload.onload = () => {
      progress.removeAttribute('value');
      update('waiting', 'Windows の保存確認を待っています…');
    };
    request.onload = () => {
      const result = request.response;
      if (request.status !== 200) {
        reject(Error(result?.error || `送信に失敗しました (HTTP ${request.status})`));
      } else if (result?.name !== file.name || result.size !== file.size ||
                 typeof result.path !== 'string' || !result.path.trim()) {
        reject(Error('保存先を確認できません。Windows のダウンロードを確認してください。'));
      } else {
        resolve(result.path);
      }
    };
    request.onerror = request.onabort = () => reject(Error('接続が切れました。Windows のダウンロードを確認してください。'));
    request.send(file);
  });
}

async function sendQueue() {
  if (sending) return;
  sending = true;
  while (queue.length) {
    const {file, progress, update} = queue.shift();
    update('sending', '送信中…');
    progress.hidden = false;
    try {
      const path = await upload(file, progress, update);
      update('done', '保存済み　' + path);
    } catch (error) {
      update('error', error.message);
    }
    progress.hidden = true;
  }
  sending = false;
  panel.hidden = false;
}

function add(file, folder) {
  const row = document.createElement('li');
  const name = document.createElement('bdi');
  name.textContent = folder || file?.name || 'ファイル';
  const size = document.createElement('small');
  const progress = document.createElement('progress');
  progress.hidden = true;
  progress.value = 0;
  progress.setAttribute('aria-label', name.textContent + ' の送信進捗');
  const status = document.createElement('span');
  row.append(name, size, progress, status);
  list.append(row);
  function update(state, text) {
    row.dataset.state = state;
    status.textContent = text;
  }
  if (folder || !file) {
    update('error', folder ? 'フォルダーは送信できません。ファイルを選択してください。' : 'ファイルを読み取れません。');
    return;
  }
  size.textContent = fileSize(file.size);
  update('queued', '送信待ち');
  queue.push({file, progress, update});
}

function showQueue() {
  panel.hidden = false;
  void sendQueue();
}

open.hidden = !canSend;
open.onclick = () => input.click();
input.onchange = () => {
  if (!canSend || !input.files.length) return;
  for (const file of input.files) add(file);
  input.value = '';
  showQueue();
};
close.onclick = () => {
  panel.hidden = true;
  if (!sending) list.replaceChildren();
};

// Prevent file navigation everywhere, including over the toolbar and Hermes.
// Only a drop over the Windows screen may start a transfer.
function fileDrag(event) {
  const data = event.dataTransfer;
  if (!data?.types.includes('Files')) return;
  event.preventDefault();
  const allowed = canSend && stage.contains(event.target);
  data.dropEffect = allowed ? 'copy' : 'none';
  if (event.type !== 'drop') {
    drop.hidden = !allowed;
    return;
  }
  drop.hidden = true;
  if (!allowed) return;
  const items = Array.from(data.items).filter(item => item.kind === 'file');
  if (items.length) {
    for (const item of items) {
      const entry = item.webkitGetAsEntry?.();
      if (entry?.isDirectory) add(null, entry.name);
      else add(item.getAsFile());
    }
  } else {
    for (const file of data.files) add(file);
  }
  showQueue();
}

for (const type of ['dragenter', 'dragover', 'drop']) document.addEventListener(type, fileDrag, true);
stage.addEventListener('dragleave', event => {
  if (!stage.contains(event.relatedTarget)) drop.hidden = true;
});
document.addEventListener('dragend', () => { drop.hidden = true; });
