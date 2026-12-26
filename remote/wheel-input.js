export function wholePixels(value) {
  return Math.trunc(value + Math.sign(value) * 1e-10);
}

export function wheelUnit(mode) {
  // DOM_DELTA_PIXEL, DOM_DELTA_PAGE (one RFB notch), DOM_DELTA_LINE.
  return mode === 0 ? 1 : mode === 2 ? 50 : 19;
}

// Busy browsers can combine several physical wheel notches into one DOM event.
// There is no portable notch size. Learn it from the current vertical burst,
// keeping an isolated large detent, a zoom step or a page event at one press.
export function wheelBurst(previous, event, now) {
  const {clientX, clientY, deltaMode, deltaY} = event;
  if (!event.isTrusted || event.deltaX || event.buttons || event.ctrlKey ||
      event.altKey || event.metaKey || event.shiftKey ||
      (deltaMode !== 0 && deltaMode !== 1)) return null;
  const pixels = Math.abs(deltaY) * wheelUnit(deltaMode);
  if (pixels < 50) return null;
  if (previous && now - previous.time <= 250 && previous.clientX === clientX &&
      previous.clientY === clientY && previous.deltaMode === deltaMode) {
    const ratio = deltaY / previous.deltaY;
    const count = Math.round(ratio);
    // Bound work per DOM event. An ambiguous change starts a new burst.
    if (count >= 1 && count <= 16 && Math.abs(ratio - count) < 1e-6) {
      return {...previous, time: now, count};
    }
  }
  return pixels <= 120 ? {clientX, clientY, deltaMode, deltaY, time: now, count: 1} : null;
}
