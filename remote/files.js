import { locale, t } from './i18n.js';

const messages = {
  file_name: t('文件名不可传输，请在本机或远端重命名。'),
  file_size: t('文件超过单次传输上限。'),
  file_exists: t('收件箱已有同名文件，原件已保留。'),
  file_reveal_failed: t('无法定位，文件可能已移动。请在远端文件管理器中查看收件箱。'),
  inbox_full: t('远端收件箱已满，请移出文件后重试。'),
  file_changed: t('远端文件已变化，请刷新列表后重试。'),
  file_offset: t('无法从上次的位置继续，请重新下载。'),
  file_upload_offset: t('上传位置已变化，请重试。'),
  file_upload_identity: t('上传记录已变化，请重试。'),
  file_timeout: t('文件传输超时，可以重试。'),
  files_locked: t('桌面已锁定，解锁后再传输。'),
  files_busy: t('上一项传输正在结束，请稍后重试。'),
  archive_limits: t('请选择限额内的文件。'),
  archive_changed: t('归档内容已变化，请重新选择文件。'),
  archive_names: t('ZIP 中的文件名冲突或包含不兼容字符，请在远端重命名。'),
  archive_mount: t('文件夹包含其他挂载位置，请将所需文件复制到发件箱后重试。'),
  directory_structure: t('文件夹层级无效，请重新选择一个文件夹。'),
};
const DEFAULT_ERROR = t('文件暂时无法传输，可以重试。');
const TRANSFER_PAUSED = new DOMException('Transfer paused', 'AbortError');
const FILE_SLOT_GRACE_MS = 3000;
const CONTINUE_UPLOAD = new Set(['file_name', 'file_size', 'file_exists']);
const progressNumber = new Intl.NumberFormat(locale, {maximumFractionDigits: 2});

function fileError(code) {
  const error = new Error(messages[code] ?? DEFAULT_ERROR);
  error.code = code;
  return error;
}

function sameEntry(file, previous) {
  return file && previous && file.name === previous.name && file.revision === previous.revision && file.bytes === previous.bytes;
}

const encoding = new TextEncoder();
const unsupported = /[/\\\p{Cc}\p{Cf}\p{Cs}]/u;

function validName(name) {
  return name && name.trim() === name && !name.startsWith('.') && !unsupported.test(name) &&
    encoding.encode(name).length <= 240;
}

export function copyName(name, folder) {
  name = Array.from(name.trim()).filter(c => !unsupported.test(c)).join('').replace(/^\.+/, '').trim() || t('副本');
  const dot = folder ? -1 : name.lastIndexOf('.');
  const extension = dot > 0 && encoding.encode(name.slice(dot)).length < 220;
  const base = extension ? name.slice(0, dot) : name;
  const suffix = extension ? name.slice(dot) : '';
  const sequence = base.match(/ \((\d{1,6})\)$/);
  const next = sequence ? Number(sequence[1]) + 1 : 2;
  const ending = ' (' + next + ')' + suffix;
  let remaining = 240 - encoding.encode(ending).length;
  let stem = '';
  for (const c of sequence ? base.slice(0, sequence.index) : base) {
    remaining -= encoding.encode(c).length;
    if (remaining < 0) break;
    stem += c;
  }
  return (stem.trim() || t('副本')) + ending;
}

// Keep a single mutable block even when a fetch returns thousands of tiny
// chunks. Completed immutable Blobs can be composed without reading them
// back into a second file-sized ArrayBuffer. No persistent browser storage.
const BLOCK_BYTES = 1024 * 1024;
const LEGACY_DOWNLOAD_BYTES = 32 * BLOCK_BYTES;

class DownloadBuffer {
  constructor(size) {
    this.byteLength = size;
    this.parts = [];
    this.block = new Uint8Array(Math.min(size, BLOCK_BYTES));
    this.used = 0;
  }

  append(bytes) {
    for (let at = 0; at < bytes.byteLength;) {
      const count = Math.min(this.block.byteLength - this.used, bytes.byteLength - at);
      this.block.set(bytes.subarray(at, at + count), this.used);
      at += count;
      this.used += count;
      if (this.used === this.block.byteLength) {
        this.parts.push(new Blob([this.block]));
        this.used = 0;
      }
    }
  }

  finish(type) {
    if (this.used) this.parts.push(new Blob([this.block.subarray(0, this.used)]));
    return new Blob(this.parts, {type});
  }
}

