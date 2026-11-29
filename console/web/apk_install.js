let dialog;

function upload(endpointId, file, replace, progress, installing) {
  return new Promise((resolve, reject) => {
    const query = new URLSearchParams({filename: file.name, replace: replace ? '1' : '0'});
    const request = new XMLHttpRequest();
    request.open('POST', '/api/endpoints/' + endpointId + '/android/apk?' + query);
    request.responseType = 'json';
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    request.upload.onprogress = event => {
      if (event.lengthComputable) progress(event.loaded / event.total);
    };
    request.upload.onload = installing;
    request.onload = () => {
      if (request.status === 201) resolve();
      else reject(Error(request.response?.error || `インストールに失敗しました (HTTP ${request.status})`));
    };
    request.onerror = () => reject(Error('接続が切れました。Androidの状態を確認してください。'));
    request.send(file);
  });
}

function createDialog() {
  const dialog = document.createElement('dialog');
  dialog.className = 'apk-dialog';
  dialog.setAttribute('aria-labelledby', 'apk-title');
  dialog.innerHTML = `
    <form>
      <h2 id="apk-title">APKをインストール</h2>
      <p data-target></p>
      <label class="apk-file">APKファイル
        <input type="file" accept=".apk,application/vnd.android.package-archive" required>
      </label>
      <label class="apk-replace"><input type="checkbox"> 既存アプリを更新する</label>
      <progress aria-label="APKのアップロード進捗" max="1" hidden></progress>
      <p class="apk-status" role="status"></p>
      <footer>
        <button type="button" data-close>閉じる</button>
        <button type="submit">インストール</button>
      </footer>
    </form>`;
  document.body.append(dialog);
  const form = dialog.querySelector('form');
  const file = form.querySelector('[type=file]');
  const replace = form.querySelector('[type=checkbox]');
  const close = form.querySelector('[data-close]');
  const submit = form.querySelector('[type=submit]');
  const status = form.querySelector('[role=status]');
  const progress = form.querySelector('progress');
  close.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => {
    if (close.disabled) event.preventDefault();
  });
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const selected = file.files[0];
    if (!selected?.size || selected.size > 512 * 1024 ** 2 || !/\.apk$/i.test(selected.name)) {
      status.textContent = '空でない512 MiB以下の .apk ファイルを選択してください。';
      return;
    }
    const update = replace.checked;
    close.disabled = submit.disabled = file.disabled = replace.disabled = true;
    status.textContent = 'アップロード中…';
    progress.value = 0;
    progress.hidden = false;
    try {
      await upload(dialog.dataset.endpoint, selected, update, fraction => { progress.value = fraction; }, () => {
        progress.hidden = true;
        status.textContent = 'Androidにインストール中…';
      });
      status.textContent = 'インストールしました';
      file.value = '';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      progress.hidden = true;
      close.disabled = submit.disabled = file.disabled = replace.disabled = false;
    }
  };
  return dialog;
}

export function openApkInstaller(endpointId, name) {
  dialog ??= createDialog();
  if (dialog.open) return;
  dialog.dataset.endpoint = endpointId;
  dialog.querySelector('form').reset();
  dialog.querySelector('[data-target]').textContent = name;
  dialog.querySelector('[role=status]').textContent = '';
  dialog.showModal();
}
