import { t } from './i18n.js';
import ZStream from '/novnc/vendor/pako/lib/zlib/zstream.js';
import { inflateInit, inflate, inflateEnd, Z_STREAM_END, Z_OK } from '/novnc/vendor/pako/lib/zlib/inflate.js';
import { clientToElement } from '/novnc/core/util/element.js';
import { isMac } from '/novnc/core/util/browser.js';
import RFB from '/novnc/core/rfb.js';
import { encodings } from '/novnc/core/encodings.js';
import { TouchpadPointer } from '/touchpad-pointer.js';
import GestureHandler from '/novnc/core/input/gesturehandler.js';
import { releaseCapture, setCapture, stopEvent } from '/novnc/core/util/events.js';
import { installCanvasDamage, copyVisibleStrip, largeScrollBand, scrollCopySamples } from '/canvas-damage.js';
import { previewTransforms, rotatedBoundsOrigin } from '/secondary-window.js';
import { SecondaryView } from '/secondary-view.js';
import { ConnectionHealth } from '/connection-health.js';
import { IdleWarning, readIdle } from '/idle.js';
import { connectionPanel } from '/quality.js';
import { wholePixels, wheelBurst, wheelUnit } from '/wheel-input.js';
import { RemoteVideo } from '/video.js';
import { RemoteAudio } from '/audio.js';
import { RemoteMicrophone } from '/microphone.js';
import { RemoteFiles } from '/files.js';
import { bindShortcuts, sendChord } from '/shortcuts.js';
import { normalizeTransferCapabilities } from '/transfer-capabilities.js';
import { browserLogout, loginRequest } from '/logout.js';
import { ClipboardPages } from '/clipboard-pages.js';
import { QuickClipboard, clipboardShortcut } from '/quick-clipboard.js';
import { arrangeToolbar } from '/toolbar.js';
import { Collaboration } from '/collaboration.js';
import {
  macCommandKeysym, macOptionCommand, needsPeriodFallback, restoreMacOption, TextInputPanel, ViewerKeyGuard,
} from '/text-input.js';

const modifierFlags = new Map([
  ['ControlLeft', 'ctrlKey'], ['ControlRight', 'ctrlKey'],
  ['ShiftLeft', 'shiftKey'], ['ShiftRight', 'shiftKey'],
  ['AltLeft', 'altKey'], ['AltRight', 'altKey'],
  ['MetaLeft', 'metaKey'], ['MetaRight', 'metaKey'],
]);
// DOM orders right before middle in buttons. RFB orders them by button number.
const mouseButtonBits = [1, 4, 2, 8];
const backMask = 1 << 7;
const heldMouseMask = 7 | backMask;
const SLOW_RFB_ROUND_TRIP_MS = 120;
const RECOVERED_RFB_ROUND_TRIP_MS = 80;
const SLOW_RFB_PROBES = 2;
const RECOVERED_RFB_PROBES = 5;
const NARROW_DOWNLOAD_BITS_PER_SECOND = 3_000_000;
// An update still being received after several display frames can
// build a queue faster than it drains. Re-evaluate on the next large update.
const SLOW_FRAME_BITS_PER_MS = 7000;
// A 32 KiB icon update takes over 100 ms at 2.5 Mbps.
const NARROW_PULL_BITS_PER_MS = 2500;
// At 50 Mbps a 400 KiB HD repaint still occupies the link for 66 ms.
const HD_SCROLL_BITS_PER_MS = 50_000;
// Keep the 1x layout independent of JPEG on a measured fast connection.
// Unknown or cached startup rates retain the standard bandwidth budget.
function fastStandardLink(bitsPerSecond, handshakeMs) {
  return bitsPerSecond >= HD_SCROLL_BITS_PER_MS * 1000 && handshakeMs <= RECOVERED_RFB_ROUND_TRIP_MS;
}
const SLOW_SCROLL_QUALITY = 3;
const MEDIUM_SCROLL_QUALITY = 6;

// Older exporters cannot restore lossless pixels at level 1.
function scrollWireQuality(quality, limits, bitsPerMs, threshold = 2200) {
  return quality === SLOW_SCROLL_QUALITY && limits?.constrained_scroll_quality === 1 &&
    bitsPerMs < threshold ? 1 : quality;
}
// Compressed 1x scroll updates can finish before a lossless 2x sample qualifies.
const STANDARD_SAMPLE = { bytes: 12 * 1024, ms: 32 };
const HD_SAMPLE = { bytes: 32 * 1024, ms: 80 };
const SLOW_FRAME_HOLD_MS = 3000;
// A new gesture may renew this deadline. Video frames by themselves
// cannot postpone the return to lossless updates indefinitely.
const HD_REFINE_DEADLINE_MS = 2400;
const HD_PRESSURE_HOLD_MS = 5000;
const HD_RECOVERY_GUARD_MS = 900;
const HD_PAINT_PAIR_MS = 650;
const CONNECTION_END_MESSAGES = {
  graphics_timeout: t('桌面画面停止响应，已暂停操作。请重新连接。'),
  transport_closed: t('桌面连接中断，已暂停操作。请重新连接。'),
  handshake_closed: t('桌面连接未建立，请重新连接。'),
  authentication: t('桌面认证失败，请使用当前会话的连接链接。'),
  peer_closed: t('远程连接已关闭，可以重新连接。'),
};
const isNarrowDownload = bitsPerSecond =>
  bitsPerSecond !== null && bitsPerSecond < NARROW_DOWNLOAD_BITS_PER_SECOND;

function imageCacheParameters(parameters, browser, interactive) {
  if (!interactive || !parameters.has('receipt') || ![1, 2].includes(browser.image_cache)) return null;
  const version = browser.image_cache_zlib ? 3 : browser.image_cache;
  let pixel = 0;
  if (version === 3 && browser.image_cache_pixel === true)
    pixel = browser.image_cache_pixel_repeat === true ? 2 : 1;
  parameters.set('images', String(version));
  if (pixel) parameters.set('pixel', String(pixel));
  const echo = version === 3 && browser.binary_probe_reply === true &&
    ['receipt', 'interactive'].every(key => parameters.getAll(key).length === 1 && parameters.get(key) === '1');
  if (echo) parameters.set('echo', '1');
  return {version, pixel, echo};
}

// Decode before both the receipt counter and the RFB client. A reconnect
// always gets a fresh dictionary, and credit counts reconstructed bytes.
function installImageCache(socket, version = 1, pixel = 0, echo = false) {
  const slots = [];
  const reuse = {until: 0, wireBytes: 0};
  // The dictionary and dispatched messages own their bytes via slice().
  // Keep only the two temporary decode buffers for the life of this socket.
  let output, inflated, lastPixel;
  let saved = 0, since = 0;
  let cursor = 0, decoding = false, failed = false;
  socket.binaryType = 'arraybuffer';
  socket.addEventListener('message', event => {
    if (decoding || typeof event.data === 'string') return;
    event.stopImmediatePropagation();
    if (failed) return;
    try {
      let bytes = new Uint8Array(event.data);
      if (bytes[0] === 0x42) {
        // Restore the text before ConnectionHealth. Controls must never
        // contribute to RFB credit, image reuse or bandwidth estimates.
        if (version !== 3 || echo !== true || bytes.length !== 17) throw new Error();
        const data = 'h:' + btoa(String.fromCharCode(...bytes.subarray(1))).slice(0, 22);
        decoding = true;
        socket.dispatchEvent(new MessageEvent('message', {data}));
        return;
      }
      reuse.wireBytes += bytes.length;
      if (version === 3 && pixel && (bytes[0] === 0x40 || bytes[0] === 0x41)) {
        // Dispatch a fresh 1×1 update. Never share storage with an RFB consumer.
        const update = new Uint8Array(20);
        update[3] = update[9] = update[11] = 1;
        if (bytes[0] === 0x40) {
          if (bytes.length !== 6) throw new Error();
          update.set(bytes.subarray(1), 15);
          if (pixel === 2) lastPixel = bytes.slice(1);
        } else {
          if (pixel !== 2 || bytes.length !== 1 || !lastPixel) throw new Error();
          update.set(lastPixel, 15);
        }
        decoding = true;
        socket.dispatchEvent(new MessageEvent('message', {data: update.buffer}));
        return;
      }
      if (version === 3 && bytes[0] === 0x80) {
        // One complete zlib stream containing a v2 packet. Allow one
        // extra byte to detect oversized output even at the exact cap.
        const cap = 16385 + 4 * 32;
        if (bytes.length > cap) throw new Error();
        const stream = new ZStream();
        if (inflateInit(stream) !== Z_OK) throw new Error();
        try {
          stream.input = bytes.subarray(1);
          stream.avail_in = stream.input.length;
          inflated ??= new Uint8Array(cap + 1);
          stream.output = inflated;
          stream.avail_out = stream.output.length;
          if (inflate(stream, 0) !== Z_STREAM_END || stream.avail_in || stream.next_out > cap)
            throw new Error();
          bytes = stream.output.subarray(0, stream.next_out);
        } finally {
          inflateEnd(stream);
        }
      }
      const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
      const count = view.getUint8(0);
      if (count > 32 || bytes.length > 16385 + 4 * count) throw new Error();
      if (!count) {
        decoding = true;
        socket.dispatchEvent(new MessageEvent('message', {data: bytes.slice(1).buffer}));
        return;
      }
      let pos = 1 + 4 * count;
      output ??= new Uint8Array(16384);
      let offset = 0;
      for (let i = 0; i < count; i++) {
        const prefix = view.getUint16(1 + 4 * i);
        const code = view.getUint16(3 + 4 * i);
        output.set(bytes.subarray(pos, pos + prefix), offset);
        pos += prefix;
        offset += prefix;
        let block;
        if (code & 0x8000) {
          block = slots[code & 0x7fff];
        } else {
          if (code < (version >= 2 ? 128 : 256) || pos + code > bytes.length) throw new Error();
          block = bytes.slice(pos, pos + code);
          slots[cursor] = block;
          cursor = (cursor + 1) % 512;
          pos += code;
        }
        output.set(block, offset);
        offset += block.length;
      }
      if (pos > bytes.length) throw new Error();
      output.set(bytes.subarray(pos), offset);
      const length = offset + bytes.length - pos;
      const now = performance.now();
      if (now - since >= 200) {
        saved = 0;
        since = now;
      }
      saved += length - bytes.length;
      if (saved >= 16384) reuse.until = now + 180;
      decoding = true;
      socket.dispatchEvent(new MessageEvent('message', {data: output.buffer.slice(0, length)}));
    } catch {
      failed = true;
      socket.close(4002, 'invalid image cache frame');
    } finally {
      decoding = false;
    }
  });
  return reuse;
}

function startupDownloadRate() {
  const rates = [];
  for (const resource of performance.getEntriesByType('resource')) {
    const {decodedBodySize, encodedBodySize, transferSize, responseStart, responseEnd} = resource;
    // Identify large modules by their original size, then measure the actual bytes on the link.
    if (!transferSize || decodedBodySize < 32 * 1024 || encodedBodySize < 16 * 1024 ||
        responseEnd <= responseStart) continue;
    const url = new URL(resource.name);
    if (url.origin !== location.origin || (url.pathname !== '/viewer.js' && !url.pathname.startsWith('/novnc/'))) continue;
    rates.push(encodedBodySize * 8000 / (responseEnd - responseStart));
  }
  // Use the fastest reading to discount a slow individual browser request.
  return rates.length >= 2 ? Math.round(Math.max(...rates)) : null;
}

const LUMA_CURSOR = 0x4c435552;
const cursorNames = new Set(`default context-menu help pointer progress wait cell crosshair text vertical-text
  alias copy move no-drop not-allowed grab grabbing e-resize n-resize ne-resize nw-resize s-resize
  se-resize sw-resize w-resize ew-resize ns-resize nesw-resize nwse-resize col-resize row-resize
  all-scroll zoom-in zoom-out`.split(/\s+/));
const LUMA_STRIP = 0x4c535452;
const LUMA_SWEEP = 0x4c535750;
const LUMA_WEBP = 0x4c574250, LUMA_DENSE = 0x4c444e53;
const SUPPORTED_MESSAGES = -131071; // LibVNCServer's 0xfffe0001 pseudo-encoding.
const FRAMEBUFFER_UPDATE = 0;
const FRAMEBUFFER_UPDATE_REQUEST = 3;
const END_CONTINUOUS_UPDATES = 150;

function initialFramebufferProbe() {
  let pending = true;
  return data => {
    // The viewer's WebSocket carries the complete RFB messages from noVNC.
    // Confirm SetEncodings with a one-pixel update before resizing the desktop.
    if (!pending || !(data instanceof Uint8Array) || data.byteLength !== 10 ||
        data[0] !== FRAMEBUFFER_UPDATE_REQUEST || data[1] || data[2] || data[3] || data[4] || data[5]) return data;
    pending = false;
    return Uint8Array.of(FRAMEBUFFER_UPDATE_REQUEST, 0, 0, 0, 0, 0, 0, 1, 0, 1);
  };
}

class BrowserGestures extends GestureHandler {
  constructor(client, discarding = false) {
    super();
    this.client = client;
    this.discarding = discarding;
    this.contactsRemain = discarding;
  }

  _eventHandler(event) {
    this.contactsRemain = Array.from(event.touches).some(touch => touch.target === this._target);
    if (this.discarding || event.type === 'touchcancel') {
      event.stopPropagation();
      event.preventDefault();
      if (this.discarding) this.discarding = this.contactsRemain;
      else this.client.cancelTouchInput();
      return;
    }
    const client = this.client;
    if (touchpad.checked) {
      stopEvent(event);
      if (client !== rfb || !connected || document.hidden || client.pad.locked || !client.inputConnected() ||
          (client._mouseButtonMask & heldMouseMask & ~client.touchButtonMask)) {
        // Let a physical drag finish, ignoring this entire touch sequence.
        this.discarding = this.contactsRemain;
        client.pad.gesture.reset();
        return;
      }
      client.pad.handle(event);
    } else {
      super._eventHandler(event);
    }
    if (event.type === 'touchend' && !this.contactsRemain) client.resumeViewportResize();
  }
}

// noVNC 1.3 has no public encoding-order option. The pinned exporter keeps
// Tight lossless when the client omits JPEG quality settings.
class ClearRFB extends RFB {
  // noVNC 1.3 assigns the visible canvas before Display opens its context.
  get _canvas() { return this.visibleCanvas; }

  set _canvas(canvas) {
    canvas.getContext('2d', { alpha: false, desynchronized: true });
    this.visibleCanvas = canvas;
  }

  constructor(...args) {
    super(...args);
    installCanvasDamage(this._display, right => {
      if (this.secondaryView && right > this.previewRegions.secondary?.x) this.secondaryView.draw();
    });
    this.quickCopies = 0;
    this.initialUpdateReceived = false;
    this.initialPullDeferred = true;
    this.continuousStopPending = false;
    this.foregroundRefreshPending = false;
    this.pinchControlSent = null;
    this.previewView = 'all';
    this.previewRegions = {};
    this.slowRoundTrips = 0;
    this.slowFrameUntil = 0;
    this.dockPullPauseUntil = 0;
    this.copyScrollUntil = 0;
    this.losslessStripBudget = false;
    this.losslessBitsPerMs = Infinity;
    this.hdScrollQuality = 0;
    this.fastWheel = false;
    this.lastNotch = false;
    this.lastRapidNotch = false;
    this.scrollPreviewQuality = 0;
    this.recoveredRoundTrips = 0;
    this.previewFrame = document.createElement('div');
    this.previewFrame.className = 'preview-frame';
    this.previewContent = document.createElement('div');
    this._canvas.replaceWith(this.previewFrame);
    this.previewFrame.append(this.previewContent);
    this._canvas.style.margin = '';
    this.previewContent.append(this._canvas);
    this.pad = new TouchpadPointer(this);
    this.trackMouseCapture();
  }

  // Keep subsequent physical button presses on the canvas. An emulated
  // capture surface can otherwise take focus on the second mousedown.
  trackMouseCapture() {
    const canvas = this._canvas;
    if (canvas.setCapture || !canvas.setPointerCapture) return;
    canvas.addEventListener('pointerdown', event => {
      if (!event.isTrusted || event.pointerType !== 'mouse' || !event.isPrimary ||
          event.button < 0 || event.button > 2 || event.buttons !== mouseButtonBits[event.button] ||
          this.touchInputInProgress || !this.inputConnected() || this !== rfb) return;
      try {
        canvas.setPointerCapture(event.pointerId);
        this.capturedMouse = event.pointerId;
      } catch {
        // A detached canvas or an already retired pointer keeps the normal fallback.
      }
    });
    canvas.addEventListener('lostpointercapture', event => {
      if (!event.isTrusted || this.capturedMouse !== event.pointerId) return;
      this.capturedMouse = null;
      if (this !== rfb) return;
      if (this._mouseButtonMask & heldMouseMask) this.releaseInput();
      else releaseCapture();
    });
  }

  releaseMouseCapture() {
    const id = this.capturedMouse;
    this.capturedMouse = null;
    if (id != null && this._canvas.hasPointerCapture(id)) this._canvas.releasePointerCapture(id);
  }

  _connect() {
    this._gestures = new BrowserGestures(this);
    this.touchButtonMask = 0;
    super._connect();
  }

  showTouchpad() {
    if (this.pad.locked) return;
    this.pad.show(previewTransforms[this.previewRegions[this.previewView]?.rotation ?? 0]);
  }

  resetTouchGestures() {
    const gestures = this._gestures;
    const target = gestures._target;
    // A fresh recognizer discards timers, tracked fingers and partial gestures.
    // Fingers still down must all lift before the next gesture can begin.
    gestures.detach();
    this.pad.gesture.reset();
    this._gestures = new BrowserGestures(this, gestures.contactsRemain);
    if (target) this._gestures.attach(target);
    this._gestureLastTapTime = null;
  }

  _handleGesture(event) {
    if (event.type === 'gesturemove' && event.detail.type === 'pinch') {
      this.pinchControlSent = false;
      try {
        super._handleGesture(event);
      } finally {
        this.pinchControlSent = null;
      }
      return;
    }
    const before = this._mouseButtonMask;
    super._handleGesture(event);
    if (event.type === 'gesturestart' && ['drag', 'longpress'].includes(event.detail.type)) {
      this.touchButtonMask |= this._mouseButtonMask & ~before;
    } else if (event.type === 'gestureend') {
      this.touchButtonMask &= this._mouseButtonMask;
    }
  }

  cancelTouchInput() {
    this.resetTouchGestures();
    this.clearPendingMouseMove();
    const touch = this.touchButtonMask;
    this.touchButtonMask = 0;
    this._mouseButtonMask &= ~touch;
    if (touch && this.lastPointer && this.inputConnected() && this.health?.check()) {
      this.sendInputCleanup(Boolean(touch & 1), () => {
        RFB.messages.pointerEvent(this._sock, ...this.lastPointer, this._mouseButtonMask);
      });
    }
    this.resumeViewportResize();
  }

  _initMsg() {
    if (this._rfbInitState === 'ClientInitialisation') this.clientInitSentAt = performance.now();
    return super._initMsg();
  }

  setAutomaticBandwidthSaving(enabled) {
    this.automaticBandwidthSaving = enabled;
    if (this.bandwidthPreference !== null || this.bandwidthSaving === enabled) return false;
    this.bandwidthSaving = enabled;
    return true;
  }

  observeBandwidthRoundTrip(roundTripMs) {
    this.slowRoundTrips = roundTripMs >= SLOW_RFB_ROUND_TRIP_MS ? this.slowRoundTrips + 1 : 0;
    this.recoveredRoundTrips = roundTripMs <= RECOVERED_RFB_ROUND_TRIP_MS ? this.recoveredRoundTrips + 1 : 0;
    if (this.slowRoundTrips >= SLOW_RFB_PROBES) return this.setAutomaticBandwidthSaving(true);
    // A fast echo measures latency, so keep the encoding suggested by a slow resource download.
    if (this.recoveredRoundTrips >= RECOVERED_RFB_PROBES && !isNarrowDownload(this.startupBitsPerSecond)) {
      return this.setAutomaticBandwidthSaving(false);
    }
    return false;
  }

  get continuousUpdatesSupported() { return this._supportsContinuousUpdates; }
  get continuousUpdatesEnabled() { return this._enabledContinuousUpdates; }
  get wantsContinuousUpdates() {
    return Boolean(this.continuousUpdatesPreference && !this.initialPullDeferred && !document.hidden);
  }
  get suspendDesktopPulls() { return document.hidden && !this.secondaryView && !this.viewOnly; }

  setContinuousUpdates(enabled) {
    if (!this.transportConnected || !this.continuousUpdatesSupported ||
        this.continuousStopPending || enabled === this._enabledContinuousUpdates) return;
    if (enabled) {
      this._enabledContinuousUpdates = true;
      this._updateContinuousUpdates();
    } else {
      this.continuousStopPending = true;
      RFB.messages.enableContinuousUpdates(this._sock, false, 0, 0, 0, 0);
    }
    this.dispatchEvent(new Event('continuousupdateschange'));
  }

  _updateContinuousUpdates() {
    // A DesktopSize rectangle can arrive before the stop acknowledgement.
    if (!this.continuousStopPending) super._updateContinuousUpdates();
  }

  _normalMsg() {
    const continuingFrame = this._FBU.rects > 0;
    const type = continuingFrame ? FRAMEBUFFER_UPDATE : this._sock.rQpeek8();
    // A sweep marker and its icon arrive as two RFB updates. The
    // marker already requested a successor on this slow pull-only link.
    const pairedPull = this.sweepEdge?.requested && this.losslessBitsPerMs < 1250 &&
      !this.continuousUpdatesSupported && hd.checked;
    if (type === FRAMEBUFFER_UPDATE &&
        (this.suspendDesktopPulls || this.initialPullDeferred || this.frameStart?.pulled || pairedPull)) {
      // Skip the automatic pull before layout, in a hidden tab, or when
      // this update has already requested its successor.
      if (!continuingFrame) this._sock.rQshift8();
      const complete = this._framebufferUpdate();
      if (pairedPull && !complete && this.frameStart) this.frameStart.pulled = true;
      if (complete && this.suspendDesktopPulls && !this._enabledContinuousUpdates) this.foregroundRefreshPending = true;
      return complete;
    }
    if (type !== END_CONTINUOUS_UPDATES) {
      const complete = super._normalMsg();
      if (complete && type === FRAMEBUFFER_UPDATE && this.sweepEdge && !this._enabledContinuousUpdates)
        this.sweepEdge.requested = true;
      return complete;
    }
    this._sock.rQshift8();
    const first = !this._supportsContinuousUpdates;
    const requestedStop = this.continuousStopPending;
    this._supportsContinuousUpdates = true;
    this._enabledContinuousUpdates = false;
    this.continuousStopPending = false;
    if ((first || requestedStop) && this.wantsContinuousUpdates) {
      this.setContinuousUpdates(true);
    } else {
      // ServerInit already issued the initial request. A stopped stream needs
      // a fresh incremental request after the acknowledgement.
      if (!first && !this.initialPullDeferred) {
        if (this.suspendDesktopPulls) this.foregroundRefreshPending = true;
        else RFB.messages.fbUpdateRequest(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);
      }
      this.dispatchEvent(new Event('continuousupdateschange'));
    }
    return true;
  }

  observeStandardTransfer(bytes, elapsed, slow) {
    // HTTP assets and the desktop socket can have very different throughput.
    // Ignore small fragments and require sustained recovery before switching back.
    if (!lowBandwidthPreview() || !fastStandardLink(this.startupBitsPerSecond, this.initRoundTripMs) ||
        bytes < 32 * 1024 || elapsed <= 0) return;
    if (slow) {
      this.standardRecovery = 0;
      if (this.standardConstrained) return;
      this.standardConstrained = true;
    } else {
      if (!this.standardConstrained) return;
      this.standardRecovery = bytes * 8 >= elapsed * HD_SCROLL_BITS_PER_MS ? this.standardRecovery + 1 : 0;
      if (this.standardRecovery < 3) return;
      this.standardConstrained = false;
    }
    this._sendEncodings();
  }

  observeDockTransfer(bytes, elapsed, now) {
    // A link can slow down mid-session while lossless icons remain
    // smaller than HD_SAMPLE. Allow two slow fragments from separate
    // updates during horizontal travel to arm a short entry probe.
    if (hd.checked && !this.scrollPreviewQuality && now - this.dockCandidateAt < 120 &&
        bytes >= 4096 && bytes < HD_SAMPLE.bytes && elapsed > 0) {
      if (bytes * 8 < elapsed * NARROW_PULL_BITS_PER_MS) {
        if (now - this.slowIconAt < 350)
          this.dockProbeUntil = Math.max(this.dockProbeUntil || 0, now + 1000);
        this.slowIconAt = now;
      } else this.slowIconAt = undefined;
    }
    // Icon transfers are much smaller than a lossless bandwidth sample.
    // Keep their estimate local to this sweep and reject isolated stalls.
    if (!hd.checked || this.scrollPreviewQuality !== MEDIUM_SCROLL_QUALITY ||
        this.awaitingDockPixels ||
        !(this.bottomTravel >= 32 && now - this.bottomMoveAt < 120) ||
        bytes < 4096 || bytes > 32768 || elapsed <= 0) return;
    const rate = bytes * 8 / elapsed;
    // A sweep may be followed by idle time without another full-frame
    // estimate. Use three consistent samples only for panel opening.
    const medium = rate < 6000 ? 1 : -1;
    this.panelSamples = medium * this.panelSamples > 0 ? this.panelSamples + medium : medium;
    if (this.panelSamples >= 3) this.panelMediumUntil = now + 45000;
    if (this.panelSamples <= -3) this.panelMediumUntil = 0;
    const direction = rate < NARROW_PULL_BITS_PER_MS ? -1 : rate >= 3200 ? 1 : 0;
    this.dockSamples = direction * this.dockSamples > 0 ? this.dockSamples + direction : direction;
    if (this.dockSamples <= -2) this.dockConstrained = true;
    if (this.dockSamples >= 3) this.dockConstrained = false;
    // A cached Dock restoration can be too small to update the 96 KiB
    // lossless estimate. Retain only recent, confirmed evidence for panels.
    if (this.dockSamples <= -2) {
      this.panelNarrowUntil = now + 5000;
      // A popup and a scroll can outlast the panel hint without producing
      // a large lossless sample. Probe the next Dock entry at level 6.
      this.dockProbeUntil = now + 12000;
    }
    if (this.dockSamples >= 3) this.panelNarrowUntil = this.dockProbeUntil = 0;
    // Negotiate before the completion pull, not a pointer interval later.
    // Only the current sweep may change quality between input events.
    if (this.sweepTimer && this.sweepTimer === this.scrollEnd &&
        this.health?.limits?.dock_sweep_quality === 4 &&
        this.dockConstrained !== undefined && !!this.narrowSweep !== this.dockConstrained) {
      this.narrowSweep = this.dockConstrained;
      this._sendEncodings();
    }
  }

