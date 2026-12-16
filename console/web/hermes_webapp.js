import {threadId} from './hermes_history.js';
import {hermesURL, selection} from './hermes_target.js';

// The gateway stores sessions under this browser's private profile.
const key = 'windows-console.hermes.profile';
let temporaryProfile;
function profileId() {
  try {
    const saved = localStorage.getItem(key);
    if (/^[a-f0-9]{32}$/.test(saved)) return saved;
    const id = crypto.randomUUID().replaceAll('-', '');
    localStorage.setItem(key, id);
    return id;
  } catch {
    return temporaryProfile ??= crypto.randomUUID().replaceAll('-', '');
  }
}

export async function requestWebapp(instance, preload = false) {
  const headers = {'Content-Type': 'application/json'};
  if (instance) headers['X-Hermes-Instance'] = instance;
  // A background tab may prepare its own document, but must not switch the
  // device being used by an active conversation in another console.
  const body = {profile_id: profileId(), thread_id: threadId};
  if (preload) headers['X-Hermes-Preload'] = '1';
  else Object.assign(body, selection());
  const response = await fetch(preload ? '/api/hermes/webapp' : hermesURL('webapp'), {
    method: 'POST', headers, redirect: 'error',
    body: JSON.stringify(body)
  });
  if (instance && response.status === 204) return null;
  const result = await response.json();
  const launchURL = /^http:\/\/hermes-[a-f0-9]{32}\.localhost(?::\d+)?\/webapp\/launch#ticket=[A-Za-z0-9_-]{43}$/;
  if (!response.ok && typeof result.error === 'string') throw Error(result.error);
  if (!response.ok || typeof result.url !== 'string' || !launchURL.test(result.url) ||
      new URL(result.url).port !== location.port) throw Error('Hermes Web アプリを起動できませんでした。');
  return {url: new URL(result.url), instance: response.headers.get('X-Hermes-Instance')};
}

async function launch(button) {
  const inWidget = button.closest('#hermes-widget');
  const error = document.getElementById(inWidget ? 'hermes-webapp-error' : 'hermes-webapp-open-error');
  function report(message) {
    error.textContent = message;
    error.hidden = false;
    if (inWidget) window.dispatchEvent(new Event('hermes:launch-error'));
  }
  error.hidden = true;
  // Reserve the tab during user activation, before requesting a single-use URL.
  const tab = window.open('', '_blank');
  if (!tab) {
    report('ポップアップを許可してからもう一度開いてください。');
    return;
  }
  tab.opener = null;
  const page = tab.document;
  page.documentElement.lang = 'ja';
  page.title = 'Hermes Web アプリ';
  const style = page.createElement('link');
  style.rel = 'stylesheet';
  style.href = new URL('/ui/hermes.css', location.origin);
  page.head.append(style);
  page.body.className = 'hermes-webapp-page';
  page.body.setAttribute('role', 'status');
  page.body.textContent = 'Hermes Web アプリを起動しています…';
  button.disabled = true;
  try {
    const {url} = await requestWebapp();
    if (!tab.closed && tab.document === page) tab.location.replace(url.href);
  } catch (reason) {
    const message = reason.message || 'Hermes Web アプリを起動できませんでした。';
    page.body.textContent = message;
    report(message);
  } finally {
    button.disabled = false;
  }
}

// The floating button is mounted asynchronously in each console.
document.addEventListener('click', event => {
  const button = event.target.closest('[data-hermes-webapp]');
  if (button && !button.disabled) void launch(button);
});
for (const button of document.querySelectorAll('[data-hermes-webapp]')) button.disabled = false;
