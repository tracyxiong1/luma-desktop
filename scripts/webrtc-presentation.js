/* Display-switch prototype driven by the isolated measurement runner. */
(stallMs) => {
  const desktop = document.querySelector('#desktop');
  const canvas = desktop.querySelector('canvas');
  const parent = canvas.parentElement;
  const video = document.createElement('video');
  video.muted = true;
  video.autoplay = true;
  video.playsInline = true;
  video.setAttribute('aria-hidden', 'true');
  parent.style.position = 'relative';
  Object.assign(video.style, {
    position: 'absolute', opacity: '0', pointerEvents: 'none', zIndex: '1',
  });
  parent.append(video);

  let requested = false;
  let lastFrame = null;
  let callback = null;
  let closed = false;
  let mode = 'rfb';
  const transitions = [];

  function setMode(next, reason) {
    if (next === mode) return;
    mode = next;
    video.style.opacity = mode === 'video' ? '1' : '0';
    transitions.push({mode, reason, at: performance.now()});
  }

  function canvasReady() {
    return canvas.isConnected && document.body.dataset.state === 'connected' && !desktop.inert;
  }

  function sizeMatches() {
    return video.videoWidth === canvas.width && video.videoHeight === canvas.height;
  }

  function align() {
    const box = canvas.getBoundingClientRect();
    const container = parent.getBoundingClientRect();
    Object.assign(video.style, {
      left: `${box.left - container.left + parent.scrollLeft}px`,
      top: `${box.top - container.top + parent.scrollTop}px`,
      width: `${box.width}px`,
      height: `${box.height}px`,
    });
  }

  function showRfb(reason = 'selected') {
    requested = false;
    setMode('rfb', reason);
  }

  function retire(reason) {
    if (closed) return;
    showRfb(reason);
    closed = true;
    clearInterval(timer);
    watcher.disconnect();
    geometry.disconnect();
    video.cancelVideoFrameCallback(callback);
    window.peer?.close();
    video.srcObject = null;
    video.remove();
  }

  function changed() {
    if (!canvasReady()) {
      retire(document.body.dataset.state === 'resizing' ? 'rfb-layout-changing' : 'rfb-unavailable');
    } else if (mode === 'video' && !sizeMatches()) {
      retire('size-changed');
    }
  }

  function onFrame(now) {
    if (closed) return;
    lastFrame = now;
    if (requested && canvasReady() && sizeMatches() && window.peer?.connectionState === 'connected') {
      align();
      setMode('video', 'decoded-frame');
    }
    callback = video.requestVideoFrameCallback(onFrame);
  }

  const timer = setInterval(() => {
    if (mode === 'video' && (window.peer?.connectionState !== 'connected' ||
        performance.now() - lastFrame >= stallMs)) showRfb('video-stalled');
  }, 50);
  const watcher = new MutationObserver(changed);
  watcher.observe(document.body, {attributes: true, attributeFilter: ['data-state']});
  watcher.observe(desktop, {childList: true, subtree: true});
  const geometry = new ResizeObserver(() => { align(); changed(); });
  geometry.observe(canvas);
  geometry.observe(parent);
  align();
  callback = video.requestVideoFrameCallback(onFrame);

  window.presentation = {
    select() {
      if (!closed && canvasReady()) requested = true;
    },
    showRfb,
    snapshot: () => ({mode, requested, lastFrame, closed, transitions}),
  };
}