  // A single lossless repaint can take several seconds on a busy HD
  // desktop. Negotiate a smaller *successor* while it drains. Never skip
  // bytes, stop forwarding input, or count image-cache hits as wire traffic.
  observeHDTransfer(frame, now, complete) {
    if (!hd.checked || !this.fullFrameReady || this.initialPullDeferred ||
        this.waitingForOutputBoundary || this.continuousUpdatesSupported ||
        document.hidden || this.health?.limits?.recovery_quality !== MEDIUM_SCROLL_QUALITY ||
        this.health.limits.constrained_scroll_quality !== 1 || this.health.limits.fast_scroll_quality !== 0) return;
    const elapsed = now - frame.time;
    const bytes = (this.imageReuse?.wireBytes ?? this.health.receivedBytes) - frame.wire;
    // Even on loopback, a large lossless update can take several display
    // intervals to encode and decode. Remember the cost, not just the rate.
    if (complete && !this.scrollPreviewQuality && !this.frameCopied &&
        bytes >= 256 * 1024 && elapsed >= 48)
      this.denseFrameUntil = now + SLOW_FRAME_HOLD_MS;
    if (!frame.saturated && !this.frameCopied && bytes >= 96 * 1024 && elapsed >= 180 &&
        bytes * 8 < elapsed * SLOW_FRAME_BITS_PER_MS && this.inputConnected()) {
      frame.saturated = true;
      if (!(now < this.hdPressure?.until)) this.hdPressure = {};
      const pressure = this.hdPressure;
      pressure.until = now + HD_PRESSURE_HOLD_MS;
      // Remember a slow Tight transfer that started during wheel
      // recovery. Never renegotiate while the protected update drains.
      if (!complete && !this.scrollPreviewQuality && this.health.limits.lossless_webp &&
          this._FBU.encoding === encodings.encodingTight &&
          pressure.wheelRecovery && pressure.wheelRecovery === this.hdLosslessUntil &&
          frame.time < pressure.wheelRecovery && frame.time >= pressure.wheelRecovery - HD_RECOVERY_GUARD_MS)
        frame.wheelRecovery = pressure.wheelRecovery;
      // Don't interrupt the exporter's own lossless refinement.
      if (!this.scrollPreviewQuality && !(frame.time < this.hdLosslessUntil) &&
          this._FBU.encoding !== LUMA_WEBP && this._FBU.encoding !== LUMA_DENSE) {
        pressure.restoreBy = now + HD_REFINE_DEADLINE_MS;
        this.previewMotion(SLOW_SCROLL_QUALITY, 500);
      }
    }
    // Once per gesture, after a full lossless update and the guard,
    // negotiate a smaller successor before the normal completion pull.
    if (complete && frame.wheelRecovery && frame.wheelRecovery === this.hdLosslessUntil &&
        frame.wheelRecovery === this.hdPressure?.wheelRecovery && this.health.limits.lossless_webp &&
        now >= frame.wheelRecovery && now < this.hdPressure.until &&
        !this.scrollPreviewQuality && !this.frameCopied && !frame.pulled &&
        bytes >= 256 * 1024 && bytes * 8 < elapsed * SLOW_FRAME_BITS_PER_MS && this.inputConnected()) {
      this.hdPressure.wheelRecovery = 0;
      this.hdPressure.restoreBy = now + HD_REFINE_DEADLINE_MS;
      this.previewMotion(SLOW_SCROLL_QUALITY, 500);
    }
    if (complete && now < this.hdPressure?.until && bytes >= 24 * 1024 &&
        this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) {
      const pressure = this.hdPressure;
      // Renew only on fresh, slow transfers. Repeated wheel events must
      // not pin the preview to a connection that has recovered.
      if (elapsed >= 45 && bytes * 8 < elapsed * SLOW_FRAME_BITS_PER_MS)
        pressure.until = now + HD_PRESSURE_HOLD_MS;
      if (now - pressure.lastPaint < HD_PAINT_PAIR_MS) pressure.movingUntil = now + 600;
      pressure.lastPaint = now;
    }
  }

