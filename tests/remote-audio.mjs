import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/audio.js', import.meta.url));
const { RemoteAudio } = await import(`data:text/javascript;base64,${source.toString('base64')}`);
const stereo = {rate:48000, frame_samples:960, channels:2};
const bytes = stereo.frame_samples * stereo.channels * 2;
const quiet = new Uint8Array(bytes);
const loud = new Uint8Array(bytes).fill(0x3f);

function player() {
  return Object.assign(Object.create(RemoteAudio.prototype), {format:stereo, voiceFormat:null, render(){}});
}

function playback() {
  // Record only first-party scheduling. A pending context.close must not
  // couple the retired reader to a new request or output graph.
  const scheduled = [];
  let disconnected = false, closing = false;
  const output = {disconnect(){ disconnected = true; }};
  const context = {
    currentTime: 1, state:'running',
    close(){ closing = true; return new Promise(()=>{}); },
    createBuffer(channels, samples, rate) {
      assert.deepEqual([channels,samples,rate], [2,960,48000]);
      const data = [new Float32Array(samples),new Float32Array(samples)];
      return {getChannelData(c){return data[c];}};
    },
    createBufferSource() {
      return {
        connect(target){ assert.equal(target, output); },
        start(when){
          const peak = Math.max(...[0,1].map(i=>Math.max(...this.buffer.getChannelData(i).map(Math.abs))));
          scheduled.push({peak,when,disconnected});
        },
      };
    },
  };
  return {controller:new AbortController(), context, output, scheduled, next:0,
    get disconnected(){return disconnected;}, get closed(){return disconnected && closing;}};
}

function timers(t) {
  const pending = new Map();
  t.mock.method(globalThis, 'setTimeout', (callback, ms) => {
    pending.set(callback, ms);
    return callback;
  });
  t.mock.method(globalThis, 'clearTimeout', id => pending.delete(id));
  return pending;
}

function response(read) {
  let released = false;
  return {headers:{get:()=> 'application/octet-stream'}, body:{getReader:()=>({
    read, releaseLock(){ released = true; },
  })}, get released(){return released;}};
}

test('a late read cannot enqueue old samples after stop or seed the next partial PCM frame', async () => {
  const client = player();
  const old = client.playback = playback();
  let resume, reads = 0;
  const delay = new Promise(resolve=>{resume=resolve;});
  const delivered = response(async ()=>++reads === 1 ? {value:loud.slice(0,bytes-1)} : delay);
  const ending = client.stream(old,'first',null,delivered);
  await Promise.resolve();
  assert.equal(reads,2);
  client.stop();
  assert.ok(old.controller.signal.aborted && old.closed);
  const fresh = client.playback = playback();
  resume({value:loud.slice(bytes-1)});
  await ending;
  assert.ok(delivered.released);
  assert.deepEqual(old.scheduled,[]);
  const pieces = [{value:quiet.slice(0,1)}, {value:quiet.slice(1)}, {done:true}];
  await client.stream(fresh,'second',null,response(async ()=>pieces.shift()));
  assert.deepEqual(fresh.scheduled,[{peak:0,when:1.06,disconnected:false}]);
});

test('queued stereo stays on its disconnected output, late replacement does not open a reader', async t => {
  const pending = timers(t);
  const client = player();
  const old = client.playback = playback();
  old.draining = new AbortController();
  for (let i=0;i<12;i++) client.playFrame(old,loud,48000,2,960);
  assert.ok(old.scheduled.length > 0 && old.scheduled.every(s=>s.peak>0 && s.when+0.02<=1.18));
  client.stop();
  assert.ok(old.controller.signal.aborted && old.draining.signal.aborted && old.disconnected);
  assert.ok(!old.closed);
  assert.deepEqual([...pending.values()], [60]);
  const fresh = client.playback = playback();
  const reply = {get body(){throw Error('retired response was used');}};
  assert.equal(await client.stream(old,'first',null,reply),null);
  assert.deepEqual(fresh.scheduled,[]);
  const [release] = pending.keys();
  release();
  assert.ok(old.closed && !fresh.disconnected && !pending.size);
});

test('rapid restarts leave at most one disconnected output waiting to close', t => {
  const pending = timers(t);
  const client = player();
  let previous, stale;
  for (let i = 0; i < 10; i++) {
    const current = client.playback = playback();
    client.playFrame(current, loud, 48000, 2, 960);
    client.stop();
    stale?.();
    assert.ok(!previous || previous.closed);
    assert.ok(current.disconnected && !current.closed && current.controller.signal.aborted);
    assert.equal(pending.size, 1);
    [stale] = pending.keys();
    previous = current;
  }
  stale();
  assert.ok(previous.closed && !pending.size);
});

test('empty or suspended output closes immediately, without resuming the device', t => {
  const pending = timers(t);
  const client = player();
  for (const state of ['running','suspended','interrupted']) {
    const current = client.playback = playback();
    if (state !== 'running') client.playFrame(current, loud, 48000, 2, 960);
    current.context.state = state;
    current.context.resume = () => assert.fail('retired output resumed');
    client.stop();
    assert.ok(current.closed && !pending.size);
  }
});

test('a pending or denied browser activation cannot start playback after cancellation', async t => {
  const pending = timers(t);
  const client = Object.assign(player(), {voice:{checked:false}, lease:'one'});
  const oldContext = globalThis.AudioContext;
  t.after(() => {
    if (oldContext === undefined) delete globalThis.AudioContext;
    else globalThis.AudioContext = oldContext;
  });
  const requests = t.mock.method(globalThis, 'fetch', () => assert.fail('no grant'));
  for (const denied of [false, true]) {
    let resolve;
    const graph = playback();
    graph.output.connect = () => {};
    graph.context.createGain = () => graph.output;
    graph.context.resume = () => denied ? Promise.reject(new Error('denied')) :
      new Promise(done => {resolve = done;});
    globalThis.AudioContext = function() {return graph.context;};
    const opening = client.start();
    if (!denied) {
      client.stop();
      resolve();
    }
    await opening;
    assert.ok(graph.closed && !pending.size);
    assert.equal(client.playback, null);
  }
  assert.equal(requests.mock.callCount(), 0);
});

test('leaving the page closes live and timer-delayed outputs before the document can freeze', t => {
  const pending = timers(t);
  const original = globalThis.window;
  globalThis.window = new EventTarget();
  t.after(() => {
    if (original === undefined) delete globalThis.window;
    else globalThis.window = original;
  });
  const button = Object.assign(new EventTarget(), {setAttribute(){}});
  const voice = Object.assign(new EventTarget(), {dataset:{}, parentElement:{}});
  const client = new RemoteAudio(button, {}, voice, false);
  for (const alreadyStopped of [false, true]) {
    const old = client.playback = playback();
    client.playFrame(old, loud, 48000, 2, 960);
    if (alreadyStopped) client.stop();
    window.dispatchEvent(new Event('pagehide'));
    assert.ok(old.closed && old.controller.signal.aborted && !pending.size);
    assert.equal(client.playback, null);
  }
});
