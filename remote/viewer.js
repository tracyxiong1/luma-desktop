import RFB from '/novnc/core/rfb.js';
import { encodings } from '/novnc/core/encodings.js';
import { releaseCapture } from '/novnc/core/util/events.js';

// noVNC 1.3 has no public encoding-order option. Keep this small adapter pinned
// and tested: never negotiate Tight/JPEG for the static lossless reference.
class ClearRFB extends RFB {
  _updateScale() {
    const native = 1 / (this.framebufferScale || 1);
    if (this._scaleViewport) {
      const size = this._screenSize();
      this._display.autoscale(size.w, size.h);
      this._display.scale = Math.min(native, this._display.scale);
    } else {
      this._display.scale = native;
    }
    this._fixScrollbars();
  }
  releaseInput() {
    this._keyboard._allKeysUp();
    if (this._mouseMoveTimer !== null) clearTimeout(this._mouseMoveTimer);
    this._mouseMoveTimer = null;
    this._mouseButtonMask = 0;
    if (Number.isFinite(this._mousePos.x)) this._sendMouse(this._mousePos.x, this._mousePos.y, 0);
    releaseCapture();
  }
  _sendEncodings() {
    RFB.messages.clientEncodings(this._sock, [
      encodings.encodingCopyRect, encodings.encodingHextile, encodings.encodingRRE,
      encodings.encodingRaw, encodings.pseudoEncodingDesktopSize,
      encodings.pseudoEncodingLastRect, encodings.pseudoEncodingQEMUExtendedKeyEvent,
      encodings.pseudoEncodingCursor, encodings.pseudoEncodingDesktopName,
    ]);
  }
}

const status = document.querySelector('#status');
const reconnect = document.querySelector('#reconnect');
const disconnect = document.querySelector('#disconnect');
const ime = document.querySelector('#ime');
const fit = document.querySelector('#fit');
const resizeDesktop = document.querySelector('#resize');
const desktop = document.querySelector('#desktop');
let rfb = null;
let lease = null;
let connected = false;
let imeEnabled = false;
let connectGeneration = 0;
let outputGeneration = 0;
let outputSequence = 0;
let outputTimer = null;
let outputAbort = null;

function state(name, text) {
  document.body.dataset.state = name;
  status.textContent = text;
  connected = name === 'connected';
  disconnect.disabled = !connected;
  ime.disabled = !connected || !imeEnabled;
}

async function connect(token = null) {
  const generation = ++connectGeneration;
  outputGeneration++;
  outputAbort?.abort();
  clearTimeout(outputTimer);
  reconnect.disabled = true;
  state('connecting', '正在连接…');
  const previous = rfb;
  if (previous) {
    rfb = null;
    await new Promise(resolve => {
      previous.addEventListener('disconnect', resolve, { once: true });
      previous.disconnect();
    });
  }
  if (generation !== connectGeneration) return;
  if (token) {
    await fetch('/session', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token }) });
    if (generation !== connectGeneration) return;
  }
  let session;
  for (let attempt = 0; attempt < 20; attempt++) {
    session = await fetch('/session').then(r => r.json());
    if (generation !== connectGeneration) return;
    if (!previous || !session.busy) break;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  if (!session.authenticated) {
    state('unauthorized', '请使用当前会话的连接链接。');
    reconnect.disabled = false;
    return;
  }
  if (session.busy) {
    state('busy', '此桌面已在另一个窗口连接，请先断开。');
    reconnect.disabled = false;
    return;
  }
  imeEnabled = session.ime;
  document.querySelector('footer').textContent = imeEnabled
    ? '清晰模式 · 默认按原始画面尺寸显示。中文输入请使用桌面输入法：点击“中 / 英”后输入拼音。'
    : '清晰模式 · 默认按原始画面尺寸显示。此会话未启用中文输入法。';
  lease = crypto.randomUUID();
  outputSequence = 0;
  const connectionLease = lease;
  const socket = new WebSocket(`ws://${location.host}/websocket?lease=${lease}`);
  const client = new ClearRFB(document.querySelector('#desktop'), socket, { shared: false });
  rfb = client;
  client.viewOnly = true;
  client.scaleViewport = fit.checked;
  client.resizeSession = false;
  client.addEventListener('connect', () => {
    if (rfb !== client) return;
    client.transportConnected = true;
    updateOutput(client, connectionLease);
  });
  client.addEventListener('disconnect', () => {
    if (rfb !== client) return;
    client.transportConnected = false;
    outputGeneration++;
    outputAbort?.abort();
    state('disconnected', '已断开，桌面应用继续运行。');
    reconnect.disabled = false;
    rfb = null;
  });
  client.addEventListener('securityfailure', () => state('failed', '连接认证失败。'));
}