  _framebufferUpdate() {
    // Only the private measurement fixture subscribes. The health counter
    // and rQlen both count reconstructed RFB bytes, including cached images.
    // The message type has already been consumed at the first invocation.
    if (!this.deliveryFrame && this._canvas?.dataset?.lumaDeliveryTrace === '1' &&
        this.health && !this._FBU.rects) {
      this.deliveryFrame = {start_ms: performance.now(), start_byte: this.health.receivedBytes - this._sock.rQlen - 1,
        active_ms: 0, calls: 0, rectangles: [], truncated: false,
        preview_quality: this.scrollPreviewQuality || null, fast_wheel: !!this.fastWheel,
        lossless_bits_per_ms: Number.isFinite(this.losslessBitsPerMs) ? this.losslessBitsPerMs : null,
        input_pulls: 0, first_input_pull_ms: null};
    }
    const trace = this.deliveryFrame;
    const entered = trace ? performance.now() : 0;
    if (this.deferredPull && !this._FBU.rects) {
      clearTimeout(this.deferredPull);
      this.deferredPull = null;
    }
    const complete = super._framebufferUpdate();
    if (complete) {
      // Large transitions can span several updates separated by a pull
      // round trip. A gap between two updates is not necessarily idle.
      if (this.transitionUntil) this.transitionFrameAt = performance.now();
      if (this.fastWheel) this.lastWheelFrameStart = this.frameStart?.time ?? performance.now();
      if (this.frameStart) {
        const now = performance.now();
        const elapsed = now - this.frameStart.time;
        const bytes = this.health.receivedBytes - this.frameStart.bytes;
        this.observeHDTransfer(this.frameStart, now, true);
        // Only measure active transfer within a fragmented update, excluding
        // idle time between frames. Let fresh samples or expiry clear the cap.
        this.observeDockTransfer(bytes, elapsed, now);
        const sample = hd.checked ? HD_SAMPLE : STANDARD_SAMPLE;
        if (bytes >= sample.bytes) {
          const slow = elapsed >= sample.ms && bytes * 8 < elapsed * SLOW_FRAME_BITS_PER_MS;
          this.observeStandardTransfer(bytes, elapsed, slow);
          // A session that started on JPEG never enters standardConstrained.
          // Look for a costly update during this gesture, not a slow login.
          if (this.standardJPEG && !hd.checked && slow && bytes >= 16 * 1024 &&
              elapsed >= 60 && now - this.lastWheelAt < 120) {
            this.standardScrollUntil = now + 240;
            // Measure the active JPEG transfer. The HD lossless sample may
            // be absent or stale after switching to standard resolution.
            this.standardScrollBitsPerMs = bytes * 8 / elapsed;
          }
          this.slowFrameUntil = slow ? now + SLOW_FRAME_HOLD_MS : 0;
          if (hd.checked && now - this.bottomMoveAt < 120) {
            // Leave the normal completion pull in place. A faster sample
            // or the end of this sweep restores speculative requests.
            this.dockPullPauseUntil = slow && bytes * 8 < elapsed * NARROW_PULL_BITS_PER_MS ? now + 240 : 0;
          }
          if (hd.checked && !this.scrollPreviewQuality) {
            this.losslessStripBudget = bytes * 8 >= elapsed * 3000;
          }
          if (hd.checked && bytes >= 96 * 1024 && !this.scrollPreviewQuality) {
            // Keep the selected level stable for the gesture. Compressed
            // frames are poor predictors of lossless repaint time.
            this.panelNarrowUntil = this.dockProbeUntil = 0;
            this.panelMediumUntil = this.panelSamples = 0;
            this.losslessBitsPerMs = bytes * 8 / elapsed;
            this.hdScrollQuality = slow ? SLOW_SCROLL_QUALITY
              : bytes * 8 < elapsed * HD_SCROLL_BITS_PER_MS ? MEDIUM_SCROLL_QUALITY : 0;
          }
          // Require a previous large slow sample in this gesture. Small
          // CopyRect scrolls benefit from waiting for the completed frame.
          if (this.pixelCarry) this.pixelCarry.largeFrame = slow && hd.checked && bytes >= 96 * 1024;
        }
        if (this.frameStart.deferPull) {
          this.deferredPull = setTimeout(() => {
            this.deferredPull = null;
            if (rfb === this) this.requestInputFrame();
          }, 50);
        }
        this.lastFragmentMs = elapsed;
        this.lastFragmentEnd = now;
        this.frameStart = null;
      }
      const fullFrame = this.unpaintedFrame?.length === 0;
      if (fullFrame) {
        this.fullFrameReady = true;
        this.unpaintedFrame = null;
        this.dispatchEvent(new Event('framecovered'));
      }
      if (this.health && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) {
        const received = this.health.receivedBytes;
        // A large CopyRect can move a whole view with just a few KB on
        // the wire. Only overlap pulls while those small updates continue.
        this.smallCopyUntil = this.frameCopied && received > this.lastUpdateBytes &&
          received - this.lastUpdateBytes <= 12 * 1024 ? performance.now() + 120 : 0;
      } else {
        this.smallCopyUntil = 0;
      }
      // Keep the baseline across quality changes so the first small update
      // is measured against its predecessor, not the entire connection.
      // Receipts count decoded bytes, but only the compressed payload
      // occupies the link. Pace timer pulls against that smaller amount.
      const wireBytes = this.imageReuse?.wireBytes ?? this.health?.receivedBytes;
      // A stream of completed icon updates already replenishes the pull
      // queue. Leave room for a timer pull when that stream goes quiet.
      if (hd.checked && this.narrowSweep && this.losslessBitsPerMs < 1250 &&
          wireBytes - this.lastWireBytes >= 2048) this.lastDockUpdate = performance.now();
      if (hd.checked && this.pixelCarry && !this.pixelCarry.scrolling &&
          !this.scrollPreviewQuality && wireBytes - this.lastWireBytes >= 32 * 1024)
        this.pixelCarry.lastLargeUpdate = performance.now();
      if (this.standardJPEG && this.pixelCarry?.scrolling) {
        const bytes = wireBytes - this.lastWireBytes;
        if (bytes >= 8192) this.pixelCarry.lastLargeUpdate = performance.now();
        // After a highlighted row changes, a cheap verified scroll copy
        // can already be flowing again. Resume timer pulls on that frame.
        else if (this.copiedPixels && bytes > 0 && bytes <= 2048)
          delete this.pixelCarry.lastLargeUpdate;
      }
      // Reuse the faster cadence only for cheap copies on this wheel target.
      if (!hd.checked && this.wheelAxes?.y) {
        const bytes = wireBytes - this.lastWireBytes;
        if (bytes >= 8192) delete this.wheelAxes.y.copyUntil;
        else if (this.copiedPixels && bytes > 0 && bytes <= 4096)
          this.wheelAxes.y.copyUntil = performance.now() + 120;
      }
      this.lastWireBytes = wireBytes;
      this.lastUpdateBytes = this.health?.receivedBytes;
      // Stock capture has no fullscreen signal. Repeated scene changes
      // suggest playback. Count split rectangles once per completed update.
      if (this.changedPixels > this._fbWidth * this._fbHeight / 2) {
        const now = performance.now();
        this.sceneChanges = now < this.sceneUntil ? this.sceneChanges + 1 : 1;
        this.sceneUntil = now + 1500;
      }
      this.changedPixels = 0;
      this.copiedPixels = 0;
      this.frameCopied = false;
      this.health?.frameDecoded(fullFrame);
      if (this.waitingForOutputBoundary && this.outputRefresh.boundaryReceived) {
        this.outputRefresh.startedAt = performance.now();
        if (!this.outputRefresh.previewOnly)
          this.outputRefresh.deadline = this.health.startLayoutFrame(this.outputRefresh.startedAt);
        if (this.encodingsDeferred) {
          this.encodingsDeferred = false;
          this._sendEncodings();
        }
        if (!this.outputRefresh.previewOnly) {
          this.invalidateFrameCoverage(this._fbWidth, this._fbHeight);
          this.initialPullDeferred = false;
          RFB.messages.fbUpdateRequest(this._sock, false, 0, 0, this._fbWidth, this._fbHeight);
        }
      }
      if (!this.initialUpdateReceived) {
        // ServerInit is followed by SetEncodings on the RFB stream. An
        // update proves the exporter has read it before we resize over HTTP.
        this.initialUpdateReceived = true;
        this.dispatchEvent(new Event('initialupdate'));
      }
    } else if (this._FBU.rects > 0) {
      if (interactive && this.health && !this.frameStart) {
        this.frameStart = { time: performance.now(), bytes: this.health.receivedBytes,
          wire: this.imageReuse?.wireBytes ?? this.health.receivedBytes };
      }
      // During sustained HD scrolling overlap one request round trip with
      // the tail of a large transfer. Suppress the normal pull on completion.
      const frame = this.frameStart;
      if (frame && !frame.saturated && hd.checked) this.observeHDTransfer(frame, performance.now(), false);
      if (frame && !frame.pulled && hd.checked && !this.initialPullDeferred &&
          !this.continuousUpdatesSupported) {
        const bytes = this.health.receivedBytes - frame.bytes;
        const now = performance.now();
        // Fast scroll updates often finish below 32 KiB. Overlap the next
        // pull while the remaining image strips are still arriving.
        // At 4 Mbps a 32 KiB wait costs 66 ms before the next request
        // even leaves the viewer.
        const midRate = this.losslessBitsPerMs >= NARROW_PULL_BITS_PER_MS &&
          this.losslessBitsPerMs <= 6000 && this.scrollTravel >= 180;
        // At 2 Mbps an image cache hit can shrink an update
        // below the normal threshold. Overlap only while hits continue
        // and the previous transfer drained within a round trip.
        const cached = this.losslessBitsPerMs >= 1600 && this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS &&
          this.scrollTravel >= 180 && now < this.imageReuse?.until &&
          this.lastFragmentMs < Math.min(120, this.initRoundTripMs || 90);
        const overlap = this.scrollPreviewQuality === SLOW_SCROLL_QUALITY
          ? bytes >= (this.fastWheel ? 8 : (midRate || cached) ? 12 : 32) * 1024 && now - this.lastWheelAt < 120
          : this.pixelCarry?.largeFrame && this.pixelCarry.scrolling && bytes >= 64 * 1024 &&
            now < this.slowFrameUntil && now - this.pixelCarry.time < 120;
        // The exporter sends the text tiles before the dense image.
        // Request its successor while those tiles are still in flight.
        // The single-rectangle image keeps its normal completion pull.
        const refiningText = !this.scrollPreviewQuality && now - this.lastWheelAt < 1500 &&
          this._FBU.encoding === LUMA_WEBP && this._FBU.rects > 1 &&
          this.health?.limits?.lossless_webp && bytes >= 8192;
        if (overlap && frame.time - this.lastFragmentEnd < 12 && this.lastFragmentMs > 145 &&
            now >= (this.nextDrain || 0) &&
            scrollWireQuality(this.scrollPreviewQuality, this.health?.limits, this.losslessBitsPerMs) === 1) {
          // Back-to-back large frames can mean several pulls are still in
          // flight. Let the next frame take over, with a bounded fallback.
          frame.pulled = frame.deferPull = true;
          this.nextDrain = now + 1150;
        } else if (overlap || refiningText) frame.pulled = this.requestInputFrame();
      }
      this.health?.frameFragment();
    }
    if (trace) {
      const now = performance.now();
      trace.active_ms += now - entered;
      trace.calls++;
      if (complete) {
        trace.complete_ms = now;
        trace.end_byte = this.health.receivedBytes - this._sock.rQlen;
        trace.pending = this._display.pending();
        this.deliveryFrame = null;
        this._canvas.dispatchEvent(new CustomEvent('luma-delivery', {detail: trace}));
      }
    }
    return complete;
  }
  _handleRect() {
    if (this.deliveryFrame && this._FBU.encoding >= 0) {
      const {x, y, width, height} = this._FBU;
      const {rectangles} = this.deliveryFrame;
      // A rectangle can re-enter the handler until all fragments arrive.
      const last = rectangles.at(-1);
      if (!last || last[0] !== x || last[1] !== y || last[2] !== width || last[3] !== height) {
        if (rectangles.length < 128) rectangles.push([x, y, width, height]);
        else this.deliveryFrame.truncated = true;
      }
    }
    // The sweep marker is a separate RFB update. Queue its pixels only
    // once the following rectangle starts, so both share a display flip.
    if (this.sweepEdge) {
      const {x, y, width, height, pixels} = this.sweepEdge;
      this.sweepEdge = null;
      this._display.blitImage(x, y, width, height, pixels, 0);
    }
    if (this._FBU.encoding === LUMA_CURSOR) {
      if (!interactive || !this.health?.limits?.named_cursor) return this._fail('Unexpected cursor shape');
      if (this._sock.rQwait('Cursor shape', 16)) return false;
      const name = String.fromCharCode(...this._sock.rQshiftBytes(16)).replace(/\0+$/, '');
      this._canvas.style.setProperty('--luma-cursor', cursorNames.has(name) ? name : 'default');
      return true;
    }
    if (this._FBU.encoding === LUMA_STRIP) {
      if (this._sock.rQwait('Dock cache', 1)) return false;
      const {x, y, width, height} = this._FBU;
      const op = this._sock.rQshift8();
      const top = this._fbHeight - 240;
      if (!this.health?.limits?.dock_cache || op > 2 || y < top || x + width > this._fbWidth ||
          y + height > this._fbHeight || !width || !height) return this._fail('Invalid Dock cache region');
      if (!op) {
        if (x || width !== this._fbWidth || height !== 240 || this._canvas.width !== width ||
            this._canvas.height !== this._fbHeight) return this._fail('Invalid Dock cache size');
        this.dockStrip = this._canvas.getContext('2d').getImageData(x, y, width, height);
      } else {
        if (this.dockStrip?.width !== this._fbWidth) return this._fail('Missing Dock cache');
        const pixels = new Uint8Array(4 * width * height);
        for (let i = 0; i < height; i++) {
          const start = 4 * ((y - top + i) * this._fbWidth + x);
          pixels.set(this.dockStrip.data.subarray(start, start + 4 * width), 4 * i * width);
        }
        if (op === 2) this.sweepEdge = {x, y, width, height, pixels};
        else this._display.blitImage(x, y, width, height, pixels, 0);
      }
      return true;
    }
    if (this._FBU.encoding === LUMA_WEBP || this._FBU.encoding === LUMA_DENSE) {
      const dense = this._FBU.encoding === LUMA_DENSE;
      const {x, y, width, height} = this._FBU;
      if (this._sock.rQwait('WebP length', 4)) return false;
      const size = this._sock.rQshift32();
      const reuse = dense && !size;
      if ((!reuse && size < 25) || size > 1024 * 1024 || !width || !height || width * height > 512 * 1024 ||
          x + width > this._fbWidth || y + height > this._fbHeight) return this._fail('Invalid WebP rectangle');
      if (this._sock.rQwait('WebP image', size, 4)) return false;
      const data = reuse ? this.lastDense : this._sock.rQshiftBytes(size);
      if (!data) return this._fail('Missing dense WebP');
      const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
      const dimensions = view.getUint32(21, true);
      // Accept only opaque, single-image RIFF/WEBP/VP8L from the exporter.
      if (!this.health?.limits?.lossless_webp || view.getUint32(4, true) !== data.byteLength - 8 ||
          view.getUint32(0) !== 0x52494646 || view.getUint32(8) !== 0x57454250 ||
          view.getUint32(12) !== 0x5650384c || data[20] !== 0x2f ||
          dimensions !== (width - 1) + (height - 1) * 16384) return this._fail('Invalid lossless WebP');
      if (dense && !reuse) this.lastDense = data.slice();
      this._display.imageRect(x, y, width, height, 'image/webp', data);
      return true;
    }
    if (this._FBU.encoding !== SUPPORTED_MESSAGES) return super._handleRect();
    if (!this.waitingForOutputBoundary || this.outputRefresh.boundaryReceived ||
        this._FBU.width !== 64 || this._FBU.height !== 0) {
      return this._fail('Unexpected SupportedMessages rectangle');
    }
    if (this._sock.rQwait('SupportedMessages', 64)) return false;
    this._sock.rQskipBytes(64);
    // Finish this entire update before requesting and counting fresh pixels.
    this.outputRefresh.boundaryReceived = true;
    return true;
  }
  trackStandardCopy() {
    // CopyRect preserves JPEG artifacts. Repaint just the moving pane
    // after a quiet interval, without refreshing the desktop around it.
    const gesture = this.pixelCarry || this.wheelAxes?.y;
    if (!Number.isFinite(gesture?.time)) return;
    if (this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) gesture.previewCopies = true;
    // The last copies can still be in transit when the viewer switches
    // back to standard JPEG. Keep the pane until the queued frame drains.
    if (performance.now() - gesture.time >= (gesture.previewCopies ? 800 : 320)) return;
    const {x, y, width, height} = this._FBU;
    const box = gesture.copies ??= {left: x, top: y, right: x + width, bottom: y + height};
    box.left = Math.min(box.left, x);
    box.top = Math.min(box.top, y);
    box.right = Math.max(box.right, x + width);
    box.bottom = Math.max(box.bottom, y + height);
    clearTimeout(this.copyRepaint);
    // Count the network trip toward the quiet period for bounded panes.
    const w = box.right - box.left, h = box.bottom - box.top;
    if (w * h > 384 * 1024) return;
    const menu = w >= 256 && w <= 384 && h >= 200 && w*h <= 128*1024;
    const fast = menu && !gesture.previewCopies;
    const quiet = fast ? 200 : 320;
    const budget = gesture.previewCopies ? 1100 : quiet + 130;
    const delay = Math.max(fast ? 80 : 150, Math.ceil(quiet - (performance.now() - gesture.time)));
    const repaint = (retry) => {
      if (rfb !== this || !this.standardJPEG || hd.checked || !this.inputConnected() ||
          this.waitingForOutputBoundary || !this.fullFrameReady || document.hidden ||
          gesture !== (this.pixelCarry || this.wheelAxes?.y)) return;
      if (this.frameStart || this._display.pending() || this.scrollPreviewQuality ||
          performance.now() - gesture.time < quiet) {
        if (retry) {
          const wait = Math.min(retry, 80);
          this.copyRepaint = setTimeout(() => repaint(retry - wait), wait);
        }
        return;
      }
      if (box.right > this._fbWidth || box.bottom > this._fbHeight) return;
      // A menu copy omits the newly exposed glyph rows. Include the
      // edges on both sides so reversing the gesture also restores them.
      const margin = menu ? 12 : 0;
      const top = Math.max(0, box.top - margin);
      const bottom = Math.min(this._fbHeight, box.bottom + margin);
      this.holdLosslessPane();
      this._sendEncodings();
      RFB.messages.fbUpdateRequest(this._sock, false, box.left, top, w, bottom - top);
    };
    this.copyRepaint = setTimeout(() => repaint(budget - delay), delay);
  }
  holdLosslessPane() {
    clearTimeout(this.restoreTextTimer);
    this.restoreTextTimer = setTimeout(() => {
      this.restoreTextTimer = null;
      if (rfb === this && this.transportConnected) this._sendEncodings();
    }, 600);
  }
  _handleDataRect() {
    const compact = this._fbWidth * this._fbHeight <= 2 * 1024 * 1024;
    const canCopy = this._FBU.encoding === encodings.encodingCopyRect &&
      this.fullFrameReady && !this.waitingForOutputBoundary && (!compact || (hd.checked && this.pixelCarry)) &&
      this._canvas.width === this._fbWidth && this._canvas.height === this._fbHeight;
    const sample = canCopy && hd.checked && !compact && !this.frameCopied && this.scrollPreviewQuality &&
      this.quickCopies !== null && performance.now() - this.lastWheelAt < 160 &&
      largeScrollBand(this._display, this._canvas, this._sock, this._FBU);
    const started = sample && performance.now();
    const strip = canCopy && copyVisibleStrip(this._display, this._canvas, this._sock, this._FBU,
      compact ? !this.copiedPixels : !this.frameCopied, compact, sample && this.quickCopies === 2);
    const complete = strip || super._handleDataRect();
    if (sample && complete) {
      this.quickCopies = scrollCopySamples(this.quickCopies, strip, performance.now() - started);
    }
    if (complete && this.standardJPEG && !this.health?.limits?.recovery_quality &&
        this._FBU.encoding !== encodings.encodingCopyRect) {
      this.changedPixels = (this.changedPixels || 0) + this._FBU.width * this._FBU.height;
    }
    // A Dock click can arrive while the previous popup is still decoding.
    // Only a fresh Dock response can arm the wait for a cold window.
    if (complete && this.launchWait && (!this.frameStart || this.frameStart !== this.launchWait.prior) &&
        this._FBU.width * this._FBU.height >= 4096) {
      if (this._FBU.y >= this._fbHeight - 160) this.launchWait.dock = true;
      else this.launchWait = null;
    }
    // Keep bandwidth sampling paused until the first bottom-edge image arrives.
    // Ignore fragments, tiny health responses and updates outside the strip.
    if (complete && this.awaitingDockPixels && this._FBU.width * this._FBU.height > 256 &&
        this._FBU.y + this._FBU.height > this._fbHeight - 160) {
      this.awaitingDockPixels = false;
      // Finish after this decoder turn unless another gesture took over.
      if (this.dockWaitTimer && this.scrollEnd === this.dockWaitTimer) {
        clearTimeout(this.scrollEnd);
        this.scrollEnd = setTimeout(() => this.finishPreview(), 0);
      }
    }
    // Hover highlights can split one scroll into several short copies.
    // Count completed rectangles within this framebuffer update only.
    if (complete && this._FBU.encoding === encodings.encodingCopyRect && !this.frameCopied) {
      if ((this.standardJPEG || (!hd.checked && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY)) &&
          this.health?.limits?.recovery_quality)
        this.trackStandardCopy();
      this.copiedPixels = (this.copiedPixels || 0) + this._FBU.width * this._FBU.height;
      if (this.copiedPixels < 384 * 1024) return true;
      this.frameCopied = true;
      const now = performance.now();
      if (!this.scrollPreviewQuality && now - this.lastWheelAt < 120) this.copyScrollUntil = now + 160;
    }
    if (complete && !this.waitingForOutputBoundary && this.unpaintedFrame?.length &&
        this._FBU.encoding !== encodings.encodingCopyRect) {
      // RFB may split the fresh pixels over several updates. Remove only the
      // pixels written by this rectangle, including when updates overlap.
      const { x, y, width, height } = this._FBU;
      this.unpaintedFrame = this.unpaintedFrame.flatMap(rect => {
        const [left, top, right, bottom] = rect;
        const x0 = Math.max(left, x);
        const y0 = Math.max(top, y);
        const x1 = Math.min(right, x + width);
        const y1 = Math.min(bottom, y + height);
        if (x0 >= x1 || y0 >= y1) return [rect];
        const remaining = [];
        if (top < y0) remaining.push([left, top, right, y0]);
        if (y1 < bottom) remaining.push([left, y1, right, bottom]);
        if (left < x0) remaining.push([left, y0, x0, y1]);
        if (x1 < right) remaining.push([x1, y0, right, y1]);
        return remaining;
      });
    }
    return complete;
  }
  _resize(width, height) {
    if (width !== this._fbWidth || height !== this._fbHeight) {
      this.framebufferResizedAt = performance.now();
      this.denseFrameUntil = 0;
      this.invalidateFrameCoverage(width, height);
    }
    super._resize(width, height);
  }
  requestHealthFrame() {
    RFB.messages.fbUpdateRequest(this._sock, false, 0, 0, 1, 1);
  }
  get waitingForOutputBoundary() {
    return this.outputRefresh?.startedAt === null;
  }
  requestOutputFrame(previewOnly = false) {
    if (this.waitingForOutputBoundary) return null;
    this.outputRefresh = { boundaryReceived: false, startedAt: null, previewOnly };
    if (!previewOnly) {
      this.fullFrameReady = false;
      this.unpaintedFrame = null;
    }
    this._sendEncodings(true);
    this.requestHealthFrame();
    return this.outputRefresh;
  }
  invalidateFrameCoverage(width, height) {
    this.quickCopies = 0;
    clearTimeout(this.copyRepaint);
    this.fullFrameReady = false;
    this.unpaintedFrame = [[0, 0, width, height]];
  }
  _updateScale() {
    const region = this.previewRegions?.[this.previewView];
    const native = 1 / (region?.scale || this.framebufferScale || 1);
    if (region) {
      const matrix = previewTransforms[region.rotation];
      const sideways = matrix[0] === 0;
      const width = sideways ? region.height : region.width;
      const height = sideways ? region.width : region.height;
      const size = this._screenSize();
      const scale = this._scaleViewport ? Math.min(native, size.w / width, size.h / height) : native;
      this._display.scale = scale;
      this.previewFrame.toggleAttribute('data-cropped', true);
      this.previewFrame.style.width = `${width * scale}px`;
      this.previewFrame.style.height = `${height * scale}px`;
      const [left, top] = rotatedBoundsOrigin(matrix, region.x, region.width, region.height);
      this.previewContent.style.transform = `matrix(${matrix.join(',')},${-left * scale},${-top * scale})`;
    } else if (this._scaleViewport) {
      const size = this._screenSize();
      this._display.autoscale(size.w, size.h);
      this._display.scale = Math.min(native, this._display.scale);
    } else {
      this._display.scale = native;
    }
    if (this === rfb) showPreviewScale(this._display.scale / native);
    this._fixScrollbars();
    if (this.pad && !this.pad.ring.hidden) this.showTouchpad();
  }
  updatePreviewRegions(primary, secondary) {
    const region = (output, x) => ({
      x, width: output.physical_width, height: output.physical_height, scale: output.scale, rotation: output.rotation,
    });
    this.previewRegions = secondary ? {
      primary: region(primary, 0), secondary: region(secondary, primary.physical_width),
    } : {};
  }
  selectPreview(view) {
    if (view !== this.previewView) {
      this.clearPendingMouseMove();
      this.previewView = view;
      if (view === 'all') {
        this.previewFrame.removeAttribute('data-cropped');
        this.previewFrame.style.width = this.previewFrame.style.height = this.previewContent.style.transform = '';
      }
    }
    this._updateScale();
  }
  focus() {
    this._canvas.focus({ preventScroll: true });
  }
  get previewScroll() {
    return [this._screen.scrollLeft, this._screen.scrollTop];
  }
  get previewScrollLimits() {
    const screen = this._screen;
    return [screen.scrollWidth - screen.clientWidth, screen.scrollHeight - screen.clientHeight];
  }
  restorePreviewScroll(position) {
    this._screen.scrollTo(...position);
    if (!this.pad.ring.hidden) this.pad.position(0, 0);
  }
  inputConnected() {
    return this.transportConnected && this._rfbConnectionState === 'connected' && !this.viewOnly;
  }
  requestInputFrame() {
    // The final pull from this update (or its existing overlap) will
    // request current pixels. Don't stack speculative pulls behind it.
    if (hd.checked && this.frameStart && (this.frameStart.saturated ||
        (performance.now() < this.hdPressure?.until &&
          (this.frameStart.pulled || this.frameStart.time < this.wheelStartAt)))) return false;
    // Stock capture can block input while writing a large lossless update.
    // Let the normal completion pull take over instead of stacking requests
    // from every key and pointer timer behind an unfinished frame.
    if (this.frameStart && !this.health?.limits?.recovery_quality) {
      if (hd.checked && this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS) return false;
      if (this.restoreTextTimer && performance.now() < this.slowFrameUntil) return false;
    }
    // A one-pixel health response can consume the outstanding pull just as
    // input arrives. Re-arm it without waiting for another round trip.
    if (interactive && this.inputConnected() && !this.continuousUpdatesEnabled &&
        !this.waitingForOutputBoundary && !this.suspendDesktopPulls) {
      RFB.messages.fbUpdateRequest(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);
      if (this.deliveryFrame) {
        this.deliveryFrame.input_pulls++;
        this.deliveryFrame.first_input_pull_ms ??= performance.now();
      }
      // A panel input arriving mid-frame already requested its successor.
      // Avoid an additional completion pull for the same transition.
      if (this.frameStart && hd.checked && this.scrollPreviewQuality === 4 &&
          performance.now() < this.panelPullUntil && !this.continuousUpdatesSupported)
        this.frameStart.pulled = true;
      return true;
    }
    return false;
  }
  followPointerMotion() {
    // Keep pull-only servers supplied during short hover and scroll animations.
    // Coalesce input bursts and leave idle refreshes to the normal RFB loop.
    // On slow links the decoder overlaps at most one pull per JPEG frame.
    // Timer pulls would queue stale frames ahead of the lossless repaint.
    if (!interactive || this.continuousUpdatesSupported || this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) return;
    // On a short but saturated standard link, completion pulls already
    // keep the socket busy. Timer pulls queue obsolete hover frames.
    if (this.standardConstrained && !hd.checked && this.initRoundTripMs <= 32) return;
    this.motionUntil = Math.max(performance.now() + 220, this.panelPullUntil || 0);
    if (this.motionTimer) return;
    const pull = () => {
      this.motionTimer = null;
      if (rfb !== this || document.hidden || !this.inputConnected() ||
          this.scrollPreviewQuality === SLOW_SCROLL_QUALITY || this.continuousUpdatesSupported || this.initialPullDeferred ||
          performance.now() >= this.motionUntil || !this.health?.check()) return;
      // A fragmented Dock frame is still arriving even if the display
      // queue is empty. Its normal completion will request the next frame.
      const now = performance.now();
      // A small correction after settling can trigger several large
      // lossless animation frames. Let a fragmented response finish before
      // requesting another one, even after the preview timer expires.
      const settlingDock = hd.checked && !this.scrollPreviewQuality && this.frameStart &&
        this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS && now - this.bottomMoveAt < 220;
      const activeIcons = hd.checked && this.narrowSweep && this.losslessBitsPerMs < 1250 &&
        now - this.bottomMoveAt < 120 && now - this.lastDockUpdate < 64;
      const deferDockPull = activeIcons || settlingDock || ((this.frameStart || now < this.dockPullPauseUntil) &&
        this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY && now - this.bottomMoveAt < 120);
      // Standard JPEG menu updates can occupy the link for several
      // timer ticks. Rely on completion pulls while they keep arriving.
      const carry = this.pixelCarry;
      // Small back-and-forth motions can repaint an entire sidebar per
      // event. Avoid queuing speculative pulls while lossless pixels drain.
      // Completion pulls continue, and sustained scrolling takes over below.
      let draining = hd.checked && carry && !carry.scrolling && !this.scrollPreviewQuality &&
        now - carry.time < 120 && (this.frameStart || now - carry.lastLargeUpdate < 64);
      if (carry?.scrolling && now - carry.time < 220) {
        // During a downlink stall leave the last request outstanding
        // and resume speculative pulls on incoming bytes.
        if (carry.pullBytes !== this.health.receivedBytes) {
          carry.pullBytes = this.health.receivedBytes;
          carry.progressAt = now;
        }
        const quietLimit = Math.max(160, (this.initRoundTripMs || 90) + 64);
        const stalled = (hd.checked || this.standardJPEG) && now - carry.progressAt >= quietLimit;
        // A final standard pull lets the exporter coalesce the remaining
        // text damage before the downlink comes back.
        if (stalled && this.standardJPEG && now - carry.time >= 96 &&
            carry.lastSettledPull !== carry.time && !this.frameStart && !this._display.pending()) {
          if (this.requestInputFrame()) carry.lastSettledPull = carry.time;
        }
        draining = stalled || (this.standardJPEG && (this.frameStart || now - carry.lastLargeUpdate < 64));
      }
      // A narrow panel opening can queue several obsolete window-focus
      // frames ahead of the submenu. Keep key and completion pulls immediate.
      const narrowPanel = hd.checked && this.scrollPreviewQuality === 4 && now < this.panelPullUntil;
      if (narrowPanel && this.frameStart) draining = true;
      if (!draining && !deferDockPull && !this._display.pending()) {
        const sent = this.requestInputFrame();
        if (sent && carry?.scrolling && now - carry.time < 120) this.health.noteScrollPull?.();
      }
      // A small scroll copy can arrive every display frame. Avoid leaving
      // it waiting for the next pull on fast links during active gestures.
      const wheelCopy = !hd.checked && now - this.wheelAxes?.y?.time < 120 &&
        now < this.wheelAxes.y.copyUntil;
      const fastScroll = (wheelCopy || (carry?.scrolling && now - carry.time < 120)) &&
        now >= this.slowFrameUntil;
      // At 1.5 Mbps a magnified HD icon can occupy the link longer
      // than the usual 32 ms timer. Keep completion pulls and the first
      // pointer sample immediate, spacing only speculative sweep pulls.
      const narrowDock = this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY &&
        this.bottomTravel >= 32 && now - this.bottomMoveAt < 120 &&
        (this.dockConstrained ?? this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS);
      // At 1 Mbps even the first two HD icons can fill a round trip.
      // Limit speculative pulls from entry while keeping completion pulls.
      const slowDock = hd.checked && this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY &&
        now - this.bottomMoveAt < 120 && this.losslessBitsPerMs < 1250 &&
        this.dockConstrained !== false;
      // Back off speculative pulls after one slow sample. A quality change
      // still needs confirmation from another transfer.
      const slowing = hd.checked && this.dockSamples === -1 && this.bottomTravel >= 32 &&
        this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY && now - this.bottomMoveAt < 120;
      const delay = slowDock || narrowPanel ? 96 : narrowDock || slowing ? 64 : fastScroll ? 16 : 32;
      this.motionTimer = setTimeout(pull, delay);
    };
    pull();
  }
  _handleMouse(event) {
    if (this.secondaryInput || this.touchInputInProgress) return stopEvent(event);
    if (event.type === 'mousemove' || event.type === 'mousedown') this.pad?.hide();
    // A stationary mousemove immediately before a click can make Wayland
    // clients schedule a hover frame and defer the press by one refresh.
    // Only elide a duplicate of the last sent position. Leave pending
    // motion, viewport transforms, scrolling, drags and all edges to noVNC.
    if (event.type === 'mousemove' && !event.buttons && !this._mouseButtonMask &&
        !event.movementX && !event.movementY && this._mouseMoveTimer == null &&
        this.inputConnected() && this.lastPointer && !this.dragViewport &&
        !this.waitingForOutputBoundary && !this.previewRegions[this.previewView]) {
      const {x, y} = clientToElement(event.clientX, event.clientY, this._canvas);
      if (x === this._mousePos.x && y === this._mousePos.y &&
          this._display.absX(x) === this.lastPointer[0] &&
          this._display.absY(y) === this.lastPointer[1]) return stopEvent(event);
    }
    if (event.type === 'mousedown' || event.type === 'mouseup') {
      this.pixelCarry = null;
      this.wheelAxes = null;
      this.wheelBurst = null;
    }
    // DOM buttons 3 and 4 overlap RFB wheel bits. The Luma input seat
    // supports Back on bit 7. Forward uses the standard browser key.
    if ((event.type === 'mousedown' || event.type === 'mouseup') && event.button >= 3) {
      stopEvent(event);
      if (!this.inputConnected()) return;
      const down = event.type === 'mousedown';
      if (event.button === 4 && down) {
        this.sendKey(0x1008ff27, 'BrowserForward');
        this.requestInputFrame();
        return;
      }
      if (event.button !== 3) return;
      if (!down && !(this._mouseButtonMask & backMask)) return;
      const pos = clientToElement(event.clientX, event.clientY, this._canvas);
      if (down) setCapture(this._canvas);
      this._handleMouseButton(pos.x, pos.y, down, backMask);
      if (down) this.requestInputFrame();
      return;
    }
    if (event.type === 'mousedown') this.launchWait = null;
    // A click just after launching an app can replace its initial
    // window before the previous state reaches a slow HD viewer.
    if (event.type === 'mousedown' && event.button === 0 && this.inputConnected() &&
        hd.checked && this.fullFrameReady && !this.waitingForOutputBoundary &&
        (this.hdScrollQuality === SLOW_SCROLL_QUALITY || performance.now() < this.panelNarrowUntil ||
         performance.now() < this.panelMediumUntil)) {
      const now = performance.now();
      const pos = clientToElement(event.clientX, event.clientY, this._canvas);
      // Cold panel popups can appear after the pointer timer expires.
      // Keep their opening frames off the one-pull-per-RTT path.
      if (!this.previewRegions[this.previewView] && this._display.absY(pos.y) < 32 * this.framebufferScale) {
        this.panelPullUntil = now + 720;
        // A panel click can open a submenu before the first popup has
        // drained. Keep that short burst out of the lossless queue.
        // Even at 4 Mbps a 300 KiB popup burst occupies over half a second.
        // Keep more detail here than on a confirmed narrow connection.
        const narrow = this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS || now < this.panelNarrowUntil;
        const fromLaunch = now < this.launchPreviewUntil && now < this.transitionUntil &&
          this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY;
        if ((!this.scrollPreviewQuality || fromLaunch) && (narrow || this.losslessBitsPerMs < 6000 || now < this.panelMediumUntil) &&
            this.health?.limits?.recovery_quality === 6) {
          // A panel click following Dock activation ends the launch gesture.
          // Otherwise each submenu key prolongs its 1.8 s preview.
          if (fromLaunch) this.launchPreviewUntil = this.transitionUntil = 0;
          const level = narrow && this.health.limits.dock_sweep_quality === 4 ? 4 : MEDIUM_SCROLL_QUALITY;
          this.previewMotion(level, 480);
          this.panelPreviewTimer = this.scrollEnd;
        }
      }
      // A recent Dock sample only informs panel clicks. Keep launch and
      // window transitions tied to the full-frame estimate.
      if (this.hdScrollQuality === SLOW_SCROLL_QUALITY) {
        // The bottom edge is a hint, not confirmation that an app opened.
        const bottom = !this.previewRegions[this.previewView] &&
          this._display.absY(pos.y) >= this._fbHeight - 160;
        const afterLaunch = !bottom && now < this.launchUntil;
        this.launchEntryAt = -Infinity;
        this.launchUntil = bottom ? now + 3000 : 0;
        const large = this.frameStart && this.health.receivedBytes - this.frameStart.bytes >= 512 * 1024;
        // A small lossless scroll strip can fit while a window-sized update
        // still takes over a second. Keep the launch preview through the
        // first section change on those links.
        if (bottom && (!this.losslessStripBudget || this.losslessBitsPerMs < 5000)) {
          this.launchPreviewUntil = now + 6000;
          if (this.losslessBitsPerMs < 2200 && this.health?.limits?.dock_sweep_quality === 4)
            this.launchWait = {prior:this.frameStart};
        } else if (!this.scrollPreviewQuality && (afterLaunch || large)) {
          this.transitionFrameAt = now;
          this.transitionUntil = now + 2000;
          this.previewMotion(MEDIUM_SCROLL_QUALITY, 480);
        }
      }
    }
    if (event.type === 'mousedown') {
      // Focus changes can expose a whole window in one update. Preserve
      // its pixels instead of scheduling a second repaint behind clicks.
      if (hd.checked) this.hdLosslessUntil = performance.now() + HD_RECOVERY_GUARD_MS;
      if (this.hdPressure) {
        this.hdPressure.wheelActive = false;
        this.hdPressure.wheelRecovery = 0;
      }
      if (event.button === 0 && this.sceneChanges >= 3 && performance.now() < this.sceneUntil) {
        this.restoreStandardText();
      }
      this.sceneChanges = 0;
      this.extendLaunchPreview();
    }
    // Pointer capture already routes the drag and its release to the
    // canvas. Stacking the emulated full-page capture on top steals wheel
    // events, which are hit-tested independently of pointer capture.
    if (event.type === 'mousedown' && this.capturedMouse != null &&
        this._canvas.hasPointerCapture(this.capturedMouse)) {
      stopEvent(event);
      const pos = clientToElement(event.clientX, event.clientY, this._canvas);
      this._handleMouseButton(pos.x, pos.y, true, 1 << event.button);
    } else {
      super._handleMouse(event);
    }
    if (event.type === 'mousedown') this.requestInputFrame();
  }
  // Temporary scroll quality requires an exporter that repaints on release.
  trackHDScroll(now, magnitude, discrete = false, pixelNotch = false) {
    if (!this.fullFrameReady || this.waitingForOutputBoundary) return;
    if (!hd.checked) {
      if (this.health?.limits?.constrained_scroll_quality !== 1) return;
      const continuing = now - this.lastWheelAt < 120;
      this.scrollTravel = continuing ? this.scrollTravel + magnitude : magnitude;
      this.lastWheelAt = now;
      const recent = now < this.standardScrollUntil;
      if (!this.scrollPreviewQuality && !recent) this.standardScrollBitsPerMs = undefined;
      const constrained = this.standardConstrained || (this.standardJPEG && recent);
      if ((constrained && continuing && this.scrollTravel >= 180) || this.scrollPreviewQuality)
        this.previewMotion(SLOW_SCROLL_QUALITY, 240);
      return;
    }
    // Smaller HD views usually fit lossless copies. Only trade quality
    // for motion on slow links, retaining more detail for icon labels.
    const compact = this._fbWidth * this._fbHeight <= 2 * 1024 * 1024;
    if (this.hdPressure && now >= this.hdPressure.until) {
      this.hdPressure = null;
      if (this.fastWheel && this.losslessBitsPerMs >= 2200) {
        this.fastWheel = false;
        this._sendEncodings();
      }
    }
    const pressured = now < this.hdPressure?.until && !(now < this.copyScrollUntil);
    if (compact && !pressured && this.hdScrollQuality !== SLOW_SCROLL_QUALITY) return;
    const continuing = now - this.lastWheelAt < 120;
    if (!continuing) {
      this.copyScrollUntil = 0;
      this.wheelStartAt = now;
    }
    this.scrollTravel = continuing ? this.scrollTravel + magnitude : magnitude;
    // On very narrow links a sustained series of large pixel deltas can
    // expose as much content as wheel notches. Never change input units.
    const notch = discrete ? magnitude >= 50 : magnitude >= 60 && (pressured || this.losslessBitsPerMs < 2200);
    const rapid = notch && this.lastNotch && now - this.lastWheelAt < 100;
    // A single late wheel event can still belong to the same gesture.
    // Only retain an existing fast preview, never start one on a slow step.
    const delayedNotch = notch && continuing && this.lastRapidNotch;
    this.lastRapidNotch = rapid;
    this.lastNotch = notch;
    // If the viewer missed a whole frame budget between notches, keep
    // the current encoding for one late sample. Do not extend the input
    // gesture, infer new travel or start fast mode from a stalled frame.
    const lateFrame = this.wheelPaintAt > this.lastWheelAt &&
      (this.wheelPaintStalled || now - this.wheelPaintAt >= 120);
    const stalled = notch && !continuing && ((this.wheelFrameDelayed && now - this.lastWheelAt < 180) ||
      (lateFrame && now - this.lastWheelAt < 220));
    this.wheelPaintAt = 0;
    this.wheelPaintStalled = false;
    this.wheelFrameDelayed = false;
    if (this.fastWheel && !rapid && !delayedNotch && !stalled) {
      this.fastWheel = false;
      this._sendEncodings();
    }
    this.lastWheelAt = now;
    const slowRoundTrip = this.initRoundTripMs >= 60 &&
      this.losslessBitsPerMs >= NARROW_PULL_BITS_PER_MS && this.losslessBitsPerMs <= 6000;
    if (pressured && (notch || this.scrollTravel >= 180 || this.scrollPreviewQuality === SLOW_SCROLL_QUALITY)) {
      this.hdPressure.restoreBy = now + HD_REFINE_DEADLINE_MS;
      this.hdPressure.wheelActive = true;
      this.launchPreviewUntil = this.transitionUntil = 0;
      if (rapid && !this.fastWheel) {
        this.fastWheel = true;
        if (this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) this._sendEncodings();
      }
      // Renegotiating the preview can spend the pending pull on a cursor
      // update. Refill it once before sending a fresh notch, so its pixels
      // don't have to wait a second round trip. Leave busy streams alone.
      const firstStep = discrete && notch && !continuing && !this.scrollPreviewQuality &&
        slowRoundTrip && !this.frameStart && !this.initialPullDeferred &&
        !this.continuousUpdatesSupported && !document.hidden && !this._display.pending();
      this.previewMotion(SLOW_SCROLL_QUALITY, 500);
      // A previous dense repaint can keep pressure active for seconds.
      // Once a fine scroll produces cheap verified copies, keep the same
      // bounded overlap as ordinary motion instead of waiting a full RTT.
      const smallCopy = continuing && magnitude <= 24 && now < this.smallCopyUntil &&
        this.lastFragmentMs < 45 && !this.frameStart && !this.initialPullDeferred &&
        !this.continuousUpdatesSupported && !document.hidden && now >= (this.nextReusePull || 0);
      if (firstStep) this.requestInputFrame();
      else if (smallCopy && this.requestInputFrame()) this.nextReusePull = now + 56;
      return;
    }
    // Avoid queuing another costly lossless frame before motion is
    // established. Leave isolated fine adjustments and cheap copies alone.
    if (!compact && !pressured && !this.scrollPreviewQuality && now < this.denseFrameUntil &&
        !(now < this.copyScrollUntil) && (magnitude >= 50 || continuing)) {
      this.previewMotion(MEDIUM_SCROLL_QUALITY, 240);
      return;
    }
    // Two three-line wheel events are only 114 units, but can expose 240
    // logical pixels. Avoid queuing detailed strips for another round trip
    // on a slow HD link. Keep the higher threshold for pixel gestures.
    const quickPair = rapid && !compact && (discrete ? slowRoundTrip : this.scrollTravel >= 120) &&
      this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY && this.hdScrollQuality === SLOW_SCROLL_QUALITY &&
      this.health?.limits?.recovery_quality === MEDIUM_SCROLL_QUALITY &&
      this.health?.limits?.constrained_scroll_quality === 1 && this.health?.limits?.fast_scroll_quality === 0;
    const sustained = continuing && (this.scrollTravel >= 180 || quickPair);
    // A large pixel step on a slow 2x link can queue a lossless strip
    // before sustained motion is detected. Start with the gentler preview
    // only when the exporter can repaint it after an isolated step.
    const largeStep = pixelNotch ? notch : !discrete && magnitude >= 60;
    if (!this.scrollPreviewQuality && !compact && largeStep &&
        !continuing && this.hdScrollQuality === SLOW_SCROLL_QUALITY &&
        this.health?.limits?.recovery_quality === MEDIUM_SCROLL_QUALITY) {
      this.previewMotion(MEDIUM_SCROLL_QUALITY, 240);
      return;
    }
    if (!this.scrollPreviewQuality && (!this.hdScrollQuality || !sustained)) return;
    if (now < this.resizePreviewUntil && !sustained) {
      this.previewMotion(MEDIUM_SCROLL_QUALITY, 1500);
      return;
    }
    this.launchPreviewUntil = 0;
    this.transitionUntil = 0;
    // With repeated large CopyRects, small exposed strips can stay lossless.
    // Avoid repainting the entire grid after the gesture. A stalled copy
    // stream or a larger wheel step still activates the normal preview.
    if (compact && !this.scrollPreviewQuality && this.losslessStripBudget &&
        magnitude <= 24 && now < this.copyScrollUntil) return;
    // A Dock sweep or click may already be using quality 6. Once the
    // wheel gesture is sustained, switch large slow views to quality 3.
    const quality = compact ? MEDIUM_SCROLL_QUALITY : this.hdScrollQuality;
    // Allow one more wheel sample beyond the 120 ms gesture window
    // before requesting the compact view's lossless repaint.
    // Let the last compressed frame drain to avoid repainting lossless pixels
    // twice during the tail of a browser's native smooth scroll.
    const constrained = sustained && scrollWireQuality(quality, this.health?.limits, this.losslessBitsPerMs) === 1;
    if (constrained && rapid && !this.fastWheel && this.health?.limits?.fast_scroll_quality === 0) {
      this.fastWheel = true;
      // A second burst can arrive before the lossless repaint timer fires.
      // previewMotion only negotiates when its local quality changes.
      if (this.scrollPreviewQuality === SLOW_SCROLL_QUALITY) this._sendEncodings();
    }
    if (this.fastWheel && !stalled) {
      // A stall can begin after the first paint. Observe only the first
      // 120 ms: a later stall cannot span 100 ms inside the 220 ms limit.
      this.wheelFrameDelayed = true;
      const observe = () => {
        if (this.lastWheelAt !== now) return;
        const at = performance.now();
        const previous = this.wheelPaintAt;
        this.wheelFrameDelayed = !previous && at - now >= 100;
        this.wheelPaintStalled = previous > now && at - previous >= 100;
        this.wheelPaintAt = at;
        if (!this.wheelFrameDelayed && !this.wheelPaintStalled && at > (previous || now) && at - now < 120)
          requestAnimationFrame(observe);
      };
      requestAnimationFrame(observe);
    }
    // A late smooth-scroll commit can invalidate both lossless workers
    // just after the usual 240 ms deadline on large quality-3 feeds.
    const settling = sustained && discrete && magnitude >= 50 && quality === SLOW_SCROLL_QUALITY &&
      this.health?.limits?.lossless_webp;
    const hold = compact && sustained ? 160 : constrained ? 430 : settling ? 360 : 240;
    this.previewMotion(sustained ? quality : this.scrollPreviewQuality, hold);
    this.wheelTailTimer = constrained && this.fastWheel && magnitude >= 50 ? this.scrollEnd : null;
    // Let the last smooth-scroll commit drain before switching back to
    // lossless updates, even if a large frame is still in flight.
    clearTimeout(this.scrollTailPull);
    if ((constrained || settling) && magnitude >= 50) {
      this.scrollTailPull = setTimeout(() => {
        if (rfb === this && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY)
          this.requestInputFrame();
      }, 265);
    }
    // When repeated images fit in a few packets, waiting for completion
    // before each pull leaves the downlink idle for a full round trip.
    // A cache hit can still leave a large uncached strip. If the last
    // transfer took a full round trip, let its regular pull make progress
    // before adding speculative requests for rapid wheel motion.
    const drainMs = Math.min(120, Math.max(60, this.initRoundTripMs || 90));
    const draining = this.fastWheel && this.lastFragmentMs >= drainMs && now - this.lastFragmentEnd < drainMs;
    const reused = !draining && now < this.imageReuse?.until;
    const smallCopy = magnitude <= 24 && now < this.smallCopyUntil;
    // A brief pause resets travel before the HD preview expires. Once
    // small copies resume, avoid waiting another 180 px to overlap pulls.
    const resumed = continuing && smallCopy && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY;
    // On a long round trip the first copy can drain before the
    // completion pull arrives. Give one wheel sample a 56 ms window
    // to request the next frame without waiting for a cached strip.
    const age = now - this.wheelStartAt;
    const starting = !compact && !draining && sustained && age >= 40 && age < 96 &&
      slowRoundTrip && this.health?.limits?.recovery_quality === MEDIUM_SCROLL_QUALITY;
    if ((sustained || resumed) && quality === SLOW_SCROLL_QUALITY && (reused || smallCopy || quickPair || starting) &&
        !this.continuousUpdatesSupported && !this.initialPullDeferred && !this.frameStart &&
        now >= (this.nextReusePull || 0) && this.requestInputFrame()) {
      this.nextReusePull = now + (reused ? 32 : 56);
    }
  }
  previewMotion(quality, hold = 240) {
    if (quality && (!this.scrollPreviewQuality || quality < this.scrollPreviewQuality)) {
      this.scrollPreviewQuality = quality;
      this._sendEncodings();
    }
    clearTimeout(this.scrollEnd);
    this.scrollEnd = setTimeout(() => this.finishPreview(), hold);
  }
  finishPreview() {
    const now = performance.now();
    // A slow update can still be in flight when the wheel stops. Release
    // the lowest quality now and wait briefly for the stream to drain.
    const pressure = this.hdPressure;
    // A new update can still be arriving when the preview timer fires.
    // Give it the rest of the existing two-paint window, within restoreBy.
    const frame = this.frameStart;
    let holdUntil = frame?.saturated ? now + 500 : pressure?.movingUntil;
    if (frame && !this.frameCopied && frame.time >= pressure?.lastPaint &&
        (this.imageReuse?.wireBytes ?? this.health?.receivedBytes) - frame.wire >= 24 * 1024)
      holdUntil = Math.max(holdUntil || 0, pressure.lastPaint + HD_PAINT_PAIR_MS);
    if (hd.checked && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY &&
        now < holdUntil && now < pressure?.restoreBy && rfb === this) {
      if (this.fastWheel) {
        this.fastWheel = false;
        this._sendEncodings();
      }
      this.scrollEnd = setTimeout(() => this.finishPreview(), Math.min(holdUntil, pressure.restoreBy) - now);
      return;
    }
    // A late Shell commit can miss the 90 ms entry preview. Avoid sending
    // the first icon losslessly over a narrow link. The replacement timer
    // is not an entry timer, so a missing update cannot extend it again.
    if (this.dockEntryTimer && this.scrollEnd === this.dockEntryTimer &&
        this.awaitingDockPixels && this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY &&
        hd.checked && this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS) {
      this.dockWaitTimer = this.scrollEnd = setTimeout(() => this.finishPreview(), 120);
      return;
    }
    // Under load even the newest update may predate the last wheel event.
    // Give the pending motion one more preview pull before asking for a
    // large lossless repaint. Never rearm this wait without fresh input.
    if (this.wheelTailTimer && this.scrollEnd === this.wheelTailTimer &&
        this.fastWheel && (this.frameStart?.time ?? this.lastWheelFrameStart) < this.lastWheelAt &&
        now - this.lastWheelAt < 670 && rfb === this && this.requestInputFrame()) {
      this.scrollEnd = setTimeout(() => this.finishPreview(), 670 - (now - this.lastWheelAt));
      return;
    }
    const remaining = this.transitionUntil - now;
    // A pointer entering a newly opened pane often precedes a wheel
    // gesture. Avoid queueing a full lossless repaint ahead of that input.
    const entering = now < this.launchUntil && now - this.launchEntryAt < 650;
    // A late window sent losslessly can block subsequent input for seconds.
    // Reuse the existing transition deadline without moving it or pulling again.
    const waiting = this.launchWait?.dock && now < this.launchUntil && now < this.launchPreviewUntil &&
      this.scrollPreviewQuality === 4 && hd.checked && !document.hidden && this.fullFrameReady &&
      !this.waitingForOutputBoundary && rfb === this && this.inputConnected();
    if (remaining > 0 && (waiting || entering || this.frameStart || now - this.transitionFrameAt < 240)) {
      this.scrollEnd = setTimeout(() => this.finishPreview(), Math.min(remaining, 120));
      return;
    }
    this.endHDScroll();
  }
  endHDScroll() {
    if (this.quickCopies === null) this.quickCopies = 0;
    this.wheelTailTimer = null;
    this.lastWheelFrameStart = undefined;
    clearTimeout(this.scrollTailPull);
    this.launchWait = null;
    const refiningResize = this.resizePreviewUntil;
    this.resizePreviewUntil = 0;
    this.launchPreviewUntil = 0;
    this.transitionUntil = 0;
    if (!this.scrollPreviewQuality) return;
    // Shrinking a slow HD desktop can split its lossless repaint across
    // several pulls. A late band must not start another preview on its own.
    // Still learn the link rate and respond immediately to fresh input.
    if (hd.checked) {
      this.hdLosslessUntil = performance.now() + (refiningResize ? HD_REFINE_DEADLINE_MS : HD_RECOVERY_GUARD_MS);
      const pressure = this.hdPressure;
      if (pressure) {
        pressure.wheelRecovery = pressure.wheelActive && !refiningResize &&
          this.scrollPreviewQuality === SLOW_SCROLL_QUALITY ? this.hdLosslessUntil : 0;
        pressure.wheelActive = false;
      }
    }
    const standardScroll = !hd.checked && this.scrollPreviewQuality === SLOW_SCROLL_QUALITY;
    clearTimeout(this.scrollEnd);
    this.scrollPreviewQuality = 0;
    this.fastWheel = false;
    // Sub-threshold tremors can keep bottomMoveAt fresh after a sweep.
    // Measure the next correction from rest, without reusing old travel.
    this.bottomTravel = 0;
    this.narrowSweep = false;
    this.dockConstrained = undefined;
    this.panelSamples = this.dockSamples = 0;
    this.awaitingDockPixels = false;
    this.bottomAnchor = this.lastPointer;
    this.bottomStartX = this.lastPointer?.[0];
    // A layout transition can disable input while the transport is live.
    // Restore lossless encoding before requesting any new desktop pixels.
    if (rfb !== this || !this.transportConnected) return;
    // The exporter already remembers preview damage. Restore it directly
    // instead of sending the same pane first as JPEG, then losslessly.
    const gesture = this.pixelCarry || this.wheelAxes?.y;
    const box = gesture?.copies;
    if (standardScroll && gesture?.previewCopies && box && this.fullFrameReady &&
        !this.waitingForOutputBoundary && this.health?.limits?.recovery_quality &&
        (box.right - box.left) * (box.bottom - box.top) <= 384 * 1024 &&
        performance.now() - gesture.time >= 240) {
      clearTimeout(this.copyRepaint);
      this.holdLosslessPane();
    }
    this._sendEncodings();
    this.requestInputFrame();
  }
  _handleWheel(event) {
    if (this.secondaryInput) return stopEvent(event);
    this.sceneChanges = 0;
    if (this.touchInputInProgress) return stopEvent(event);
    if (!this.inputConnected()) return super._handleWheel(event);
    this.pad?.hide();
    const now = performance.now();
    this.wheelBurst = wheelBurst(this.wheelBurst, event, now);
    const notches = this.wheelBurst?.count ?? 1;
    if (!interactive) {
      for (let i = 0; i < notches; i++) super._handleWheel(event);
      return;
    }
    stopEvent(event);
    // Use the same distance for HD motion detection and wheel rounding.
    // RFB has no page unit. Send one wheel notch to the hovered surface
    // instead of redirecting a PageDown key to the focused application.
    const mode = event.deltaMode;
    const unit = wheelUnit(mode);
    const magnitude = Math.max(Math.abs(event.deltaX), Math.abs(event.deltaY)) * unit;
    // Empty wheel samples must neither start nor prolong a pixel gesture.
    if (!magnitude) return;
    const posKey = [event.clientX, event.clientY, event.shiftKey, event.altKey, event.metaKey];
    // Match the compositor's finger timeout. A trackpad can accelerate past
    // 50px, but keep large single-axis steps and 100/120px mouse notches discrete.
    let carry = this.pixelCarry;
    // Anchor jitter tolerance to the gesture start. A one-pixel tremor
    // must not turn accelerated finger motion into discrete mouse notches.
    // Allow jitter only during closely spaced samples. After a pause,
    // a different pointer position starts a new target even one pixel away.
    const samePoint = carry && event.clientX === carry.lastX && event.clientY === carry.lastY;
    const continuing = carry && now - carry.time < (samePoint ? 120 : 50) &&
      Math.abs(event.clientX - carry.key[0]) <= 1 &&
      Math.abs(event.clientY - carry.key[1]) <= 1 &&
      posKey.slice(2).every((v, i) => v === carry.key[i + 2]);
    // A diagonal pixel sample can start above the single-axis notch
    // threshold. Rounding it to wheel buttons discards the smaller axis.
    const diagonal = event.deltaX !== 0 && event.deltaY !== 0;
    const precisePixels = this.pixelScroll && !this.previewRegions[this.previewView] &&
      mode === WheelEvent.DOM_DELTA_PIXEL && !event.ctrlKey &&
      magnitude < (continuing || diagonal ? 100 : 50);
    // Let motion detection use the same unit as the input sent below.
    // A new 50 px single-axis step sends a notch, while an accelerating
    // or diagonal trackpad gesture can still send 50 px as pixels.
    const pixelNotch = mode === WheelEvent.DOM_DELTA_PIXEL && !precisePixels && magnitude >= 50 && magnitude < 100;
    if (!event.ctrlKey) this.trackHDScroll(now, magnitude,
      mode === WheelEvent.DOM_DELTA_LINE || magnitude >= 100 || pixelNotch, pixelNotch);
    if (precisePixels) {
      // Qt Wayland can turn each fractional sample into a whole pixel.
      // Carry signed fractions across the gesture, including reversals.
      if (!continuing) carry = this.pixelCarry = {key: posKey, x: 0, y: 0, travelX: 0, travelY: 0};
      carry.time = now;
      carry.lastX = event.clientX;
      carry.lastY = event.clientY;
      carry.x += event.deltaX;
      carry.y += event.deltaY;
      // Decimal samples can add up to just below a whole pixel (10 × 0.1).
      let dx = wholePixels(carry.x), dy = wholePixels(carry.y);
      carry.x -= dx;
      carry.y -= dy;
      this.wheelAxes = null;
      this.wheelBurst = null;
      if (!dx && !dy) return;
      const pos = clientToElement(event.clientX, event.clientY, this._canvas);
      const x = this._display.absX(pos.x), y = this._display.absY(pos.y);
      // The scroll packet also positions the seat. A throttled older move
      // must not end this gesture or move a held selection back afterwards.
      this.clearPendingMouseMove();
      // Sustained scrolling needs frequent pulls to reuse small shifted strips.
      // Once movement leaves the initial slop, keep them through reversals.
      if (!carry.scrolling) {
        carry.travelX += dx;
        carry.travelY += dy;
        carry.scrolling = Math.max(Math.abs(carry.travelX), Math.abs(carry.travelY)) >= 12;
      }
      // The server accepts at most 50 logical pixels in sixteenths per packet.
      // Split both axes together on whole pixels to avoid extra Qt rounding.
      const parts = Math.max(Math.abs(dx), Math.abs(dy)) > 50 ? 2 : 1;
      for (let remaining = parts; remaining > 0; remaining--) {
        const stepX = Math.trunc(dx / remaining), stepY = Math.trunc(dy / remaining);
        dx -= stepX;
        dy -= stepY;
        const sx = stepX * 16, sy = stepY * 16;
        this._sock.send(new Uint8Array([254, x >> 8, x, y >> 8, y, sx >> 8, sx, sy >> 8, sy]));
      }
      this.lastPointer = [x, y];
      // A slow transfer should not stall the next small CopyRect. During
      // sustained motion keep the pull timer active at either resolution.
      // Isolated deltas still wait for decoding when the link is slow.
      if (now >= this.slowFrameUntil || carry.scrolling) this.followPointerMotion();
      return;
    }
    this.pixelCarry = null;
    // RFB wheel buttons represent whole notches. Round a pixel gesture to
    // the nearest notch and carry the rounding error into the next event.
    // Each detected detent needs a separate RFB press and release.
    // Keep partial notches local to the same pointer position, modifiers
    // and wheel unit. A new target must not inherit a pending zoom step.
    const key = [...posKey, event.ctrlKey, mode];
    if (!this.wheelAxes || !key.every((v, i) => v === this.wheelAxes.key[i])) {
      this.wheelAxes = {key, x: {}, y: {}};
    }
    const step = (axis, delta) => {
      if (!delta) return 0;
      const direction = Math.sign(delta);
      const pixels = Math.abs(delta) * unit;
      if (direction !== axis.direction || now - axis.time > 250 || pixels >= 50) axis.remainder = 0;
      axis.time = now;
      axis.direction = direction;
      axis.remainder += Math.min(pixels, 50);
      if (axis.remainder < 25) return 0;
      axis.remainder -= 50;
      return direction * 50;
    };
    const deltaX = step(this.wheelAxes.x, event.deltaX);
    const deltaY = step(this.wheelAxes.y, event.deltaY);
    if (deltaX || deltaY) {
      const stepEvent = new WheelEvent('wheel', {
        clientX: event.clientX, clientY: event.clientY, deltaX, deltaY,
      });
      for (let i = 0; i < notches; i++) super._handleWheel(stepEvent);
    }
  }
  _sendMouse(x, y, mask, cleanup = false) {
    const region = this.previewRegions[this.previewView];
    if (region) {
      const scale = this._display.scale;
      if (region.rotation) {
        const matrix = previewTransforms[region.rotation];
        const [a, b, c, d] = matrix;
        // noVNC supplies the point relative to the rotated canvas's bounding box.
        const [left, top] = rotatedBoundsOrigin(matrix, 0, this._fbWidth, this._fbHeight);
        const u = x + left * scale;
        const v = y + top * scale;
        [x, y] = [a * u + b * v, c * u + d * v];
      }
      // Captured drags can leave the visible crop while the canvas still has
      // coordinates for the hidden screen. Keep their endpoint in view.
      x = Math.max((region.x + 0.5) * scale, Math.min(x, (region.x + region.width - 0.5) * scale));
      y = Math.max(0.5 * scale, Math.min(y, (region.height - 0.5) * scale));
    }
    super._sendMouse(x, y, mask);
    // A synthetic release uses the old canvas position, not a Dock entry.
    if (cleanup) return;
    if (this.inputConnected()) {
      const point = [this._display.absX(x), this._display.absY(y)];
      // On a slow link the first lossless icon can fill the downlink
      // before a sweep is detected. Arm on edge entry, then extend only
      // during fast horizontal motion. Skip held buttons and touch.
      // Icon updates can fall below the large-frame bandwidth sample.
      // A compressed icon arriving quickly does not end an active sweep.
      const bottom = this._fbHeight - 160;
      const now = performance.now();
      if (!mask && now < this.launchPreviewUntil && now < this.transitionUntil &&
          this.lastPointer?.[1] >= bottom && point[1] < bottom)
        this.launchEntryAt = now;
      // Keep the stricter entry threshold, but tolerate a late pointer
      // sample during a sweep until its lossless timer expires.
      const probeDock = now < this.dockProbeUntil && this.health?.limits?.dock_sweep_quality === 4;
      const activeSweep = this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY && this.bottomTravel >= 32;
      // A late fine step can arrive while waiting for the first icon.
      // Preserve travel only while this entry still owns the timer.
      const entryPending = this.awaitingDockPixels && this.scrollEnd &&
        (this.scrollEnd === this.dockEntryTimer || this.scrollEnd === this.dockWaitTimer);
      const longSweepHold = 430;
      const sweepHold = this.scrollEnd && this.scrollEnd === this.longSweepTimer ? longSweepHold : 240;
      // A reversal can span two delayed pointer samples. Keep its
      // displacement even when the first icon has already arrived.
      const turnHold = 160;
      const turning = this.scrollEnd && this.scrollEnd === this.dockTurnTimer;
      const entryHold = turning ? turnHold : entryPending ? 120 : 90;
      const recent = now - this.bottomMoveAt < (activeSweep ? sweepHold : entryHold);
      const sweeping = this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY && recent;
      const atDock = !mask && !this.touchInputInProgress && hd.checked && this.fullFrameReady &&
        !this.waitingForOutputBoundary && point[1] >= bottom;
      if (atDock && !this.scrollPreviewQuality && this.lastPointer?.[1] >= bottom &&
          Math.abs(point[0] - this.lastPointer[0]) > Math.abs(point[1] - this.lastPointer[1])) {
        this.dockCandidateAt = now;
      } else if (!atDock || this.scrollPreviewQuality) {
        this.dockCandidateAt = this.slowIconAt = undefined;
      }
      const trackSweep = !this.scrollPreviewQuality && this.hdScrollQuality === MEDIUM_SCROLL_QUALITY &&
        this.health?.limits?.dock_sweep_quality === 4;
      // On a high-latency link a full icon can already be queued by
      // the time horizontal travel reveals a sweep. Probe only a known
      // crossing into the bottom 64 logical pixels, not a stationary sample.
      // Fine steps can cross the outer and inner edges in separate events.
      // Arm once per crossing, without extending the deadline on jitter.
      if (!atDock || !trackSweep || !(this.initRoundTripMs > RECOVERED_RFB_ROUND_TRIP_MS)) {
        this.dockApproachUntil = 0;
      } else if (this.lastPointer?.[1] < bottom) {
        this.dockApproachUntil = now + 120;
      }
      const remoteEntry = now < this.dockApproachUntil &&
        point[1] >= this._fbHeight - 64 * (this.framebufferScale || 1);
      if (remoteEntry) this.dockApproachUntil = 0;
      const previewEntry = this.hdScrollQuality === SLOW_SCROLL_QUALITY ||
        now < this.slowFrameUntil || probeDock || remoteEntry;
      if (atDock && (previewEntry || sweeping || trackSweep)) {
        // Accumulate net displacement from the last accepted sample.
        // Fine pointer steps can cross an entire icon at high refresh rates.
        // Oscillation inside the dead zone must not renew the quality timer.
        if (!recent || !this.bottomAnchor) {
          this.bottomAnchor = point;
          this.bottomStartX = point[0];
          this.bottomTravel = 0;
        }
        const stepX = point[0] - this.bottomAnchor[0];
        const dx = Math.abs(stepX);
        const dy = Math.abs(point[1] - this.bottomAnchor[1]);
        const advanced = dx >= 8 && dx > dy;
        if (advanced || dy >= 8) {
          if (!advanced) this.bottomStartX = point[0];
          this.bottomTravel = advanced ? this.bottomTravel + dx : 0;
          this.bottomAnchor = point;
        }
        // After a long sweep the link can slow down before a new rate
        // sample arrives. Protect the first reversal from a lossless pull.
        const turn = this.dockTurn;
        const reverse = turn && now < turn.until && (turn.x - point[0]) * turn.direction >= 16 &&
          Math.abs(turn.y - point[1]) < 8 && this.losslessBitsPerMs < 6000 &&
          this.health?.limits?.dock_sweep_quality === 4;
        if (turn && (now >= turn.until || Math.abs(point[0] - turn.x) >= 16 ||
                     Math.abs(point[1] - turn.y) >= 8)) this.dockTurn = null;
        if (advanced && this.bottomTravel >= 32 &&
            (previewEntry || sweeping || Math.abs(point[0] - this.bottomStartX) >= 32)) {
          // Keep the first icon sharp. Only compress sustained sweeps when
          // the exporter can restore the full strip at this quality level.
          const narrow = this.dockConstrained ?? this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS;
          // On a narrow connection the pointer may already be an icon
          // away before the first pixels return. Use net travel so back
          // and forth movement over one target keeps the entry quality.
          const crossed = Math.abs(point[0] - this.bottomStartX) >= 96;
          if (!!this.narrowSweep !== narrow && (!this.awaitingDockPixels || crossed) &&
              this.health?.limits?.dock_sweep_quality === 4 &&
              (!this.scrollPreviewQuality || this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY)) {
            this.narrowSweep = narrow;
            if (this.scrollPreviewQuality) this._sendEncodings();
          }
          // A full strip refinement already in flight cannot be overtaken
          // on reversal. Allow a brief pause after crossing two icons. Only
          // real motion can renew this longer timer, never a repeated point.
          if ((Math.abs(point[0] - this.bottomStartX) >= 192 || (recent && activeSweep && sweepHold === longSweepHold)) &&
              this.health?.limits?.dock_sweep_quality === 4 &&
              this.losslessBitsPerMs < 6000) {
            this.previewMotion(MEDIUM_SCROLL_QUALITY, longSweepHold);
            this.longSweepTimer = this.scrollEnd;
            this.dockTurn = {x:point[0], y:point[1], direction:Math.sign(stepX),
                             until:now + 1100};
          } else {
            this.previewMotion(MEDIUM_SCROLL_QUALITY);
          }
          this.sweepTimer = this.scrollEnd;
        } else if (activeSweep && recent && !dx && !dy && now - this.bottomMoveAt >= 120 &&
                   sweepHold === 240 && this.sweepTimer === this.scrollEnd) {
          // A delayed endpoint can precede a reversal by one input sample.
          // Bridge it once, without letting stationary repeats hold JPEG.
          this.previewMotion(MEDIUM_SCROLL_QUALITY, 140);
          this.sweepTimer = null;
        // After a pause inside the Dock, two fine steps can queue multiple
        // lossless icons before the full sweep threshold is reached.
        } else if (previewEntry && !this.scrollPreviewQuality && (remoteEntry || reverse || !this.lastPointer || this.lastPointer[1] < bottom ||
                   (advanced && this.bottomTravel >= 16 && this.bottomTravel > dx &&
                    this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS))) {
          // A vertical entry animates the icon again when its label opens.
          // Keep these intermediate frames out of the lossless queue.
          const entering = this.lastPointer && this.lastPointer[1] < bottom &&
            this.health?.limits?.dock_sweep_quality === 4 && this.losslessBitsPerMs < 6000;
          const hold = entering ? 320 : reverse ? turnHold : 90;
          this.previewMotion(MEDIUM_SCROLL_QUALITY, hold);
          this.dockEntryUntil = now + hold;
          if (reverse) this.dockTurnTimer = this.scrollEnd;
          this.dockEntryTimer = this.scrollEnd;
          this.awaitingDockPixels = true;
        } else if (sweeping && advanced && this.bottomTravel > 0 &&
                   (entryPending || this.dockEntryTimer === this.scrollEnd)) {
          // Steps as small as 8px can take several intervals to reach
          // the sweep threshold. Never shorten the label or reversal hold.
          if (this.scrollEnd !== this.dockEntryTimer || now + 90 >= (this.dockEntryUntil ?? 0)) {
            this.previewMotion(MEDIUM_SCROLL_QUALITY, 90);
            this.dockEntryTimer = this.scrollEnd;
          }
        }
        this.bottomMoveAt = now;
      } else {
        this.dockTurn = null;
        this.bottomMoveAt = -Infinity;
        this.panelSamples = this.dockSamples = 0;
        this.dockConstrained = undefined;
        this.awaitingDockPixels = false;
        if (this.narrowSweep) {
          this.narrowSweep = false;
          if (this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY) this._sendEncodings();
        }
      }
      this.followPointerMotion();
      this.lastPointer = point;
      this.resumeViewportResize();
    }
  }
  // On constrained links a menu opened from the Dock can change again
  // before its first lossless update arrives. Keep navigation in the same
  // preview. After six seconds only an ongoing arrow sequence can extend it.
  extendLaunchPreview(code) {
    const now = performance.now();
    // A menu traversal can outlast the launch window. Keep its existing
    // preview through consecutive arrow presses without reopening it.
    const arrow = code === 'ArrowDown' || code === 'ArrowUp';
    const continuing = arrow && now - this.lastLaunchArrow < 180;
    this.lastLaunchArrow = arrow ? now : undefined;
    if (continuing && this.launchPreviewUntil && now >= this.launchPreviewUntil &&
        now < this.transitionUntil && this.scrollPreviewQuality && hd.checked &&
        this.fullFrameReady && !this.waitingForOutputBoundary && this.inputConnected()) {
      this.transitionUntil = Math.max(this.transitionUntil, now + 240);
      this.previewMotion(this.scrollPreviewQuality, 240);
      return;
    }
    if (now < this.launchPreviewUntil && hd.checked && this.inputConnected() &&
        !this.waitingForOutputBoundary && this.fullFrameReady) {
      // A busy launch can still be delivering the first window at 2 s.
      // Allow it to drain without extending the idle or section-click timer.
      this.transitionUntil = now + (now < this.launchUntil ? 2400 : 2000);
      this.transitionFrameAt = now;
      // Several large redraws can arrive before the first scroll. Reuse
      // the exporter's refinable Dock quality only on very narrow links.
      const narrow = this.losslessBitsPerMs < 2200 && this.health?.limits?.dock_sweep_quality === 4;
      this.previewMotion(narrow ? 4 : MEDIUM_SCROLL_QUALITY, 1800);
    }
  }
  _handleKeyEvent(keysym, code, down) {
    if (this.pinchControlSent !== null && code === 'ControlLeft') {
      // noVNC uses Ctrl+wheel for pinch and can emit a release without a press.
      // Keep a keyboard-held Control and release only a key borrowed by the pinch.
      if (down) {
        const keys = this._keyboard._keyDownList;
        this.pinchControlSent = !(keys.ControlLeft || keys.ControlRight);
      }
      if (!this.pinchControlSent) return;
      this.pinchControlSent = down;
    }
    // Dismissing a large popup can expose a full wallpaper before the
    // next Dock click. Only use temporary compression with guaranteed
    // refinement on narrow HD links.
    if (down && code === 'Escape' && hd.checked && this.fullFrameReady &&
        this.health?.limits?.recovery_quality === 6 && this.losslessBitsPerMs < NARROW_PULL_BITS_PER_MS &&
        !this.waitingForOutputBoundary && this.inputConnected()) {
      this.previewMotion(MEDIUM_SCROLL_QUALITY, 1200);
    }
    // Opening a submenu can take most of the original panel preview.
    // Bridge one horizontal navigation step, never a later gesture.
    if (down && (code === 'ArrowRight' || code === 'ArrowLeft') &&
        this.panelPreviewTimer && this.scrollEnd === this.panelPreviewTimer &&
        (this.scrollPreviewQuality === MEDIUM_SCROLL_QUALITY || this.scrollPreviewQuality === 4) && hd.checked &&
        this.fullFrameReady && !this.waitingForOutputBoundary && this.inputConnected()) {
      this.panelPreviewTimer = null;
      this.previewMotion(this.scrollPreviewQuality, 480);
    }
    if (down && (code === 'Escape' || code === 'F11')) this.restoreStandardText();
    if (down) {
      clearTimeout(this.copyRepaint);
      this.sceneChanges = 0;
      this.extendLaunchPreview(code);
    }
    super._handleKeyEvent(keysym, code, down);
    if (down) this.requestKeyboardFrame();
    else this.resumeViewportResize();
  }
  requestKeyboardFrame() {
    // Keep key events immediate. During a typing burst, a pull between
    // every press and release breaks up the gateway's buffered key batches.
    const now = performance.now();
    if (!this.health?.limits?.recovery_quality || !(now < this.nextKeyPull)) {
      if (this.requestInputFrame()) this.nextKeyPull = now + 32;
    }
  }
  restoreStandardText() {
    // Stock capture has no automatic lossless refinement. Negotiate
    // before input triggers the redraw so restored text stays sharp
    // without requesting a second full desktop over the slow link.
    if ((this.standardJPEG || this.restoreTextTimer) &&
        !this.health?.limits?.recovery_quality && this.inputConnected() &&
        !this.waitingForOutputBoundary) {
      clearTimeout(this.restoreTextTimer);
      const deadline = performance.now() + 3200;
      const resume = () => {
        // At low rates the previous window can still be draining when
        // the redraw starts. Bound the wait even during continuous motion.
        if (this.frameStart && performance.now() < deadline) {
          this.restoreTextTimer = setTimeout(resume, 200);
          return;
        }
        this.restoreTextTimer = null;
        if (rfb === this && this.transportConnected) this._sendEncodings();
      };
      this.restoreTextTimer = setTimeout(resume, 1200);
      if (this.standardJPEG) this._sendEncodings();
    }
  }
  get touchInputInProgress() {
    return this._gestures.contactsRemain && !this._gestures.discarding;
  }
  get inputInProgress() {
    return this.touchInputInProgress || Object.keys(this._keyboard._keyDownList).length > 0 ||
      Boolean(this._mouseButtonMask & heldMouseMask);
  }
  resumeViewportResize() {
    if (this.restoreAfterInput && rfb === this && this.inputConnected() && !this.inputInProgress) {
      this.restoreAfterInput = false;
      if (!this.secondaryView && this.previewRegions.secondary) switchPreview(this, selectedPreview);
    }
    if (this.resizeAfterInput && rfb === this && this.inputConnected() && !this.inputInProgress) {
      this.resizeAfterInput = false;
      scheduleOutput(true);
    }
  }
  sendInputCleanup(releaseLeft, release) {
    if (releaseLeft) {
      // F22 explicitly withdraws a held drag. A key-only recovery must not
      // cancel the user's still-held pointer or a later physical drop.
      RFB.messages.keyEvent(this._sock, 0xffd3, 1);
      RFB.messages.keyEvent(this._sock, 0xffd3, 0);
    }
    // Bracket synthetic key and button releases with the private F24 marker.
    // The core can drain exactly those inputs without confirming an action.
    RFB.messages.keyEvent(this._sock, 0xffd5, 1);
    try {
      release();
    } finally {
      RFB.messages.keyEvent(this._sock, 0xffd5, 0);
    }
  }
  clearPendingMouseMove() {
    if (this._mouseMoveTimer !== null) clearTimeout(this._mouseMoveTimer);
    this._mouseMoveTimer = null;
  }
  // Both canvases reserve the same local commands. Only the primary
  // window owns the toolbar and may request browser clipboard access.
  localCanvasCommand(event) {
    const operation = clipboardMax && connected && clipboardShortcut(event);
    const toolbar = event.code === 'KeyP' && event.ctrlKey && event.altKey &&
      event.shiftKey && !event.metaKey && !event.getModifierState('AltGraph');
    if (!toolbar && (!operation || !quickClipboard.allowed(operation))) return false;
    event.preventDefault();
    event.stopImmediatePropagation();
    viewerKeys.takeLocal(event.code);
    if (event.target !== this._canvas || event.repeat) return true;
    if (toolbar) {
      if (displayTools.popover) displayTools.showPopover();
      fit.focus();
    } else if (!this.touchInputInProgress && !(this._mouseButtonMask & heldMouseMask) &&
        !Object.keys(this._keyboard._keyDownList).some(code => !modifierFlags.has(code))) {
      quickClipboard.start(operation);
    }
    return true;
  }

