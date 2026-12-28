// Feed synthetic DOM changes to the same observer used on the isolated test page.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

const source = readFileSync(0, 'utf8');
const body = {dataset: {state: 'connected'}};
const bandwidth = {dataset: {handshakeMs: '4'}};
const origin = 'https://example.invalid';
const resources = [];
const desktop = {inert: false};
const canvas = {width: 1280, height: 720, getBoundingClientRect: () => ({x: 0, y: 64, width: 1280, height: 720})};
const badge = {textContent: '', contains: node => node === badge,
  getBoundingClientRect: () => ({x: 500, y: 700, width: 130, height: 30, right: 630, bottom: 730})};
const elements = {'#bandwidth-saving': bandwidth, '#response-notice': badge, '#desktop': desktop, '#desktop canvas': canvas};
let now = 100, notify, paint;
class MutationObserver {
  constructor(callback) { notify = callback; }
  observe() {}
  disconnect() { notify = null; }
}
const read = runInNewContext('(' + source + ')()', {
  URL, MutationObserver, location: {origin},
  document: {body, querySelector: key => elements[key], activeElement: canvas, elementFromPoint: () => canvas},
  innerWidth: 1280, innerHeight: 900,
  getComputedStyle: () => ({visibility: 'visible', opacity: '1', pointerEvents: 'none'}),
  requestAnimationFrame: fn => { paint = fn; },
  performance: {now: () => now, getEntriesByType: () => resources},
});
function state(time, value) {
  now = time;
  body.dataset.state = value;
  notify([{target: body, attributeName: 'data-state'}]);
}
function request(path, startTime, base = origin) {
  resources.push({name: base + path + '?lease=private', startTime, responseStart: 0, responseEnd: startTime + 5});
}
now = 500;
badge.textContent = 'private';
notify([{target: badge}]);
now = 517;
paint();
badge.textContent = '';
body.dataset.healthReason = 'graphics_timeout';
body.dataset.healthDetails = JSON.stringify({pendingFrameAgeMs: 3012, closeCode: 'private', url: 'private'});
state(1000, 'retrying');
delete body.dataset.healthReason;
delete body.dataset.healthDetails;
state(1200, 'connecting');
state(1250, 'draining');
state(1350, 'connecting');
now = 1470;
bandwidth.dataset.handshakeMs = '17';
notify([{target: bandwidth, attributeName: 'data-handshake-ms'}]);
state(1800, 'connected');
assert.equal(notify, null);

request('/session', 99);
request('/session', 1201, 'https://other.invalid');
request('/private', 1300);
request('/session', 1801);
request('/disconnect', 999);
for (let i = 0; i < 20; i++) request('/session', 1201 + i);
const report = JSON.parse(JSON.stringify(read()));
assert.deepEqual(report.loss, {reason: 'graphics_timeout', pendingFrameAgeMs: 3012});
assert.deepEqual(report.phases, {connecting: 200, draining: 250, rfb_notice: 470, client_init_duration: 17, connected: 800});
assert.deepEqual(report.feedback, {available: true, shown: 1, connected: true, in_view: true, canvas_unchanged: true,
  canvas_focus: true, pass_through: true, clear_on_retry: true, notice_lead_ms: 500, sample_lead_ms: 483, clear_on_return: true});
assert.equal(report.http_count, 21);
assert.equal(report.http.length, 16);
assert.deepEqual(report.http[0], {path: '/disconnect', start: -1, headers: null, end: 4});
assert.ok(!JSON.stringify(report).includes('private'));
