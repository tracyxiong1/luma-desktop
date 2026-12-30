import { t } from './i18n.js';

// Serialize cookie changes across tabs, including two first visits from the
// same private link before either tab has received its browser cookie.
export function loginRequest(path, options) {
  const send = () => fetch(path, options);
  return navigator.locks ? navigator.locks.request('luma.viewer.login', {signal: options.signal}, send) : send();
}

// A login spans the tabs of one browser. Only the gateway can revoke it;
// notifications carry a public identifier, never the HttpOnly credential.
export function browserLogout(stop, signedOut) {
  const button = document.querySelector('#logout');
  const dialog = document.querySelector('#logout-panel');
  const confirm = document.querySelector('#logout-confirm');
  const cancel = document.querySelector('#logout-cancel');
  const error = document.querySelector('#logout-error');
  const toolbar = document.querySelector('.actions');
  const key = 'luma.viewer.logout';
  let login, password, channel;

  function finish(id) {
    if (!id || id !== login) return;
    login = null;
    dialog.close();
    button.hidden = true;
    stop();
    signedOut(password);
  }

  // A frozen history entry or a pending /session reply can miss the live event.
  function checkLogout() {
    try { return login && localStorage.getItem(key) === login; }
    catch { return false; }
  }
  window.addEventListener('storage', event => {
    if (event.key === key) finish(event.newValue);
  });
  function subscribe() {
    if (window.BroadcastChannel) {
      channel = new BroadcastChannel(key);
      channel.onmessage = event => finish(event.data);
    }
  }
  subscribe();
  window.addEventListener('pagehide', () => {
    channel?.close();
    channel = null;
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    subscribe();
    if (checkLogout()) finish(login);
  });

  button.addEventListener('click', () => {
    error.textContent = '';
    confirm.textContent = t('退出登录');
    dialog.showModal();
  });
  dialog.addEventListener('cancel', event => {
    if (confirm.disabled) event.preventDefault();
  });
  cancel.addEventListener('click', () => dialog.close());
  confirm.addEventListener('click', async () => {
    const id = login;
    if (!id || confirm.disabled) return;
    confirm.disabled = cancel.disabled = true;
    confirm.textContent = t('正在退出…');
    error.textContent = '';
    stop();
    let success = false, changed = false;
    try {
      const response = await loginRequest('/logout', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({login_id: id}), signal: AbortSignal.timeout(5000), keepalive: true});
      changed = response.status === 409;
      success = response.ok && (await response.json()).authenticated === false;
    } catch { /* A lost response is not confirmation. The request is safe to repeat. */ }
    confirm.disabled = cancel.disabled = false;
    if (!success) {
      if (login !== id) return;
      error.textContent = changed ? t('登录状态已改变。请刷新页面后重新退出。') :
        t('已断开，无法确认退出。请检查网络后重试。');
      confirm.textContent = t('重试退出');
      confirm.focus();
      return;
    }
    try { localStorage.setItem(key, id); } catch { /* Storage may be disabled. */ }
    channel?.postMessage(id);
    finish(id);
  });

  return {
    accept(session) {
      if (session.authenticated === false && login) {
        password = session.password_login;
        finish(login);
        return false;
      }
      login = session.login_id;
      password = session.password_login;
      button.hidden = !login;
      if (!checkLogout()) return true;
      finish(login);
      return false;
    },
    place(state) {
      // The entry and spectator views hide the whole tools row.
      const target = state === 'watching' ? document.querySelector('#join-actions .collaboration-actions') :
        ['busy', 'available', 'disconnected', 'failed', 'lost', 'blocked'].includes(state)
          ? document.querySelector('.session-actions') : toolbar;
      if (target.contains(button)) return;
      if (target === toolbar) document.querySelector('#more-options').before(button);
      else target.append(button);
    },
  };
}