  // Both canvases must inspect the original event before preventing the
  // browser default. Keep noVNC's key ledger for physical release and blur.
  normalizeCanvasKey(event) {
    if (event.type === 'keydown' && this.localCanvasCommand(event)) return true;
    if (isMac() && macOptionCommand(event, this._keyboard, viewerKeys.commandKeys)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return true;
    }
    if (event.type !== 'keydown') return false;
    const command = isMac() && macCommandKeysym(event);
    if (!command && !needsPeriodFallback(event)) return false;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!event.repeat) this._keyboard._sendKeyEvent(command || 0x2e, event.code, true);
    return true;
  }
  reconcileInput(event, canvas = this._canvas) {
    if (!event.isTrusted || !this.inputConnected()) return;
    if (event.type !== 'pointermove' && (event.target === canvas || this._screen.contains(event.target))) {
      if (recoveryAttempts) this.firstRecoveryInput ??= performance.now();
      if (interactive && (event.type === 'pointerdown' || event.type === 'wheel' ||
          (event.type === 'keydown' && !event.repeat))) this.health?.noteInput();
    }
    // A pointer in another window has a different PointerEvent prototype.
    const pointer = event.type.startsWith('pointer');
    if (pointer && (event.pointerType !== 'mouse' ||
        (event.type === 'pointermove' && event.button !== -1))) return;
    if (!pointer && event.isComposing) return;

    const keys = this._keyboard._keyDownList;
    const currentModifier = modifierFlags.get(event.code);
    const altGraph = event.getModifierState('AltGraph');
    const freshPress = event.type === 'keydown' && !event.repeat;
    const wasCompanion = freshPress && viewerKeys.commandKeys.has(event.code);
    const stale = (freshPress || viewerKeys.commandKeys.size) && isMac() ?
      viewerKeys.missingCommandUps(event, canvas, keys, currentModifier) : [];
    for (const code of Object.keys(keys)) {
      const flag = modifierFlags.get(code);
      if (altGraph && (flag === 'ctrlKey' || flag === 'altKey')) continue;
      // A new physical press of the same key also proves its old release was lost.
      if ((freshPress && code === event.code) || (flag && flag !== currentModifier && !event[flag])) stale.push(code);
    }

    let mask = this._mouseButtonMask;
    if (pointer) {
      let buttons = event.buttons;
      const changed = mouseButtonBits[event.button] ?? 0;
      // Compare the state before the event. noVNC will forward the actual
      // down/up after this capture handler, including the last button release.
      if (event.type === 'pointerdown') buttons &= ~changed;
      if (event.type === 'pointerup') buttons |= changed;
      const observed = (buttons & 1) | ((buttons & 4) >> 1) | ((buttons & 2) << 1) |
        (buttons & 8 ? backMask : 0);
      mask &= observed | this.touchButtonMask | ~heldMouseMask;
    }
    const pointerChanged = mask !== this._mouseButtonMask;
    const recoverOption = event.target === canvas && event.altKey && !event.metaKey &&
      keys.AltLeft === 0xffe9 && isMac();
    if (!stale.length && !pointerChanged && !recoverOption) return;
    if (!this.health?.check()) return;
    if (isMac() && viewerKeys.completesMacShortcut(event, canvas, keys, stale, wasCompanion)) {
      // Drain just the companion before noVNC forwards this physical event.
      // A later keyup after Command is suppressed by the guard.
      this._keyboard._sendKeyEvent(keys[stale[0]], stale[0], false);
      return;
    }
    if (stale.length || pointerChanged) this.sendInputCleanup(Boolean(this._mouseButtonMask & 1) && !(mask & 1), () => {
      for (const code of stale) this._keyboard._sendKeyEvent(keys[code], code, false);
      if (pointerChanged) {
        this.clearPendingMouseMove();
        this._mouseButtonMask = mask;
        // Release at the last sent position before the new physical movement.
        if (this.lastPointer) RFB.messages.pointerEvent(this._sock, ...this.lastPointer, mask);
      }
    });
    // Cleanup only releases keys. Restore Option outside the cancellation
    // bracket, before noVNC forwards the next character or pointer event.
    if (recoverOption) restoreMacOption(this._keyboard);
    if (pointerChanged) {
      if (mask === 0) {
        this.releaseMouseCapture();
        releaseCapture();
      }
      this.resumeViewportResize();
    }
  }
  releaseInput(cancelTouch = true) {
    // Focus may return to the same canvas after a full key release.
    // A retiring client must not invalidate a replacement's held keys.
    if (this === rfb) viewerKeys.beginCanvas();
    clearTimeout(this.copyRepaint);
    this.pixelCarry = null;
    this.wheelAxes = null;
    this.wheelBurst = null;
    if (cancelTouch && this._gestures.contactsRemain) this.resetTouchGestures();
    else if (cancelTouch) this.pad?.gesture.reset();
    const canSend = this.inputConnected() && this.health?.check();
    const release = () => {
      // noVNC's deferred Windows Ctrl cannot follow focus to the other window.
      clearTimeout(this._keyboard._altGrTimeout);
      this._keyboard._altGrArmed = false;
      this._keyboard._allKeysUp();
      this.clearPendingMouseMove();
      this.touchButtonMask = 0;
      this._mouseButtonMask = 0;
      if (!canSend || !this.inputConnected()) return;
      if (this.secondaryInput || (this.pad && !this.pad.ring.hidden)) {
        // A scale change can invalidate the previous CSS mouse position.
        if (this.lastPointer) RFB.messages.pointerEvent(this._sock, ...this.lastPointer, 0);
      } else if (Number.isFinite(this._mousePos.x)) {
        this._sendMouse(this._mousePos.x, this._mousePos.y, 0, true);
      }
    };
    if (canSend) {
      this.sendInputCleanup(Boolean(this._mouseButtonMask & 1), release);
    } else {
      // A lost/view-only client must clear local state without queuing input.
      const onkeyevent = this._keyboard.onkeyevent;
      this._keyboard.onkeyevent = () => {};
      try { release(); }
      finally { this._keyboard.onkeyevent = onkeyevent; }
    }
    this.secondaryInput = false;
    this.releaseMouseCapture();
    releaseCapture();
    this.resumeViewportResize();
  }
  _sendEncodings(outputBoundary = false) {
    if (this.waitingForOutputBoundary && !outputBoundary) {
      // SetEncodings without the marker would clear the outstanding request.
      this.encodingsDeferred = true;
      return;
    }
    if (this.clientInitSentAt !== undefined) {
      this.initRoundTripMs = Math.round(performance.now() - this.clientInitSentAt);
      this.clientInitSentAt = undefined;
      if (this.initRoundTripMs >= SLOW_RFB_ROUND_TRIP_MS) this.setAutomaticBandwidthSaving(true);
    }
    this.sceneChanges = 0;
    this.standardJPEG = false;
    const available = [encodings.encodingCopyRect];
    if ((interactive || this.bandwidthSaving) && this._fbDepth === 24) {
      available.push(encodings.encodingTight, encodings.pseudoEncodingCompressLevel0 + (interactive && hd.checked ? 3 : 1));
      // Tight can choose JPEG even for text in the same tile as an icon.
      if (!this.scrollPreviewQuality && lowBandwidthPreview() && !this.restoreTextTimer && (this.standardConstrained ||
          !fastStandardLink(this.startupBitsPerSecond, this.initRoundTripMs))) {
        this.standardJPEG = true;
        available.push(encodings.pseudoEncodingQualityLevel0 + 7);
      } else if (this.scrollPreviewQuality) {
        // Standard samples come from smaller strips, so allow for the first
        // chunk arriving before the transfer timer starts.
        const level = hd.checked
          ? scrollWireQuality(this.scrollPreviewQuality, this.health?.limits, this.losslessBitsPerMs)
          : scrollWireQuality(this.scrollPreviewQuality, this.health?.limits, this.standardScrollBitsPerMs,
                              NARROW_PULL_BITS_PER_MS);
        const fast = this.fastWheel && (level === 1 ||
          (hd.checked && level === SLOW_SCROLL_QUALITY && performance.now() < this.hdPressure?.until));
        const sweep = level === MEDIUM_SCROLL_QUALITY && this.narrowSweep;
        available.push(encodings.pseudoEncodingQualityLevel0 + (fast ? 0 : sweep ? 4 : level));
      }
    }
    RFB.messages.clientEncodings(this._sock, [
      ...available, encodings.encodingHextile, encodings.encodingRRE,
      encodings.encodingRaw, encodings.pseudoEncodingDesktopSize,
      encodings.pseudoEncodingLastRect, encodings.pseudoEncodingQEMUExtendedKeyEvent,
      encodings.pseudoEncodingCursor, encodings.pseudoEncodingDesktopName,
      encodings.pseudoEncodingContinuousUpdates,
      ...(interactive && this.health?.limits?.named_cursor ? [LUMA_CURSOR] : []),
      ...(this.health?.limits?.dock_cache && hd.checked ? [LUMA_STRIP, LUMA_SWEEP] : []),
      ...(this.health?.limits?.lossless_webp ? [LUMA_WEBP, LUMA_DENSE] : []),
      ...(outputBoundary ? [SUPPORTED_MESSAGES] : []),
    ]);
  }
}

