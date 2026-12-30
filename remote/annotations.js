// Coordinates span 0..10000 on the entire RFB picture. The owner's copy
// inherits the desktop's crop, scale and rotation without intercepting input.
const byId = id => document.getElementById(id);

export function containedImage(width, height, imageWidth, imageHeight) {
  const scale = Math.min(width / imageWidth, height / imageHeight);
  return [imageWidth * scale, imageHeight * scale];
}

export function trimStrokes(lines) {
  // Keep space for a two-coordinate pointer in the bounded snapshot.
  let remaining = 2046;
  for (let i = lines.length - 1; i >= 0; i--) {
    remaining -= lines[i].length;
    if (remaining < 0 || lines.length - i > 16) {
      lines.splice(0, i + 1);
      break;
    }
  }
}

class Ink {
  constructor(layer, source, onChange) {
    this.onChange = onChange;
    this.element = document.createElement('div');
    this.element.className = 'ink-strokes ' + source;
    this.element.innerHTML = '<svg viewBox="0 0 10000 10000" preserveAspectRatio="none"><path/><path/></svg>' +
      '<div class="ink-spot" hidden></div>';
    layer.append(this.element);
    this.dot = this.element.lastElementChild;
    this.paths = this.element.querySelectorAll('path');
    this.lines = [];
    this.spot = [];
  }

  get visible() { return Boolean(this.lines.length || this.spot.length); }

  paint(lines = [], spot = [], age = 0) {
    clearTimeout(this.fade);
    clearTimeout(this.expire);
    this.lines = lines;
    this.spot = spot;
    const d = lines.map(row => 'M' + row.join(' ') + (row.length === 2 ? 'l0 0' : '')).join('');
    for (const path of this.paths) path.setAttribute('d', d);
    this.dot.hidden = !spot.length;
    if (spot.length) {
      this.dot.style.left = spot[0] / 100 + '%';
      this.dot.style.top = spot[1] / 100 + '%';
      this.fade = setTimeout(() => {
        this.dot.hidden = true;
        this.spot = [];
        this.onChange();
      }, Math.max(0, 2000 - age));
    }
    if (d) this.expire = setTimeout(() => this.paint(), Math.max(0, 30000 - age));
    this.onChange();
  }
}

export class Annotations {
  sequence = 0;
  revision = 0;
  pen = false;

