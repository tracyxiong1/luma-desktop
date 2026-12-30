import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/files.js', import.meta.url));
const { RemoteFiles, copyName } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

test('copy suggestions fit the Inbox byte limit and preserve file extensions', () => {
  assert.equal(copyName('folder.v1', true), 'folder.v1 (2)');
  assert.equal(copyName('a (9).txt'), 'a (10).txt');
  assert.equal(copyName('.hidden'), 'hidden (2)');
  for (const name of ['🌱'.repeat(59), '好'.repeat(78), 'x'.repeat(236)]) {
    const copy = copyName(name + '.txt');
    assert.ok(copy.endsWith(' (2).txt') && !copy.includes('\ufffd'));
    assert.ok(Buffer.byteLength(copy) <= 240);
  }
});

function panel(t, fetch) {
  const previous = {window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch};
  t.after(() => Object.assign(globalThis, previous));
  const control = () => Object.assign(new EventTarget(), {
    querySelector: control, querySelectorAll: () => [], classList: {remove() {}, toggle() {}},
    setAttribute() {}, append() {}, replaceChildren() {}, contains: () => false,
    showModal() { this.open = true; },
    close() { this.open = false; },
  });
  const desktop = control();
  globalThis.document = {querySelector: selector => selector === '#desktop' ? desktop : control(), createElement: control};
  globalThis.window = {};
  globalThis.fetch = fetch;
  const files = new RemoteFiles();
  const limits = {upload: true, download: true, batch_files: 4, max_bytes: 1024, batch_bytes: 4096};
  files.update('first', limits, 'desktop');
  files.panel.open = true;
  files.input.files = ['conflict', 'interrupted', 'last'].map(name => Object.assign(new Blob([name]), {name}));
  files.pickFiles();
  return files;
}

for (const complete of [false, true]) {
  test(`batch retry after a conflict ${complete ? 'confirms a lost final reply' : 'resumes the exact checkpoint'}`, async t => {
    const requests = [];
    const files = panel(t, async (path, {headers, body}) => {
      if (path === '/files/upload/progress') {
        const {ticket, lease, name, size} = JSON.parse(body);
        requests.push(['progress', lease, name, ticket]);
        return Response.json({offset: complete ? size : 3, complete});
      }
      const lease = headers['X-Luma-Lease'];
      const name = headers['X-Luma-Name'];
      const ticket = headers['X-Luma-Upload'];
      const offset = Number(headers['X-Luma-Upload-Offset']);
      requests.push(['upload', lease, name, ticket, offset, await body.text()]);
      if (lease === 'first') {
        if (name === 'conflict') return Response.json({error: 'file_exists'}, {status: 409});
        throw new TypeError('connection lost');
      }
      return Response.json({offset: offset + body.size, complete: true});
    });
    await files.send();
    assert.deepEqual(requests.map(r => r[2]), ['conflict', 'interrupted']);
    const ticket = requests[1][3];
    files.update(null, files.capability, 'desktop');
    files.update('second', files.capability, 'desktop');
    files.panel.open = true;
    await files.send();
    assert.deepEqual(requests[2], ['progress', 'second', 'interrupted', ticket]);
    if (!complete) assert.deepEqual(requests[3], ['upload', 'second', 'interrupted', ticket, 3, 'errupted']);
    const remaining = requests.slice(complete ? 3 : 4);
    assert.deepEqual(remaining.map(r => [r[1], r[2], r[4]]), [['second', 'last', 0]]);
    assert.deepEqual(files.queue.map(file => file.name), ['conflict']);
    assert.equal(files.upload.disabled, true);
    assert.equal(files.uploadAttempt, null);
  });
}

const MiB = 1024 * 1024;

function downloadPanel(t, fetch) {
  const files = panel(t, fetch);
  files.input.files = [];
  files.pickFiles();
  Object.assign(files.capability, {member_bytes: 32 * MiB, max_bytes: 128 * MiB, batch_bytes: 128 * MiB});
  files.save = blob => { files.saved = blob; };
  return files;
}

function downloadHeaders(length, offset = 0, generation = 1) {
  return new Headers({'Content-Length': String(length), 'Content-Type': 'application/octet-stream',
    'X-Luma-Download-Offset': String(offset), 'X-Luma-Lock-Generation': String(generation)});
}

test('single files, batches, ZIPs and folders enforce separate limits', t => {
  const files = downloadPanel(t);
  const large = {size: 128 * MiB, bytes: 128 * MiB};
  assert.equal(files.limitError([large], 'size'), '');
  assert.ok(files.limitError([{size: large.size + 1}], 'size'));
  assert.ok(files.limitError([large, {size: 0}], 'size'));
  assert.ok(files.limitError([large, {bytes: 0}], 'bytes'));
  assert.ok(files.folderError({name: 'folder', entries: [{path: ['one'], file: large}]}));
  assert.equal(files.limitError(Array(4).fill({size: 32 * MiB}), 'size'), '');
});