const status = document.querySelector('#status');
const linkStatus = document.querySelector('#link-status');
// Dismiss a rejected link once the user resumes the still-connected desktop.
function dismissLinkStatus() {
  if (connected && linkStatus.textContent) linkStatus.textContent = '';
}
document.addEventListener('pointerdown', dismissLinkStatus, true);
document.addEventListener('keydown', dismissLinkStatus, true);
const responseNotice = document.querySelector('#response-notice');
const reconnect = document.querySelector('#reconnect');
const disconnect = document.querySelector('#disconnect');
const ime = document.querySelector('#ime');
const shortcutOpen = document.querySelector('#shortcut-open');
const shortcutPanel = document.querySelector('#shortcut-panel');
const startupBitsPerSecond = startupDownloadRate();
const audio = new RemoteAudio(document.querySelector('#audio'), document.querySelector('#audio-status'),
  document.querySelector('#audio-voice'), isNarrowDownload(startupBitsPerSecond));
const microphone = new RemoteMicrophone(document.querySelector('#microphone'), document.querySelector('#microphone-status'));
const files = new RemoteFiles(focusDesktop);
const previewOptions = new URLSearchParams(location.search);
const interactive = previewOptions.get('lite') === '1';
// Share one startup budget between passive admission and the first connect.
// A failed Shell must not keep ordinary applications out of reach.
const initialShellDeadline = performance.now() + 10000;
const hd = document.querySelector('#preview-hd');
document.querySelector('#lite-control').hidden = !interactive;
document.body.classList.toggle('interactive-preview', interactive);
hd.checked = interactive && previewOptions.get('hd') === '1';
const lowBandwidthPreview = () => interactive && !hd.checked;
hd.addEventListener('change', () => {
  const url = new URL(location.href);
  url.searchParams.set('hd', hd.checked ? '1' : '0');
  history.replaceState(history.state, '', url.pathname + url.search);
  if (rfb?.transportConnected) {
    clearTimeout(rfb.copyRepaint);
    clearTimeout(rfb.restoreTextTimer);
    rfb.restoreTextTimer = null;
    clearTimeout(rfb.scrollEnd);
    rfb.scrollPreviewQuality = 0;
    rfb.hdPressure = null;
    rfb.hdLosslessUntil = 0;
    rfb.denseFrameUntil = 0;
    rfb.fastWheel = false;
    rfb.quickCopies = 0;
    rfb.standardScrollUntil = 0;
    rfb.standardScrollBitsPerMs = undefined;
    rfb._sendEncodings();
    // A HiDPI viewport may also stay at 1× when the output hits its size cap.
    // Wait for the negotiated geometry before asking for another full frame.
    rfb.losslessRefreshPending = hd.checked && rfb.inputConnected();
  }
  showBandwidthSelection(rfb);
  scheduleOutput(true);
});
const fit = document.querySelector('#fit');
const previewScale = document.querySelector('#preview-scale');
const toggleFit = document.querySelector('#toggle-fit');
const fitDescription = fit.getAttribute('aria-description');

function showPreviewScale(ratio) {
  // Compare CSS pixels to logical desktop pixels, independent of HD rendering.
  const percent = Math.round(ratio * 1000) / 10;
  const text = percent > 0 && percent < 100 ? `${percent}%` : '';
  if (previewScale.textContent === text) return;
  previewScale.textContent = text;
  updateCompactScale();
  const description = text ? t('{hint}当前预览为原尺寸的 {scale}。', {hint: fitDescription, scale: text}) : fitDescription;
  fit.setAttribute('aria-description', description);
  fit.parentElement.title = t('缩放预览 · {description}', {description});
}

const resizeDesktop = document.querySelector('#resize');
const fixedSizeOpen = document.querySelector('#fixed-size-open');
const fixedSizePanel = document.querySelector('#fixed-size-panel');
const fixedSizeForm = document.querySelector('#fixed-size-form');
const fixedSizeCurrent = document.querySelector('#fixed-size-current');
const fixedSizeApply = document.querySelector('#fixed-size-apply');
const fixedWidth = document.querySelector('#fixed-width');
const fixedHeight = document.querySelector('#fixed-height');
const defaultFixedSize = { width: 1280, height: 800 };
let fixedSize = defaultFixedSize;
const touchpad = document.querySelector('#touchpad');
const padHelp = document.querySelector('#touchpad-help');
const previewPan = document.querySelector('#preview-pan');
const toolbar = document.querySelector('.actions');
const displayOptionsKey = 'luma.viewer.display';
let initialDisplayOptionsApplied = false;
const nativePreviewScroll = { all: [0, 0], primary: [0, 0], secondary: [0, 0] };
let selectedPreview = 'all';
const encodingOptionsKey = 'luma.viewer.encoding';
const savedEncodingOptions = loadSessionOptions(encodingOptionsKey);
const bandwidthSaving = document.querySelector('#bandwidth-saving');
const bandwidthAutomatic = document.querySelector('#bandwidth-automatic');
// A browser may restore a checked box after the previous connection
// automatically selected Tight. Only a saved choice is a manual override.
let bandwidthPreference = typeof savedEncodingOptions?.bandwidthSaving === 'boolean'
  ? savedEncodingOptions.bandwidthSaving : null;
const continuousUpdates = document.querySelector('#continuous-updates');
const continuousUpdatesControl = document.querySelector('#continuous-updates-control');
let continuousUpdatesPreference = savedEncodingOptions?.continuousUpdates !== false;
const secondaryDisplay = document.querySelector('#secondary-display');
const secondaryOrientation = document.querySelector('#secondary-orientation');
const secondaryRotation = document.querySelector('#secondary-rotation');
const previewOutput = document.querySelector('#preview-output');
const secondaryWindow = document.querySelector('#secondary-window');
const secondaryStatus = document.querySelector('#secondary-window-status');
const previewOutputControl = document.querySelector('#preview-output-control');
const desktop = document.querySelector('#desktop');
const desktopSize = document.querySelector('#desktop-size');
const renderScale = document.querySelector('#render-scale');
const inputHint = document.querySelector('#input-hint');
const displayTools = document.querySelector('#display-tools');
const displayOptions = document.querySelector('#display-options');
const fillViewport = document.querySelector('#fill-viewport');
if (interactive) {
  // Reuse the live output summary and the actual form controls. No secondary
  // copy of the negotiated desktop state is maintained by the toolbar.
  fixedSizeOpen.append(document.querySelector('.display-info'));
  fixedSizeOpen.setAttribute('aria-label', t('设置固定桌面尺寸'));
  fixedSizeOpen.setAttribute('aria-describedby', 'desktop-size render-scale');
  document.querySelector('footer').hidden = true;
  arrangeToolbar(toolbar, fit);
}
const video = new RemoteVideo(desktop, document.querySelector('#video-mode'), document.querySelector('#video-status'));
const clipboardOpen = document.querySelector('#clipboard-open');
const clipboardPanel = document.querySelector('#clipboard-panel');
const clipboardText = document.querySelector('#clipboard-text');
const clipboardSend = document.querySelector('#clipboard-send');
const clipboardReceive = document.querySelector('#clipboard-receive');
const clipboardReceiveImage = document.querySelector('#clipboard-receive-image');
const clipboardPreview = document.querySelector('#clipboard-image');
const clipboardCopy = document.querySelector('#clipboard-copy');
const clipboardStatus = document.querySelector('#clipboard-status');
const clipboardLimit = document.querySelector('#clipboard-limit');
let rfb = null;
let lease = null;
const lastConnectionKey = 'luma.previousConnectionDigest';
let lastConnection = performance.getEntriesByType('navigation')[0]?.type === 'reload'
  ? history.state?.[lastConnectionKey] ?? null : null;
let connected = false;
let imeEnabled = false;
let audioFormat = null;
let audioVoiceFormat = null;
let audioHandoff = false;
let microphoneFormat = null;
let fileCapability = null;
let fileSource = null;
let videoConfig = null;
let connectGeneration = 0;
let outputGeneration = 0;
let outputSequence = 0;
let outputTimer = null;
let outputAbort = null;
let connectAbort = null;
let linkAbort = null;
let quickClipboardCapability = null;
let clipboardMax = 0;
let clipboardHtmlMax = 0;
let clipboardCanSend = false;
let clipboardCanReceive = false;
let clipboardHtmlSend = false;
let clipboardHtmlReceive = false;
let clipboardPngMax = 0;
let clipboardSequence = 0;
let clipboardEdit = null;
const clipboardPages = new ClipboardPages(clipboardText, () => clipboardEdit?.text, (text, caret = null) => {
  setClipboardDraft(clipboardEdit, text, '', null, false, caret);
  updateClipboardButtons('');
});
let clipboardAbort = null;
let textInputCapability = null;
const viewerKeys = new ViewerKeyGuard();
const dismissShortcuts = bindShortcuts(shortcutOpen, shortcutPanel,
  () => connected && rfb && lease ? { client: rfb, lease } : null, release, focusDesktop);
const textInput = new TextInputPanel(release, () => rfb?.focus(), () => rfb?.health.check());
const quickClipboard = new QuickClipboard(textInput, () => ++clipboardSequence, focusDesktop);
const collaboration = new Collaboration(() => rfb, state, () => disconnectViewer(true));
// The local JSON-lines client may draw on this viewer's live board only.
export function annotate(command) {
  return collaboration.ink.annotate(command);
}

const showQuality = connectionPanel(() => rfb);
const passwordForm = document.querySelector('#password-form');
const passwordField = document.querySelector('#access-password');
const passwordFeedback = document.querySelector('#password-feedback');
const revealPassword = document.querySelector('#reveal-password');
const logout = browserLogout(() => {
  collaboration.leave();
  disconnectViewer(false);
  lease = null;
}, password => {
  lastConnection = null;
  collaboration.ticket = null;
  fileCapability = fileSource = null;
  reconnect.disabled = true;
  state(password ? 'password' : 'signed-out', password ? t('已退出登录') : t('已退出登录。请重新打开私有链接登录。'));
  if (password) passwordField.focus();
  else document.querySelector('#connection-detail').focus();
});
let waitForConsent = previewOptions.get('join') === '1';

function loadSessionOptions(key) {
  try {
    return JSON.parse(sessionStorage.getItem(key));
  } catch { return null; }
}

