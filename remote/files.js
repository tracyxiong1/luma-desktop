const messages = {
  file_name: '文件名不可传输，请在本机或远端重命名。',
  file_size: '文件超过单次传输上限。',
  file_exists: '远端收件箱已有同名文件，请重命名后重试。',
  inbox_full: '远端收件箱已满，请移出文件后重试。',
  file_changed: '远端文件已变化，请刷新列表后重试。',
  file_offset: '无法从上次的位置继续，请重新下载。',
  file_upload_offset: '上传位置已变化，请重试。',
  file_upload_identity: '上传记录已变化，请重试。',
  file_timeout: '文件传输超时，可以重试。',
  files_locked: '桌面已锁定，解锁后再传输。',
  files_busy: '上一项传输正在结束，请稍后重试。',
  archive_limits: '请选择限额内的文件。',
  archive_changed: '归档内容已变化，请重新选择文件。',
  archive_names: 'ZIP 中的文件名冲突或包含不兼容字符，请在远端重命名。',
  archive_mount: '文件夹包含其他挂载位置，请将所需文件复制到发件箱后重试。',
};
const DEFAULT_ERROR = '文件暂时无法传输，可以重试。';
const CONTINUE_UPLOAD = new Set(['file_name', 'file_size', 'file_exists']);

function sameEntry(file, previous) {
  return previous && file.name === previous.name && file.revision === previous.revision && file.bytes === previous.bytes;
}

export class RemoteFiles {
  constructor() {
    this.button = document.querySelector('#files-open');
    this.panel = document.querySelector('#files-panel');
    this.input = document.querySelector('#files-input');
    this.upload = document.querySelector('#files-upload');
    this.refresh = document.querySelector('#files-refresh');
    this.archive = document.querySelector('#files-archive');
    this.list = document.querySelector('#files-outbox');
    this.results = document.querySelector('#files-results');
    this.status = document.querySelector('#files-status');
    this.limit = document.querySelector('#files-limit');
    this.lease = null;
    this.capability = null;
    this.source = null;
    this.partial = null;
    this.uploadAttempt = null;
    this.request = null;
    this.queue = [];
    this.selected = new Map();
    this.resultRows = new Map();
    this.retry = false;

    this.button.addEventListener('click', () => {
      if (!this.lease || !this.capability || this.panel.open) return;
      // A previous opening's close event can still be queued.
      this.clear();
      this.panel.showModal();
      void this.load();
    });
    this.panel.addEventListener('close', () => {
      if (!this.panel.open) this.clear();
    });
    this.input.addEventListener('change', () => {
      this.uploadAttempt = null;
      this.queue = Array.from(this.input.files);
      this.retry = false;
      this.results.replaceChildren();
      this.resultRows.clear();
      this.status.textContent = '';
      this.render();
    });
    this.upload.addEventListener('click', () => void this.send());
    this.refresh.addEventListener('click', () => void this.load());
    this.archive.addEventListener('click', () => void this.receiveArchive());
    this.render();
  }

  update(lease, capability, source) {
    if (!capability || this.source !== source || (!source && this.lease !== lease)) {
      this.partial = null;
      this.uploadAttempt = null;
    }
    if (this.lease !== lease || !capability) {
      if (this.panel.open) this.panel.close();
      this.clear();
    }
    this.lease = lease;
    this.capability = capability;
    this.source = source;
    this.render();
  }

  clear() {
    this.request?.abort();
    this.request = null;
    if (!this.partial?.received || this.partial.received === this.partial.buffer.byteLength) this.partial = null;
    this.input.value = '';
    this.status.textContent = '';
    this.list.replaceChildren();
    this.results.replaceChildren();
    this.resultRows.clear();
    this.selected.clear();
    this.retry = this.uploadAttempt !== null;
    if (this.retry) {
      for (const file of this.queue) this.uploadResult(file, '等待继续上传。');
    } else {
      this.queue = [];
    }
    this.render();
  }

