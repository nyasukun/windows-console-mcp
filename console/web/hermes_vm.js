import {config} from './vm_config.js';
import {widget} from './hermes_ui.js';

const form = widget.querySelector('#hermes-vm-draft');
const fields = form.querySelector('fieldset');
const name = document.getElementById('hermes-vm-name');
const template = document.getElementById('hermes-vm-template');
const resources = document.getElementById('hermes-vm-resources');
const username = document.getElementById('hermes-vm-username');
const error = document.getElementById('hermes-vm-error');
const create = document.getElementById('hermes-vm-create');
const dismiss = document.getElementById('hermes-vm-dismiss');
let current;

// Keep the review fields out of the management editor's DOM until requested.
form.remove();

export function clearVmDraft() {
  const previous = current;
  current = undefined;
  form.hidden = true;
  form.remove();
  form.reset();
  template.replaceChildren();
  error.textContent = '';
  error.hidden = true;
  fields.disabled = false;
  create.disabled = false;
  create.textContent = 'VM を作成';
  previous?.session.onReviewChange?.();
}

// Only the console can confirm a Webapp proposal on the review socket.
export function reviewVmEvent(session, event, slot) {
  const confirmation = session.confirmation;
  if (confirmation && confirmation.draftId === event.draft_id) {
    if (event.type === 'decision_error') {
      confirmation.reject(Object.assign(Error(event.message), {status: event.status}));
    } else if (event.vm) {
      confirmation.resolve(event.vm);
    }
    session.confirmation = undefined;
  }
  const draft = event.draft;
  if (!draft) return;
  clearVmDraft();
  slot.append(form);
  current = {templates: draft.templates, session, draftId: event.draft_id};
  name.value = draft.name;
  username.value = draft.username || '';
  document.getElementById('hermes-vm-network').textContent = draft.network_label;
  for (const item of draft.templates) template.add(new Option(item.name, item.id));
  template.value = draft.template_id;
  template.onchange();
  form.hidden = false;
  session.onReviewChange?.();
}

template.onchange = () => {
  const selected = current.templates[template.selectedIndex];
  resources.textContent = selected ? config(selected) : 'テンプレートを選択してください。';
};

function decide({session, draftId}, decision) {
  if (session.closing || session.socket.readyState !== WebSocket.OPEN) return;
  session.socket.send(JSON.stringify({type: 'decision', draft_id: draftId, ...decision}));
  if (decision.status === 'create') {
    return new Promise((resolve, reject) => {
      session.confirmation = {draftId, resolve, reject};
      session.onReviewChange?.();
    });
  }
}

dismiss.onclick = () => {
  if (!current || fields.disabled) return;
  decide(current, {status: current.uncertain ? 'unknown' : 'dismissed'});
  clearVmDraft();
};

// Editing the proposal must not implicitly activate the create button.
form.onkeydown = event => {
  if (event.key === 'Enter' && event.target instanceof HTMLInputElement && !event.isComposing) {
    event.preventDefault();
  }
};

form.onsubmit = async event => {
  event.preventDefault();
  if (!current || fields.disabled || create.disabled || event.submitter !== create) return;
  const proposal = current;
  const selected = proposal.templates.find(item => item.id === template.value);
  const vmName = name.value.trim();
  const user = username.value.trim();
  if (!vmName || !selected) {
    error.textContent = vmName ? 'テンプレートを選択してください。' : 'VM 名を入力してください。';
    error.hidden = false;
    return;
  }
  const data = {status: 'create', name: vmName, template_id: selected.id};
  if (selected.revision) data.template_revision = selected.revision;
  if (user) data.username = user;
  fields.disabled = true;
  create.textContent = '作成中…';
  error.hidden = true;
  try {
    const vm = await decide(proposal, data);
    if (!vm?.id) throw Error('作成結果を確認できません。VM 一覧を確認してください。');
  } catch (reason) {
    if (proposal !== current) return;
    fields.disabled = false;
    create.textContent = 'VM を作成';
    if (reason.status === 409) {
      error.textContent = reason.message;
    } else {
      // Creation may have completed even if the call disconnected.
      proposal.uncertain = true;
      create.disabled = true;
      error.textContent = '作成結果を確認できません。重複を防ぐため、VM 一覧を確認してください。';
      window.dispatchEvent(new Event('hermes:refresh'));
    }
    error.hidden = false;
    proposal.session.onReviewChange?.();
    return;
  }
  window.dispatchEvent(new Event('hermes:refresh'));
  if (proposal !== current) return;
  clearVmDraft();
};
