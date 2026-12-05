import {openApkInstaller} from './apk_install.js';
import {openAgentGuide as loadAgentGuide} from './agent_guide.js';
import {startupLogs} from './startup_logs.js';
import {fileTransferServices, makeDeviceDraggable, topologyEditor, topologyGraph} from './topology.js';

const $ = id => document.getElementById(id);
const editor = $('editor');
const fields = $('fields');
let inventory, submit, afterSubmit, busy = false;
let latestRefresh = 0;
const painted = new Map();

function openAgentGuide(item) {
  void loadAgentGuide(item).catch(error => message($('message'), error.message));
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function action(text, click, {disabled = false, danger = false} = {}) {
  const button = element('button', text, danger ? 'danger' : '');
  button.type = 'button';
  button.disabled = disabled;
  button.onclick = click;
  return button;
}

function message(node, text = '') {
  node.textContent = text;
  node.hidden = !text;
}

async function api(path, method = 'GET', data = {}) {
  const response = await fetch('/api/' + path, method === 'GET' ? {} : {
    method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw Error(result.error || `操作に失敗しました (HTTP ${response.status})`);
  return result;
}

async function refresh({paint = true} = {}) {
  const request = ++latestRefresh;
  try {
    const result = await api('management');
    if (request !== latestRefresh) return;
    inventory = result;
    if (paint && !busy) {
      render();
      const target = document.getElementById(location.hash.slice(1));
      if (target) {
        target.scrollIntoView({block: 'center'});
        target.focus({preventScroll: true});
      }
    }
    message($('message'), inventory.docker_error);
  } catch (error) {
    if (request === latestRefresh) message($('message'), error.message);
  }
}

function setBusy(value) {
  busy = value;
  $('management-controls').disabled = value;
}

async function operate(path, method, data, {confirmation, progress, vmId, onError, onSuccess} = {}) {
  if (busy || (confirmation && !window.confirm(confirmation))) return;
  setBusy(true);
  clearRecovery();
  message($('message'));
  message($('operation'), progress);
  const state = vmId && $('vm-state-' + vmId);
  const previousState = state && [state.textContent, state.className];
  if (state) {
    state.textContent = progress;
    state.className = 'state pending';
  }
  try {
    await api(path, method, data);
    if (onSuccess) onSuccess();
    else await refresh({paint: false});
  } catch (error) {
    await refresh({paint: false});
    message($('message'), error.message);
    onError?.();
  } finally {
    setBusy(false);
    if (state?.isConnected) [state.textContent, state.className] = previousState;
    render();
    message($('operation'));
  }
}

function clearRecovery() {
  $('recovery').replaceChildren();
  $('recovery').hidden = true;
}

function forceStop(vm) {
  return operate(`vms/${vm.id}/stop`, 'POST', {force: true}, {
    confirmation: `「${vm.name}」の電源を強制的に切りますか？保存していないデータは失われます。`,
    progress: vm.name + ' を強制停止しています…', vmId: vm.id
  });
}

function forceDelete(vm) {
  return operate(`vms/${vm.id}`, 'DELETE', {force: true}, {
    confirmation: `「${vm.name}」の電源を強制的に切り、VMと仮想ディスクを完全に削除します。この操作は元に戻せません。削除しますか？`,
    progress: vm.name + ' を強制停止して削除しています…', vmId: vm.id
  });
}

function offerRecovery(vm) {
  const current = inventory.vms.find(item => item.id === vm.id);
  if (!current || stopped.has(current.status)) return;
  const recovery = $('recovery');
  recovery.append(element('span', '終了を待てない場合は、強制停止するか、仮想ディスクごと削除できます。'),
    action('強制停止', () => forceStop(current), {danger: true}),
    action('強制停止して削除', () => forceDelete(current), {danger: true}));
  recovery.hidden = false;
}

function empty(text) {
  return element('p', text, 'empty');
}

function config(vm) {
  return `${vm.vcpus} vCPU · ${vm.ram_mib.toLocaleString()} MiB · ${vm.disk_gib} GiB`;
}

const stopped = new Set(['stopped', 'created', 'exited', 'dead']);
const statuses = {
  running: '稼働中', stopped: '停止中', created: '停止中', exited: '停止中',
  dead: '異常終了', paused: '一時停止', restarting: '再起動中', deleting: '削除処理中', unknown: '不明'
};

function stateBadge(vm) {
  return element('span', statuses[vm.status] || vm.status, `state ${vm.status}`);
}

function serviceState(status) {
  return status ? statuses[status] || status : '状態不明';
}

function renderVMs(topologies) {
  $('vm-count').textContent = inventory.vms.length;
  if (!inventory.vms.length) {
    const onboarding = element('div', undefined, 'onboarding');
    if (inventory.templates.length) {
      onboarding.append(element('p', 'テンプレートから最初の VM を作成できます。'));
    } else if (inventory.images.length) {
      onboarding.append(element('p', '最初に、インストール ISO とマシンサイズを選んでテンプレートを作成します。'));
    } else {
      onboarding.append(element('p', '最初にインストール ISO を登録してください。'));
    }
    $('vms').replaceChildren(onboarding);
    return;
  }
  const table = element('table');
  const header = table.createTHead().insertRow();
  for (const title of ['VM', 'ネットワーク', '状態', '操作']) {
    const th = element('th', title);
    th.scope = 'col';
    header.append(th);
  }
  const rows = table.createTBody();
  for (const vm of inventory.vms) {
    const row = rows.insertRow();
    identifyDevice(row, vm);
    makeDeviceDraggable(row, vm, canMove);
    const identity = row.insertCell();
    identity.append(element('strong', vm.name), element('div', config(vm), 'meta'));
    if (vm.gpu_enabled) identity.append(element('div', '専用GPUを割り当て', 'meta'));
    if (vm.legacy_container) identity.append(element('div', vm.image_id, 'meta'));
    const topology = topologies.get(vm.topology_id);
    const network = row.insertCell();
    network.className = 'vm-network';
    const connection = vm.legacy_container ? 'NAT（' + (vm.legacy_internet ? '有効' : '無効') + '）' :
      topology || (vm.internet_enabled ? '個別NAT（有効に設定）' : '外部接続なし');
    network.append(element('span', connection), element('div', vm.segment || '', 'meta'));
    const state = stateBadge(vm);
    state.id = 'vm-state-' + vm.id;
    row.insertCell().append(state);
    const actions = element('div', undefined, 'actions');
    const path = `vms/${vm.id}`;
    if (vm.status === 'running') {
      const consoleLink = consoleLinkFor(vm);
      actions.append(consoleLink, action('停止', () => operate(path + '/stop', 'POST', {}, {
        progress: vm.name + ' の Windows の終了を待っています…', vmId: vm.id, onError: () => offerRecovery(vm)
      })));
    }
    if (!stopped.has(vm.status) && vm.status !== 'deleting') {
      const menu = element('details', undefined, 'action-menu');
      const toggle = element('summary', 'その他');
      toggle.setAttribute('aria-label', vm.name + ' のその他の操作');
      menu.append(toggle);
      if (['running', 'paused', 'restarting'].includes(vm.status)) menu.append(action('強制停止', () => {
        menu.open = false;
        forceStop(vm);
      }, {danger: true}));
      menu.append(action('強制停止して削除', () => {
        menu.open = false;
        forceDelete(vm);
      }, {danger: true}));
      actions.append(menu);
    } else if (stopped.has(vm.status)) {
      actions.append(action('起動', () => startDevice(vm, false)),
        action('起動して開く', () => startDevice(vm, true)));
      if (!vm.legacy_container) {
        actions.append(action('接続先を変更', () => openNetwork(vm)), action('GPU設定', () => openGPU(vm)));
        if (!vm.topology_id) actions.append(action('インターネット設定', () => openInternet(vm)));
      }
    }
    if (vm.status === 'deleting') {
      actions.append(action('削除を再試行', () => forceDelete(vm), {danger: true}));
    } else if (stopped.has(vm.status)) {
      actions.append(action('削除', () => operate(path, 'DELETE', {}, {
        confirmation: `「${vm.name}」と仮想ディスクを完全に削除しますか？`,
        progress: vm.name + ' を削除しています…', vmId: vm.id
      }), {danger: true}));
    }
    if (vm.status !== 'deleting') addSessionActions(actions, vm);
    row.insertCell().append(actions);
  }
  const scroll = element('div', undefined, 'scroll');
  scroll.append(table);
  $('vms').replaceChildren(scroll);
}

function renderCards(id, items, detail, edit, remove, emptyText) {
  $(id).replaceChildren(...(items.length ? items.map(item => {
    const card = element('div', undefined, 'card');
    const content = element('div');
    content.append(element('strong', item.name), ...detail(item).map(line => element('div', line, 'meta')));
    const buttons = element('div', undefined, 'actions');
    buttons.append(action('編集', () => edit(item), {disabled: busy}),
      action('削除', () => remove(item), {disabled: busy, danger: true}));
    card.append(content, buttons);
    return card;
  }) : [empty(emptyText)]));
}

function paintSection(id, state, draw) {
  const signature = JSON.stringify(state);
  if (painted.get(id) === signature) return;
  draw();
  painted.set(id, signature);
}

function render() {
  if (!inventory) return;
  const newVM = $('new-vm');
  const newLabel = !inventory.images.length ? '＋ ISO を登録' :
    inventory.templates.length ? '＋ VM を作成' : '＋ テンプレートを作成';
  if (newVM.textContent !== newLabel) newVM.textContent = newLabel;
  newVM.disabled = busy;
  $('new-template').disabled = busy || !inventory.images.length;
  $('new-topology').disabled = busy;
  $('new-endpoint').disabled = busy;
  $('refresh').disabled = busy;
  const imageNames = new Map(inventory.images.map(image => [image.id, image.name]));
  const topologyNames = inventory.topologies.map(topology => [topology.id, topology.name]);
  paintSection('vms', [inventory.vms, topologyNames, !inventory.vms.length &&
    [!!inventory.templates.length, !!inventory.images.length]], () => renderVMs(new Map(topologyNames)));
  paintSection('templates', [inventory.templates, inventory.images], () =>
    renderCards('templates', inventory.templates, item => [imageNames.get(item.image_id) || item.image_id, config(item)], openTemplate,
    item => operate(`templates/${item.id}`, 'DELETE', {}, {
      confirmation: `テンプレート「${item.name}」を削除しますか？`,
      progress: item.name + ' を削除しています…'
    }),
    inventory.images.length ? 'VM を作成するにはテンプレートを追加してください。' :
      '先にインストール ISO を登録してください。'));
  paintSection('images', inventory.images, renderISOs);
  paintSection('endpoints', [inventory.endpoints, topologyNames], () => renderEndpoints(new Map(topologyNames)));
  paintSection('topologies', [inventory.topologies, inventory.vms, inventory.endpoints], renderTopologies);
  paintSection('system-services', inventory.vms.map(vm => [vm.id, vm.name]), () => {
    $('system-section').hidden = !inventory.vms.length;
    $('system-services').replaceChildren(fileTransferServices(inventory.vms));
  });
}

function canMove(item) {
  return !busy && !item.legacy_container && stopped.has(item.status);
}

function resourcePath(item) {
  return `${item.kind ? 'endpoints' : 'vms'}/${item.id}`;
}

function identifyDevice(node, item) {
  node.id = 'device-' + resourcePath(item).replace('/', '-');
  node.tabIndex = -1;
}

function consoleLinkFor(item) {
  const link = element('a', 'コンソールを開く');
  link.href = '/' + resourcePath(item) + '/console/';
  return link;
}

function addSessionActions(actions, item) {
  if (item.status !== 'stopped') actions.append(action('ログ', () => openDeviceLogs(item)));
  actions.append(action('AIエージェントで操作', () => openAgentGuide(item)));
}

function openDeviceLogs(item, starting = false) {
  const dialog = $('startup-dialog');
  const status = $('startup-status');
  const output = $('startup-output');
  const close = $('startup-close');
  const path = resourcePath(item);
  output.replaceChildren();
  const logs = startupLogs(output, '/api/' + path + '/logs', {fresh: starting});
  $('startup-heading').textContent = starting ? '起動ログ' : 'ログ';
  status.textContent = starting ? item.name + ' を起動しています…' : item.name;
  close.disabled = starting;
  dialog.addEventListener('close', logs.stop, {once: true});
  dialog.oncancel = event => { if (close.disabled) event.preventDefault(); };
  close.onclick = () => dialog.close();
  dialog.showModal();
  logs.show();
  return {dialog, status, close, path};
}

async function startDevice(item, open) {
  if (busy) return;
  const {dialog, status, close, path} = openDeviceLogs(item, true);
  let failed = false;
  await operate(path + '/start', 'POST', {}, {
    onSuccess: open ? () => location.assign(consoleLinkFor(item).href) : undefined,
    onError: () => {
      failed = true;
      status.textContent = $('message').textContent;
    }
  });
  close.disabled = false;
  if (!failed && !open) dialog.close();
}

function renderEndpoints(topologies) {
  const cards = (inventory.endpoints || []).map(item => {
    const card = element('div', undefined, 'card');
    identifyDevice(card, item);
    makeDeviceDraggable(card, item, canMove);
    const detail = element('div');
    const kind = {browser: 'Chrome', linux: 'Linux', android: 'Android'}[item.kind];
    const network = item.address ? [topologies.get(item.topology_id), item.segment, item.address].join(' · ') :
      item.internet_enabled ? '個別NAT 有効' : '外部接続なし';
    detail.append(element('strong', item.name), element('div', kind + ' · ' + network, 'meta'), stateBadge(item));
    if (item.gpu_enabled) detail.append(element('div', 'NVIDIA GPUを使用', 'meta'));
    const buttons = element('div', undefined, 'actions');
    const path = resourcePath(item);
    if (item.status === 'running') buttons.append(consoleLinkFor(item));
    if (item.status === 'running' && item.kind === 'android') {
      buttons.append(action('APKをインストール', () => openApkInstaller(item.id, item.name)));
    }
    if (['running', 'paused', 'restarting'].includes(item.status)) {
      buttons.append(action('停止', () => operate(path + '/stop', 'POST', {}, {
        progress: item.name + ' を停止しています…'
      })));
    } else if (stopped.has(item.status)) {
      buttons.append(action('起動', () => startDevice(item, false)), action('起動して開く', () => startDevice(item, true)),
      action('接続先を変更', () => openNetwork(item)), action('削除', () => operate(path, 'DELETE', {}, {
        confirmation: `「${item.name}」とコンテナのデータを完全に削除しますか？`,
        progress: item.name + ' を削除しています…'
      }), {danger: true}));
      if (!item.topology_id) buttons.append(action('インターネット設定', () => openInternet(item)));
      if (item.kind === 'browser') buttons.append(action('GPU設定', () => openGPU(item)));
      buttons.append(action('Compose / Dockerfile', () => openProject(item)));
    }
    addSessionActions(buttons, item);
    card.append(detail, buttons);
    return card;
  });
  $('endpoints').replaceChildren(...(cards.length ? cards : [empty('Chrome、Android、Linuxのコンテナを作成できます。')]));
}

function renderISOs() {
  const items = inventory.images.map(image => {
    const card = element('div', undefined, 'card');
    const content = element('div');
    content.append(element('strong', image.name), element('div',
      image.id + ' · ' + (image.bytes / 1024 ** 3).toFixed(2) + ' GiB', 'meta'));
    const actions = element('div', undefined, 'actions');
    const endpoint = 'images/' + encodeURIComponent(image.id);
    actions.append(action('名前変更', () => dialog('ISO の名前変更', '保存', () => {
      const name = input('表示名', image.name, {maxLength: 80});
      return () => ({name: name.value});
    }, endpoint, 'PUT')), action('削除', () => operate(endpoint, 'DELETE', {}, {
      confirmation: `「${image.name}」のISOファイルをホストから削除しますか？`,
      progress: image.name + ' を削除しています…'
    }), {danger: true}));
    card.append(content, actions);
    return card;
  });
  $('images').replaceChildren(...(items.length ? items : [empty('登録済みのISOはありません。')]));
}

function renderTopologies() {
  $('topologies').replaceChildren(topologyGraph(inventory, {
    get busy() { return busy; },
    button: action, edit: openTopology, dns: openDNS, move: openNetwork, state: stateBadge, serviceState,
    power: (item, running) => operate(`topologies/${item.id}/power`, 'PUT', {running}, {
      progress: item.name + (running ? ' のネットワークを起動しています…' : ' のネットワークを停止しています…')
    }),
    canMove,
    consoleLink: consoleLinkFor,
    attach: (vm, topology_id, segment) => operate(resourcePath(vm) + '/network', 'PUT', {topology_id, segment}, {
      progress: vm.name + ' の接続先を変更しています…', vmId: vm.id
    }),
    remove: removeTopology
  }));
}

function removeTopology(item) {
  const members = [...inventory.vms, ...(inventory.endpoints || [])].filter(vm => vm.topology_id === item.id);
  if (members.length) {
    message($('message'), '先に接続先を変更してください · ' + members.map(vm => vm.name).join('、'));
    $('message').scrollIntoView({block: 'nearest'});
    return;
  }
  operate(`topologies/${item.id}`, 'DELETE', {}, {
    confirmation: `「${item.name}」を削除しますか？`, progress: item.name + ' を削除しています…'
  });
}

function field(label, control) {
  const checkbox = control.type === 'checkbox';
  const wrapper = element('div', undefined, checkbox ? 'field check' : 'field');
  control.id = 'field-' + fields.childElementCount;
  const caption = element('label', label);
  caption.htmlFor = control.id;
  wrapper.append(...(checkbox ? [control, caption] : [caption, control]));
  fields.append(wrapper);
  return control;
}

function input(label, value, attributes = {}) {
  return field(label, Object.assign(element('input'), {required: true, value}, attributes));
}

function select(label, value, options) {
  const control = element('select');
  for (const [id, text] of options) control.add(new Option(text, id));
  control.value = value;
  return field(label, control);
}

function dialog(title, button, build, endpoint, method, next) {
  if (busy) return;
  fields.replaceChildren();
  $('form-title').textContent = title;
  $('submit').textContent = button;
  $('submit').disabled = false;
  editor.classList.toggle('topology-dialog', endpoint.split('/')[0] === 'topologies');
  afterSubmit = next;
  message($('form-error'));
  const data = build();
  submit = () => api(endpoint, method, data());
  editor.showModal();
}

function openTemplate(item, next) {
  dialog(item ? 'テンプレートを編集' : 'テンプレートを追加', '保存', () => {
    const name = input('名前', item?.name || '', {maxLength: 80});
    const choices = inventory.images.map(image => [image.id, image.name]);
    if (item && !choices.some(([id]) => id === item.image_id)) {
      choices.unshift(['', `${item.image_id}（利用不可）`]);
    }
    const image = select('インストール ISO', item && choices.some(([id]) => id === item.image_id) ?
      item.image_id : choices[0]?.[0], choices);
    image.required = true;
    const cpu = input('vCPU', item?.vcpus || 4, {type: 'number', min: 1, max: 64});
    const ram = input('RAM (MiB)', item?.ram_mib || 8192, {type: 'number', min: 2048, max: 262144});
    const disk = input('ディスク (GiB)', item?.disk_gib || 80, {type: 'number', min: 32, max: 4096});
    return () => ({name: name.value, image_id: image.value, vcpus: cpu.valueAsNumber,
      ram_mib: ram.valueAsNumber, disk_gib: disk.valueAsNumber});
  }, item ? `templates/${item.id}` : 'templates', item ? 'PUT' : 'POST', next);
}

function openISOUpload(next) {
  if (busy) return;
  let file, progress;
  dialog('ISO を登録', '登録', () => {
    file = input('ISO ファイル', '', {type: 'file', accept: '.iso'});
    progress = element('progress');
    progress.max = 100;
    progress.hidden = true;
    progress.setAttribute('aria-label', 'ISOのアップロード進捗');
    fields.append(progress);
    return () => ({});
  }, 'images', 'POST', next);
  submit = () => new Promise((resolve, reject) => {
    const selected = file.files[0];
    if (!selected?.size || !/\.iso$/i.test(selected.name)) {
      reject(Error('空でない .iso ファイルを選択してください。'));
      return;
    }
    const request = new XMLHttpRequest();
    request.open('POST', '/api/images/' + encodeURIComponent(selected.name) + '/upload');
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    progress.hidden = false;
    progress.value = 0;
    request.upload.onprogress = event => {
      if (event.lengthComputable) progress.value = event.loaded / event.total * 100;
    };
    request.onload = () => {
      progress.hidden = true;
      if (request.status === 201) resolve();
      else reject(Error(request.response?.error || `ISO登録に失敗しました (HTTP ${request.status})`));
    };
    request.onerror = () => {
      progress.hidden = true;
      reject(Error('接続が切れました。ISOファイルを再送信してください。'));
    };
    request.responseType = 'json';
    request.send(selected);
  });
}

function openTopology(item) {
  const members = item ? [...inventory.vms, ...(inventory.endpoints || [])].filter(vm => vm.topology_id === item.id) : [];
  dialog(item ? 'トポロジーを編集' : 'トポロジーを作成', '保存', () =>
    topologyEditor(item, members, {
      fields, input, button: action, submitButton: $('submit'), isStopped: vm => stopped.has(vm.status)
    }), item ? `topologies/${item.id}` : 'topologies', item ? 'PUT' : 'POST');
}

function openDNS(item) {
  dialog(`${item.name} の DNS 設定`, '保存', () => {
    const enabled = input('DNS を有効にする', '', {type: 'checkbox', required: false, checked: item.dns != null});
    const table = element('div', undefined, 'dns-records');
    const rows = element('div', undefined, 'dns-rows');
    const addresses = element('datalist');
    addresses.id = 'dns-addresses';
    for (const container of inventory.endpoints || []) {
      if (container.topology_id === item.id && container.address) {
        addresses.append(new Option(container.name, container.address));
      }
    }
    function addRecord({name = '', address = ''} = {}) {
      const row = element('div', undefined, 'dns-record');
      const nameField = Object.assign(element('input'), {value: name, required: true, placeholder: 'app.example.test'});
      const addressField = Object.assign(element('input'), {value: address, required: true, placeholder: '10.40.0.14'});
      addressField.setAttribute('list', addresses.id);
      const nameLabel = element('label', 'ドメイン名');
      const addressLabel = element('label', '接続先 IPv4');
      nameLabel.append(nameField);
      addressLabel.append(addressField);
      row.append(nameLabel, addressLabel, action('行を削除', () => row.remove()));
      rows.append(row);
    }
    table.append(element('p', '接続先には同じトポロジーのIPを指定します。コンテナ名から候補を選べます。', 'meta'),
      addresses, rows, action('＋ レコードを追加', () => addRecord()));
    function toggle() {
      table.hidden = !enabled.checked;
      for (const field of rows.querySelectorAll('input')) field.disabled = !enabled.checked;
    }
    enabled.onchange = toggle;
    for (const record of item.dns || []) addRecord(record);
    fields.append(table);
    toggle();
    return () => ({records: enabled.checked ? [...rows.children].map(row => {
      const [name, address] = row.querySelectorAll('input');
      return {name: name.value.trim(), address: address.value.trim()};
    }) : null});
  }, `topologies/${item.id}/dns`, 'PUT');
}

function networkFields(vm, allowDirect = false) {
  const options = [['', '接続なし'], ...inventory.topologies.map(topology => [topology.id, topology.name])];
  const topology = select('トポロジ', vm?.topology_id || '', options);
  const segment = select('セグメント', '', []);
  const nat = allowDirect ? natField(false) : null;
  function populate(value) {
    segment.replaceChildren();
    const target = inventory.topologies.find(item => item.id === topology.value);
    segment.closest('.field').hidden = !target;
    if (nat) nat.closest('.nat-setting').hidden = !!target;
    for (const cidr of target?.segments || []) segment.add(new Option(cidr, cidr));
    if (value) segment.value = value;
  }
  topology.onchange = () => populate();
  populate(vm?.segment);
  return () => ({
    topology_id: topology.value || null, segment: segment.value || null,
    ...(nat && {internet_enabled: !topology.value && nat.checked})
  });
}

function openVM() {
  dialog('VM を作成', '作成', () => {
    const name = input('VM 名', '', {maxLength: 80});
    const templates = inventory.templates.map(item => [item.id, `${item.name}（${config(item)}）`]);
    const template = select('テンプレート', templates[0][0], templates);
    const network = networkFields(undefined, true);
    const gpu = gpuField(false, false);
    const guide = action('AIエージェントで操作', () => openAgentGuide({
      name: name.value, templateId: template.value, network: network()
    }));
    guide.classList.add('agent-guide-entry');
    fields.append(guide);
    return () => ({name: name.value, template_id: template.value, gpu_enabled: gpu.checked, ...network()});
  }, 'vms', 'POST');
}

function openEndpoint() {
  dialog('コンテナを作成', '作成', () => {
    const name = input('コンテナ名', '', {maxLength: 80});
    const kind = select('種類', 'browser', [['browser', 'Chrome'], ['android', 'Android'], ['linux', 'Linux']]);
    const network = networkFields(undefined, true);
    const gpu = gpuField(true, false);
    const updateGPU = () => { gpu.closest('.field').hidden = kind.value !== 'browser'; };
    kind.addEventListener('change', updateGPU);
    updateGPU();
    const guide = action('AIエージェントで操作', () => openAgentGuide({
      name: name.value, kind: kind.value, network: network()
    }));
    guide.classList.add('agent-guide-entry');
    fields.append(guide);
    return () => ({name: name.value, kind: kind.value, gpu_enabled: kind.value === 'browser' && gpu.checked, ...network()});
  }, 'endpoints', 'POST');
}

function natField(enabled) {
  const checkbox = field('インターネット接続を有効にする（個別NAT）',
    Object.assign(element('input'), {type: 'checkbox', checked: enabled}));
  const description = element('p', 'トポロジーに接続していないときの外部通信を許可します。', 'meta');
  const group = element('div', undefined, 'field nat-setting');
  checkbox.closest('.field').before(group);
  group.append(checkbox.closest('.field'), description);
  return checkbox;
}

function openInternet(vm) {
  dialog(`${vm.name} のインターネット設定`, '保存', () => {
    const nat = natField(!!vm.internet_enabled);
    return () => ({enabled: nat.checked});
  }, resourcePath(vm) + '/internet', 'PUT');
}

function gpuField(browser, enabled) {
  return field(browser ? 'NVIDIA GPUを使用する' : 'ホストの専用GPUを割り当てる',
    Object.assign(element('input'), {type: 'checkbox', checked: enabled}));
}

function openGPU(item) {
  dialog(`${item.name} のGPU設定`, '保存', () => {
    const browser = item.kind === 'browser';
    const gpu = gpuField(browser, !!item.gpu_enabled);
    fields.append(element('p', browser ? '次の起動からホスト側で設定した NVIDIA GPU を使います。' :
      'ホスト管理者が VFIO に割り当てた専用GPUを次の起動から使います。Windows には対応するGPUドライバーが必要です。', 'meta'));
    return () => ({enabled: gpu.checked});
  }, resourcePath(item) + '/gpu', 'PUT');
}

async function openProject(item) {
  const endpoint = resourcePath(item) + '/project';
  try {
    const project = await api(endpoint, 'POST');
    dialog(`${item.name} の Compose / Dockerfile`, 'ビルドして適用', () => {
      fields.append(element('p', 'ホストで下のファイルを編集します。通常の起動・停止ではコンテナのデータを保持します。'));
      for (const [label, path] of [['Compose', project.compose], ['Dockerfile', project.dockerfile]]) {
        fields.append(element('strong', label), element('code', path, 'meta'));
      }
      fields.append(element('p', '適用するとコンテナを作り直します。ホームとChromeプロファイルは残り、Linuxのホーム外に直接加えた変更は置き換わります。', 'meta'));
      return () => ({});
    }, endpoint + '/apply', 'POST');
  } catch (error) {
    message($('message'), error.message);
  }
}

function openNetwork(vm) {
  dialog(`${vm.name} の接続先`, '保存', () => networkFields(vm), resourcePath(vm) + '/network', 'PUT');
}

function beginVMCreation() {
  if (!inventory.images.length) openISOUpload(() => { if (inventory.images.length) beginVMCreation(); });
  else if (inventory.templates.length) openVM();
  else openTemplate(undefined, () => { if (inventory.templates.length) openVM(); });
}

$('new-vm').onclick = beginVMCreation;
$('new-iso').onclick = () => openISOUpload();
$('new-template').onclick = () => openTemplate();
$('new-topology').onclick = () => openTopology();
$('new-endpoint').onclick = openEndpoint;
$('agent-start').onclick = () => openAgentGuide();
$('refresh').onclick = refresh;
$('cancel').onclick = () => editor.close();
editor.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
$('editor-form').onsubmit = async event => {
  event.preventDefault();
  if (busy || $('submit').disabled) return;
  setBusy(true);
  fields.inert = true;
  $('submit').disabled = $('cancel').disabled = true;
  message($('form-error'));
  let saved = false;
  try {
    await submit();
    saved = true;
    editor.close();
    await refresh({paint: false});
  } catch (error) {
    message($('form-error'), error.message);
  } finally {
    setBusy(false);
    fields.inert = false;
    $('submit').disabled = $('cancel').disabled = false;
    if (saved) {
      render();
      afterSubmit?.();
    }
  }
};
for (const id of ['new-vm', 'new-template', 'new-topology', 'new-endpoint']) $(id).disabled = true;
refresh();
