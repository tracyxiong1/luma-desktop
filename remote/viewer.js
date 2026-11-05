import RFB from '/novnc/core/rfb.js';
import { encodings } from '/novnc/core/encodings.js';
import { releaseCapture } from '/novnc/core/util/events.js';

// noVNC 1.3 has no public encoding-order option. Keep this small adapter pinned
// and tested: never negotiate Tight/JPEG for the static lossless reference.
class ClearRFB extends RFB {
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
let rfb = null;
let lease = null;
let connected = false;
let imeEnabled = false;
let connectGeneration = 0;

function state(name, text) {
  document.body.dataset.state = name;
  status.textContent = text;
  connected = name === 'connected';
  disconnect.disabled = !connected;
  ime.disabled = !connected || !imeEnabled;
}

async function connect(token = null) {
  const generation = ++connectGeneration;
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
  const socket = new WebSocket(`ws://${location.host}/websocket?lease=${lease}`);
  const client = new ClearRFB(document.querySelector('#desktop'), socket, { shared: false });
  rfb = client;
  client.scaleViewport = fit.checked;
  client.resizeSession = false;
  client.addEventListener('connect', () => {
    if (rfb !== client) return;
    state('connected', '已连接');
    reconnect.disabled = false;
    client.focus();
  });
  client.addEventListener('disconnect', () => {
    if (rfb !== client) return;
    state('disconnected', '已断开，桌面应用继续运行。');
    reconnect.disabled = false;
    rfb = null;
  });
  client.addEventListener('securityfailure', () => state('failed', '连接认证失败。'));
}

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