for (const changed of [false, true]) {
  test(`a short stream resumes across block boundaries with ${changed ? 'a new' : 'the same'} lock generation`, async t => {
    const file = {name: 'large', revision: 'stable', bytes: 128 * MiB};
    const prefix = new Uint8Array(MiB + 17).fill(83);
    const files = downloadPanel(t, async (_path, {body}) => {
      const {offset} = JSON.parse(body);
      if (!offset) return new Response(prefix, {headers: downloadHeaders(file.bytes)});
      return new Response('tail', {headers: downloadHeaders(file.bytes - offset, offset, changed ? 2 : 1)});
    });
    await files.receive(file);
    assert.equal(files.partial.received, prefix.length);
    assert.equal(files.partial.buffer.block.length, MiB);
    assert.equal(files.partial.buffer.parts.length, 1);
    assert.ok(files.partial.buffer.parts[0] instanceof Blob);
    await files.receive(file);
    assert.equal(files.saved, undefined);
    if (changed) assert.equal(files.partial, null);
    else assert.equal(files.partial.received, prefix.length + 4);
  });
}

test('a failed Blob allocation cannot leave a partially appended chunk for retry', async t => {
  const file = {name: 'large', revision: 'v', bytes: 3 * MiB};
  const files = downloadPanel(t, async () => new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(512));
      controller.enqueue(new Uint8Array(2 * MiB));
      controller.close();
    },
  }), {headers: downloadHeaders(file.bytes)}));
  const original = globalThis.Blob;
  t.after(() => { globalThis.Blob = original; });
  globalThis.Blob = class { constructor() { throw new DOMException('full', 'QuotaExceededError'); } };
  await files.receive(file);
  assert.match(files.status.textContent, /暂存/);
  assert.equal(files.partial, null);
  assert.equal(files.saved, undefined);
});

test('without streaming, only small complete downloads use the Blob fallback', async t => {
  let length = 33 * MiB, reads = 0, request;
  const files = downloadPanel(t, async (_path, {signal}) => {
    request = signal;
    return {ok: true, headers: downloadHeaders(length), body: null, blob: async () => {
      reads++;
      return new Blob(['abc']);
    }};
  });
  await files.receive({name: 'large', bytes: length});
  assert.match(files.status.textContent, /流式下载/);
  assert.ok(request.aborted);
  assert.equal(reads, 0);
  length = 3;
  await files.receive({name: 'small', bytes: length});
  assert.equal(await files.saved.text(), 'abc');
  assert.equal(reads, 1);
});

test('a files_locked refusal drops retained downloads and local upload selections', async t => {
  const files = downloadPanel(t, async () => Response.json({error: 'files_locked'}, {status: 409}));
  files.partial = {received: 1, buffer: {byteLength: 5}};
  files.queue = [{name: 'item', size: 7}];
  files.uploadAttempt = {file: files.queue[0]};
  await files.load();
  assert.equal(files.partial, null);
  assert.equal(files.uploadAttempt, null);
  assert.deepEqual(files.queue, []);
  assert.match(files.status.textContent, /锁定/);
});

test('upload-only opening, searching and stale download controls never contact the Outbox', async t => {
  const requests = [];
  const files = panel(t, async path => { requests.push(path); });
  files.partial = {name: 'part', received: 1, buffer: new Uint8Array(2)};
  files.update('second', {...files.capability, download: false}, 'desktop');
  files.button.dispatchEvent(new Event('click'));
  assert.equal(files.panel.open, true);
  assert.equal(files.partial, null);
  assert.equal(files.resumeButton.hidden, true);
  assert.equal(files.input.disabled, false);
  assert.equal(files.downloadSection.hidden, true);
  assert.equal(files.refresh.disabled, true);
  assert.equal(files.searchInput.disabled, true);
  const file = {name: 'first', bytes: 1};
  await files.load('one');
  await files.receive(file);
  await files.receiveFolder({name: 'folder'});
  files.setSelected(file, true);
  files.setSelected({name: 'second', bytes: 2}, true);
  await files.receiveArchive();
  assert.deepEqual(requests, []);
});

test('download-only reconnect forgets interrupted uploads, blocks drops and still lists files', async t => {
  const requests = [];
  const files = panel(t, async path => {
    requests.push(path);
    return Response.json({files: []});
  });
  const queued = files.queue;
  files.uploadAttempt = {file: queued[0], ticket: 'pending'};
  files.folderAttempt = {ticket: 'folder'};
  files.update('second', {...files.capability, upload: false}, 'desktop');
  assert.equal(files.uploadAttempt, null);
  assert.equal(files.folderAttempt, null);
  assert.deepEqual(files.queue, []);
  assert.equal(files.uploadSection.hidden, true);
  assert.equal(files.input.disabled, true);
  assert.equal(files.folderInput.disabled, true);
  assert.equal(files.downloadSection.hidden, false);
  files.folderDrop.hidden = false;
  const drag = Object.assign(new Event('dragover'), {dataTransfer: {types: ['Files']}});
  document.querySelector('#desktop').dispatchEvent(drag);
  assert.equal(drag.dataTransfer.dropEffect, 'none');
  files.panel.open = true;
  files.pickFiles();
  assert.deepEqual(files.queue, []);
  files.queue = queued;
  await files.send();
  assert.deepEqual(requests, []);
  await files.load();
  assert.deepEqual(requests, ['/files/list']);
});
