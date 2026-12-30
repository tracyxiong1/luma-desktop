// RFB keysyms and noVNC physical codes. Keep the set explicit: higher
// function keys include private input-cancellation markers.
// Use Luma's prefix order regardless of tap or tab order. Shift before
// Super can pass a workspace shortcut through to the application.
const modifiers = {
  super: [0xffeb, 'MetaLeft'], ctrl: [0xffe3, 'ControlLeft'],
  alt: [0xffe9, 'AltLeft'], shift: [0xffe1, 'ShiftLeft'],
};
const special = {
  Backspace: 0xff08, Tab: 0xff09, Enter: 0xff0d, Escape: 0xff1b, Space: 0x20,
  Home: 0xff50, ArrowLeft: 0xff51, ArrowUp: 0xff52, ArrowRight: 0xff53, ArrowDown: 0xff54,
  PageUp: 0xff55, PageDown: 0xff56, End: 0xff57, Insert: 0xff63, Delete: 0xffff,
};

function keyPair(key, shiftOnly) {
  if (Object.hasOwn(special, key)) return [special[key], key];
  if (/^F([1-9]|1[0-2])$/.test(key)) return [0xffbd + Number(key.slice(1)), key];
  // With Shift alone the guest resolves the resulting symbol, and would
  // temporarily release Shift for a lowercase letter or unshifted digit.
  if (/^[a-z]$/.test(key)) {
    const upper = key.toUpperCase();
    return [(shiftOnly ? upper : key).charCodeAt(0), 'Key' + upper];
  }
  if (/^[0-9]$/.test(key)) return [(shiftOnly ? ')!@#$%^&*('[key] : key).charCodeAt(0), 'Digit' + key];
}

export function sendChord(client, held, key) {
  const main = keyPair(key, held.length === 1 && held[0] === 'shift');
  if (!main || held.some(name => !Object.hasOwn(modifiers, name))) return;
  const keys = Object.keys(modifiers).filter(name => held.includes(name)).map(name => modifiers[name]);
  keys.push(main);
  // Each attempted press gets a matching release, even if a subsequent
  // press or release throws. No deferred work can target a future lease.
  function press(index) {
    const [symbol, code] = keys[index];
    try {
      client.sendKey(symbol, code, true);
      if (index + 1 < keys.length) press(index + 1);
    } finally {
      client.sendKey(symbol, code, false);
    }
  }
  press(0);
  client.requestKeyboardFrame();
}

function modified(event) {
  return event.ctrlKey || event.metaKey || event.altKey || event.shiftKey ||
    event.isComposing || event.getModifierState('AltGraph');
}

export function bindShortcuts(opener, panel, current, release, focusDesktop) {
  const presets = panel.querySelector('#shortcut-presets');
  const toggles = [...panel.querySelectorAll('[data-modifier]')];
  let target = null;

  function resetMode() {
    for (const button of toggles) button.setAttribute('aria-pressed', 'false');
    panel.querySelector('#shortcut-letters').open = false;
    panel.setAttribute('aria-describedby', presets.checked ? 'shortcut-hint' : 'shortcut-keypad-hint');
    for (const body of panel.querySelectorAll('.dialog-body')) body.scrollTop = 0;
  }

  function dismiss() {
    target = null;
    if (panel.open) panel.close();
    resetMode();
  }

  function ready(snapshot) {
    const active = current();
    return snapshot?.lease && snapshot.lease === active?.lease && snapshot.client === active.client &&
      !document.hidden && document.hasFocus() && active.client.inputConnected() &&
      !active.client.inputInProgress && active.client.health.check();
  }

  opener.addEventListener('click', event => {
    if (!event.isTrusted || panel.open || !release()) return;
    const snapshot = current();
    if (!ready(snapshot)) return;
    target = snapshot;
    presets.checked = true;
    panel.showModal();
    resetMode();
  });
  // Firefox can leave a focused shortcut partly clipped after its label wraps.
  panel.addEventListener('focusin', ({target}) => {
    if (target.matches('.dialog-body :focus-visible')) {
      target.scrollIntoView({block: 'nearest', inline: 'nearest'});
    }
  });
  panel.addEventListener('change', resetMode);
  panel.addEventListener('close', () => {
    if (!panel.open) dismiss();
  });
  window.addEventListener('blur', () => {
    if (panel.open) dismiss();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && panel.open) dismiss();
  });

  panel.addEventListener('keydown', event => {
    if ((event.key === 'Enter' || event.key === ' ') && (event.repeat || modified(event))) {
      event.preventDefault();
    }
  });
  panel.addEventListener('click', event => {
    const button = event.target.closest('[data-shortcut], [data-key], [data-modifier]');
    const snapshot = target;
    if (!button || !event.isTrusted || modified(event) || !panel.open || !ready(snapshot)) return;
    const { shortcut, modifier, key } = button.dataset;
    if (presets.checked !== Boolean(shortcut)) return;
    if (modifier) {
      button.setAttribute('aria-pressed', String(button.getAttribute('aria-pressed') !== 'true'));
      return;
    }
    let held, main;
    if (shortcut) {
      held = shortcut.split('+');
      main = held.pop();
      // Existing browser preset IDs omit their common Ctrl prefix.
      if (held[0] !== 'super') held.unshift('ctrl');
    } else {
      held = toggles.filter(item => item.getAttribute('aria-pressed') === 'true')
        .map(item => item.dataset.modifier);
      main = key;
    }
    dismiss();
    focusDesktop();
    if (ready(snapshot) && document.activeElement === snapshot.client._canvas) {
      sendChord(snapshot.client, held, main);
    }
  });
  return dismiss;
}