export class RemoteFiles {
  constructor(focusDesktop) {
    this.focusDesktop = focusDesktop;
    this.button = document.querySelector('#files-open');
    this.panel = document.querySelector('#files-panel');
    this.backgroundButton = document.querySelector('#files-background');
    this.pauseButton = document.querySelector('#files-pause');
    this.resumeButton = document.querySelector('#files-resume-download');
    this.backgroundLabel = document.querySelector('#files-background-label');
    this.backgroundStatus = document.querySelector('#files-background-status');
    this.uploadSection = document.querySelector('#files-upload-section');
    this.downloadSection = document.querySelector('#files-download-section');
    this.input = document.querySelector('#files-input');
    this.chosen = document.querySelector('#files-chosen');
    this.folderResult = document.querySelector('#files-folder-result');
    this.upload = document.querySelector('#files-upload');
    this.folderInput = document.querySelector('#files-folder-input');
    this.folderUpload = document.querySelector('#files-folder-upload');
    this.folderDrop = document.querySelector('#files-folder-drop');
    this.folderDrop.hidden = typeof window.DataTransferItem?.prototype.webkitGetAsEntry !== 'function';
    this.refresh = document.querySelector('#files-refresh');
    this.archive = document.querySelector('#files-archive');
    this.searchForm = document.querySelector('#files-search');
    this.searchInput = document.querySelector('#files-search-input');
    this.searchSubmit = document.querySelector('#files-search-submit');
    this.searchClear = document.querySelector('#files-search-clear');
    this.selectionReview = document.querySelector('#files-selection');
    this.selectionSummary = this.selectionReview.querySelector('summary');
    this.selectionList = this.selectionReview.querySelector('ul');
    this.list = document.querySelector('#files-outbox');
    this.results = document.querySelector('#files-results');
    this.status = document.querySelector('#files-status');
    this.revealNotice = document.querySelector('#file-reveal-notice');
    this.transferProgress = document.querySelector('#files-transfer-progress');
    this.progressBar = document.querySelector('#files-progress');
    this.progressText = document.querySelector('#files-progress-text');
    this.limit = document.querySelector('#files-limit');
    this.lease = null;
    this.capability = null;
    this.source = null;
    this.partial = null;
    this.uploadAttempt = null;
    this.folder = null;
    this.folderAttempt = null;
    this.request = null;
    this.backgrounded = false;
    this.transferActive = false;
    this.fileSlotRetryUntil = 0;
    this.pauseUpload = null;
    this.pauseCompletion = null;
    this.displayTransition = null;
    this.downloadFetch = null;
    this.downloadWaiting = false;
    this.queue = [];
    this.query = '';
    this.selected = new Map();
    this.resultRows = new Map();
    this.conflicts = new Map();
    this.retry = false;

    const openPanel = () => {
      if (!this.lease || !this.capability || this.panel.open) return;
      const restoring = this.backgrounded;
      // A previous opening's close event can still be queued.
      if (!restoring) this.clear();
      this.panel.showModal();
      this.backgrounded = false;
      if (restoring) this.render();
      else if (this.capability.download) void this.load();
    };
    this.button.addEventListener('click', openPanel);
    const desktop = document.querySelector('#desktop');
    const canDrop = () => this.lease && this.capability?.upload && !this.panel.open &&
      !this.request && !this.backgrounded && !this.uploadAttempt && !this.folderAttempt &&
      !desktop.inert && !this.folderDrop.hidden;
    desktop.addEventListener('dragover', event => {
      if (!event.dataTransfer?.types.includes('Files')) return;
      event.preventDefault();
      const ready = Boolean(canDrop());
      event.dataTransfer.dropEffect = ready ? 'copy' : 'none';
      desktop.classList.toggle('file-drop-ready', ready);
    });
    desktop.addEventListener('dragleave', event => {
      if (!desktop.contains(event.relatedTarget)) desktop.classList.remove('file-drop-ready');
    });
    desktop.addEventListener('drop', event => {
      desktop.classList.remove('file-drop-ready');
      const data = event.dataTransfer;
      if (!data?.types.includes('Files')) return;
      event.preventDefault();
      if (!canDrop()) return;
      // A directory can appear as a zero-byte File. Reject the whole mixed
      // selection rather than silently discarding part of it.
      const items = Array.from(data.items).filter(item => item.kind === 'file');
      const oversized = items.length > this.capability.batch_files;
      const valid = !oversized && items.length && items.length === data.files.length &&
        items.every(item => item.webkitGetAsEntry()?.isFile);
      openPanel();
      if (!this.panel.open) return;
      if (!valid) {
        const row = document.createElement('li');
        row.textContent = oversized ? messages.archive_limits : t('请只拖入普通文件。传输目录请使用「选择文件夹」。');
        this.results.append(row);
        return;
      }
      this.input.files = data.files;
      this.pickFiles();
      for (const file of this.queue) this.uploadResult(file, t('等待确认上传'));
    });
    this.backgroundButton.addEventListener('click', () => {
      if (!this.transferActive || !this.panel.open) return;
      this.backgrounded = true;
      this.panel.close();
      this.render();
    });
    this.pauseButton.addEventListener('click', () => {
      if (!this.transferActive || !this.panel.open || this.request.signal.aborted) return;
      this.fileSlotRetryUntil = performance.now() + FILE_SLOT_GRACE_MS;
      this.pauseCompletion = this.pauseUpload?.() ?? null;
      this.request.abort(TRANSFER_PAUSED);
    });
    this.resumeButton.addEventListener('click', () => {
      if (this.resumeButton.disabled) return;
      const partial = this.partial;
      if (partial.archive) void this.receiveArchive();
      else if (partial.directory) void this.receiveFolder(partial.directory);
      else void this.receive(partial.file);
    });
    this.panel.addEventListener('close', () => {
      if (!this.panel.open && !this.backgrounded) this.clear();
    });
    this.input.addEventListener('change', () => this.pickFiles());
    this.upload.addEventListener('click', () => void this.send());
    this.folderInput.addEventListener('change', () => this.pickFolder());
    this.folderUpload.addEventListener('click', () => void this.sendFolder());
    this.folderDrop.addEventListener('dragover', event => { event.preventDefault(); });
    this.folderDrop.addEventListener('drop', event => {
      event.preventDefault();
      if (this.folderDrop.getAttribute('aria-disabled') === 'true') return;
      const items = Array.from(event.dataTransfer.items).filter(item => item.kind === 'file');
      const root = items.length === 1 ? items[0].webkitGetAsEntry() : null;
      if (!root?.isDirectory) {
        this.status.textContent = messages.directory_structure;
        return;
      }
      void this.readFolder(root);
    });
    this.refresh.addEventListener('click', () => void this.load());
    this.archive.addEventListener('click', () => void this.receiveArchive());
    this.searchForm.addEventListener('submit', event => {
      event.preventDefault();
      void this.load(this.searchInput.value.trim());
    });
    this.searchClear.addEventListener('click', () => {
      this.searchInput.value = '';
      this.searchInput.focus();
      void this.load('');
    });
    this.selectionReview.addEventListener('toggle', () => this.renderSelectionSummary());
    this.render();
  }

  pickFiles() {
    if (!this.capability?.upload) return;
    this.uploadAttempt = null;
    this.queue = Array.from(this.input.files);
    this.retry = false;
    this.results.replaceChildren();
    this.resultRows.clear();
    this.conflicts.clear();
    this.status.textContent = '';
    this.render();
  }