function restoreDisplayOptions(followWindow) {
  const saved = loadSessionOptions(displayOptionsKey);
  const follow = followWindow === true;
  fit.checked = saved?.fit !== false;
  resizeDesktop.checked = typeof saved?.resize === 'boolean' ? saved.resize : follow;
  const size = saved?.fixedSize;
  if ([size?.width, size?.height].every(axis => Number.isSafeInteger(axis) && axis > 0 && axis % 4 === 0)) {
    fixedSize = { width: size.width, height: size.height };
  }
  if (Object.hasOwn(nativePreviewScroll, saved?.previewOutput)) selectedPreview = saved.previewOutput;
  for (const view of Object.keys(nativePreviewScroll)) {
    const scroll = saved?.previewScroll?.[view] ?? (view === 'all' ? saved?.nativeScroll : null);
    if (Array.isArray(scroll) && scroll.length === 2 &&
        scroll.every(value => Number.isFinite(value) && value >= 0)) nativePreviewScroll[view] = scroll;
  }
}

function rememberNativeScroll(client) {
  if (client.scaleViewport) return;
  const limits = client.previewScrollLimits;
  const previous = nativePreviewScroll[client.previewView];
  nativePreviewScroll[client.previewView] = client.previewScroll.map((offset, axis) => {
    const saved = previous[axis];
    const limit = limits[axis];
    // Resizing can clamp the visible position, including to zero. Scroll
    // metrics are integer CSS pixels, but a scroll offset can be fractional.
    return saved > limit && Math.abs(offset - limit) < 1 ? saved : offset;
  });
}

function saveDisplayOptions() {
  try {
    const { all, ...perOutput } = nativePreviewScroll;
    sessionStorage.setItem(displayOptionsKey, JSON.stringify({
      fit: fit.checked, resize: resizeDesktop.checked, fixedSize,
      nativeScroll: all, previewOutput: selectedPreview, previewScroll: perOutput,
    }));
  } catch { /* The current page can still use the choices. */ }
}

function saveEncodingOptions() {
  try {
    sessionStorage.setItem(encodingOptionsKey, JSON.stringify({
      bandwidthSaving: bandwidthPreference, continuousUpdates: continuousUpdatesPreference,
    }));
  } catch { /* The current page can still use the choices. */ }
}

function updateCompactScale() {
  if (!interactive) return;
  toggleFit.hidden = !connected || (fit.checked && !previewScale.textContent);
  toggleFit.textContent = fit.checked ? t('适应 {scale}', {scale: previewScale.textContent}) : t('原尺寸');
  toggleFit.setAttribute('aria-pressed', String(fit.checked));
  toggleFit.setAttribute('aria-label', fit.checked ? t('切换至原尺寸') : t('适合窗口'));
}

function updatePanButton() {
  previewPan.hidden = fit.checked;
  previewPan.disabled = !connected;
  updateCompactScale();
}

function state(name, text, canCancelConnect = false) {
  responseNotice.textContent = '';
  document.body.dataset.state = name;
  logout.place(name);
  document.body.classList.toggle('entry-view', ['password', 'busy', 'available', 'signed-out'].includes(name));
  const shortStatus = { password: t('等待登录'), connected: t('我在操作'), resizing: t('调整中'), busy: t('已占用'), available: t('可接手'),
    watching: t('仅观看'), disconnected: t('已断开'), retrying: t('重连中'), failed: t('连接失败'), blocked: t('已暂停'),
    lost: t('已中断'), unauthorized: t('链接失效'), draining: t('交接中'), validating: t('验证中'), connecting: t('连接中') };
  status.textContent = interactive || name === 'watching' ? shortStatus[name] ?? text : text;
  const panel = document.querySelector('#connection-panel');
  document.querySelector('#handoff-context').hidden = name !== 'available';
  panel.hidden = name === 'connected' || (!interactive && !['busy', 'available', 'watching', 'resizing', 'blocked', 'password', 'signed-out'].includes(name));
  passwordForm.hidden = name !== 'password';
  if (passwordForm.hidden) {
    passwordField.value = '';
    showPassword(false);
    passwordError('');
  }
  document.querySelector('#connection-detail').textContent = name === 'resizing'
    ? t('{status} 暂时无法输入。', {status: text}) : text;
  reconnect.textContent = name === 'retrying' ? t('立即重试') : name === 'available' ? t('接手桌面') : t('重新连接');
  if (name === 'retrying') reconnect.disabled = !navigator.onLine;
  if (!connected && name === 'connected') viewerKeys.beginCanvas();
  connected = name === 'connected';
  document.querySelector('#return-desktop').hidden = !connected;
  document.querySelector('#pan-hint').hidden = true;
  padHelp.hidden = true;
  touchpad.disabled = !connected;
  if (!connected) rfb?.pad.hide();
  else if (touchpad.checked) rfb.showTouchpad();
  updatePanButton();
  if (!connected && name !== 'resizing') {
    desktopSize.textContent = '';
    renderScale.textContent = '';
    showPreviewScale(1);
  }
  const activeLease = connected || name === 'resizing' ? lease : null;
  const canSetFixedSize = Boolean(activeLease && rfb?.presentedSize);
  fixedSizeOpen.disabled = fixedSizeCurrent.disabled = fixedSizeApply.disabled = !canSetFixedSize;
  if (!activeLease && fixedSizePanel.open) fixedSizePanel.close();
  if (!connected) video.update(videoConfig, activeLease);
  disconnect.disabled = activeLease === null && !canCancelConnect;
  disconnect.querySelector('span').textContent = canCancelConnect ? t('取消连接') : interactive ? t('断开连接') : t('断开');
  disconnect.title = canCancelConnect ? t('取消连接') : t('断开连接，桌面应用继续运行');
  if (!activeLease) {
    fillViewport.hidden = true;
    if (displayTools.popover) displayTools.hidePopover();
    document.querySelector('#more-tools').hidePopover?.();
  }
  showContinuousUpdates(rfb);
  ime.disabled = !connected || !imeEnabled;
  shortcutOpen.disabled = !connected;
  if (!connected && shortcutPanel.open) dismissShortcuts();
  audio.update(activeLease, audioFormat, audioVoiceFormat, audioHandoff);
  microphone.update(activeLease, microphoneFormat);
  files.update(activeLease, fileCapability, fileSource, name === 'resizing');
  if (interactive) {
    // Keep available tools in place while resizing or renewing the lease.
    ime.hidden = !imeEnabled;
    audio.button.hidden = !audio.format;
    clipboardOpen.hidden = !clipboardMax;
    files.button.hidden = !fileCapability;
  }
  // The regular viewer also supports reconnecting a live lease. Keep that
  // action with its scrollable tools until it becomes the way back in.
  if (name === 'available') panel.append(reconnect);
  else if (reconnect.parentElement === panel) disconnect.before(reconnect);
  if (!interactive) {
    if (activeLease && reconnect.parentElement !== toolbar) toolbar.append(reconnect);
    if (!activeLease && reconnect.parentElement === toolbar) disconnect.before(reconnect);
  }
  reconnect.hidden = Boolean(interactive && activeLease) || ['watching', 'password', 'signed-out'].includes(name);
  showQuality(Boolean(activeLease));
  disconnect.hidden = disconnect.disabled;
  secondaryDisplay.disabled = !connected || secondaryDisplay.hidden;
  secondaryRotation.disabled = !connected || secondaryOrientation.hidden;
  if (!connected) {
    if (name === 'resizing') rfb?.secondaryView?.pause();
    else rfb?.secondaryView?.window.close();
    secondaryStatus.textContent = '';
  }
  updateSecondaryControls();
  clipboardOpen.disabled = !connected || !clipboardMax;
  textInput.update(activeLease, textInputCapability, connected);
  quickClipboard.update(connected ? rfb : null, activeLease, quickClipboardCapability);
  if (clipboardEdit && clipboardEdit.lease !== activeLease) clearClipboardPanel();
  else if (clipboardPanel.open) updateClipboardButtons();
  desktop.inert = !connected;
  desktop.setAttribute('aria-disabled', String(!connected));
  collaboration.sync(name, activeLease);
}

function stopClient(client) {
  if (!client) return;
  if (client.inputConnected() && client._screen.isConnected) rememberNativeScroll(client);
  clearTimeout(client.restoreTextTimer);
  clearTimeout(client.motionTimer);
  clearTimeout(client.scrollEnd);
  client.idleWarning?.stop();
  client.health?.stop();
  client.transportConnected = false;
  client.secondaryView?.window.close();
  // Stop sends before ungrabbing: noVNC clears its pressed-key state while
  // ungrabbing, but those synthetic releases must not queue on a lost socket.
  client.viewOnly = true;
  client.releaseInput();
  if (rfb === client) rfb = null;
  if (client._rfbConnectionState !== 'disconnected') client.disconnect();
}

function showBandwidthSelection(client) {
  bandwidthSaving.checked = client?.bandwidthSaving ?? (bandwidthPreference === true);
  bandwidthSaving.parentElement.hidden = interactive;
  bandwidthAutomatic.hidden = interactive || bandwidthPreference === null;
  bandwidthSaving.dataset.mode = bandwidthPreference === null ? 'automatic' : 'manual';
  bandwidthSaving.dataset.handshakeMs = String(client?.initRoundTripMs ?? '');
  bandwidthSaving.dataset.startupBitsPerSecond = String(client?.startupBitsPerSecond ?? '');
  bandwidthSaving.title = bandwidthPreference === null && bandwidthSaving.checked
    ? t('已根据连接状况启用无损省流量') : '';
}

function setBandwidthPreference(preference) {
  bandwidthPreference = preference;
  saveEncodingOptions();
  const client = rfb;
  if (client) {
    client.bandwidthPreference = preference;
    client.bandwidthSaving = preference ?? client.automaticBandwidthSaving;
    if (client.transportConnected) client._sendEncodings();
  }
  showBandwidthSelection(client);
}

function showContinuousUpdates(client) {
  continuousUpdatesControl.hidden = !client?.continuousUpdatesSupported;
  continuousUpdates.checked = Boolean(client?.continuousUpdatesEnabled);
  continuousUpdates.disabled = !connected || continuousUpdatesControl.hidden || client.continuousStopPending;
}

// A 202 acknowledges only the stop request. The session check below
// still waits for the input fence before opening another connection.
let acknowledgedDisconnect;
async function retireLease(connectionLease) {
  if (!connectionLease) return;
  try {
    const response = await fetch('/disconnect', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: connectionLease }), signal: AbortSignal.timeout(1500), keepalive: true });
    if (response.status === 202 && lease === connectionLease) acknowledgedDisconnect = connectionLease;
  } catch { /* The transport's own deadline remains in force when HTTP also fails. */ }
}

function focusReconnect() {
  const active = document.activeElement;
  // A closed dialog can retain its active descendant until focusout is delivered.
  const closedDialog = active?.closest('dialog:not([open])');
  if (!document.hidden && document.hasFocus() && !document.querySelector('dialog[open]') &&
      (!active || active === document.body || active.matches(':disabled') || closedDialog)) {
    reconnect.focus();
  }
}

function offerReconnect() {
  reconnect.disabled = false;
  focusReconnect();
}

function focusReconnectOnReturn() {
  if (!rfb && !reconnect.disabled) focusReconnect();
}

// Retry only a previously usable preview. The normal connect path fences
// the old lease and refuses an occupied desktop before enabling input.
// Keep the half-second fallback if the gateway cannot acknowledge retirement.
// Later attempts still use the full backoff after an unsuccessful connection.
const retryDelaysSeconds = [0.5, 2.5, 4, 4, 20, 30, 30, 30];
let recoveryTimer;
let recoveryAttempts = 0;
let sessionFailures = 0;
let recoverable = false;
let slowRecovery = false;

// Spend a retry only when starting a connection. An offline or hidden
// viewer can outlast the entire backoff without a usable network.
function resumePreview() {
  if (!interactive || !recoverable || document.hidden || !navigator.onLine ||
      document.body.dataset.state !== 'retrying' || recoveryAttempts >= 3) return;
  recoveryAttempts++;
  void connect(true);
}

function retryPreview(retirement) {
  if (!interactive || !recoverable) return;
  clearTimeout(recoveryTimer);
  if (recoveryAttempts >= 3 || sessionFailures >= retryDelaysSeconds.length) {
    recoverable = false;
    state('failed', t('自动重连已停止。网络恢复后，请点击“重新连接”。若网关已重启，请用会话目录中最新的连接链接。'));
    offerReconnect();
    return;
  }
  if (!navigator.onLine || document.hidden) {
    state('retrying', !navigator.onLine ? t('网络已断开，恢复后自动重连…') : t('连接中断，返回后重连…'), true);
    return;
  }
  const generation = connectGeneration;
  const index = Math.min(recoveryAttempts + sessionFailures, retryDelaysSeconds.length - 1);
  const deadline = performance.now() + 1000 * retryDelaysSeconds[index];
  state('retrying', t('连接中断，自动重连'), true);
  // Keep the live announcement stable while the visible time counts down.
  const remaining = document.createElement('span');
  remaining.setAttribute('aria-hidden', 'true');
  (interactive ? document.querySelector('#connection-detail') : status).append(remaining);
  function countdown() {
    if (generation !== connectGeneration || !remaining.isConnected) return;
    const ms = deadline - performance.now();
    if (ms <= 0) return resumePreview();
    const seconds = Math.ceil(ms / 1000);
    remaining.textContent = t('（{seconds} 秒）', {seconds});
    recoveryTimer = setTimeout(countdown, Math.ceil(ms - (seconds - 1) * 1000));
  }
  // On the first retry, start the session check early only if the
  // gateway has accepted retirement of this exact lease. connect() still
  // waits for the input fence and rejects an occupied desktop.
  if (index === 0 && lease) {
    const retiring = lease;
    remaining.textContent = t('（{seconds} 秒）', {seconds: 1});
    recoveryTimer = setTimeout(() => {
      if (generation !== connectGeneration || !remaining.isConnected) return;
      if (lease === retiring && acknowledgedDisconnect === retiring) return resumePreview();
      countdown();
      // A late 202 can still save the remainder of the first backoff.
      // Keep the fallback timer for failed or missing acknowledgements.
      retirement?.then(() => {
        if (generation === connectGeneration && remaining.isConnected &&
            lease === retiring && acknowledgedDisconnect === retiring) resumePreview();
      });
    }, 200);
  } else countdown();
}

window.addEventListener('offline', () => {
  if (document.body.dataset.state === 'retrying') retryPreview();
});
window.addEventListener('online', resumePreview);

function stopIdleRecovery(unknown = false) {
  clearTimeout(recoveryTimer);
  recoverable = false;
  document.body.dataset.healthReason = unknown ? 'transport_closed' : 'idle_timeout';
  state('disconnected', unknown ? t('上一次连接已失效，请重新连接。') :
    t('因长时间未操作，连接已断开。桌面应用仍在运行。'));
  offerReconnect();
}

// A closed socket or failed output request may preempt the next warning.
// Standard viewers and delegated controllers do not automatically recover.
async function checkIdleDisconnect(client, connectionLease) {
  if (!client.idleEnabled) return;
  const generation = connectGeneration;
  try {
    const result = await readIdle(connectionLease, connectAbort.signal);
    if (generation === connectGeneration && lease === connectionLease && result.error === 'idle_timeout') {
      stopIdleRecovery();
    }
  } catch { /* Automatic recovery checks again after a network outage. */ }
}

function connectionLost(client, connectionLease, reason, details) {
  if (rfb !== client) return;
  const delegated = collaboration.delegated || Boolean(collaboration.assistance);
  if (client?.fullFrameReady) slowRecovery = client.hdScrollQuality === SLOW_SCROLL_QUALITY;
  outputGeneration++;
  outputAbort?.abort();
  clearTimeout(outputTimer);
  outputTimer = null;
  stopClient(client);
  document.body.dataset.healthReason = reason;
  if (details) document.body.dataset.healthDetails = JSON.stringify(details);
  if (reason === 'idle_timeout') return stopIdleRecovery();
  state(delegated ? 'busy' : reason === 'peer_closed' ? 'disconnected' : 'lost',
    CONNECTION_END_MESSAGES[reason] ?? t('连接已失去响应，已暂停操作。请重新连接。'));
  offerReconnect();
  // Closing a browser WebSocket may flush bytes it already queued. Revoke
  // only this lease when the independent control request can still arrive.
  const retirement = retireLease(connectionLease);
  void checkIdleDisconnect(client, connectionLease);
  if (!delegated && ['transport_closed', 'probe_timeout', 'graphics_timeout', 'handshake_closed',
       'connect_timeout', 'send_timeout'].includes(reason)) retryPreview(retirement);
}

function cancelLinkValidation() {
  linkAbort?.abort();
  linkAbort = null;
  linkStatus.textContent = '';
}

async function connect(recovering = false) {
  const resumeEvent = reconnect.dataset.resume;
  delete reconnect.dataset.resume;
  clearTimeout(recoveryTimer);
  if (!recovering) {
    slowRecovery = false;
    recoveryAttempts = 0;
    sessionFailures = 0;
    recoverable = false;
  }
  cancelLinkValidation();
  const generation = ++connectGeneration;
  connectAbort?.abort();
  const controller = new AbortController();
  connectAbort = controller;
  const current = () => generation === connectGeneration;
  const request = (path, options = {}) => fetch(path, { ...options,
    signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]) });
  outputGeneration++;
  outputAbort?.abort();
  clearTimeout(outputTimer);
  outputTimer = null;
  reconnect.disabled = true;
  delete document.body.dataset.healthReason;
  delete document.body.dataset.healthDetails;
  state('connecting', t('正在连接…'), true);
  const previous = rfb;
  const previousLease = lease;
  rfb = null;
  lease = null;
  previous?.releaseInput();
  stopClient(previous);
  let sessionUnavailable = false;
  try {
    const alreadyRequested = previousLease === acknowledgedDisconnect;
    acknowledgedDisconnect = null;
    if (!alreadyRequested) await retireLease(previousLease);
    if (!current()) return;
    const previousConnection = previousLease ? { previous_lease: previousLease } :
      lastConnection ? { previous_connection_digest: lastConnection } : null;
    const sessionPath = previousConnection ? `/session?${new URLSearchParams(previousConnection)}` : '/session';
    let session;
    let busyElsewhere;
    let waitingForShell = false;
    for (let drainPolls = 0; drainPolls < 50;) {
      // A transient HTTP outage can outlast the socket retry budget while
      // the browser still reports online. No desktop connection exists yet.
      sessionUnavailable = true;
      const response = await request(sessionPath, {headers: {'X-Luma-Viewer': collaboration.viewer}});
      if ([502, 503, 504].includes(response.status)) throw new Error('Session temporarily unavailable');
      // fetch resolves on headers. A truncated successful response is
      // still a session outage and has not attempted a desktop socket.
      sessionUnavailable = response.ok;
      session = await response.json();
      sessionUnavailable = false;
      if (!current()) return;
      if (!logout.accept(session)) return;
      if (recovering && session.idle?.expired) return stopIdleRecovery(session.idle.unknown);
      document.body.dataset.inputState = session.input_state || 'unavailable';
      busyElsewhere = session.busy && session.previous_connection !== true;
      // The gateway may precede the first Shell. Never delay a handoff,
      // a reconnect to an existing desktop, or the previous lease's drain.
      const starting = !session.busy && session.input_ready &&
        session.remote_input?.shell_starting === true && session.remote_input.lease_generation === 0 &&
        performance.now() < initialShellDeadline;
      document.body.dataset.inputReady = String(session.input_ready === true && !starting);
      if (!session.authenticated || ['blocked', 'unavailable'].includes(session.input_state) || busyElsewhere) break;
      if (starting) {
        if (!waitingForShell) state('connecting', t('桌面正在启动…'), true);
        waitingForShell = true;
      } else {
        if (!session.busy && session.input_ready) break;
        waitingForShell = false;
        drainPolls++;
        if (document.body.dataset.state !== 'draining') {
          state('draining', t('正在结束上一次连接，确认完成后才能继续操作…'), true);
        }
      }
      await new Promise(resolve => setTimeout(resolve, 100));
      if (!current()) return;
    }
    if (!session.authenticated) {
      if (session.password_login) {
        state('password', 'Luma Desktop');
        passwordField.focus();
        return;
      }
      state('unauthorized', t('入口已失效，请用会话目录中最新的连接链接。'));
      offerReconnect();
      return;
    }
    collaboration.supported = session.collaboration === true;
    if (session.input_state === 'blocked' || session.input_state === 'unavailable') {
      state('blocked', session.input_state === 'blocked'
        ? t('远程输入已关闭，当前桌面不能重新接受远程操作。应用仍在运行。')
        : t('远程输入控制不可用，操作已暂停。应用仍在运行。'));
      offerReconnect();
      return;
    }
    if (busyElsewhere) {
      state('busy', t('另一个窗口正在操作'));
      offerReconnect();
      return;
    }
    if (session.busy || !session.input_ready) {
      // The old socket can outlive one polling window. Retry only a
      // previously usable preview, within the existing attempt limit.
      // A different owner or blocked input has already returned above.
      if (recovering && (session.previous_connection === true || session.input_state === 'draining')) {
        retryPreview();
        return;
      }
      state('draining', t('旧连接尚未结束，操作仍已暂停。请稍后重新连接。'));
      offerReconnect();
      return;
    }
    if (waitForConsent) {
      state('available', t('桌面已空闲'));
      offerReconnect();
      return;
    }
    // The longer draining message can wrap and temporarily reduce the
    // desktop height. Restore the connecting layout before measuring it.
    if (waitingForShell || document.body.dataset.state === 'draining') state('connecting', t('正在连接…'), true);
    if (!initialDisplayOptionsApplied) {
      restoreDisplayOptions(session.follow_window);
      fit.disabled = resizeDesktop.disabled = false;
      initialDisplayOptionsApplied = true;
    }
    session = normalizeTransferCapabilities(session);
    imeEnabled = session.ime;
    textInputCapability = session.text_input;
    clipboardCanSend = session.clipboard?.send === true;
    clipboardCanReceive = session.clipboard?.receive === true;
    quickClipboardCapability = session.clipboard;
    clipboardMax = session.clipboard?.max_bytes || 0;
    clipboardHtmlMax = session.clipboard?.html_max_bytes ?? clipboardMax;
    clipboardHtmlSend = session.clipboard?.html_send === true;
    clipboardHtmlReceive = session.clipboard?.html_receive === true &&
      !!(window.ClipboardItem && navigator.clipboard?.write);
    clipboardPngMax = session.clipboard?.png_max_bytes || 0;
    audioFormat = session.audio;
    audioVoiceFormat = session.audio_voice;
    audioHandoff = session.audio_handoff === true;
    microphoneFormat = session.microphone;
    fileCapability = session.files && { ...session.files, reveal: session.file_reveal };
    fileSource = session.remote_input?.source_epoch;
    videoConfig = session.video;
    clipboardOpen.title = !clipboardMax ? t('此会话未启用剪贴板传输') : !clipboardCanSend ? t('仅读取远端剪贴板') :
      !clipboardCanReceive ? t('仅发送到远端剪贴板') : t('手动传输文本');
    clipboardSequence = 0;
    inputHint.textContent = imeEnabled
      ? t('中文输入请点“中 / 英”。')
      : t('此会话未启用中文输入法。');
    ime.title = inputHint.textContent;
    const connectionLease = crypto.randomUUID();
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(connectionLease));
    if (!current()) return;
    // Keep the previous digest through all failed /session checks. The
    // gateway rechecks the deadline during the actual WebSocket upgrade.
    const recovery = recovering && session.idle?.timeout && lastConnection;
    lastConnection = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    // Reload can identify its own connection without persisting the lease used for control requests.
    try {
      history.replaceState({ ...history.state, [lastConnectionKey]: lastConnection }, '');
    } catch { /* A browser may disallow writing to history. */ }
    lease = connectionLease;
    outputSequence = 0;
    const parameters = new URLSearchParams({lease});
    if (recovery) parameters.set('recovery', recovery);
    if (resumeEvent) parameters.set('resume', resumeEvent);
    if (collaboration.supported) parameters.set('viewer', collaboration.viewer);
    if (session.transport.browser.receipt_window_bytes) parameters.set('receipt', '1');
    if (interactive) parameters.set('interactive', '1');
    const cache = imageCacheParameters(parameters, session.transport.browser, interactive);
    const socketUrl = new URL('/websocket', location.href);
    socketUrl.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    socketUrl.search = parameters;
    sessionFailures = 0;
    const socket = new WebSocket(socketUrl);
    const reuse = cache ? installImageCache(socket, cache.version, cache.pixel, cache.echo) : null;
    let closeDetails;
    // noVNC reports server-side closes as clean after its RFB handshake.
    // Keep the WebSocket status before noVNC publishes its disconnect event.
    socket.addEventListener('close', event => {
      closeDetails = { closeCode: event.code, cleanClose: event.wasClean };
    }, { once: true });
    let client;
    const prepare = initialFramebufferProbe();
    const health = new ConnectionHealth(socket, session.transport.browser,
      (reason, details) => connectionLost(client, connectionLease, reason, details),
      roundTripMs => {
        // Count a usable session separately from consecutive handshake failures.
        // Require a fresh gateway echo after real input, not just an open socket.
        if (rfb === client && recoveryAttempts && client.inputConnected() && !document.hidden &&
            client.firstRecoveryInput !== undefined && performance.now() >= client.recoveryReadyAt + 5000 &&
            performance.now() - roundTripMs > client.firstRecoveryInput) {
          recoveryAttempts = 0;
        }
        if (rfb === client && client.observeBandwidthRoundTrip(roundTripMs)) {
          client._sendEncodings();
          showBandwidthSelection(client);
        }
      }, data => client?.secondaryInput ? client.secondaryView.guard(data) : prepare(data));
    client = new ClearRFB(desktop, socket, { shared: false });
    client.bandwidthPreference = bandwidthPreference;
    client.continuousUpdatesPreference = continuousUpdatesPreference;
    client.supportsSecondaryWindow = session.remote_input?.delivery === 'control';
    client.pixelScroll = session.remote_input?.pixel_scroll === true;
    client.startupBitsPerSecond = startupBitsPerSecond;
    client.automaticBandwidthSaving = isNarrowDownload(startupBitsPerSecond);
    client.bandwidthSaving = bandwidthPreference ?? client.automaticBandwidthSaving;
    client.health = health;
    client.idleEnabled = session.idle?.timeout > 0;
    // Only use measured module transfers on cold opens. A cached page
    // without a usable rate keeps the lossless first frame.
    const slowOpen = startupBitsPerSecond > 0 && startupBitsPerSecond < SLOW_FRAME_BITS_PER_MS * 1000;
    client.recoveringLease = recovering;
    client.previewFirstFrame = interactive && hd.checked && (recovering ? slowRecovery : slowOpen) &&
      session.transport.browser.recovery_quality === MEDIUM_SCROLL_QUALITY;
    client.imageReuse = reuse;
    rfb = client;
    client.viewOnly = true;
    client.scaleViewport = fit.checked;
    client.resizeSession = false;
    client._canvas.setAttribute('aria-label', t('远端桌面，按 Ctrl+Alt+Shift+P 进入本机工具栏'));
    client._canvas.setAttribute('aria-keyshortcuts', 'Control+Alt+Shift+P');
    const handleCanvasKey = event => {
      if (rfb === client && client.inputConnected()) client.normalizeCanvasKey(event);
    };
    client._canvas.addEventListener('keyup', handleCanvasKey, true);
    client._canvas.addEventListener('keydown', handleCanvasKey, true);
    const scrollView = client._screen;
    scrollView.classList.add('preview-scroll');
    scrollView.tabIndex = -1;
    scrollView.setAttribute('role', 'region');
    scrollView.setAttribute('aria-label', t('预览视野'));
    scrollView.setAttribute('aria-describedby', 'preview-pan-help');
    const localKeys = new Set();
    let returnToCanvas = false;
    const exitsPan = event => event.key === 'Enter' || event.key === 'Escape';
    scrollView.addEventListener('keydown', event => {
      if (event.target !== scrollView) return;
      if (!event.repeat) localKeys.add(event.code || event.key);
      if (exitsPan(event)) event.preventDefault();
    });
    scrollView.addEventListener('keyup', event => {
      if (event.target !== scrollView) return;
      const pressedHere = localKeys.delete(event.code || event.key);
      if (exitsPan(event)) {
        event.preventDefault();
        // The Enter that activated the toolbar button started outside this view.
        returnToCanvas ||= pressedHere;
      }
      if (returnToCanvas && localKeys.size === 0 && rfb === client && client.inputConnected()) client.focus();
    });
    scrollView.addEventListener('blur', () => {
      localKeys.clear();
      returnToCanvas = false;
    });
    client._screen.addEventListener('scroll', () => {
      if (rfb === client && connected) rememberNativeScroll(client);
    }, { passive: true });
    client.addEventListener('connect', () => {
      if (rfb !== client) return;
      client.transportConnected = true;
      if (client.idleEnabled && session.idle.warning > 0) {
        client.idleWarning = new IdleWarning(connectionLease, collaboration.viewer,
          () => connectionLost(client, connectionLease, 'idle_timeout'), focusDesktop);
        void client.idleWarning.check();
      }
      showBandwidthSelection(client);
      health.start(() => client.requestHealthFrame(), interactive ? delayed => {
        if (rfb !== client || lease !== connectionLease || !connected || document.hidden) return;
        responseNotice.textContent = delayed ? t('等待桌面响应…') : '';
      } : null);
    });
    client.addEventListener('continuousupdateschange', () => {
      if (rfb === client) showContinuousUpdates(client);
    });
    client.addEventListener('initialupdate', () => {
      updateOutput(client, connectionLease);
    }, { once: true });
    client.addEventListener('disconnect', event => {
      if (rfb !== client) return;
      const clean = event.detail.clean && closeDetails?.cleanClose && closeDetails.closeCode === 1000;
      const reason = !client.transportConnected ? 'handshake_closed' : clean ? 'peer_closed' : 'transport_closed';
      connectionLost(client, connectionLease, reason, closeDetails);
    });
    client.addEventListener('securityfailure', () => {
      if (rfb === client) connectionLost(client, connectionLease, 'authentication');
    });
  } catch {
    if (!current()) return;
    state('failed', t('无法连接，请检查网络和会话状态。若网关已重启，请用会话目录中最新的连接链接。'));
    offerReconnect();
    if (recovering) {
      if (sessionUnavailable) {
        // Charge this attempt to the endpoint outage, not the WebSocket.
        recoveryAttempts--;
        sessionFailures++;
      }
      retryPreview();
    }
  }
}

