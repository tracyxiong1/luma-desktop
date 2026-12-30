import { t } from './i18n.js';
// A spectator never opens an RFB socket. Only a consenting, connected
// owner can publish a short-lived preview of the remote canvas.
import { Annotations } from '/annotations.js';

const element = id => document.getElementById(id);
function message(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function targetLabel(foreground) {
  if (!foreground?.id) return t('桌面');
  const app = foreground.desktop?.replace(/^org\.luma\./, '').replace(/\.desktop$/, '');
  return (app || t('窗口')) + ' #' + foreground.id;
}

export class Collaboration {
  viewer = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
  supported = false;
  mode = null;
  sharing = false;
  delegated = false;
  pending = null;
  request = null;
  notice = '';
  serial = 0;

  constructor(client, setState, handoff) {
    this.client = client;
    this.setState = setState;
    this.handoff = handoff;
    this.frame = element('shared-frame');
    this.stage = element('shared-view');
    this.ink = new Annotations(this.viewer, this.frame);
    this.owner = element('owner-panel');
    this.join = element('join-actions');
    for (const [id, action] of Object.entries({
      'request-watch': 'watch', 'request-control': 'control', 'withdraw-request': 'withdraw',
      'allow-request': 'allow', 'decline-request': 'decline', 'stop-sharing': 'stop',
      'stop-watching': 'stop', 'reclaim-control': 'reclaim', 'return-control': 'return',
      'assist-request': 'assist', 'finish-help': 'finish', 'cancel-help': 'cancel_help',
    })) {
      element(id).addEventListener('click', event => {
        if (!event.isTrusted || !this.mode || event.currentTarget.hidden || this.deciding) return;
        this.notice = '';
        void this.exchange(action);
      });
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) this.clearFrame();
      else if (this.mode && !this.deciding) void this.exchange();
    });
  }

  sync(state, lease) {
    if (state === 'resizing') this.ink.reset();
    const mode = !this.supported ? null : ['connected', 'resizing'].includes(state) ? 'owner' :
      ['busy', 'available', 'watching'].includes(state) ? 'peer' : null;
    if (mode === this.mode && (mode !== 'owner' || this.lease === lease)) return;
    this.serial++;
    clearTimeout(this.timer);
    this.abort?.abort();
    this.mode = mode;
    this.lease = mode === 'owner' ? lease : null;
    this.deciding = this.sharing = false;
    if ((mode === 'peer' && state !== 'available') || state === 'disconnected') this.delegated = false;
    this.request = this.pending = this.stream = this.published = this.copy = null;
    this.assistance = null;
    element('assistance-tools').hidden = element('assist-request').hidden = true;
    this.notice = '';
    this.join.hidden = this.owner.hidden = this.stage.hidden = element('shared-tools').hidden = true;
    element('status').removeAttribute('title');
    this.clearFrame();
    if (mode) this.timer = setTimeout(() => this.exchange(), 0);
  }

  clearFrame() {
    this.ink.reset();
    clearTimeout(this.expiry);
    this.received = null;
    this.frame.hidden = true;
    this.frame.removeAttribute('src');
    element('shared-status').hidden = false;
  }

  preview() {
    const client = this.client();
    if (!this.sharing || !client?.inputConnected() || document.hidden || !client._canvas.width) return null;
    const source = client._canvas;
    const video = source.parentElement.querySelector('video');
    const ratio = Math.min(1, 1280 / source.width, 900 / source.height);
    const copy = this.copy ??= document.createElement('canvas');
    const width = Math.round(source.width * ratio);
    const height = Math.round(source.height * ratio);
    if (copy.width !== width) copy.width = width;
    if (copy.height !== height) copy.height = height;
    const current = video?.style.opacity === '1' && video.readyState >= 2 ? video : source;
    copy.getContext('2d', {alpha: false}).drawImage(current, 0, 0, width, height);
    for (const quality of [.75, .42, .2]) {
      const image = copy.toDataURL('image/jpeg', quality).split(',')[1];
      if (image?.length <= 350000) {
        const payload = image === this.published?.image ? {refresh: this.published.key} : {image};
        return {...payload, stream: this.stream, configuration: Number(client.outputConfigurationId)};
      }
    }
    return null;
  }

  async exchange(action = 'status') {
    if (!this.mode) return;
    const serial = ++this.serial;
    clearTimeout(this.timer);
    this.abort?.abort();
    this.abort = new AbortController();
    this.deciding = action !== 'status';
    try {
      const preview = !this.deciding && this.preview();
      const start = performance.now();
      const response = await fetch('/collaboration', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({viewer: this.viewer, lease: this.lease, request: this.request,
          touchpad: this.mode === 'owner' && element('touchpad').checked,
          ticket: this.ticket, event: this.assistance?.event,
          hidden: document.hidden, received: this.received, action: preview ? 'frame' : action, ...preview}),
        signal: AbortSignal.any([this.abort.signal, AbortSignal.timeout(3500)]),
      });
      if (serial !== this.serial) return;
      if (response.status === 403 && this.mode === 'peer') {
        this.setState('unauthorized', t('当前入口已失效，请使用会话目录中最新的连接链接。'));
        return;
      }
      if (!response.ok) throw new Error('session unavailable');
      const result = await response.json();
      if (serial !== this.serial) return;
      if (this.mode === 'owner') {
        if (preview) this.published = result.published ?
          {key: result.published, image: preview.image ?? this.published?.image} : null;
        this.renderOwner(result);
      } else {
        if (result.frame) result.age_ms += performance.now() - start;
        this.renderPeer(result, action);
      }
    } catch {
      if (serial !== this.serial) return;
      this.clearFrame();
      if (this.mode === 'peer') {
        message(element('join-context'), t('正在重试。若网关已重启，请用会话目录中的最新链接。'));
        this.join.hidden = false;
      }
    } finally {
      if (serial === this.serial) {
        this.deciding = false;
        const delay = this.sharing || !this.stage.hidden ? 700 : this.mode === 'owner' ? 1400 : 900;
        this.timer = setTimeout(() => this.exchange(), delay);
      }
    }
  }

  renderOwner(result) {
    const client = this.client();
    if (element('touchpad').checked) client?.pad.syncLock(result);
    if (result.board && !document.hidden && client?.inputConnected() &&
        Number(client.outputConfigurationId) === result.configuration) {
      this.ink.attach(result.board, client.previewContent, this.lease);
    } else this.ink.reset();
    if (result.role === 'yielding') return this.handoff();
    if ((result.role === 'paused' && !result.locked) || result.role === 'waiting') return;
    const focused = document.activeElement;
    const inPanel = this.owner.contains(focused) || element('shared-tools').contains(focused);
    this.assistance = result.assistance;
    const assisting = this.assistance?.stage === 'assisting';
    element('assistance-tools').hidden = !assisting;
    if (assisting) this.ticket = null;
    this.sharing = result.sharing === true && !this.assistance;
    this.delegated = result.delegated === true;
    this.stream = result.stream;
    if (result.request && result.request !== this.request) element('quality-panel').hidePopover?.();
    this.request = result.request;
    this.owner.hidden = !this.request;
    this.owner.dataset.number = result.number ?? '';
    this.owner.dataset.mode = result.mode ?? '';
    element('shared-tools').hidden = !this.sharing;
    element('allow-request').hidden = element('decline-request').hidden = !this.request;
    element('return-control').hidden = !this.delegated;
    element('stop-sharing').hidden = !this.sharing || this.delegated;
    if (this.sharing) {
      const text = (this.delegated ? t('原窗口可观看并收回控制') : t('正在共享桌面画面')) + ' · ' + targetLabel(result.foreground);
      element('shared-tools').title = element('status').title = text;
      message(element('shared-target'), targetLabel(result.foreground));
    } else {
      element('status').removeAttribute('title');
      this.published = this.copy = null;
    }
    if (this.request) {
      const take = result.mode === 'control';
      message(element('allow-request'), take ? t('同意交接') : t('允许观看'));
      message(element('request-title'), take ? t('请求接手桌面') : t('请求观看桌面'));
      message(element('request-number'), result.number);
      message(element('request-info'), take ?
        t('请先核对编号。对方将控制桌面，你可以观看并随时收回控制。') :
        t('请先核对编号。对方可观看和标注画面，不能操作桌面或收听声音。'));
    }
    if (inPanel && !focused.getClientRects().length && this.client()?.inputConnected()) this.client().focus();
  }

  renderPeer(result, action) {
    const focused = document.activeElement;
    const watching = result.role === 'watching';
    const ready = result.role === 'available';
    const paused = result.role === 'paused';
    const blocked = result.role === 'blocked';
    const state = watching ? 'watching' : ready ? 'available' : blocked ? 'blocked' : 'busy';
    this.assistance = result.assistance;
    element('assist-request').hidden = !this.assistance;
    let detail = t('另一个窗口正在操作');
    if (ready) {
      this.delegated = result.delegated === true;
      detail = result.reserved ? t('可以接手桌面了') : t('桌面已空闲');
      message(element('handoff-context'), this.delegated ? t('接手后，原窗口仍可观看并随时收回控制。') : '');
    } else if (watching) detail = result.frame ? targetLabel(result.foreground) : t('等待画面');
    else if (blocked) detail = t('远端输入暂不可用，请检查会话状态。');
    else if (result.offering) detail = t('正在等对方接手，最多保留 20 秒。');
    else if (result.reserved) detail = t('正在交接控制权…');
    else if (paused) detail = result.locked ? t('桌面已锁定，共享已停止。') : t('正在等待桌面画面…');
    else if (result.pending) detail = t('正在等待对方同意');
    if (document.body.dataset.state !== state) this.setState(state, detail);
    else message(element('connection-detail'), detail);
    this.stage.hidden = !watching;
    this.join.hidden = ready || blocked;
    if (!watching || !result.frame || result.age_ms >= 3000 || document.hidden ||
        (!result.image && result.frame !== this.received)) this.clearFrame();
    else {
      if (result.image) this.frame.src = 'data:image/jpeg;base64,' + result.image;
      this.received = result.frame;
      this.frame.hidden = false;
      this.ink.attach(result.board, this.stage);
      element('shared-status').hidden = true;
      clearTimeout(this.expiry);
      this.expiry = setTimeout(() => this.clearFrame(), Math.max(0, 3000 - result.age_ms));
    }
    const pending = result.pending;
    this.join.dataset.number = result.number ?? '';
    // A new connection cannot complete while an offer is outstanding.
    // Keep the one action which can change that state in the foreground.
    if (state === 'busy') {
      element('reconnect').hidden = Boolean(result.reserved || pending || this.assistance);
      message(element('status'), result.reserved ? t('交接中') : pending ? t('等待同意') :
        result.locked ? t('已锁定') : t('已占用'));
    }
    if (this.pending && !pending && !ready && !result.reserved && action !== 'withdraw' &&
        (!watching || this.pending === 'control')) this.notice = t('请求未获同意或已过期。');
    this.pending = pending;
    const canAsk = !ready && !paused && !blocked && !pending && !result.reserved && !result.occupied && !result.reclaim;
    element('request-watch').hidden = !canAsk || watching;
    element('request-control').hidden = !canAsk;
    element('withdraw-request').hidden = !pending;
    element('stop-watching').hidden = !watching || Boolean(pending) || result.reclaim;
    element('reclaim-control').hidden = !result.reclaim;
    message(element('reclaim-control'), result.offering ? t('取消交接') : t('收回控制'));
    let context = canAsk && !watching ? t('观看时可标注。接手后，对方可随时收回控制。') : '';
    if (pending) context = watching ? t('等待同意 · {number}', {number: result.number})
      : t('请求编号 {number}', {number: result.number});
    else if (result.occupied) context = t('对方正在与另一个窗口协作。');
    if (this.assistance) {
      const {reason, task, window} = this.assistance;
      const purpose = {login: t('登录'), decision: t('做出选择'), approval: t('批准操作'), other: t('处理问题')}[reason];
      context = t('Agent 请求你{purpose}{target}。任务说明「{task}」。接手后 Agent 无法观看，请核实内容后操作。', {
        purpose, target: window ? t(' · 窗口 #{window}', {window}) : '', task,
      });
    }
    message(element('join-context'), this.assistance ? context : this.notice || context);
    if ((this.join.contains(focused) || focused === element('reconnect')) && !focused.getClientRects().length) {
      const next = this.join.querySelector('button:not([hidden])');
      (this.join.hidden || !next ? element('reconnect') : next).focus({ preventScroll: true });
    }
  }

  leave() {
    if (this.mode !== 'peer') return;
    void fetch('/collaboration', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({viewer: this.viewer, action: 'stop'}), keepalive: true}).catch(() => {});
  }
}