  update(lease, capability, source, resizing) {
    // Checkpoints belong to one desktop and one set of transfer permissions.
    const resetTransfers = this.source !== source || this.capability?.upload !== capability?.upload ||
      this.capability?.download !== capability?.download;
    if (!capability || resetTransfers || (!source && this.lease !== lease)) {
      this.partial = null;
      this.uploadAttempt = null;
      this.folder = null;
      this.folderAttempt = null;
    }
    if (this.lease !== lease || resetTransfers || !capability) {
      clearTimeout(this.revealTimer);
      this.revealNotice.textContent = '';
      if (this.panel.open) this.panel.close();
      this.clear();
    }
    if (!lease || !capability?.upload) document.querySelector('#desktop').classList.remove('file-drop-ready');
    this.lease = lease;
    this.capability = capability;
    this.source = source;
    if (resizing && !this.displayTransition) {
      this.displayTransition = new AbortController();
      if (!this.partial || this.partial.received < this.partial.buffer.byteLength) this.downloadFetch?.abort();
    } else if (!resizing && this.displayTransition) {
      const transition = this.displayTransition;
      this.displayTransition = null;
      transition.abort();
    }
    this.render();
  }

  clear() {
    this.request?.abort();
    this.request = null;
    this.backgrounded = false;
    this.transferActive = false;
    this.fileSlotRetryUntil = 0;
    this.pauseUpload = null;
    this.pauseCompletion = null;
    this.downloadFetch = null;
    this.downloadWaiting = false;
    if (!this.partial?.received || this.partial.received === this.partial.buffer.byteLength) this.partial = null;
    this.input.value = '';
    this.folderInput.value = '';
    this.query = '';
    this.searchInput.value = '';
    this.status.textContent = '';
    this.transferProgress.hidden = true;
    this.list.replaceChildren();
    this.selectionReview.open = false;
    this.selectionList.replaceChildren();
    this.results.replaceChildren();
    this.resultRows.clear();
    this.folderResult.replaceChildren();
    this.folderConflict = false;
    this.selected.clear();
    this.retry = this.uploadAttempt !== null;
    if (this.retry) {
      for (const file of this.queue) {
        const code = this.conflicts.get(file);
        this.uploadResult(file, messages[code] ?? t('等待继续上传。'), code);
      }
    } else {
      this.queue = [];
      this.conflicts.clear();
    }
    this.render();
  }

  render() {
    const enabled = Boolean(this.lease && this.capability);
    const busy = this.request !== null;
    const upload = enabled && this.capability.upload;
    const download = enabled && this.capability.download;
    this.uploadSection.hidden = this.results.hidden = !this.capability?.upload;
    this.downloadSection.hidden = !this.capability?.download;
    this.button.disabled = !enabled;
    this.button.title = this.capability ? t('打开远程文件传输') : t('此会话未启用文件传输');
    this.backgroundButton.hidden = this.pauseButton.hidden = !this.transferActive;
    const pending = this.partial?.received > 0 && this.partial.received < this.partial.buffer.byteLength;
    this.resumeButton.disabled = this.resumeButton.hidden = !download || busy || !pending;
    this.resumeButton.title = pending ? this.partial.name : '';
    this.backgroundLabel.hidden = !this.backgrounded;
    const transferLabel = this.downloadWaiting ? t('等待画面') : t('传输中');
    this.backgroundLabel.textContent = this.backgrounded ? (busy ? transferLabel : t('查看结果')) : '';
    const announcement = this.backgrounded ?
      (busy && !this.downloadWaiting ? t('文件正在后台传输。') : this.status.textContent) : '';
    if (this.backgroundStatus.textContent !== announcement) this.backgroundStatus.textContent = announcement;
    this.input.disabled = !upload || busy;
    const allowFolder = upload && Boolean(this.capability.directory_entries);
    this.folderInput.disabled = !allowFolder || busy || !('webkitdirectory' in this.folderInput);
    this.folderUpload.disabled = !allowFolder || busy || !this.folder || this.folderConflict || Boolean(this.folderError(this.folder));
    const folderAction = this.folderAttempt ? t('继续上传文件夹') : t('上传文件夹');
    this.folderUpload.textContent = this.folder
      ? t('{action}「{name}」', {action: folderAction, name: this.folder.name}) : folderAction;
    this.folderUpload.title = this.folder?.name ?? '';
    this.folderDrop.setAttribute('aria-disabled', String(!allowFolder || busy));
    const uploadError = this.capability && this.limitError(this.queue, 'size');
    const selected = Array.from(this.selected.values());
    const downloadError = this.capability && this.limitError(selected, 'bytes');
    const remaining = this.queue.length - this.conflicts.size;
    this.chosen.textContent = this.queue.length === 1 ? this.queue[0].name :
      this.queue.length ? t('已选 {count} 个', {count: this.queue.length}) : '';
    this.chosen.title = this.chosen.textContent;
    this.upload.disabled = !upload || busy || !remaining || Boolean(uploadError);
    this.upload.textContent = !remaining && this.conflicts.size ? t('请先改名') :
      this.retry ? t('重试剩余 {count} 个文件', {count: remaining}) :
      this.queue.length > 1 ? t('上传 {count} 个文件', {count: this.queue.length}) : t('上传');
    for (const row of [this.results, this.folderResult]) {
      for (const control of row.querySelectorAll('input, button')) {
        control.disabled = !upload || busy || Boolean(this.displayTransition) ||
          Boolean(this.uploadAttempt && control.closest('.rename-upload'));
      }
    }
    this.refresh.disabled = !download || busy;
    this.searchInput.disabled = this.searchSubmit.disabled = this.searchClear.disabled = !download || busy;
    this.archive.disabled = !download || busy || selected.length < 2 || Boolean(downloadError);
    this.archive.textContent = selected.length > 1 ? t('下载 ZIP（{count}）', {count: selected.length}) : t('下载 ZIP');
    this.renderSelectionSummary();
    for (const button of this.selectionList.querySelectorAll('button')) button.disabled = !download || busy;
    for (const button of this.list.querySelectorAll('button')) button.disabled = !download || busy;
    for (const choice of this.list.querySelectorAll('input')) {
      choice.checked = this.selected.has(choice.dataset.name);
      choice.disabled = !download || busy || (!choice.checked && this.selected.size >= this.capability.max_items);
    }
    this.limit.textContent = this.capability ?
      t('单文件 {size} MiB。每批最多 {count} 个、{total} MiB，批量和文件夹内每个文件限 {member} MiB。', {
        size: this.capability.max_bytes / 1048576, count: this.capability.batch_files,
        total: this.capability.batch_bytes / 1048576, member: this.memberLimit() / 1048576,
      }) : '';
    if (uploadError || downloadError) this.limit.textContent += ' ' + (uploadError || downloadError);
  }