  render() {
    const enabled = Boolean(this.lease && this.capability);
    const busy = this.request !== null;
    this.button.disabled = !enabled;
    this.button.title = this.capability ? '打开远程文件传输' : '此会话未启用文件传输';
    this.input.disabled = !enabled || busy;
    const uploadError = this.capability && this.limitError(this.queue, 'size');
    const selected = Array.from(this.selected.values());
    const downloadError = this.capability && this.limitError(selected, 'bytes');
    this.upload.disabled = !enabled || busy || !this.queue.length || Boolean(uploadError);
    this.upload.textContent = this.retry ? `重试剩余 ${this.queue.length} 个文件` :
      this.queue.length > 1 ? `上传 ${this.queue.length} 个文件` : '上传';
    this.refresh.disabled = !enabled || busy;
    this.archive.disabled = !enabled || busy || selected.length < 2 || Boolean(downloadError);
    this.archive.textContent = selected.length > 1 ? `下载 ZIP（${selected.length}）` : '下载 ZIP';
    for (const control of this.list.querySelectorAll('button, input')) control.disabled = !enabled || busy;
    this.limit.textContent = this.capability ?
      `每个文件上限 ${this.capability.max_bytes / 1048576} MiB，每批最多 ${this.capability.batch_files} 个、${this.capability.batch_bytes / 1048576} MiB。` : '';
    if (uploadError || downloadError) this.limit.textContent += ' ' + (uploadError || downloadError);
  }

  limitError(files, sizeKey) {
    if (files.some(file => file[sizeKey] > this.capability.max_bytes)) return messages.file_size;
    if (files.length > this.capability.batch_files ||
        files.reduce((total, file) => total + file[sizeKey], 0) > this.capability.batch_bytes) {
      return messages.archive_limits;
    }
    return '';
  }