function requestedViewport(capabilities) {
  const target = capabilities.canvas ?? capabilities.output;
  const bounds = resizeDesktop.checked ? desktop.getBoundingClientRect() : fixedSize;
  const align = size => Math.floor(size / 4) * 4;
  const width = Math.max(target.min_width ?? 640, align(bounds.width));
  let height = Math.max(480, align(bounds.height));
  const [maxWidth, maxHeight] = target.max_physical_size;
  const scales = capabilities.scales;
  const preferred = lowBandwidthPreview() ? scales[0] : (scales.find(value => value >= devicePixelRatio) ?? scales.at(-1));
  // The compact bar frees 52 CSS pixels. Near the output ceiling, taking
  // those last few rows can drop the entire desktop from 2× to 1.5×.
  const sharpHeight = align(maxHeight / preferred);
  const retainDensity = interactive && hd.checked && resizeDesktop.checked &&
    !document.fullscreenElement && preferred > scales[0] && width * preferred <= maxWidth &&
    height > sharpHeight && height - sharpHeight <= 52;
  fillViewport.hidden = !retainDensity;
  if (retainDensity && fillViewport.getAttribute('aria-pressed') !== 'true') height = sharpHeight;
  // Keep the logical dimensions when a lower render scale can fit them.
  const scale = scales.findLast(value => value <= preferred && width * value <= maxWidth &&
    height * value <= maxHeight) ?? scales[0];
  return { width: Math.min(width, align(maxWidth / scale)), height: Math.min(height, align(maxHeight / scale)), scale };
}

async function updateOutput(client, connectionLease, secondaryChange = null, refreshOnForeground = false) {
  if (rfb !== client || !client.transportConnected || !client.initialUpdateReceived) return;
  // Zoom and ResizeObserver can report the same geometry separately while
  // the first POST is settling. Preserve its sequence and full-frame barrier.
  const pending = client.pendingViewport;
  if (!secondaryChange && !refreshOnForeground && pending?.generation === outputGeneration) {
    const { width, height, scale } = requestedViewport(pending.capabilities);
    if (width === pending.width && height === pending.height && scale === pending.scale) return;
  }
  if (secondaryChange) {
    // A viewport update can be awaiting capabilities while the toolbar is still usable.
    const interruptedResize = !client.changingSecondary && outputAbort?.signal.aborted === false;
    client.resizeAfterSecondary ||= interruptedResize || outputTimer !== null || client.resizeAfterInput;
    client.changingSecondary = true;
    clearTimeout(outputTimer);
    outputTimer = null;
  }
  const generation = ++outputGeneration;
  outputAbort?.abort();
  const controller = new AbortController();
  outputAbort = controller;
  const current = () => rfb === client && generation === outputGeneration;
  // Share one retry across all geometry polls. Never replay a layout
  // mutation or retry an explicit lease rejection.
  let retriedOutputRead = false;
  async function request(path, options = {}) {
    let response;
    try {
      response = await fetch(path, { ...options,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]) });
      if (!response.ok) throw new Error('Output request failed');
      const value = await response.json();
      if (!current()) throw new Error('Superseded output request');
      return value;
    } catch (error) {
      if (retriedOutputRead || options.method || !current() || controller.signal.aborted ||
          (response && !response.ok && ![502, 503, 504].includes(response.status))) throw error;
      retriedOutputRead = true;
      await new Promise(resolve => setTimeout(resolve, 200));
      if (!current() || controller.signal.aborted) throw error;
      return request(path, options);
    }
  }
  try {
    // A secondary change owns layout settlement from its first capability
    // request. Returning to the tab must refresh within that transaction.
    if (refreshOnForeground || secondaryChange) {
      client.outputFocus = document.activeElement;
      if (secondaryChange || client.secondaryInput) {
        client.releaseInput();
        if (!current()) return;
      }
      client.endHDScroll();
      client.viewOnly = true;
      state('resizing', refreshOnForeground ? t('正在恢复桌面画面…') : t('正在调整桌面…'));
      reconnect.disabled = true;
    }
    const supersedesResize = document.body.dataset.state === 'resizing';
    const path = `/output?lease=${connectionLease}`;
    const capabilities = await request(path);
    const target = capabilities.canvas ?? capabilities.output;
    const { width, height, scale } = secondaryChange ? target : requestedViewport(capabilities);
    const samePhysicalSize = width * scale === target.physical_width && height * scale === target.physical_height;
    const logicalChange = width !== target.width || height !== target.height || scale !== target.scale;
    // A local fit can change even when the already presented output stays put.
    const unchangedOutput = !secondaryChange && !logicalChange && samePhysicalSize &&
        capabilities.output.pending_configuration_id === null &&
        client.outputConfigurationId === target.configuration_id &&
        target.presented_configuration_id === target.configuration_id &&
        client._fbWidth === target.physical_width && client._fbHeight === target.physical_height &&
        client.fullFrameReady;
    if (connected && unchangedOutput) {
      if (client.losslessRefreshPending) {
        client.losslessRefreshPending = false;
        RFB.messages.fbUpdateRequest(client._sock, false, 0, 0, client._fbWidth, client._fbHeight);
      }
      client._updateScale();
      return;
    }
    // Preserve pressed keys and pointer sequences in the old layout until release.
    // A touch may still be waiting to be recognized as a tap or drag.
    if (connected && !secondaryChange && client.inputInProgress) {
      client.resizeAfterInput = true;
      return;
    }
    client.resizeAfterInput = false;
    if (!secondaryChange) client.pendingViewport = { generation, capabilities, width, height, scale };

    // The inert canvas and temporarily disabled controls can lose focus.
    // Carry the original target across superseded requests until one settles.
    const focused = document.activeElement;
    if (!supersedesResize || focused !== document.body) client.outputFocus = focused;
    client.releaseInput();
    if (!current()) return;
    client.endHDScroll();
    // Keep the first frame responsive on slow HD shrinks. A short scroll
    // may arrive while the full lossless repaint would still be in flight.
    const shrinking = width * height * scale * scale < client._fbWidth * client._fbHeight;
    if (connected && shrinking && !refreshOnForeground && !secondaryChange &&
        hd.checked && client.hdScrollQuality === SLOW_SCROLL_QUALITY &&
        !client.waitingForOutputBoundary && client.fullFrameReady) {
      client.resizePreviewUntil = client.losslessStripBudget ? 0 : performance.now() + 4000;
      client.previewMotion(MEDIUM_SCROLL_QUALITY, client.losslessStripBudget ? 480 : 1800);
    }
    client.viewOnly = true;
    state('resizing', refreshOnForeground ? t('正在恢复桌面画面…') : t('正在调整桌面…'));
    reconnect.disabled = true;
    client.framebufferScale = scale;
    client._updateScale();
    // The HTTP resize can overtake SetEncodings on the desktop socket.
    // Confirm the slow-link preview before exposing a full new framebuffer.
    const frameBudget = 1000 * (client.health.limits.graphics_progress_limit_s ?? client.health.limits.graphics_timeout_s);
    if (shrinking && client.resizePreviewUntil > performance.now() &&
        client.health.limits.recovery_quality === 6) {
      const marker = client.requestOutputFrame(true);
      const deadline = performance.now() + frameBudget;
      while (marker && marker.startedAt === null) {
        if (performance.now() >= deadline) throw new Error('Resize preview did not settle');
        await new Promise(resolve => setTimeout(resolve, 10));
        if (!current()) return;
      }
    }
    const rotating = secondaryChange && 'rotation' in secondaryChange;
    const endpoint = rotating ? '/output/secondary/rotation' : secondaryChange ? '/output/secondary' : '/output';
    const change = secondaryChange ?? { width, height, scale };
    // A superseded size may have reached the compositor but not this canvas.
    // The latest size can match the old canvas even when it differs from target.
    // A reconnect can also decode the old scene at the right pixel size before
    // the previous lease's output change has been presented.
    const pendingPresentation = target.presented_configuration_id !== target.configuration_id ||
        capabilities.output.pending_configuration_id !== null;
    let refreshNeeded = client.initialPullDeferred || refreshOnForeground || secondaryChange || supersedesResize || pendingPresentation ||
        (samePhysicalSize && logicalChange);
    const previousFramebufferResize = client.framebufferResizedAt;
    // A new lease can already have the requested layout. Use its presented
    // snapshot to start the full refresh without a no-op resize and poll.
    // Never skip a sequence barrier after a request on this lease.
    const initialLayoutReady = client.initialPullDeferred && !outputSequence && !secondaryChange &&
        !supersedesResize && !pendingPresentation && !logicalChange && samePhysicalSize &&
        client._fbWidth === target.physical_width && client._fbHeight === target.physical_height;
    const reuseLayout = initialLayoutReady || (refreshOnForeground && unchangedOutput);
    // On a slow HD link the full lossless desktop can block input for
    // seconds. Use the same bounded preview and refinement as reconnect.
    const previewReturn = refreshOnForeground && unchangedOutput && interactive && hd.checked &&
      client.hdScrollQuality === SLOW_SCROLL_QUALITY &&
      client.health.limits.recovery_quality === MEDIUM_SCROLL_QUALITY;
    const applied = reuseLayout ? { configuration_id: target.configuration_id } : await request(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: connectionLease, sequence: ++outputSequence, ...change }),
    });
    const geometryDeadline = performance.now() + 6000;
    let frameDeadline = null;
    let refresh = null;
    let requestedSize = false;
    // A foreground return with the same presented configuration has
    // already checked the geometry too. Recheck after fresh pixels arrive.
    let presentedWhileDecoding = reuseLayout ? capabilities : null;
    while (current()) {
      const snapshot = presentedWhileDecoding ?? await request(path);
      const { canvas, output: primary, outputs, secondary_connected: secondary } = snapshot;
      const output = canvas ?? primary;
      const right = outputs.find(candidate => !candidate.primary);
      const hasExpectedLayout = output.configuration_id === applied.configuration_id && output.scale === scale &&
          output.width === width && output.height === height;
      const hasExpectedGeometry = hasExpectedLayout && client._fbWidth === output.physical_width &&
          client._fbHeight === output.physical_height;
      const secondaryReady = !secondaryChange ||
        (rotating ? right?.rotation === secondaryChange.rotation : secondary === secondaryChange.connected);
      const hasPresentation = output.presented_configuration_id === applied.configuration_id;
      // Initial pulls are suspended. Give the exporter a request on which
      // to deliver DesktopSize without waiting for the next health tick.
      // This pixel never replaces the boundary and full refresh below.
      if (client.initialPullDeferred && !requestedSize && secondaryReady && hasExpectedLayout &&
          hasPresentation && !hasExpectedGeometry && !client.waitingForOutputBoundary &&
          !document.hidden && current()) {
        client.requestHealthFrame();
        requestedSize = true;
      }
      const now = performance.now();
      if (hasExpectedGeometry && secondaryReady && hasPresentation) {
        if (frameDeadline === null) {
          const resizedAt = client.framebufferResizedAt;
          // A new framebuffer size already supplies the boundary for an ordinary resize.
          const receivingResizedFrame = !refreshNeeded && !samePhysicalSize && !client.fullFrameReady &&
            resizedAt != null && resizedAt !== previousFramebufferResize;
          frameDeadline = receivingResizedFrame ? client.health.startLayoutFrame(resizedAt) : now + frameBudget;
        }
        if (refreshNeeded && !refresh) {
          // A slow HD connection still requires every fresh pixel and the
          // layout barrier. Restore lossless quality after input resumes.
          if (previewReturn && !document.hidden) client.scrollPreviewQuality = MEDIUM_SCROLL_QUALITY;
          if (client.initialPullDeferred && client.previewFirstFrame && hd.checked && !document.hidden &&
              (!client.recoveringLease || initialLayoutReady))
            client.scrollPreviewQuality = MEDIUM_SCROLL_QUALITY;
          refresh = client.requestOutputFrame();
          if (refresh && !document.hidden) client.foregroundRefreshPending = false;
        }
      }
      // Keep the marker deadline short. Only a marker decoded within it
      // starts the bounded budget for transferring the fresh full frame.
      const startedAt = refresh?.startedAt;
      const deadline = startedAt != null && startedAt < frameDeadline
        ? refresh.deadline : frameDeadline ?? geometryDeadline;
      if (now >= deadline) throw new Error('Output did not settle');
      const layoutReady = hasExpectedGeometry && secondaryReady && hasPresentation && (!refreshNeeded || refresh);
      if (layoutReady && client.fullFrameReady && !client._display.pending()) {
        // Confirm the configuration again after decoding before enabling input.
        if (presentedWhileDecoding) {
          presentedWhileDecoding = null;
          continue;
        }
        // Another tab switch can occur after this frame began. Keep the
        // canvas inert until a refresh has also covered that return.
        if (!document.hidden && client.foregroundRefreshPending) {
          refreshNeeded = true;
          refresh = null;
          frameDeadline = null;
          continue;
        }
        client.framebufferScale = scale;
        client.updatePreviewRegions(primary, right);
        previewOutputControl.hidden = !right;
        if (!right) client.secondaryView?.window.close();
        previewOutput.value = client.secondaryView ? 'primary' : right ? selectedPreview : 'all';
        client.selectPreview(previewOutput.value);
        if (!client.health.check()) return;
        client.losslessRefreshPending = false;
        client.outputConfigurationId = output.configuration_id;
        if ((client.previewFirstFrame || previewReturn) && client.scrollPreviewQuality)
          client.previewMotion(client.scrollPreviewQuality, previewReturn ? 1500 : 800);
        client.previewFirstFrame = false;
        client.viewOnly = false;
        client.secondaryConnected = secondary;
        secondaryDisplay.hidden = typeof secondary !== 'boolean';
        secondaryDisplay.textContent = secondary ? t('断开副屏') : t('连接副屏');
        secondaryOrientation.hidden = !secondary || !right;
        if (right) secondaryRotation.value = String(right.rotation);
        fixedWidth.min = output.min_width ?? 640;
        fixedHeight.min = 480;
        [fixedWidth.max, fixedHeight.max] = output.max_physical_size;
        client.presentedSize = { width: output.width, height: output.height };
        desktopSize.textContent = t('桌面 {width}×{height}', output);
        renderScale.textContent = `${output.scale}×`;
        state('connected', t('已连接'));
        client.secondaryView?.resume();
        recoverable = true;
        if (recoveryAttempts && client.recoveryReadyAt === undefined) {
          client.recoveryReadyAt = performance.now();
          clearTimeout(recoveryTimer);
          recoveryTimer = setTimeout(() => {
            if (rfb === client && client.transportConnected) recoveryAttempts = 0;
          }, 30000);
        }
        client.setContinuousUpdates(client.wantsContinuousUpdates);
        video.update(videoConfig, connectionLease, output.configuration_id);
        reconnect.disabled = false;
        const targetFocus = client.outputFocus ?? null;
        client.outputFocus = null;
        if (document.activeElement === document.body) {
          const dialog = document.querySelector('dialog[open]');
          if (dialog) {
            // Resizing can disable a dialog button without closing its dialog.
            if (dialog.contains(targetFocus)) targetFocus.focus();
          } else {
            let priorFocus = targetFocus;
            if (fixedSizePanel.contains(targetFocus)) priorFocus = fixedSizeOpen;
            else if (clipboardPanel.contains(targetFocus)) priorFocus = clipboardOpen;
            else if (shortcutPanel.contains(targetFocus)) priorFocus = shortcutOpen;
            const panning = priorFocus === client._screen && !client.scaleViewport;
            if (priorFocus && priorFocus !== document.body && (panning || !desktop.contains(priorFocus))) {
              priorFocus.focus({ preventScroll: priorFocus !== clipboardOpen && priorFocus !== shortcutOpen });
            }
            if (document.activeElement === document.body) client.focus();
          }
        }
        if (!client.scaleViewport) client.restorePreviewScroll(nativePreviewScroll[client.previewView]);
        return;
      }
      // Once the geometry is confirmed, leave the shared link to framebuffer data.
      presentedWhileDecoding = layoutReady ? snapshot : null;
      // Wake on fresh pixel coverage instead of waiting a whole poll.
      // The next iteration still checks the display queue and revalidates
      // the server configuration before accepting any input.
      await new Promise(resolve => {
        const delay = layoutReady && client.fullFrameReady ? 16 : 100;
        const timer = setTimeout(wake, delay);
        function wake() {
          clearTimeout(timer);
          client.removeEventListener('framecovered', wake);
          resolve();
        }
        if (!client.fullFrameReady) client.addEventListener('framecovered', wake);
      });
    }
  } catch {
    if (!current()) return;
    clearTimeout(outputTimer);
    outputTimer = null;
    stopClient(client);
    state('failed', refreshOnForeground ? t('无法恢复桌面画面，请重新连接。') : t('无法调整桌面，请重新连接。'));
    offerReconnect();
    void retireLease(connectionLease);
    void checkIdleDisconnect(client, connectionLease);
  } finally {
    if (client.pendingViewport?.generation === generation) client.pendingViewport = null;
    if (outputAbort === controller) outputAbort = null;
    if (secondaryChange && current()) {
      client.changingSecondary = false;
      if (connected && client.resizeAfterSecondary) scheduleOutput(true);
      client.resizeAfterSecondary = false;
    }
  }
}

function scheduleOutput(force = false) {
  if (!force && !resizeDesktop.checked) return;
  const client = rfb;
  const connectionLease = lease;
  if (!client?.transportConnected || !client.initialUpdateReceived) return;
  if (client.changingSecondary) {
    client.resizeAfterSecondary = true;
    return;
  }
  // Start a single shrink promptly. Keep the longer debounce when
  // the browser is still sending a sequence of resize notifications.
  const shrink = !force && connected && outputTimer === null && client.presentedSize &&
    (desktop.clientWidth < client.presentedSize.width || desktop.clientHeight < client.presentedSize.height);
  clearTimeout(outputTimer);
  outputTimer = setTimeout(() => {
    outputTimer = null;
    updateOutput(client, connectionLease);
  }, shrink ? 100 : 200);
}

function watchPixelRatio() {
  matchMedia(`(resolution: ${devicePixelRatio}dppx)`).addEventListener('change', () => {
    watchPixelRatio();
    scheduleOutput(true);
  }, { once: true });
}
watchPixelRatio();
new ResizeObserver(() => {
  if (rfb?.inputConnected() && !rfb.scaleViewport) rfb.restorePreviewScroll(nativePreviewScroll[rfb.previewView]);
  scheduleOutput();
}).observe(desktop);

function release(cancelTouch = true) {
  const client = rfb;
  if (!connected || !client || !lease) return false;
  client.releaseInput(cancelTouch);
  return connected && rfb === client;
}

function clipboardSizeError() {
  return t('文本超出 {limit} 字节限额。', {limit: clipboardMax});
}

function updateClipboardButtons(draftMessage) {
  const {text, html, png} = clipboardEdit;
  const limit = html ? clipboardHtmlMax : clipboardMax;
  const bytes = clipboardSize(text, html);
  clipboardLimit.textContent = png
    ? t('PNG · {bytes} / {limit} 字节', {bytes: png.size, limit: clipboardPngMax})
    : html ? t('{bytes} / {limit} 字节（含格式）', {bytes, limit})
           : t('{bytes} / {limit} 字节', {bytes, limit});
  clipboardText.setAttribute('aria-invalid', String(bytes > limit));
  if (draftMessage !== undefined) clipboardStatus.textContent = bytes > limit ? clipboardSizeError() : draftMessage;
  const transferring = clipboardAbort !== null;
  clipboardPages.update(transferring);
  clipboardText.readOnly = transferring || !clipboardCanSend;
  clipboardSend.hidden = !clipboardCanSend;
  clipboardReceive.hidden = clipboardCopy.hidden = !clipboardCanReceive;
  clipboardReceiveImage.hidden = !clipboardCanReceive || !clipboardPngMax;
  clipboardSend.disabled = !clipboardCanSend || !connected || transferring ||
    (png ? png.size > clipboardPngMax : !bytes || bytes > limit);
  clipboardReceive.disabled = !clipboardCanReceive || !connected || transferring;
  clipboardReceiveImage.disabled = clipboardReceive.disabled || !clipboardPngMax;
  clipboardCopy.disabled = !clipboardCanReceive || transferring ||
    (png ? !(window.ClipboardItem && navigator.clipboard?.write) : !text);
}

function clipboardSize(text, html) {
  const encoder = new TextEncoder();
  return encoder.encode(text).byteLength + encoder.encode(html).byteLength;
}

function clearClipboardPanel() {
  if (clipboardEdit) setClipboardImage(clipboardEdit, null);
  clipboardEdit = null;
  clipboardAbort?.abort();
  clipboardAbort = null;
  clipboardPages.load('');
  clipboardStatus.textContent = '';
  if (clipboardPanel.open) clipboardPanel.close();
}

function setClipboardDraft(edit, text, html = '', png = null, paste = false, caret = null) {
  // The textarea normalizes CR and CRLF to LF. Keep the original until the user edits it.
  clipboardPages.load(text, paste ? edit.text : null, caret);
  edit.text = text;
  edit.html = html;
  setClipboardImage(edit, png);
}

function setClipboardImage(edit, png) {
  if (edit.imageUrl) URL.revokeObjectURL(edit.imageUrl);
  edit.png = png;
  edit.imageUrl = png ? URL.createObjectURL(png) : null;
  if (png) clipboardPreview.src = edit.imageUrl;
  else clipboardPreview.removeAttribute('src');
  clipboardPreview.hidden = !png;
}