  memberLimit() {
    return this.capability.member_bytes ?? this.capability.max_bytes;
  }

  limitError(files, sizeKey) {
    if (files.length === 1 && sizeKey === 'size') {
      return files[0].size > this.capability.max_bytes ? messages.file_size : '';
    }
    if (files.some(file => file[sizeKey] > this.memberLimit())) return t('大文件请单独传输。');
    if (files.length > this.capability.batch_files ||
        files.reduce((total, file) => total + file[sizeKey], 0) > this.capability.batch_bytes) {
      return messages.archive_limits;
    }
    return '';
  }

  showProgress(value, total, direction) {
    this.transferProgress.hidden = total === 0;
    if (total === 0) return;
    const divisor = total >= 1048576 ? 1048576 : total >= 1024 ? 1024 : 1;
    const unit = divisor === 1048576 ? 'MiB' : divisor === 1024 ? 'KiB' : 'B';
    const amount = `${progressNumber.format(value / divisor)} / ${progressNumber.format(total / divisor)} ${unit}`;
    const label = direction === 'upload' && value === total ? t('等待远端确认保存…') : amount;
    this.progressBar.max = total;
    this.progressBar.value = value;
    if (this.progressText.textContent !== label) {
      this.progressBar.setAttribute('aria-valuetext', label);
      this.progressText.textContent = label;
    }
  }