async function updateOutput(client, connectionLease) {
  if (rfb !== client || !client.transportConnected) return;
  const generation = ++outputGeneration;
  outputAbort?.abort();
  const controller = new AbortController();
  outputAbort = controller;
  const current = () => rfb === client && generation === outputGeneration;
  async function request(path, options = {}) {
    const response = await fetch(path, { ...options,
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]) });
    if (!response.ok) throw new Error('Output request failed');
    const value = await response.json();
    if (!current()) throw new Error('Superseded output request');
    return value;
  }
  client.releaseInput();
  client.viewOnly = true;
  state('resizing', '正在调整桌面…');
  reconnect.disabled = true;
  try {
    await request('/release', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: connectionLease }) });
    const path = `/output?lease=${connectionLease}`;
    const capabilities = await request(path);
    const scale = capabilities.scales.find(value => value >= devicePixelRatio) ?? capabilities.scales.at(-1);
    const maximum = capabilities.output.max_physical_size;
    const bounds = desktop.getBoundingClientRect();
    const width = Math.min(Math.max(640, Math.floor((resizeDesktop.checked ? bounds.width : 1280) / 4) * 4),
      Math.floor(maximum[0] / scale / 4) * 4);
    const height = Math.min(Math.max(480, Math.floor((resizeDesktop.checked ? bounds.height : 800) / 4) * 4),
      Math.floor(maximum[1] / scale / 4) * 4);
    client.framebufferScale = scale;
    client._updateScale();
    const applied = await request('/output', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: connectionLease, sequence: ++outputSequence, width, height, scale }) });
    const deadline = performance.now() + 6000;
    while (current()) {
      const { output } = await request(path);
      if (output.configuration_id === applied.configuration_id && output.scale === scale &&
          output.width === width && output.height === height &&
          client._fbWidth === width * scale && client._fbHeight === height * scale) {
        client.framebufferScale = scale;
        client._updateScale();
        client.viewOnly = false;
        state('connected', '已连接');
        reconnect.disabled = false;
        client.focus();
        document.querySelector('footer').textContent =
          (devicePixelRatio > scale ? `此会话最高支持 ${scale} 倍清晰度。` : '清晰模式。') +
          (imeEnabled ? '中文请点击“中 / 英”后输入拼音。' : '此会话未启用中文输入法。');
        return;
      }
      if (performance.now() >= deadline) throw new Error('Output did not settle');
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  } catch {
    if (!current()) return;
    state('failed', '无法调整桌面，请重新连接。');
    reconnect.disabled = false;
  }
}

function scheduleOutput(force = false) {
  if (!force && !resizeDesktop.checked) return;
  clearTimeout(outputTimer);
  const client = rfb;
  const connectionLease = lease;
  if (!client?.transportConnected) return;
  outputTimer = setTimeout(() => updateOutput(client, connectionLease), 200);
}

function watchPixelRatio() {
  matchMedia(`(resolution: ${devicePixelRatio}dppx)`).addEventListener('change', () => {
    watchPixelRatio();
    scheduleOutput(true);
  }, { once: true });
}
watchPixelRatio();
new ResizeObserver(() => scheduleOutput()).observe(desktop);

function release() {
  if (connected && lease) {
    rfb.releaseInput();
    fetch('/release', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease }), keepalive: true }).catch(() => {});
  }
}

reconnect.addEventListener('click', () => connect().catch(() => {
  state('failed', '无法连接，请检查会话是否仍在运行。');
  reconnect.disabled = false;
}));
disconnect.addEventListener('click', () => { release(); rfb?.disconnect(); });
fit.addEventListener('change', () => { if (rfb) rfb.scaleViewport = fit.checked; });
resizeDesktop.addEventListener('change', () => scheduleOutput(true));
ime.addEventListener('click', () => {
  if (!connected) return;
  rfb.sendKey(0xffe3, 'ControlLeft', true);
  rfb.sendKey(0x20, 'Space');
  rfb.sendKey(0xffe3, 'ControlLeft', false);
  rfb.focus();
});
window.addEventListener('blur', release);
document.addEventListener('visibilitychange', () => { if (document.hidden) release(); });
window.addEventListener('pagehide', () => { release(); rfb?.disconnect(); });

async function connectFromLink() {
  const token = new URLSearchParams(location.hash.slice(1)).get('token');
  history.replaceState(null, '', location.pathname);
  try {
    await connect(token);
  } catch {
    state('failed', '无法连接，请检查会话是否仍在运行。');
    reconnect.disabled = false;
  }
}
// A restarted gateway can keep the same SSH forwarding/browser address.
// Following its new credential link then changes only the fragment; modules
// do not run again on that navigation.
window.addEventListener('hashchange', connectFromLink);
await connectFromLink();
