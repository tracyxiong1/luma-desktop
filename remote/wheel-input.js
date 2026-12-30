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

// The secondary window sends discrete RFB wheel buttons. Accumulate small
// deltas only at the same framebuffer point within one physical gesture.
export function secondaryWheel(previous, x, y, event) {
  const { deltaMode, timeStamp } = event;
  const modifiers = [event.ctrlKey, event.shiftKey, event.altKey, event.metaKey, event.buttons];
  const continuing = previous && timeStamp >= previous.timeStamp && timeStamp - previous.timeStamp < 120 &&
    previous.x === x && previous.y === y && previous.deltaMode === deltaMode &&
    modifiers.every((value, index) => value === previous.modifiers[index]);
  const unit = wheelUnit(deltaMode);
  const steps = [];
  function axis(delta, carry, negative, positive) {
    if (!delta) return 0;
    const distance = delta * unit + (continuing && delta * carry > 0 ? carry : 0);
    if (Math.abs(distance) < 50) return distance;
    steps.push(distance < 0 ? negative : positive);
    return 0;
  }
  const dx = axis(event.deltaX, previous?.dx, 32, 64);
  const dy = axis(event.deltaY, previous?.dy, 8, 16);
  return { x, y, timeStamp, deltaMode, modifiers, dx, dy, steps };
}