  async perform(direction, loading, work, {bytes = 0, transfer = false} = {}) {
    if (!this.panel.open || !this.lease || !this.capability?.[direction] || this.request) return;
    const controller = new AbortController();
    const lease = this.lease;
    this.request = controller;
    this.transferActive = transfer;
    const current = () => this.request === controller && this.lease === lease && (this.panel.open || this.backgrounded);
    const budgetRate = this.capability.transfer_budget_bytes_per_second;
    const transferMs = Number.isSafeInteger(budgetRate) && budgetRate > 0 ? Math.ceil(1000 * bytes / budgetRate) : 0;
    const timer = setTimeout(() => controller.abort(new DOMException('Timeout', 'TimeoutError')), 95000 + transferMs);
    const retryBusyUntil = this.fileSlotRetryUntil;
    const post = async (path, options, signal = controller.signal) => {
      for (;;) {
        const response = await fetch(path, {method: 'POST', ...options, signal});
        if (response.ok) return response;
        const {error} = await response.json();
        if (error === 'files_locked' && current()) {
          this.partial = this.uploadAttempt = this.folder = this.folderAttempt = null;
          this.clear();
          this.status.textContent = messages.files_locked;
        }
        // A paused connection can still be releasing the gateway's file slot.
        if (error !== 'files_busy' || performance.now() >= retryBusyUntil) throw fileError(error);
        await new Promise(resolve => setTimeout(resolve, 100));
      }
    };
    const json = (path, data = {}, signal = controller.signal) => post(path, {
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease, ...data}),
    }, signal);
    this.status.textContent = loading;
    const startingControl = document.activeElement;
    let focusedControl = startingControl;
    this.render();
    if (!this.panel.contains(focusedControl) || !focusedControl.disabled) focusedControl = null;
    // Disabling the action can blur it. Honor any later focus choice while the request runs.
    const relinquishFocus = event => {
      if (event.target !== focusedControl) focusedControl = null;
    };
    if (focusedControl) this.panel.addEventListener('focusin', relinquishFocus);
    try {
      await work({post, json, lease, current, signal: controller.signal});
    } catch (error) {
      if (current()) this.status.textContent = this.errorText(error);
    } finally {
      clearTimeout(timer);
      this.panel.removeEventListener('focusin', relinquishFocus);
      if (this.request === controller && this.pauseCompletion) {
        const confirmed = await this.pauseCompletion;
        if (current()) {
          if (!confirmed) this.status.textContent = t('远端未确认暂停，可以重试。');
          this.fileSlotRetryUntil = performance.now() + FILE_SLOT_GRACE_MS;
        }
      }
      if (this.request === controller) {
        const active = document.activeElement;
        let target = active === this.pauseButton ? startingControl : focusedControl;
        const restoreFocus = target && this.panel.open && current();
        this.request = null;
        this.transferActive = false;
        this.pauseCompletion = null;
        this.transferProgress.hidden = true;
        this.render();
        if (restoreFocus && document.hasFocus() &&
            (document.activeElement === document.body || document.activeElement === target ||
             document.activeElement === this.pauseButton)) {
          if (target.disabled) {
            if (target === this.upload) target = this.results.querySelector('input:enabled') || this.input;
            else if (target === this.folderUpload) target = this.folderResult.querySelector('input:enabled') || this.folderInput;
            else if (target === this.resumeButton) target = this.refresh;
          }
          if (this.panel.contains(target) && !target.disabled) target.focus();
        }
      }
    }
  }

  errorText(error) {
    if (error === TRANSFER_PAUSED) return t('传输已暂停，可以继续。');
    if (error.name === 'TimeoutError') return messages.file_timeout;
    return error instanceof TypeError || error.name === 'AbortError' ?
      t('连接中断或文件已变化，可以重试。') : error.message;
  }

  folderError({name, entries}) {
    const limits = this.capability;
    if (entries.length >= limits.directory_entries) return messages.archive_limits;
    let total = 0;
    for (const {path, file} of entries) {
      if (path.some(part => !validName(part))) return t('文件夹内有不支持的名称，请在本机改名后重新选择。');
      if (path.length + (file ? 0 : 1) > limits.directory_depth ||
          encoding.encode([name, ...path].join('/')).length > limits.directory_path_bytes) return messages.archive_limits;
      if (file) {
        if (file.size > this.memberLimit()) return messages.file_size;
        total += file.size;
        if (total > limits.batch_bytes) return messages.archive_limits;
      }
    }
    return '';
  }

  pickFolder() {
    if (!this.panel.open || !this.lease || !this.capability?.upload || !this.capability.directory_entries || this.request) return;
    this.folder = null;
    this.folderAttempt = null;
    this.folderConflict = false;
    this.folderResult.replaceChildren();
    const files = Array.from(this.folderInput.files);
    if (files.length) {
      const entries = [];
      const visited = new Set();
      const name = files[0].webkitRelativePath.split('/')[0];
      for (const file of files) {
        const [root, ...path] = file.webkitRelativePath.split('/');
        if (!name || root !== name || !path.length) {
          this.status.textContent = messages.directory_structure;
          this.render();
          return;
        }
        for (let depth = 1; depth < path.length; depth++) {
          const parent = path.slice(0, depth);
          const key = parent.join('/');
          if (!visited.has(key)) {
            visited.add(key);
            entries.push({path: parent, file: null});
          }
        }
        entries.push({path, file});
        if (entries.length >= this.capability.directory_entries) {
          this.status.textContent = messages.archive_limits;
          this.render();
          return;
        }
      }
      this.folder = {name, entries};
    }
    this.status.textContent = this.folder ? this.folderError(this.folder) : '';
    this.render();
  }

  async readFolder(root) {
    await this.perform('upload', t('正在读取文件夹…'), async ({current}) => {
      this.folder = null;
      this.folderAttempt = null;
      const entries = [];
      const limits = this.capability;
      async function visit(entry, path) {
        if (!current()) return;
        if ((path.length && entries.length >= limits.directory_entries - 1) ||
            path.length + Number(entry.isDirectory) > limits.directory_depth) {
          throw new Error(messages.archive_limits);
        }
        if (entry.isFile) {
          const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
          if (current()) entries.push({path, file});
        } else if (entry.isDirectory) {
          if (path.length) entries.push({path, file: null});
          const reader = entry.createReader();
          while (current()) {
            const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
            if (!children.length) break;
            for (const child of children) await visit(child, [...path, child.name]);
          }
        }
      }
      await visit(root, []);
      if (!current()) return;
      this.folder = {name: root.name, entries};
      this.folderConflict = false;
      this.folderResult.replaceChildren();
      this.folderInput.value = '';
      this.status.textContent = this.folderError(this.folder);
    });
  }

  async sendFolder() {
    const folder = this.folder;
    if (!folder || !this.capability?.directory_entries || this.folderError(folder)) return;
    const bytes = folder.entries.reduce((total, {file}) => total + (file?.size ?? 0), this.capability.directory_manifest_bytes);
    const retry = this.folderAttempt !== null;
    await this.perform('upload', retry ? t('正在续传文件夹…') : t('正在上传文件夹…'), async io => {
      if (!retry) {
        const entries = folder.entries.map(({path, file}) => ({path, size: file?.size ?? null}));
        const encoded = new TextEncoder().encode(JSON.stringify({name: folder.name, entries}));
        if (encoded.byteLength > this.capability.directory_manifest_bytes) throw new Error(messages.archive_limits);
        const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', encoded));
        if (!io.current()) return;
        io.signal.throwIfAborted();
        const revision = Array.from(digest, value => value.toString(16).padStart(2, '0')).join('');
        const files = folder.entries.flatMap(({file}) => file ? [file] : []);
        this.folderAttempt = {ticket: crypto.randomUUID().replaceAll('-', ''), body: new Blob([encoded, ...files]),
          manifest: {manifest_bytes: encoded.byteLength, manifest_revision: revision}};
      }
      const {ticket, body, manifest} = this.folderAttempt;
      try {
        if (!await this.uploadBlob(folder.name, body, ticket, retry, io, manifest)) return;
      } catch (failure) {
        const error = io.signal.aborted ? io.signal.reason : failure;
        if (io.current() && (error.code === 'file_upload_identity' || CONTINUE_UPLOAD.has(error.code))) {
          this.folderAttempt = null;
          if (error.code === 'file_exists' || error.code === 'file_name') {
            this.folderConflict = true;
            this.renameAction(this.folderResult, folder, true);
          }
        }
        throw error;
      }
      this.folder = null;
      this.folderAttempt = null;
      this.folderInput.value = '';
      this.status.textContent = t('文件夹已存入远端收件箱。');
      this.folderResult.textContent = folder.name;
      this.revealAction(this.folderResult, folder.name);
    }, {bytes, transfer: true});
  }

  async uploadBlob(name, body, ticket, retry, {post, json, lease, current, signal}, manifest = {}) {
    const offer = {ticket, name, size: body.size, ...manifest};
    const progress = retry ? await (await json('/files/upload/progress', offer)).json() : {offset: 0, complete: false};
    if (!current()) return false;
    signal.throwIfAborted();
    const {offset, complete} = progress;
    if (!Number.isSafeInteger(offset) || offset < 0 || offset > body.size ||
        typeof complete !== 'boolean' || (complete && offset !== body.size)) {
      throw new Error(t('无法确认上传进度，请重试。'));
    }
    if (!complete) {
      const headers = {'Content-Type': 'application/octet-stream', 'X-Luma-Lease': lease,
        'X-Luma-Name': encodeURIComponent(name), 'X-Luma-Upload': ticket,
        'X-Luma-Upload-Size': String(body.size), 'X-Luma-Upload-Offset': String(offset)};
      if (manifest.manifest_bytes) {
        headers['X-Luma-Manifest-Bytes'] = String(manifest.manifest_bytes);
        headers['X-Luma-Manifest-Revision'] = manifest.manifest_revision;
      }
      const monitor = new AbortController();
      let timer;
      let observed = offset;
      this.showProgress(observed, body.size, 'upload');
      const observing = () => current() && !monitor.signal.aborted;
      const poll = async () => {
        if (!observing()) return;
        try {
          const response = await json('/files/upload/progress', {...offer, live: true}, monitor.signal);
          const {offset: received} = await response.json();
          if (observing() && Number.isSafeInteger(received) && received > observed && received <= body.size) {
            observed = received;
            this.showProgress(observed, body.size, 'upload');
          }
        } catch {
          // The transfer itself decides whether the upload succeeded or needs a retry.
        }
        if (observing() && observed < body.size) timer = setTimeout(poll, 1000);
      };
      if (offset < body.size) timer = setTimeout(poll, 1000);
      const pause = () => json('/files/upload/progress', {...offer, pause: true}, AbortSignal.timeout(3500))
        .then(() => true, () => false);
      this.pauseUpload = pause;
      try {
        const saved = await (await post('/files/upload/resume', {headers, body: body.slice(offset)})).json();
        if (saved?.complete !== true || saved.offset !== body.size) throw new Error(t('上传未完成，可以继续。'));
      } finally {
        if (this.pauseUpload === pause) this.pauseUpload = null;
        clearTimeout(timer);
        monitor.abort();
      }
    }
    return current();
  }

  async send() {
    if (!this.queue.length || !this.capability || this.limitError(this.queue, 'size')) return;
    const files = this.queue.filter(file => !this.conflicts.has(file));
    if (!files.length) return;
    // The gateway keeps one checkpoint. Resolve it before retrying an
    // earlier name conflict, which would otherwise replace its ticket.
    const pending = files.indexOf(this.uploadAttempt?.file);
    if (pending > 0) files.unshift(files.splice(pending, 1)[0]);
    const bytes = files.reduce((total, file) => total + file.size, 0);
    await this.perform('upload', t('正在上传…'), async io => {
      const {current, signal} = io;
      let completed = 0;
      let latest = '';
      for (let i = 0; i < files.length && current(); i++) {
        const file = files[i];
        this.transferProgress.hidden = true;
        this.status.textContent = t('正在上传 {index} / {total}…', {index: i + 1, total: files.length});
        try {
          signal.throwIfAborted();
          const resuming = this.uploadAttempt?.file === file;
          if (!resuming) this.uploadAttempt = {file, ticket: crypto.randomUUID().replaceAll('-', '')};
          const ticket = this.uploadAttempt.ticket;
          if (!await this.uploadBlob(file.name, file, ticket, resuming, io)) return;
          this.uploadAttempt = null;
          this.queue = this.queue.filter(item => item !== file);
          latest = t('已存入远端收件箱。');
          this.uploadResult(file, t('已上传'), 'saved');
          completed++;
        } catch (failure) {
          if (!current()) return;
          const error = signal.aborted ? signal.reason : failure;
          latest = this.errorText(error);
          if (error.code === 'file_exists' || error.code === 'file_name') this.conflicts.set(file, error.code);
          this.uploadResult(file, files.length === 1 && this.conflicts.has(file) ? t('请修改上传名称') : latest, error.code);
          if (error.code === 'file_upload_identity' || CONTINUE_UPLOAD.has(error.code)) this.uploadAttempt = null;
          if (!CONTINUE_UPLOAD.has(error.code)) break;
        }
      }
      if (current()) {
        this.input.value = '';
        this.retry = Boolean(this.queue.length);
        const stopped = signal.reason === TRANSFER_PAUSED && this.retry ? t('传输已暂停。') : '';
        this.status.textContent = files.length === 1 ? latest :
          [stopped, t('已上传 {done} 个，剩余 {left} 个。', {done: completed, left: this.queue.length})]
            .filter(Boolean).join(' ');
      }
    }, {bytes, transfer: true});
  }

  renameAction(row, file, folder = false) {
    const form = document.createElement('form');
    form.className = 'rename-upload';
    const field = document.createElement('input');
    field.setAttribute('aria-label', t('新名称 {name}', {name: file.name}));
    field.value = copyName(file.name, folder);
    field.required = true;
    const submit = document.createElement('button');
    submit.textContent = t('改名上传');
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (this.request || submit.disabled) return;
      const name = field.value.trim();
      if (name === file.name || !validName(name)) {
        this.status.textContent = t('请使用不同的新名称，不含路径，最多 240 字节。');
        field.focus();
        return;
      }
      if (folder) {
        const error = this.folderError({...file, name});
        if (error) {
          this.status.textContent = error;
          field.focus();
          return;
        }
        this.folderConflict = false;
        file.name = name;
        row.replaceChildren();
        void this.sendFolder();
      } else {
        const renamed = new File([file], name, { type: file.type, lastModified: file.lastModified });
        this.conflicts.delete(file);
        this.queue[this.queue.indexOf(file)] = renamed;
        this.resultRows.delete(file);
        this.resultRows.set(renamed, row);
        row.textContent = t('{name} · 等待上传', {name});
        void this.send();
      }
    });
    form.append(field, submit);
    row.append(form);
  }

  revealAction(row, name) {
    if (!this.capability.reveal) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = t('在远端定位');
    button.setAttribute('aria-label', t('在远端定位 {name}', {name}));
    button.addEventListener('click', () => this.perform('upload', t('正在打开收件箱…'), async ({json, current}) => {
      await json('/files/reveal', {name});
      if (!current()) return;
      this.panel.close();
      this.focusDesktop();
      this.revealNotice.textContent = t('已切换到远端收件箱。');
      clearTimeout(this.revealTimer);
      this.revealTimer = setTimeout(() => { this.revealNotice.textContent = ''; }, 4200);
    }));
    row.append(button);
  }

  uploadResult(file, result, code) {
    let item = this.resultRows.get(file);
    if (!item) {
      item = document.createElement('li');
      this.resultRows.set(file, item);
      this.results.append(item);
    }
    item.textContent = `${file.name} · ${result}`;
    if (code === 'saved') this.revealAction(item, file.name);
    else if (this.conflicts.has(file)) this.renameAction(item, file);
  }

  renderSelectionSummary() {
    const text = t('已选 {count} 项', {count: this.selected.size});
    if (this.selectionSummary.textContent !== text) this.selectionSummary.textContent = text;
    this.selectionReview.hidden = !this.selected.size && !this.selectionReview.open;
  }

  setSelected(file, checked) {
    if (this.partial?.archive) {
      this.partial = null;
      this.status.textContent = '';
    }
    if (checked) this.selected.set(file.name, file);
    else this.selected.delete(file.name);
    this.renderSelectedFiles();
    this.render();
  }

  renderSelectedFiles() {
    const rows = Array.from(this.selected.values(), (file, index) => {
      const item = document.createElement('li');
      const name = document.createElement('span');
      name.textContent = file.name;
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = t('取消选择');
      remove.setAttribute('aria-label', t('取消选择 {name}', {name: file.name}));
      remove.addEventListener('click', () => {
        const restoreFocus = document.activeElement === remove;
        this.setSelected(file, false);
        if (restoreFocus) {
          const buttons = this.selectionList.querySelectorAll('button');
          (buttons[Math.min(index, buttons.length - 1)] ?? this.selectionSummary).focus();
        }
      });
      item.append(name, remove);
      return item;
    });
    this.selectionList.replaceChildren(...rows);
  }

  async load(query = this.query) {
    await this.perform('download', t('正在读取远端发件箱…'), async ({json, current}) => {
      const previousSelection = this.partial?.archive ?? Array.from(this.selected.values());
      const tracked = previousSelection.map(file => file.name);
      const partialItem = this.partial?.directory ?? this.partial?.file;
      if (partialItem && !tracked.includes(partialItem.name)) tracked.push(partialItem.name);
      const response = await json('/files/list', {query, tracked});
      const {files, directories = [], truncated, tracked: retained = [], lock_generation} = await response.json();
      if (!current()) return;
      this.query = query;
      this.searchInput.value = query;
      const entries = new Map([...files, ...directories, ...retained].map(file => [file.name, file]));
      this.selected.clear();
      for (const previous of previousSelection) {
        const file = entries.get(previous.name);
        if (file && sameEntry(file, previous)) this.selected.set(file.name, file);
      }
      const removed = previousSelection.length - this.selected.size;
      let archiveChanged = false;
      if (this.partial && this.partial.generation !== (lock_generation?.toString() ?? null)) {
        this.partial = null;
      } else if (this.partial?.archive) {
        if (removed) {
          this.partial = null;
          archiveChanged = true;
        }
      } else if (partialItem && !sameEntry(entries.get(partialItem.name), partialItem)) {
        archiveChanged = Boolean(this.partial.directory);
        this.partial = null;
      }
      const fileRows = files.map(file => {
        const item = document.createElement('li');
        const choice = document.createElement('input');
        choice.type = 'checkbox';
        choice.dataset.name = file.name;
        choice.setAttribute('aria-label', t('选择 {name}', {name: file.name}));
        choice.addEventListener('change', () => this.setSelected(file, choice.checked));
        const button = document.createElement('button');
        button.textContent = file.name;
        button.title = t('下载 {name}', {name: file.name});
        button.addEventListener('click', () => void this.receive(file));
        const size = document.createElement('span');
        size.textContent = `${file.bytes.toLocaleString(locale)} B`;
        item.append(choice, button, size);
        return item;
      });
      const folderRows = directories.map(folder => {
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = folder.name;
        button.setAttribute('aria-label', t('下载文件夹 {name}', {name: folder.name}));
        button.addEventListener('click', () => void this.receiveFolder(folder));
        const kind = document.createElement('span');
        kind.textContent = t('文件夹 · ZIP');
        item.append(button, kind);
        return item;
      });
      this.list.replaceChildren(...folderRows, ...fileRows);
      this.renderSelectedFiles();
      const listing = truncated ? t('仅显示部分文件，请缩小搜索范围或整理远端发件箱。') :
        files.length || directories.length ? '' : query ? t('没有匹配的文件或文件夹。') : t('远端发件箱没有可下载的文件。');
      const selectionNotice = removed ? t('已取消选择 {count} 项（文件已变更或不再可用）。', {count: removed}) : '';
      this.status.textContent = [
        listing, archiveChanged ? messages.archive_changed : this.resumeMessage(), selectionNotice,
      ].filter(Boolean).join(' ');
    });
  }

  resumeMessage() {
    const partial = this.partial;
    if (!partial?.received) return '';
    return t('已保留 {bytes} 字节，可继续下载「{name}」。', {
      bytes: partial.received.toLocaleString(locale), name: partial.name,
    });
  }

  async receive(file) {
    if (!this.capability || !Number.isSafeInteger(file.bytes) || file.bytes < 0 ||
        file.bytes > this.capability.max_bytes) return;
    const resume = sameEntry(file, this.partial?.file) && this.partial.received > 0;
    await this.perform('download', resume ? t('正在续传…') : t('正在下载…'), async ({json, current, signal}) => {
      if (!resume) this.partial = null;
      await this.download({file, name: file.name, type: 'application/octet-stream'},
        (offset, signal) => json('/files/download', {name: file.name, revision: file.revision, offset}, signal),
        current, signal);
    }, {bytes: file.bytes, transfer: true});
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
    await this.perform('download', resume ? t('正在续传 ZIP…') : t('正在打包和下载…'), async ({json, current, signal}) => {
      if (!resume) this.partial = null;
      await this.download({...plan, type: 'application/zip'},
        (offset, signal) => json(path, {...offer, offset, archive_revision: this.partial?.revision}, signal),
        current, signal);
    }, {bytes: this.capability?.archive_bytes ?? 0, transfer: true});
  }

  async waitForDisplay(current, signal) {
    const previous = this.status.textContent;
    this.status.textContent = t('等待桌面画面，下载将自动继续…');
    this.downloadWaiting = true;
    this.render();
    try {
      while (current() && this.displayTransition && !signal.aborted) {
        const transition = AbortSignal.any([this.displayTransition.signal, signal]);
        await new Promise(resolve => transition.addEventListener('abort', resolve, {once: true}));
      }
    } finally {
      if (current()) {
        this.downloadWaiting = false;
        this.status.textContent = previous;
        this.render();
      }
    }
    signal.throwIfAborted();
  }

  async download(plan, request, current, signal) {
    let resumeDeadline = 0;
    try {
      while (current()) {
        if (this.displayTransition) {
          await this.waitForDisplay(current, signal);
          resumeDeadline = performance.now() + FILE_SLOT_GRACE_MS;
        }
        if (!current()) return;
        signal.throwIfAborted();
        const attempt = new AbortController();
        this.downloadFetch = attempt;
        try {
          await this.downloadResponse(plan, request, current, AbortSignal.any([signal, attempt.signal]));
          return;
        } catch (failure) {
          if (attempt.signal.aborted && !signal.aborted) {
            resumeDeadline = performance.now() + FILE_SLOT_GRACE_MS;
            continue;
          }
          attempt.abort();
          // Allow the interrupted HTTP response to release the gateway's file slot.
          if (failure.code !== 'files_busy' || performance.now() >= resumeDeadline || signal.aborted) throw failure;
          await new Promise(resolve => setTimeout(resolve, 100));
        } finally {
          if (this.downloadFetch === attempt) this.downloadFetch = null;
        }
      }
    } catch (failure) {
      if (!current()) return;
      const error = signal.aborted ? signal.reason : failure;
      const partial = this.partial;
      if (error.code === 'file_changed' || error.code === 'file_offset' || error.code === 'archive_changed' ||
          !partial?.received || partial.received === partial.buffer.byteLength) {
        this.partial = null;
      }
      const message = this.resumeMessage();
      throw message ? new Error(`${this.errorText(error)} ${message}`) : error;
    }
  }

  async downloadResponse(plan, request, current, signal) {
    const offset = this.partial?.received ?? 0;
    const response = await request(offset, signal);
    if (!current()) return;
    const lengthHeader = response.headers.get('Content-Length');
    const length = Number(lengthHeader);
    const size = length + offset;
    const revision = response.headers.get('X-Luma-Archive-Revision');
    const generation = response.headers.get('X-Luma-Lock-Generation');
    const archive = plan.type === 'application/zip';
    const limit = archive ? this.capability.archive_bytes : plan.file.bytes;
    if (!Number.isSafeInteger(length) || length < 0 || String(length) !== lengthHeader ||
        !Number.isSafeInteger(limit) || size > limit || (!archive && size !== limit) ||
        (archive && !/^[a-f0-9]{64}$/.test(revision)) ||
        (this.partial && (size !== this.partial.buffer.byteLength || revision !== this.partial.revision ||
          generation !== this.partial.generation)) ||
        response.headers.get('Content-Type') !== plan.type ||
        response.headers.get('X-Luma-Download-Offset') !== String(offset)) {
      this.partial = null;
      throw new Error(t('下载响应的位置、长度或版本有误，请重新下载。'));
    }
    signal.throwIfAborted();
    if (!response.body?.getReader) {
      // Older browsers can still hand a small, uninterrupted response to the download manager.
      if (offset || size > LEGACY_DOWNLOAD_BYTES) {
        throw new Error(t('大文件或续传需要支持流式下载的浏览器，请更新浏览器。'));
      }
      const blob = await response.blob();
      if (!current()) return;
      signal.throwIfAborted();
      if (blob.size !== size) throw new Error(t('下载未完成。'));
      return this.save(blob, plan.name);
    }
    const download = this.partial ??= {...plan, revision, generation, buffer: new DownloadBuffer(size), received: 0};
    this.showProgress(download.received, size, 'download');
    const reader = response.body.getReader();
    try {
      for (;;) {
        const {done, value} = await reader.read();
        if (!current()) return;
        signal.throwIfAborted();
        if (done) break;
        if (value.byteLength > size - download.received) {
          this.partial = null;
          throw new Error(t('下载响应超过文件长度，请重新下载。'));
        }
        try {
          download.buffer.append(value);
        } catch {
          // A failed Blob allocation may have committed only part of this chunk.
          this.partial = null;
          throw new Error(t('浏览器无法暂存文件，请释放空间后重新下载。'));
        }
        download.received += value.byteLength;
        this.showProgress(download.received, size, 'download');
      }
    } finally {
      reader.releaseLock();
    }
    if (download.received !== size) throw new Error(t('下载未完成。'));
    const blob = download.buffer.finish(plan.type);
    this.partial = null;
    if (blob.size !== size) throw new Error(t('下载未完成。'));
    this.save(blob, plan.name);
  }

  save(blob, name) {
    const href = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = href;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
    this.status.textContent = t('文件已交给浏览器保存。');
  }
}