  async perform(loading, work) {
    if (!this.panel.open || !this.lease || !this.capability || this.request) return;
    const controller = new AbortController();
    const lease = this.lease;
    this.request = controller;
    const current = () => this.request === controller && this.panel.open && this.lease === lease;
    const timer = setTimeout(() => controller.abort(new DOMException('Timeout', 'TimeoutError')), 95000);
    const post = async (path, options) => {
      const response = await fetch(path, { method: 'POST', ...options, signal: controller.signal });
      if (!response.ok) {
        const {error} = await response.json();
        const failure = new Error(messages[error] ?? DEFAULT_ERROR);
        failure.code = error;
        throw failure;
      }
      return response;
    };
    const json = (path, data = {}) => post(path, {
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease, ...data}),
    });
    this.status.textContent = loading;
    this.render();
    try {
      await work({post, json, lease, current});
    } catch (error) {
      if (current()) this.status.textContent = this.errorText(error);
    } finally {
      clearTimeout(timer);
      if (this.request === controller) {
        this.request = null;
        this.render();
      }
    }
  }

  errorText(error) {
    if (error.name === 'TimeoutError') return messages.file_timeout;
    return error instanceof TypeError ? '连接中断或文件已变化，可以重试。' : error.message;
  }

  async send() {
    if (!this.queue.length || !this.capability || this.limitError(this.queue, 'size')) return;
    await this.perform('正在上传…', async ({post, json, lease, current}) => {
      const files = this.queue.slice();
      let completed = 0;
      let latest = '';
      for (let i = 0; i < files.length && current(); i++) {
        const file = files[i];
        this.status.textContent = `正在上传 ${i + 1} / ${files.length}…`;
        try {
          const resuming = this.uploadAttempt?.file === file;
          if (!resuming) this.uploadAttempt = {file, ticket: crypto.randomUUID().replaceAll('-', '')};
          const ticket = this.uploadAttempt.ticket;
          const progress = resuming ? await (await json('/files/upload/progress', {
            ticket, name: file.name, size: file.size,
          })).json() : {offset: 0, complete: false};
          if (!current()) return;
          const {offset, complete} = progress;
          if (!Number.isSafeInteger(offset) || offset < 0 || offset > file.size ||
              typeof complete !== 'boolean' || (complete && offset !== file.size)) {
            throw new Error('无法确认上传进度，请重试。');
          }
          if (!complete) {
            const response = await post('/files/upload/resume', {
              headers: {'Content-Type': 'application/octet-stream', 'X-Luma-Lease': lease,
                'X-Luma-Name': encodeURIComponent(file.name), 'X-Luma-Upload': ticket,
                'X-Luma-Upload-Size': String(file.size), 'X-Luma-Upload-Offset': String(offset)},
              body: file.slice(offset),
            });
            const saved = await response.json();
            if (saved.complete !== true || saved.offset !== file.size) throw new Error('上传未完成，可以继续。');
          }
          if (!current()) return;
          this.uploadAttempt = null;
          this.queue = this.queue.filter(item => item !== file);
          latest = '已存入远端 Remote Inbox。';
          this.uploadResult(file, latest);
          completed++;
        } catch (error) {
          if (!current()) return;
          latest = this.errorText(error);
          this.uploadResult(file, latest);
          if (error.code === 'file_upload_identity' || CONTINUE_UPLOAD.has(error.code)) this.uploadAttempt = null;
          if (!CONTINUE_UPLOAD.has(error.code)) break;
        }
      }
      if (current()) {
        this.input.value = '';
        this.retry = Boolean(this.queue.length);
        this.status.textContent = files.length === 1 ? latest :
          `已上传 ${completed} 个，剩余 ${this.queue.length} 个。`;
      }
    });
  }

  uploadResult(file, result) {
    let item = this.resultRows.get(file);
    if (!item) {
      item = document.createElement('li');
      this.resultRows.set(file, item);
      this.results.append(item);
    }
    item.textContent = `${file.name} · ${result}`;
  }

  async load() {
    await this.perform('正在读取远端发件箱…', async ({json, current}) => {
      const response = await json('/files/list');
      const {files, directories = [], truncated} = await response.json();
      if (!current()) return;
      this.selected.clear();
      let archiveChanged = false;
      if (this.partial?.archive) {
        const available = this.partial.archive.map(previous => files.find(file => sameEntry(file, previous)));
        if (available.every(Boolean)) {
          for (const file of available) this.selected.set(file.name, file);
        } else {
          this.partial = null;
          archiveChanged = true;
        }
      } else if (this.partial?.directory) {
        if (!directories.some(folder => sameEntry(folder, this.partial.directory))) {
          this.partial = null;
          archiveChanged = true;
        }
      } else if (this.partial && !files.some(file => sameEntry(file, this.partial.file))) {
        this.partial = null;
      }
      const fileRows = files.map(file => {
        const item = document.createElement('li');
        const choice = document.createElement('input');
        choice.type = 'checkbox';
        choice.checked = this.selected.has(file.name);
        choice.setAttribute('aria-label', `选择 ${file.name}`);
        choice.addEventListener('change', () => {
          if (this.partial?.archive) {
            this.partial = null;
            this.status.textContent = '';
          }
          if (choice.checked) this.selected.set(file.name, file);
          else this.selected.delete(file.name);
          this.render();
        });
        const button = document.createElement('button');
        button.textContent = file.name;
        button.title = `下载 ${file.name}`;
        button.addEventListener('click', () => void this.receive(file));
        const size = document.createElement('span');
        size.textContent = `${file.bytes.toLocaleString()} B`;
        item.append(choice, button, size);
        return item;
      });
      const folderRows = directories.map(folder => {
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = folder.name;
        button.setAttribute('aria-label', `下载文件夹 ${folder.name}`);
        button.addEventListener('click', () => void this.receiveFolder(folder));
        const kind = document.createElement('span');
        kind.textContent = '文件夹 · ZIP';
        item.append(button, kind);
        return item;
      });
      this.list.replaceChildren(...folderRows, ...fileRows);
      const listing = truncated ? '仅显示部分文件，请整理远端发件箱。' :
        files.length || directories.length ? '' : '远端发件箱没有可下载的文件。';
      this.status.textContent = [listing, archiveChanged ? messages.archive_changed : this.resumeMessage()]
        .filter(Boolean).join(' ');
    });
  }

  resumeMessage() {
    const partial = this.partial;
    if (!partial?.received) return '';
    const action = partial.archive ? '下载 ZIP' : partial.directory?.name ?? partial.name;
    return `已保留 ${partial.received.toLocaleString()} 字节。点「${action}」继续下载。`;
  }

  async receive(file) {
    if (!this.capability || !Number.isSafeInteger(file.bytes) || file.bytes < 0 ||
        file.bytes > this.capability.max_bytes) return;
    const resume = sameEntry(file, this.partial?.file) && this.partial.received > 0;
    await this.perform(resume ? '正在续传…' : '正在下载…', async ({json, current}) => {
      if (!resume) this.partial = null;
      await this.download({file, name: file.name, type: 'application/octet-stream'},
        offset => json('/files/download', {name: file.name, revision: file.revision, offset}), current);
    });
  }

  async receiveArchive() {
    const files = Array.from(this.selected.values());
    if (files.length < 2 || !this.capability || this.limitError(files, 'bytes')) return;
    const previous = this.partial?.archive;
    const resume = previous?.length === files.length && files.every((file, i) => sameEntry(file, previous[i]));
    const offers = files.map(({name, revision}) => ({name, revision}));
    await this.receiveZip({archive: files, name: 'Luma Outbox.zip'}, '/files/archive', {files: offers}, resume);
  }

  async receiveFolder(folder) {
    const resume = sameEntry(folder, this.partial?.directory);
    await this.receiveZip({directory: folder, name: folder.name+'.zip'}, '/files/archive-directory',
      {name: folder.name, revision: folder.revision}, resume);
  }

  async receiveZip(plan, path, offer, resume) {
    await this.perform(resume ? '正在续传 ZIP…' : '正在打包和下载…', async ({json, current}) => {
      if (!resume) this.partial = null;
      const revision = this.partial?.revision;
      await this.download({...plan, type: 'application/zip'},
        offset => json(path, {...offer, offset, archive_revision: revision}), current);
    });
  }

  async download(plan, request, current) {
    const offset = this.partial?.received ?? 0;
    try {
      const response = await request(offset);
      if (!current()) return;
      const lengthHeader = response.headers.get('Content-Length');
      const length = Number(lengthHeader);
      const size = length + offset;
      const revision = response.headers.get('X-Luma-Archive-Revision');
      const archive = plan.type === 'application/zip';
      const limit = archive ? this.capability.archive_bytes : plan.file.bytes;
      if (!Number.isSafeInteger(length) || length < 0 || String(length) !== lengthHeader ||
          !Number.isSafeInteger(limit) || size > limit || (!archive && size !== limit) ||
          (archive && !/^[a-f0-9]{64}$/.test(revision)) ||
          (this.partial && (size !== this.partial.buffer.byteLength || revision !== this.partial.revision)) ||
          response.headers.get('Content-Type') !== plan.type ||
          response.headers.get('X-Luma-Download-Offset') !== String(offset)) {
        this.partial = null;
        throw new Error('下载响应的位置、长度或版本有误，请重新下载。');
      }
      const download = this.partial ??= {...plan, revision, buffer: new Uint8Array(size), received: 0};
      const reader = response.body.getReader();
      try {
        for (;;) {
          const {done, value} = await reader.read();
          if (!current()) return;
          if (done) break;
          if (value.byteLength > size - download.received) {
            this.partial = null;
            throw new Error('下载响应超过文件长度，请重新下载。');
          }
          download.buffer.set(value, download.received);
          download.received += value.byteLength;
        }
      } finally {
        reader.releaseLock();
      }
      if (download.received !== size) throw new Error('下载未完成。');
      const blob = new Blob([download.buffer], {type: plan.type});
      this.partial = null;
      this.save(blob, plan.name);
    } catch (error) {
      if (!current()) return;
      const partial = this.partial;
      if (error.code === 'file_changed' || error.code === 'file_offset' || error.code === 'archive_changed' ||
          !partial?.received || partial.received === partial.buffer.byteLength) {
        this.partial = null;
      }
      const message = this.resumeMessage();
      throw message ? new Error(`${this.errorText(error)} ${message}`) : error;
    }
  }

  save(blob, name) {
    const href = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = href;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
    this.status.textContent = '文件已交给浏览器保存。';
  }
}
