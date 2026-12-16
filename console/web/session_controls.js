import {openAgentGuide} from './agent_guide.js';
import {startupLogs} from './startup_logs.js';

const match = location.pathname.match(/^\/(vms|endpoints)\/([0-9a-f]{12})\/console\/$/);
export const sessionAPI = match ? '/api/' + match[1] + '/' + match[2] : undefined;
export let sessionTarget;

const toolbar = document.querySelector('[data-session-controls]');
if (toolbar) {
  const status = document.querySelector('#status');
  const name = document.querySelector('[data-session-name]');
  const manager = document.createElement('a');
  manager.href = match ? '/vms/#device-' + match[1] + '-' + match[2] : '/vms/';
  manager.textContent = 'VM・コンテナ管理';
  toolbar.append(manager);

  function button(label, action) {
    const control = document.createElement('button');
    control.type = 'button';
    control.textContent = label;
    control.onclick = async () => {
      try {
        await action();
      } catch (error) {
        status.textContent = error.message;
      }
    };
    toolbar.append(control);
    return control;
  }

  button('再接続', () => location.reload());
  if (document.fullscreenEnabled) {
    const full = button('全画面', () =>
      document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen());
    document.addEventListener('fullscreenchange', () => {
      full.textContent = document.fullscreenElement ? '全画面を終了' : '全画面';
    });
  }

  if (sessionAPI) {
    sessionTarget = fetch(sessionAPI + '/session').then(async response => {
      if (!response.ok) throw Error('端末情報を読み込めません');
      const item = await response.json();
      name.textContent = item.name;
      document.title = item.name + ' · ' + document.title;
      return item;
    }).catch(() => undefined);

    button('ログ', () => {
      const dialog = document.createElement('dialog');
      dialog.id = 'startup-dialog';
      dialog.setAttribute('aria-label', 'ログ');
      const heading = document.createElement('h2');
      heading.textContent = 'ログ';
      const output = document.createElement('div');
      const form = document.createElement('form');
      form.method = 'dialog';
      const close = document.createElement('button');
      close.textContent = '閉じる';
      form.append(close);
      dialog.append(heading, output, form);
      document.body.append(dialog);
      const logs = startupLogs(output, sessionAPI + '/logs');
      dialog.addEventListener('close', () => {
        logs.stop();
        dialog.remove();
      }, {once: true});
      dialog.showModal();
      logs.show();
    });
    button('AIエージェントで操作', async () => {
      const item = await sessionTarget;
      if (!item) throw Error('端末情報を読み込めません');
      await openAgentGuide(item);
    });
  }
}