async function transferClipboard(operation, receiveImage = false) {
  if (operation === 'send' ? !clipboardCanSend : !clipboardCanReceive) return;
  const edit = clipboardEdit;
  if (!connected || !edit || !clipboardPanel.open || !clipboardMax || clipboardAbort || !rfb?.health.check()) return;
  const controller = new AbortController();
  clipboardAbort = controller;
  const current = () => clipboardEdit === edit && clipboardPanel.open && clipboardAbort === controller;
  const sequence = ++clipboardSequence;
  const png = receiveImage || (operation === 'send' && edit.png);
  let headers, body;
  if (png) {
    headers = {'X-Luma-Lease': edit.lease, 'X-Luma-Clipboard-Operation': operation,
      'X-Luma-Clipboard-Sequence': String(sequence)};
    if (operation === 'send') {
      headers['Content-Type'] = 'image/png';
      body = edit.png;
    }
  } else {
    const data = {lease: edit.lease, sequence, operation};
    if (operation === 'send') {
      data.text = edit.text;
      if (edit.html) data.html = edit.html;
    } else if (clipboardHtmlReceive) {
      data.include_html = true;
    }
    headers = {'Content-Type': 'application/json'};
    body = JSON.stringify(data);
  }
  const readAction = receiveImage ? clipboardReceiveImage : clipboardReceive;
  let returnToRead = operation === 'receive' && document.activeElement === readAction;
  const keepNewFocus = () => { returnToRead = false; };
  clipboardStatus.textContent = t('正在传输…');
  updateClipboardButtons();
  clipboardText.focus({preventScroll: returnToRead});
  if (returnToRead) {
    clipboardPanel.addEventListener('focusin', keepNewFocus);
    clipboardPanel.addEventListener('pointerdown', keepNewFocus);
  }
  try {
    const response = await fetch(png ? '/clipboard/png' : '/clipboard', {
      method: 'POST', headers, body,
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
    });
    if (receiveImage && response.ok) {
      const image = await response.blob();
      if (!current()) return;
      clipboardPanel.removeEventListener('focusin', keepNewFocus);
      setClipboardDraft(edit, '', '', image);
      clipboardStatus.textContent = t('已读取图片，可选择复制到本机。');
      return;
    }
    const result = await response.json();
    if (!current()) return;
    // Resetting the editor's native undo history can refocus it internally.
    clipboardPanel.removeEventListener('focusin', keepNewFocus);
    if (!response.ok) {
      const errors = {
        clipboard_locked: t('桌面已锁定，解锁后可重试。'),
        clipboard_text: t('请使用限额内的文本或格式化文本。'),
        clipboard_text_size: clipboardSizeError(),
        clipboard_unavailable: t('远端没有可传输的文本。请在远端重新复制。'),
        clipboard_image_unavailable: t('远端没有可传输的 PNG，请在远端重新复制。'),
        clipboard_image_format: t('图片格式不可用，请复制一张静态 PNG。'),
        clipboard_image_size: t('图片超出 4 MiB 限额。'),
        clipboard_image_busy: t('已有图片正在传输，请重试。'),
        clipboard_read_expired: t('读取未完成。请在远端重新复制后重试。'),
      };
      clipboardStatus.textContent = errors[result.error] ?? t('传输未完成，请重试。');
    } else if (operation === 'receive' && typeof result.text === 'string') {
      setClipboardDraft(edit, result.text, typeof result.html === 'string' ? result.html : '');
      clipboardStatus.textContent = t('已读取，可选择复制到本机。');
    } else if (operation === 'send') {
      setClipboardDraft(edit, '');
      clipboardStatus.textContent = t('已发送。在远端应用中粘贴即可。');
    }
  } catch {
    if (current()) clipboardStatus.textContent = t('传输未完成，请重试。');
  } finally {
    clipboardPanel.removeEventListener('focusin', keepNewFocus);
    clipboardPanel.removeEventListener('pointerdown', keepNewFocus);
    if (current()) {
      clipboardAbort = null;
      updateClipboardButtons();
      if (returnToRead && !readAction.disabled && document.activeElement === clipboardText &&
          document.hasFocus()) readAction.focus();
    }
  }
}

clipboardOpen.addEventListener('click', () => {
  if (!clipboardMax || clipboardPanel.open || !release()) return;
  clearClipboardPanel();
  clipboardEdit = { lease, text: '', html: '' };
  updateClipboardButtons();
  clipboardPanel.showModal();
  (clipboardCanSend ? clipboardText : clipboardReceive).focus();
});
clipboardPanel.addEventListener('close', () => { if (!clipboardPanel.open) clearClipboardPanel(); });
clipboardText.addEventListener('input', () => {
  if (!clipboardEdit) return;
  clipboardEdit.text = clipboardPages.input();
  clipboardEdit.html = '';
  setClipboardImage(clipboardEdit, null);
  updateClipboardButtons('');
});

clipboardText.addEventListener('paste', event => {
  const edit = clipboardEdit;
  if (!clipboardCanSend || !edit || clipboardAbort) return;
  const text = event.clipboardData?.getData('text/plain');
  if (!clipboardPages.wholeSelection()) {
    if (text && clipboardPages.needsPages(text)) {
      event.preventDefault();
      const draft = clipboardPages.insert(text);
      setClipboardDraft(edit, draft.text, '', null, true, draft.caret);
      updateClipboardButtons('');
    }
    return;
  }
  const png = clipboardPngMax && Array.from(event.clipboardData?.items ?? [])
    .find(item => item.kind === 'file' && item.type === 'image/png')?.getAsFile();
  if (png) {
    event.preventDefault();
    if (png.size > clipboardPngMax) {
      clipboardStatus.textContent = t('图片超出 4 MiB 限额。');
      return;
    }
    setClipboardDraft(edit, '', '', png);
    updateClipboardButtons('');
    return;
  }
  const html = clipboardHtmlSend ? event.clipboardData?.getData('text/html') : '';
  if (!text || (!html && !text.includes('\r') && !clipboardPages.parts && !clipboardPages.needsPages(text))) return;
  event.preventDefault();
  const dropHtml = html && clipboardSize(text, html) > clipboardHtmlMax;
  setClipboardDraft(edit, text, dropHtml ? '' : html, null, true);
  const end = clipboardText.value.length;
  clipboardText.setSelectionRange(end, end);
  updateClipboardButtons(dropHtml ? t('格式超出限额，保留纯文本。') : '');
});
clipboardSend.addEventListener('click', () => transferClipboard('send'));
clipboardReceive.addEventListener('click', () => transferClipboard('receive'));
clipboardReceiveImage.addEventListener('click', () => transferClipboard('receive', true));
clipboardCopy.addEventListener('click', async () => {
  const edit = clipboardEdit;
  if (!clipboardCanReceive || !edit || !clipboardPanel.open || (!edit.png && !edit.text)) return;
  const {text, html, png} = edit;
  const richCopy = html && window.ClipboardItem && navigator.clipboard?.write;
  const current = () => clipboardEdit === edit && clipboardPanel.open && edit.text === text &&
    edit.html === html && edit.png === png;
  try {
    if (png) {
      await navigator.clipboard.write([new ClipboardItem({'image/png': png})]);
    } else if (richCopy) {
      await navigator.clipboard.write([new ClipboardItem({
        'text/plain': new Blob([text], {type: 'text/plain'}),
        'text/html': new Blob([html], {type: 'text/html'}),
      })]);
    } else {
      await navigator.clipboard.writeText(text);
    }
    if (current()) clipboardStatus.textContent = png ? t('图片已复制到本机。') :
      richCopy ? t('已复制到本机，保留格式。') : t('已复制到本机。');
  } catch {
    if (!current()) return;
    if (png) {
      clipboardStatus.textContent = t('浏览器未能写入图片，请重试。');
      return;
    }
    clipboardPages.selectAll();
    clipboardStatus.textContent = t('已选中文本，可用系统快捷键复制。');
  }
});

reconnect.addEventListener('click', () => {
  waitForConsent = false;
  // Advancing a pending attempt must not discard the rest of the retry budget.
  if (document.body.dataset.state === 'retrying') resumePreview();
  else void connect();
});
disconnect.addEventListener('click', () => disconnectViewer(false));
function disconnectViewer(handoff) {
  clearTimeout(recoveryTimer);
  recoverable = false;
  const cancelling = ['retrying', 'validating', 'connecting', 'draining'].includes(document.body.dataset.state);
  cancelLinkValidation();
  connectGeneration++;
  connectAbort?.abort();
  release();
  stopClient(rfb);
  outputGeneration++;
  outputAbort?.abort();
  clearTimeout(outputTimer);
  outputTimer = null;
  if (handoff) state('busy', t('正在交接控制权…'));
  else state('disconnected', cancelling ? t('已取消连接。') : t('已断开，桌面应用继续运行。'));
  offerReconnect();
  void retireLease(lease);
}
const fullscreenButton = document.querySelector('#preview-fullscreen');
const fullscreenStatus = document.querySelector('#fullscreen-status');
if (document.fullscreenEnabled) {
  fullscreenButton.parentElement.hidden = false;
  const tools = document.querySelector('header');
  let revealTimer;
  function hideTools() {
    clearTimeout(revealTimer);
    revealTimer = null;
    document.body.classList.remove('show-tools');
  }
  function revealAtTop(event) {
    if (tools.contains(event.target)) return;
    if (event.type === 'pointerdown' || event.pointerType !== 'mouse' || event.buttons ||
        event.clientY > 3 || Math.abs(event.clientX - innerWidth / 2) > 100) {
      if (revealTimer) hideTools();
      return;
    }
    if (!revealTimer) revealTimer = setTimeout(() => document.body.classList.add('show-tools'), 250);
  }
  if (interactive) fullscreenButton.title = t('全屏时将鼠标停在顶部中央可显示工具栏');
  document.addEventListener('fullscreenchange', () => {
    hideTools();
    if (interactive && document.fullscreenElement) {
      if (document.activeElement === fullscreenButton && rfb?.inputConnected()) rfb.focus();
      document.addEventListener('pointermove', revealAtTop, true);
      document.addEventListener('pointerdown', revealAtTop, true);
      document.addEventListener('pointerleave', hideTools);
    } else {
      document.removeEventListener('pointermove', revealAtTop, true);
      document.removeEventListener('pointerdown', revealAtTop, true);
      document.removeEventListener('pointerleave', hideTools);
    }
    fullscreenButton.querySelector('span').textContent = document.fullscreenElement ? t('退出全屏') : t('全屏预览');
    fullscreenButton.title = document.fullscreenElement ? t('退出全屏') : t('全屏预览');
    fullscreenStatus.textContent = '';
  });
  fullscreenButton.addEventListener('click', async () => {
    fullscreenStatus.textContent = '';
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else {
        await document.documentElement.requestFullscreen();
      }
    } catch {
      fullscreenStatus.textContent = t('浏览器无法切换全屏，请重试。');
    }
  });
}
function revealToolbarFocus(target) {
  if (!toolbar.contains(target) || !target.matches(':focus-visible')) return;
  const margin = 4;
  const visible = toolbar.getBoundingClientRect();
  const action = target.closest('label') ?? target;
  let bounds = action.getBoundingClientRect();
  if (bounds.width + 2 * margin > visible.width) bounds = target.getBoundingClientRect();
  if (bounds.left < visible.left + margin) {
    toolbar.scrollLeft += Math.floor(bounds.left - visible.left - margin);
  } else if (bounds.right > visible.right - margin) {
    toolbar.scrollLeft += Math.ceil(bounds.right - visible.right + margin);
  }
}
const returnDesktop = document.querySelector('#return-desktop');
function focusDesktop() {
  if (!connected || !rfb?.inputConnected() || document.querySelector('dialog[open]')) return;
  document.querySelector('header :popover-open')?.hidePopover();
  rfb.focus();
}
returnDesktop.addEventListener('click', focusDesktop);
document.querySelector('header').addEventListener('keydown', event => {
  if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing ||
      event.repeat || !connected) return;
  event.preventDefault();
  focusDesktop();
});
// Esc explicitly returns to the desktop. A form's Close button retains
// native focus restoration for users continuing through the toolbar.
for (const dialog of [files.panel, clipboardPanel, shortcutPanel, fixedSizePanel]) {
  dialog.addEventListener('cancel', event => {
    if (!connected || event.defaultPrevented) return;
    event.preventDefault();
    dialog.close();
    focusDesktop();
  });
}
toolbar.addEventListener('focusin', ({ target }) => revealToolbarFocus(target));
new ResizeObserver(() => revealToolbarFocus(document.activeElement)).observe(toolbar);
toolbar.addEventListener('wheel', event => {
  // Leave native horizontal scrolling and modified browser gestures alone.
  if (!event.cancelable || event.defaultPrevented || event.ctrlKey || event.metaKey ||
      event.altKey || event.shiftKey) return;
  const mode = event.deltaMode;
  if (event.deltaX || !event.deltaY) return;
  const unit = mode === WheelEvent.DOM_DELTA_PAGE ? toolbar.clientWidth :
    mode === WheelEvent.DOM_DELTA_LINE ? parseFloat(getComputedStyle(toolbar).fontSize) : 1;
  const before = toolbar.scrollLeft;
  toolbar.scrollLeft += event.deltaY * unit;
  if (toolbar.scrollLeft !== before) event.preventDefault();
}, { passive: false });
let padHintTimer;
touchpad.addEventListener('change', () => {
  const client = rfb;
  if (!client?.inputConnected()) return;
  client.cancelTouchInput();
  if (touchpad.checked) {
    client.showTouchpad();
    if (!collaboration.deciding) void collaboration.exchange();
  } else client.pad.hide();
  clearTimeout(padHintTimer);
  padHelp.hidden = !touchpad.checked;
  if (!padHelp.hidden) padHintTimer = setTimeout(() => { padHelp.hidden = true; }, 5000);
  focusDesktop();
});
let panHintTimer;
toggleFit.addEventListener('click', () => fit.click());
fit.addEventListener('change', () => {
  if (rfb?.inputConnected()) rememberNativeScroll(rfb);
  saveDisplayOptions();
  updatePanButton();
  if (!rfb) return;
  rfb.scaleViewport = fit.checked;
  if (rfb.inputConnected() && !fit.checked) rfb.restorePreviewScroll(nativePreviewScroll[rfb.previewView]);
  if (interactive) {
    const hint = document.querySelector('#pan-hint');
    clearTimeout(panHintTimer);
    hint.hidden = fit.checked || !connected;
    if (!hint.hidden) panHintTimer = setTimeout(() => { hint.hidden = true; }, 4500);
  }
});
let secondaryNoticeTimer;
function secondaryNotice(message) {
  clearTimeout(secondaryNoticeTimer);
  if (displayTools.popover) displayTools.hidePopover();
  secondaryStatus.textContent = message;
  secondaryNoticeTimer = setTimeout(() => { secondaryStatus.textContent = ''; }, 6500);
}

function updateSecondaryControls() {
  const split = Boolean(rfb?.secondaryView);
  secondaryWindow.hidden = previewOutputControl.hidden || !rfb?.supportsSecondaryWindow;
  secondaryWindow.disabled = !connected || secondaryWindow.hidden;
  secondaryWindow.textContent = split ? t('还原到一个窗口') : t('副屏独立窗口');
  previewOutput.disabled = !connected || previewOutputControl.hidden || split;
}

function switchPreview(client, view) {
  client.restoreAfterInput = false;
  rememberNativeScroll(client);
  if (client.inputInProgress) client.releaseInput();
  if (rfb !== client) return;
  previewOutput.value = view;
  client.selectPreview(view);
  if (!client.scaleViewport) client.restorePreviewScroll(nativePreviewScroll[view]);
}

secondaryWindow.addEventListener('click', () => {
  const client = rfb;
  if (secondaryWindow.disabled || !client?.inputConnected() || !client.previewRegions.secondary || !client.health.check()) return;
  secondaryStatus.textContent = '';
  if (client.secondaryView) {
    client.secondaryView.window.close();
    return;
  }
  const view = new SecondaryView(client, lease, viewerKeys, () => {
    if (rfb !== client) return;
    updateSecondaryControls();
    if (connected && client.inputConnected()) {
      // The popup can close without the primary losing focus. Preserve
      // its held keys and the coordinate system of any active drag.
      if (client.previewView !== selectedPreview) {
        if (client.inputInProgress) client.restoreAfterInput = true;
        else switchPreview(client, selectedPreview);
      }
      if (view.unavailable) secondaryNotice(t('副屏窗口已关闭。请确认桌面已解锁且连接正常，再重新打开。'));
    }
  });
  if (!view.window.open(t('Luma · 副屏'))) {
    secondaryNotice(t('无法打开副屏窗口。请允许弹出窗口后重试。'));
    return;
  }
  if (displayTools.popover) displayTools.hidePopover();
  client.secondaryView = view;
  switchPreview(client, 'primary');
  updateSecondaryControls();
  view.resume();
});

previewOutput.addEventListener('change', () => {
  const client = rfb;
  if (!client?.inputConnected() || previewOutput.disabled) return;
  selectedPreview = previewOutput.value;
  switchPreview(client, selectedPreview);
  saveDisplayOptions();
});
previewPan.addEventListener('click', () => {
  if (rfb?.inputConnected() && !rfb.scaleViewport) rfb._screen.focus({ preventScroll: true });
});
function showFixedSize(size) {
  for (const [input, axis] of [[fixedWidth, 'width'], [fixedHeight, 'height']]) {
    input.value = Math.max(Number(input.min), Math.min(Number(input.max), size[axis]));
  }
}
fixedSizeOpen.addEventListener('click', () => {
  if (fixedSizeOpen.disabled) return;
  if (displayTools.popover) {
    displayTools.hidePopover();
    displayOptions.focus();
  }
  const current = rfb.presentedSize;
  document.querySelector('#fixed-size-actual').textContent =
    t('当前桌面 {width}×{height} · {scale} 渲染。下方为目标尺寸。', {
      width: current.width, height: current.height, scale: renderScale.textContent,
    });
  showFixedSize(interactive && resizeDesktop.checked ? current : fixedSize);
  fixedSizePanel.showModal();
});
fixedSizeCurrent.addEventListener('click', () => {
  if (!fixedSizeCurrent.disabled) showFixedSize(rfb.presentedSize);
});
document.querySelector('#fixed-size-reset').addEventListener('click', () => showFixedSize(defaultFixedSize));
document.querySelector('#fixed-size-cancel').addEventListener('click', () => fixedSizePanel.close());
fixedSizeForm.addEventListener('submit', event => {
  event.preventDefault();
  if (fixedSizeApply.disabled) return;
  fixedSize = { width: fixedWidth.valueAsNumber, height: fixedHeight.valueAsNumber };
  resizeDesktop.checked = false;
  saveDisplayOptions();
  fixedSizePanel.close();
  scheduleOutput(true);
});
resizeDesktop.addEventListener('change', () => {
  saveDisplayOptions();
  scheduleOutput(true);
});
fillViewport.addEventListener('click', () => {
  fillViewport.setAttribute('aria-pressed', String(fillViewport.getAttribute('aria-pressed') !== 'true'));
  scheduleOutput(true);
});
bandwidthSaving.addEventListener('change', () => setBandwidthPreference(bandwidthSaving.checked));
bandwidthAutomatic.addEventListener('click', () => {
  bandwidthSaving.focus();
  setBandwidthPreference(null);
});
continuousUpdates.addEventListener('change', () => {
  if (continuousUpdates.disabled || !rfb) return;
  continuousUpdatesPreference = continuousUpdates.checked;
  rfb.continuousUpdatesPreference = continuousUpdatesPreference;
  saveEncodingOptions();
  rfb.setContinuousUpdates(rfb.wantsContinuousUpdates);
});
secondaryDisplay.addEventListener('click', () => {
  const client = rfb;
  if (connected && typeof client?.secondaryConnected === 'boolean') {
    updateOutput(client, lease, { connected: !client.secondaryConnected });
  }
});
secondaryRotation.addEventListener('change', () => {
  const client = rfb;
  if (connected && client?.secondaryConnected) {
    updateOutput(client, lease, { rotation: Number(secondaryRotation.value) });
  }
});
ime.addEventListener('click', () => {
  const client = rfb;
  if (!connected || !client?.health.check()) return;
  sendChord(client, ['ctrl'], 'Space');
  if (rfb === client) client.focus();
});
// A finished drag can leave the desktop selection active while the browser
// drops canvas focus onto the page. Recover only that unclaimed focus. Never
// redirect a key from a local control or carry a drag across a session change.
function trackDragFocus() {
  let drag = null;
  const cancel = () => { drag = null; };
  const current = () => connected && lease && rfb?.inputConnected() && !document.hidden && document.hasFocus();
  window.addEventListener('pointerdown', event => {
    cancel();
    if (event.isTrusted && event.pointerType === 'mouse' && event.isPrimary &&
        event.button === 0 && event.buttons === 1 && event.target === rfb?._canvas && current()) {
      drag = { lease, id: event.pointerId, x: event.clientX, y: event.clientY };
    }
  }, true);
  window.addEventListener('pointerup', event => {
    if (!drag || !event.isTrusted || event.pointerId !== drag.id) return;
    if (!current() || drag.lease !== lease || event.button !== 0 || event.buttons ||
        (event.clientX === drag.x && event.clientY === drag.y) ||
        document.activeElement !== rfb._canvas) return cancel();
    drag.finished = true;
  }, true);
  for (const type of ['pointercancel', 'keydown', 'visibilitychange', 'pagehide']) {
    window.addEventListener(type, cancel, true);
  }
  window.addEventListener('blur', event => {
    if (event.target === window) return cancel();
    if (!drag || event.target !== rfb?._canvas) return;
    const completed = drag;
    cancel();
    if (!completed.finished || event.relatedTarget || !current()) return;
    queueMicrotask(() => {
      if (current() && lease === completed.lease && document.activeElement === document.body &&
          !document.querySelector('dialog[open]')) rfb.focus();
    });
  }, true);
}

// noVNC registers a bubbling blur handler that also calls _allKeysUp(). Run
// cancellation first and empty that key list before its handler can run.
window.addEventListener('blur', event => release(event.target === window || event.target === rfb?._canvas), true);
trackDragFocus();
window.addEventListener('focus', focusReconnectOnReturn);
document.addEventListener('visibilitychange', () => {
  const hidden = document.hidden;
  if (hidden) {
    responseNotice.textContent = '';
    if (!rfb?.secondaryInput) release();
  } else focusReconnectOnReturn();
  const client = rfb;
  if (!client) {
    if (!hidden) resumePreview();
    return;
  }
  // A short background stay may end before the stream responds or while a
  // previously shown canvas is still settling a layout update.
  if (hidden && client.presentedSize) client.foregroundRefreshPending = true;
  client.setContinuousUpdates(client.wantsContinuousUpdates);
  if (!hidden && connected && client.foregroundRefreshPending) {
    client.foregroundRefreshPending = false;
    updateOutput(client, lease, null, true);
  }
}, true);
// A browser can miss focus loss or the hardware release while another window
// owns focus. Reconcile before noVNC handles the next trusted input. A wheel
// carries modifier state without changing the held pointer buttons.
for (const type of ['keydown', 'keyup', 'pointermove', 'pointerdown', 'pointerup', 'wheel']) {
  window.addEventListener(type, event => {
    if ((type === 'keydown' || type === 'keyup') && viewerKeys.consumes(event, rfb?._canvas)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    if (rfb?.secondaryInput) {
      if (!document.hasFocus()) return;
      rfb.secondaryView.window.release();
    }
    if (connected) rfb?.reconcileInput(event);
  }, true);
}
window.addEventListener('pagehide', () => {
  if (['password', 'signed-out'].includes(document.body.dataset.state)) {
    cancelLinkValidation();
    passwordField.value = '';
    return;
  }
  collaboration.leave();
  clearTimeout(recoveryTimer);
  recoverable = false;
  cancelLinkValidation();
  connectGeneration++;
  connectAbort?.abort();
  outputGeneration++;
  outputAbort?.abort();
  clearTimeout(outputTimer);
  release();
  stopClient(rfb);
  if (initialDisplayOptionsApplied) saveDisplayOptions();
  state('disconnected', t('已断开，桌面应用继续运行。'));
  reconnect.disabled = false;
  void retireLease(lease);
}, true);
window.addEventListener('pageshow', event => {
  if (event.persisted && document.body.dataset.state === 'disconnected') offerReconnect();
});

function showPassword(visible) {
  passwordField.type = visible ? 'text' : 'password';
  revealPassword.title = visible ? t('隐藏密码') : t('显示密码');
  revealPassword.setAttribute('aria-label', revealPassword.title);
}

function passwordError(text) {
  passwordField.setAttribute('aria-invalid', String(Boolean(text)));
  passwordFeedback.textContent = text;
}

revealPassword.addEventListener('click', () => {
  showPassword(passwordField.type === 'password');
  passwordField.focus({ preventScroll: true });
});
passwordField.addEventListener('input', () => passwordError(''));
document.addEventListener('visibilitychange', () => {
  if (document.hidden) showPassword(false);
});
passwordForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (passwordForm.hidden || linkAbort) return;
  const controller = linkAbort = new AbortController();
  const submit = passwordForm.querySelector('button[type=submit]');
  const label = submit.querySelector('span');
  submit.disabled = passwordField.disabled = revealPassword.disabled = true;
  label.textContent = t('正在验证…');
  showPassword(false);
  passwordError('');
  const body = JSON.stringify({password: passwordField.value});
  passwordField.value = '';
  let response;
  try {
    response = await loginRequest('/session', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body, signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)])});
  } catch { /* Report transport failure without echoing the request. */ }
  submit.disabled = passwordField.disabled = revealPassword.disabled = false;
  label.textContent = t('连接桌面');
  if (linkAbort !== controller) return;
  linkAbort = null;
  if (response?.ok) return connect();
  passwordError(response?.status === 429 ? t('尝试过于频繁，请稍后再试。') :
    response?.status === 403 ? t('访问密码不正确，请重试。') : t('无法连接，请稍后再试。'));
  passwordField.focus();
});

async function connectFromLink(event) {
  const fragment = new URLSearchParams(location.hash.slice(1));
  const token = fragment.get('token');
  if (token === null) {
    if (!event) await connect();
    return;
  }
  history.replaceState(history.state, '', location.pathname + location.search);
  cancelLinkValidation();
  if (!rfb && !reconnect.disabled) {
    reconnect.disabled = true;
    state('validating', t('正在验证连接链接…'), true);
  }
  const controller = new AbortController();
  linkAbort = controller;
  let response;
  try {
    response = await loginRequest('/session', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token }), signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3000)]) });
  } catch { /* Handle a failed or cancelled validation without touching the live connection. */ }
  if (linkAbort !== controller) return;
  linkAbort = null;
  if (response?.ok) {
    collaboration.ticket = fragment.get('assist') || null;
    await connect();
    return;
  }
  const rejected = response?.status === 403;
  const message = rejected ? t('连接链接无效，请使用当前会话的链接。') : t('无法验证连接链接，请稍后重试。');
  if (rfb || (reconnect.disabled && document.body.dataset.state !== 'validating')) {
    linkStatus.textContent = message;
  } else {
    state(rejected ? 'unauthorized' : 'failed', message);
    offerReconnect();
  }
}
// A restarted gateway can keep the same SSH forwarding/browser address.
// Following its new credential link then changes only the fragment; modules
// do not run again on that navigation.
window.addEventListener('hashchange', connectFromLink);
showBandwidthSelection(null);
await connectFromLink();
