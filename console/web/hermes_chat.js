// Chat and calls run in the official Webapp. Only the user's VM approval
// belongs in the local console, on the private connection that owns the draft.
import {connectHermes, get, showReview} from './hermes_ui.js';
import {threadId} from './hermes_history.js';
import {clearVmDraft, reviewVmEvent} from './hermes_vm.js';

function openProposal(id) {
  history.replaceState(null, '', location.pathname);
  get('thread').hidden = false;
  get('embed').hidden = true;
  showReview();
  const status = get('messages');
  status.textContent = '作成案を読み込んでいます…';
  const socket = connectHermes('chat');
  const session = {socket};
  let finished = false;
  socket.onmessage = ({data}) => {
    const event = JSON.parse(data);
    switch (event.type) {
    case 'ready':
      socket.send(JSON.stringify({type: 'review', id: '1', draft_id: id, thread_id: threadId}));
      break;
    case 'result':
    case 'notice':
    case 'decision_error':
      reviewVmEvent(session, event, get('chat-review'));
      if (event.content) status.textContent = event.content;
      if (event.type === 'notice') {
        finished = true;
        socket.close();
      }
      break;
    case 'error':
      finished = true;
      status.textContent = event.message;
      socket.close();
      break;
    }
  };
  socket.onclose = () => {
    if (session.confirmation) {
      session.confirmation.reject(Error('接続が切れました。'));
      status.textContent = '作成結果を確認できません。VM 一覧を確認してください。';
      window.dispatchEvent(new Event('hermes:refresh'));
    } else if (!finished) {
      status.textContent = '接続が切れました。Hermes Web アプリで作成案を再度依頼してください。';
    }
    clearVmDraft();
    const resume = () => {
      get('thread').hidden = true;
      get('embed').hidden = false;
    };
    if (get('panel').hidden) resume();
    else window.addEventListener('hermes:close', resume, {once: true});
  };
  window.addEventListener('pagehide', () => socket.close(), {once: true});
}

const proposal = location.hash.match(/^#hermes-review-([a-f0-9]{32})$/);
if (proposal) openProposal(proposal[1]);
