// The direct viewer has a fixed-height header. Measure the actual controls
// (including session-specific options and translated names) before deciding
// which ones to move. Keep one copy of every control and its event handlers.
export function arrangeToolbar(toolbar, fit) {
  const display = document.querySelector('#display-tools');
  const options = document.querySelector('#display-options');
  const more = document.querySelector('#more-tools');
  const overflow = document.querySelector('#more-options');
  if (!('showPopover' in display)) return;

  // Keep the monitor choices together in their original tab order. The
  // display popover is also opened by the canvas keyboard shortcut.
  display.append(...toolbar.querySelectorAll('#preview-output-control, #secondary-window, #secondary-display, #secondary-orientation'));
  const compact = matchMedia('(max-width: 760px)');
  const items = [
    '#logout', '#quality-open', '#continuous-updates-control', 'label:has(#audio-voice)', '#microphone-status',
    '#video-mode', '#audio', '#ime', '#clipboard-quick-send', '#clipboard-quick-receive',
    '#shortcut-open', '#lite-control',
    '#clipboard-open', '#files-open', '#local-text-open', '#preview-pan',
    '#toggle-fit', '#microphone',
  ].map(selector => {
    const control = toolbar.querySelector(selector);
    const home = document.createComment(selector);
    control.before(home);
    return { control, home };
  });
  function distribute(collapseDisplay) {
    if (collapseDisplay !== !options.hidden) {
      options.hidden = !collapseDisplay;
      display.popover = collapseDisplay ? 'auto' : null;
    }
    for (const { control, home } of items) {
      if (more.contains(control)) home.after(control);
    }
    overflow.hidden = true;
    for (const { control } of items) {
      if (toolbar.scrollWidth <= toolbar.clientWidth) break;
      if (!toolbar.contains(control) || control.hidden || control.getAttribute('aria-pressed') === 'true' && control.id === 'microphone') continue;
      overflow.hidden = false;
      more.append(control);
    }
  }
  function arrange() {
    if (more.matches(':popover-open') || display.matches(':popover-open')) return;
    const focused = document.activeElement;
    distribute(compact.matches);
    // Sharing, live audio and long display values can leave less room than
    // the viewport suggests. Keep session actions and the live mic reachable.
    if (options.hidden && toolbar.scrollWidth > toolbar.clientWidth) distribute(true);
    if (display.contains(focused) && !options.hidden)
      options.focus({ preventScroll: true });
    else if (focused === options && options.hidden)
      fit.focus({ preventScroll: true });
    else if (more.contains(focused) || (focused === overflow && !overflow.hidden))
      overflow.focus({ preventScroll: true });
    else if (focused === overflow && overflow.hidden) (options.hidden ? fit : options).focus();
    else if (focused !== document.body && document.activeElement === document.body && toolbar.contains(focused))
      focused.focus({ preventScroll: true });
  }
  let frame;
  function schedule() {
    if (frame) return;
    frame = requestAnimationFrame(() => { frame = null; arrange(); });
  }
  new ResizeObserver(schedule).observe(toolbar);
  const observer = new MutationObserver(records => {
    // Ignore our own moves. Capability, count and size changes can occur
    // without changing the space allocated to the row.
    if (records.some(({ target }) => ![toolbar, more, overflow, options].includes(target))) schedule();
  });
  observer.observe(toolbar, { subtree: true, attributes: true, attributeFilter: ['hidden', 'aria-pressed'],
    childList: true, characterData: true });
  compact.addEventListener('change', schedule);
  more.addEventListener('toggle', schedule);
  display.addEventListener('toggle', schedule);
  more.addEventListener('click', event => {
    if (!event.target.closest('button[aria-haspopup=dialog], #clipboard-open, #clipboard-quick-send, ' +
        '#clipboard-quick-receive, #preview-pan, #ime')) return;
    // Move focus to a visible invoker before showModal records its return target.
    more.hidePopover();
    overflow.focus({ preventScroll: true });
  }, true);
  arrange();
}
