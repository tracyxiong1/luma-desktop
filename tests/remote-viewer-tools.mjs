import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

async function load(name) {
  const source = readFileSync(new URL('../remote/' + name + '.js', import.meta.url));
  return import('data:text/javascript;base64,' + source.toString('base64'));
}
const {latencyChart, sampleQuality} = await load('quality');
const {Annotations, containedImage, trimStrokes} = await load('annotations');

test('RFB samples count compressed bytes, elapsed time and only this connection', () => {
  const health = {receivedBytes: 0, decodedUpdates: 0, roundTripMs: null};
  const client = {health, imageReuse: {wireBytes: 10}};
  const first = sampleQuality(client, null, 100);
  assert.equal(first.fps, null);
  health.receivedBytes = 3e6;
  health.decodedUpdates = 6;
  health.roundTripMs = 42;
  client.imageReuse.wireBytes += 250000;
  const second = sampleQuality(client, first, 2100);
  assert.equal(second.rtt, 42);
  assert.equal(second.fps, 3);
  assert.equal(second.mbps, 1);
  assert.equal(sampleQuality(client, second, 3100).mbps, 0);
  assert.equal(sampleQuality({health: {...health}}, second, 3100).mbps, null);
  assert.equal(sampleQuality({health}, null, 3100).bytes, 3e6);
});

test('annotation surface excludes letterboxing on both axes', () => {
  assert.deepEqual(containedImage(900, 500, 1280, 800), [800, 500]);
  assert.deepEqual(containedImage(320, 640, 1280, 800), [320, 200]);
});

test('a peer clearing during an agent send retires that target without replaying a stroke', async () => {
  const requests = [];
  const controller = new AbortController();
  const ink = Object.assign(Object.create(Annotations.prototype), {
    abort: controller, board: 'old', sequence: 0,
    local: {lines: [[20, 20]], spot: [], paint() {}}, peer: {paint() {}},
    tools: {}, layer: {remove() {}, removeAttribute() {}},
    post(data) {
      requests.push(data.action);
      if (data.action === 'annotations') return Promise.resolve({accepted: false});
      return new Promise((_, reject) => controller.signal.addEventListener('abort', reject));
    },
  });
  const outgoing = ink.send(true);
  await ink.receive();
  assert.equal(await outgoing, 'capture_again');
  assert.equal(ink.board, null);
  assert.equal(ink.sending, false);
  assert.deepEqual(requests, ['annotate', 'annotations']);
});

test('a failed annotation upload has an unknown outcome and is never retried', async () => {
  let sent = 0;
  const ink = Object.assign(Object.create(Annotations.prototype), {
    abort: new AbortController(), board: 'live', sequence: 0,
    local: {lines: [], spot: [50, 70], paint() {}}, peer: {paint() {}},
    tools: {}, layer: {remove() {}, removeAttribute() {}},
    async post() { sent++; throw new Error('offline'); },
  });
  assert.equal(await ink.send(true), 'check_result');
  assert.equal(ink.board, null);
  assert.equal(sent, 1);
});

test('latency chart shows only measured samples at their probe times', () => {
  assert.deepEqual(latencyChart([], 0), {line: '', area: '', seconds: 5, end: undefined});
  const samples = [{time: 0, value: 1200}, {time: 30500, value: 20}];
  const single = latencyChart(samples, 30500);
  assert.deepEqual(single, {line: '', area: '', seconds: 5, end: [260, 8]});
  samples.push({time: 35500, value: 10});
  const pair = latencyChart(samples, 35500);
  assert.equal(pair.line, 'M4,8L260,27');
  assert.equal(pair.area, 'M4,8L260,27V54H4Z');
  assert.equal(latencyChart(samples, 36500).seconds, 10);
  assert.equal(latencyChart(samples, 65501).line, '');
});

test('both local tools and the agent keep the latest bounded strokes with room for a point', () => {
  const rows = Array.from({length: 22}, (_, i) => [i, i]);
  trimStrokes(rows);
  assert.equal(rows.length, 16);
  assert.equal(rows[0][0], 6);
  const long = Array(1024).fill(42);
  rows.push(long, long);
  trimStrokes(rows);
  assert.deepEqual(rows, [long]);
  rows.push(Array(1022).fill(8));
  trimStrokes(rows);
  assert.equal(rows.length, 2);
});

const {normalizeTransferCapabilities} = await load('transfer-capabilities');

for (const [tool, first, second] of [['files', 'upload', 'download'], ['clipboard', 'send', 'receive']]) {
  test(tool + ' accepts legacy limits but never infers a missing direction from a partial grant', () => {
    const limit = {max_bytes: 1024};
    const normalize = value => normalizeTransferCapabilities({[tool]: value})[tool];
    assert.deepEqual(normalize(limit), {...limit, [first]: true, [second]: true});
    for (const [allowed, denied] of [[first, second], [second, first]]) {
      const oneWay = {...limit, [allowed]: true, [denied]: false};
      assert.deepEqual(normalize(oneWay), oneWay);
      assert.deepEqual(normalize({...limit, [allowed]: true}), oneWay);
      assert.deepEqual(normalize({...limit, [allowed]: true, [denied]: 'true'}), oneWay);
      assert.equal(normalize({...limit, [denied]: false}), null);
      assert.equal(normalize({...limit, [denied]: null}), null);
    }
    assert.equal(normalize({...limit, [first]: false, [second]: false}), null);
    for (const value of [null, undefined, {}, [], true, 'enabled']) assert.equal(normalize(value), null);
    for (const max_bytes of [0, -1, '1024', true, 0.5, Infinity, 2 ** 53]) {
      assert.equal(normalize({max_bytes}), null);
      assert.equal(normalize({max_bytes, [first]: true}), null);
    }
  });
}

test('only uploaders can reveal files and unrelated session fields survive normalization', () => {
  const session = {file_reveal: true, files: {max_bytes: 1024}, ime: true};
  assert.equal(normalizeTransferCapabilities(session).file_reveal, true);
  session.files.download = true;
  const result = normalizeTransferCapabilities(session);
  assert.equal(result.file_reveal, false);
  assert.equal(result.ime, true);
});