  constructor(viewer, frame) {
    this.viewer = viewer;
    this.frame = frame;
    this.tools = byId('annotation-tools');
    this.layer = document.createElement('div');
    this.layer.className = 'ink-layer';
    this.layer.setAttribute('aria-hidden', 'true');
    this.peer = new Ink(this.layer, 'peer', () => this.controls());
    this.local = new Ink(this.layer, 'local', () => this.controls());
    this.reset();
    new ResizeObserver(() => this.fit()).observe(frame);
    frame.addEventListener('load', () => this.fit());
    for (const tool of ['point-tool', 'pen-tool']) {
      byId(tool).addEventListener('click', () => {
        this.pen = tool === 'pen-tool';
        byId('point-tool').setAttribute('aria-pressed', String(!this.pen));
        byId('pen-tool').setAttribute('aria-pressed', String(this.pen));
        this.layer.classList.toggle('drawing', this.pen);
      });
    }
    byId('undo-ink').addEventListener('click', () => {
      this.local.lines.pop();
      this.change([]);
    });
    for (const id of ['clear-ink', 'clear-shared-ink']) {
      byId(id).addEventListener('click', () => this.clear());
    }
    this.layer.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0 || this.tools.hidden || this.stroke) return;
      this.layer.setPointerCapture(event.pointerId);
      this.stroke = this.pen ? [] : null;
      if (this.stroke) this.local.lines.push(this.stroke);
      this.move(event);
    });
    this.layer.addEventListener('pointermove', event => {
      if (this.layer.hasPointerCapture(event.pointerId)) this.move(event);
    });
    this.layer.addEventListener('pointerup', event => {
      if (this.layer.hasPointerCapture(event.pointerId)) this.move(event);
    });
    this.layer.addEventListener('lostpointercapture', () => { this.stroke = null; });
  }

  controls() {
    byId('undo-ink').disabled = !this.local.lines.length;
    byId('clear-ink').disabled = !this.local.visible && !this.peer.visible;
    byId('clear-shared-ink').hidden = !this.lease || !this.peer.visible;
  }

  fit() {
    if (this.tools.hidden || !this.frame.naturalWidth) return;
    const rect = this.frame.getBoundingClientRect();
    const [width, height] = containedImage(rect.width, rect.height,
      this.frame.naturalWidth, this.frame.naturalHeight);
    this.layer.style.width = width + 'px';
    this.layer.style.height = height + 'px';
  }

  reset(reason = 'check_result') {
    if (this.board === null) return;
    this.abort?.abort(reason);
    clearTimeout(this.flush);
    this.board = this.lease = null;
    this.abort = null;
    this.pending = this.sending = false;
    this.stroke = null;
    this.tools.hidden = true;
    this.layer.remove();
    this.layer.removeAttribute('style');
    this.local.paint();
    this.peer.paint();
  }

  attach(board, container, lease = null) {
    if (this.board === board) return;
    this.reset('capture_again');
    if (!board) return;
    this.lease = lease;
    this.board = board;
    this.abort = new AbortController();
    this.layer.dataset.revision = String(++this.revision);
    container.append(this.layer);
    this.tools.hidden = Boolean(lease);
    this.fit();
    void this.receive();
  }

  move(event) {
    const rect = this.layer.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const unit = v => Math.max(0, Math.min(10000, Math.round(v * 10000)));
    const point = [unit((event.clientX - rect.left) / rect.width), unit((event.clientY - rect.top) / rect.height)];
    if (!this.stroke) return this.change(point);
    const line = this.stroke;
    if (line.length && Math.hypot(point[0] - line.at(-2), point[1] - line.at(-1)) < 12) return;
    // Thin long strokes without losing the current endpoint.
    if (line.length >= 1024) {
      this.stroke = line.filter((_, i) => i % 4 < 2);
      this.local.lines[this.local.lines.length - 1] = this.stroke;
    }
    this.stroke.push(...point);
    this.change([]);
  }

  post(data) {
    return fetch('/collaboration', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({viewer: this.viewer, board: this.board, lease: this.lease, ...data}),
      signal: AbortSignal.any([this.abort.signal, AbortSignal.timeout(3200)]),
    }).then(response => response.json());
  }

  async clear() {
    if (!this.board) return;
    // Even if the peer's first stroke hasn't arrived yet, a human clearing
    // the board must retire all in-flight pen moves from both participants.
    const {abort, lease} = this;
    this.peer.paint();
    this.local.paint();
    try {
      const result = await this.post({action: 'clear-annotations'});
      if (!abort.signal.aborted) this.attach(result.board, this.layer.parentElement, lease);
    } catch {
      if (!abort.signal.aborted) this.reset();
    }
  }

  change(spot) {
    trimStrokes(this.local.lines);
    this.local.paint(this.local.lines, spot);
    this.pending = true;
    if (!this.sending) void this.send();
  }

  // The local collaboration client uses the same approved board as the UI.
  // A command waits for the gateway acknowledgement, never for a mouse event.
  async annotate({revision, tool, points}) {
    if (!this.board || document.hidden || String(revision) !== this.layer.dataset.revision)
      return 'capture_again';
    if (this.pending || this.sending || this.stroke) return 'annotation_busy';
    const {lines} = this.local;
    if (tool === 'undo') lines.pop();
    else if (tool === 'clear') lines.length = 0;
    else if (tool !== 'point') lines.push(points);
    trimStrokes(lines);
    this.local.paint(lines, tool === 'point' ? points : []);
    return this.send(true);
  }

  // Coalesce motion into the latest bounded snapshot; only one request in flight.
  async send(immediate = false) {
    const {abort} = this;
    this.sending = true;
    this.pending = false;
    try {
      const result = await this.post({action: 'annotate', sequence: ++this.sequence,
        lines: this.local.lines, spot: this.local.spot});
      if (abort.signal.aborted) return abort.signal.reason;
      if (!result.accepted) {
        this.reset();
        return 'capture_again';
      }
    } catch {
      if (abort.signal.aborted) return abort.signal.reason;
      this.reset();
      return 'check_result';
    }
    const next = () => {
      this.sending = false;
      if (this.pending) void this.send();
    };
    if (immediate) next();
    else this.flush = setTimeout(next, 60);
    return null;
  }

  async receive() {
    const {abort, board} = this;
    let sequence = 0;
    try {
      while (!abort.signal.aborted) {
        const result = await this.post({action: 'annotations', sequence});
        if (abort.signal.aborted) return;
        // A cleared or retired board is a known invalidation. An in-flight
        // command must ask for a fresh target even if the poll returns first.
        if (result.board !== board) return this.reset('capture_again');
        if (result.sequence === sequence) continue;
        sequence = result.sequence;
        this.peer.paint(result.lines, result.spot, result.age_ms);
      }
    } catch { /* Next ordinary preview response revalidates the board. */ }
    if (!abort.signal.aborted) this.reset();
  }
}
