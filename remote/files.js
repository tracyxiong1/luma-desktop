const messages = {
  file_name: '文件名不可传输，请在本机或远端重命名。',
  file_size: '文件超过单次传输上限。',
  file_exists: '远端收件箱已有同名文件，请重命名后重试。',
  inbox_full: '远端收件箱已满，请移出文件后重试。',
  file_changed: '远端文件已变化，请刷新列表后重试。',
  file_timeout: '文件传输超时，可以重试。',
  files_locked: '桌面已锁定，解锁后再传输。',
  files_busy: '上一项传输正在结束，请稍后重试。',
};

export class RemoteFiles {
  constructor() {
    this.button = document.querySelector('#files-open');
    this.panel = document.querySelector('#files-panel');
    this.input = document.querySelector('#files-input');
    this.upload = document.querySelector('#files-upload');
    this.refresh = document.querySelector('#files-refresh');
    this.list = document.querySelector('#files-outbox');
    this.status = document.querySelector('#files-status');
    this.limit = document.querySelector('#files-limit');
    this.lease = null;
    this.capability = null;
    this.request = null;

    this.button.addEventListener('click', () => {
      if (!this.lease || !this.capability) return;
      this.panel.showModal();
      void this.load();
    });
    this.panel.addEventListener('close', () => this.clear());
    this.input.addEventListener('change', () => this.render());
    this.upload.addEventListener('click', () => void this.send());
    this.refresh.addEventListener('click', () => void this.load());
    this.render();
  }

  update(lease, capability) {
    if (this.lease !== lease || !capability) {
      if (this.panel.open) this.panel.close();
      this.clear();
    }
    this.lease = lease;
    this.capability = capability;
    this.render();
  }

  clear() {
    this.request?.abort();
    this.request = null;
    this.input.value = '';
    this.status.textContent = '';
    this.list.replaceChildren();
    this.render();
  }

  render() {
    const enabled = Boolean(this.lease && this.capability);
    const busy = this.request !== null;
    const file = this.input.files[0];
    this.button.disabled = !enabled;
    this.button.title = this.capability ? '打开远程文件传输' : '此会话未启用文件传输';
    this.input.disabled = !enabled || busy;
    this.upload.disabled = !enabled || busy || !file || file.size > this.capability.max_bytes;
    this.refresh.disabled = !enabled || busy;
    for (const button of this.list.querySelectorAll('button')) button.disabled = !enabled || busy;
    this.limit.textContent = this.capability ? `单个文件上限 ${this.capability.max_bytes / 1048576} MiB。` : '';
    if (enabled && !busy && file?.size > this.capability.max_bytes) {
      this.limit.textContent = messages.file_size + this.limit.textContent;
    }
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
        throw new Error(messages[error] ?? '文件暂时无法传输，可以重试。');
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
      if (current()) this.status.textContent = error.name === 'TimeoutError' ? messages.file_timeout :
        error instanceof TypeError ? '连接中断或文件已变化，可以重试。' : error.message;
    } finally {
      clearTimeout(timer);
      if (this.request === controller) {
        this.request = null;
        this.render();
      }
    }
  }

  async send() {
    const file = this.input.files[0];
    if (!file || file.size > this.capability?.max_bytes) return;
    await this.perform('正在上传…', async ({post, lease, current}) => {
      const response = await post('/files/upload', {
        headers: {'Content-Type': 'application/octet-stream', 'X-Luma-Lease': lease,
          'X-Luma-Name': encodeURIComponent(file.name)}, body: file,
      });
      await response.json();
      if (!current()) return;
      this.input.value = '';
      this.status.textContent = '已存入远端 Remote Inbox。';
    });
  }

  async load() {
    await this.perform('正在读取远端发件箱…', async ({json, current}) => {
      const response = await json('/files/list');
      const {files, truncated} = await response.json();
      if (!current()) return;
      this.list.replaceChildren(...files.map(file => {
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.textContent = file.name;
        button.title = `下载 ${file.name}`;
        button.addEventListener('click', () => void this.receive(file));
        const size = document.createElement('span');
        size.textContent = `${file.bytes.toLocaleString()} B`;
        item.append(button, size);
        return item;
      }));
      this.status.textContent = truncated ? '仅显示部分文件，请整理远端发件箱。' :
        files.length ? '' : '远端发件箱没有可下载的文件。';
    });
  }

  async receive(file) {
    await this.perform('正在下载…', async ({json, current}) => {
      const response = await json('/files/download', {name: file.name, revision: file.revision});
      const blob = await response.blob();
      if (!current()) return;
      if (blob.size !== file.bytes) throw new Error('下载不完整，请刷新后重试。');
      const href = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = href;
      link.download = file.name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
      this.status.textContent = '文件已交给浏览器保存。';
    });
  }
}
