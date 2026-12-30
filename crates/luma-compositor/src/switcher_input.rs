//! Arbitrate a switcher prefix before keys reach XKB or the asynchronous IME.
use std::collections::HashSet;

use smithay::{
    backend::input::{KeyState, Keycode},
    desktop::Window,
    utils::SERIAL_COUNTER,
};

use crate::{
    dock_keyboard::ShellEntryTarget,
    focus::KeyboardFocus,
    grouped_work::{RailKey, WORK_RAIL_SHORTCUT},
    ime_gate::KeyEvent,
    remote_input::{RemoteInput, INPUT_CANCEL_KEY, POINTER_CANCEL_KEY},
    shell_gestures::{GestureKind, FIRST_BUTTON_CODE},
    shortcuts::Action,
    Luma,
};

const PREFIX_LIMIT: usize = 32;
const SEPARATE_WORK_APP_KEY: u32 = 95; // F11
const GROUPED_WORK_KEY: u32 = 96; // F12
const OVERVIEW_CLOSE_KEY: u32 = 25; // W
const OVERVIEW_CLOSE_WORKSPACE_KEY: u32 = 119; // Delete
const OVERVIEW_MOVE_DISPLAY_KEY: u32 = 111; // Up
const EMERGENCY_EXIT_KEY: u32 = 115; // Physical End, excluding KP_End.
const LEFT_ALT: u32 = 64; // Right Alt can be AltGr.

fn logo(key: Keycode) -> bool {
    matches!(key.raw(), 133 | 134)
}
fn shift(key: Keycode) -> bool {
    matches!(key.raw(), 50 | 62)
}
fn control(key: Keycode) -> bool {
    matches!(key.raw(), 37 | 105)
}
fn prefix_modifier(key: Keycode) -> bool {
    logo(key) || shift(key)
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum PrefixScope {
    #[default]
    Ordinary,
    // A live drag may be interrupted by Lock, never by a window action.
    DragLock,
    DockToggle,
    ModalHandoff,
    LaunchShellEntry,
}

#[derive(Default)]
pub struct SystemKeys {
    physical: HashSet<Keycode>,
    consumed: HashSet<Keycode>,
    // Shift can reach the application before it becomes part of a shortcut.
    // Its release still belongs on the ordinary input path.
    forwarded_shifts: HashSet<Keycode>,
    // An Alt pressed before Super already belongs to the client. Never take
    // its release or treat a held AltGr as an Option key.
    left_alt: Option<KeyEvent>,
    pub(crate) dock_toggle: Option<crate::shell_identity::ShellRegistration>,
    prefix: Vec<KeyEvent>,
    // A buffered chord may finish through a verified modal handoff, but its
    // original key edges must never be flushed to the new application surface.
    prefix_scope: PrefixScope,
    // Once ordinary input has received a Super press, leave its chord alone.
    passthrough: bool,
    // Claimed modifiers drain without ever entering the seat or IME.
    gesture: bool,
    cancel_key: Option<u32>,
    pub(crate) remote_input_cleanup: bool,
}

impl SystemKeys {
    pub(crate) fn for_input(input: &RemoteInput) -> Self {
        // Control events translate F22/F24 directly, even without an X server.
        // Only the host delivery path needs an explicitly configured keymap.
        let mapped = input.enabled()
            && std::env::var("LUMA_REMOTE_CANCEL_KEY")
                .ok()
                .and_then(|key| key.parse().ok())
                == Some(INPUT_CANCEL_KEY);
        Self {
            cancel_key: (input.uses_control_events() || mapped)
                .then_some(u32::from(INPUT_CANCEL_KEY)),
            ..Self::default()
        }
    }

    pub(crate) fn physical_idle(&self) -> bool {
        self.physical.is_empty()
    }

    pub(crate) fn physical_input_held(&self, key: Keycode) -> bool {
        self.physical.contains(&key) && !self.consumed.contains(&key)
    }

    pub(crate) fn drag_lock_pending(&self) -> bool {
        self.prefix_scope == PrefixScope::DragLock
    }

    pub(crate) fn shift_held(&self) -> bool {
        self.physical.iter().any(|&key| shift(key))
    }

    pub(crate) fn desktop_command_held(&self) -> bool {
        // Super may still belong to the shortcut prefix, outside XKB. Only
        // a held Super (optionally with Shift) modifies a desktop selection.
        self.prefix_scope == PrefixScope::Ordinary
            && self.prefix.iter().all(|event| prefix_modifier(event.code))
            && self.physical.iter().any(|&key| logo(key))
            && self
                .physical
                .iter()
                .all(|&key| prefix_modifier(key) && !self.consumed.contains(&key))
    }

    pub(crate) fn matches_physical_modifier(&self, modifier: crate::hot_corners::Modifier) -> bool {
        use crate::hot_corners::Modifier;
        if modifier == Modifier::None {
            return self.physical_idle();
        }
        !self.physical_idle()
            && self.physical.iter().all(|&key| match modifier {
                Modifier::None => false,
                Modifier::Super => logo(key),
                Modifier::Shift => shift(key),
                Modifier::Control => control(key),
                Modifier::Alt => key.raw() == LEFT_ALT,
            })
    }

    fn emergency_exit_chord(&self, key: Keycode) -> bool {
        !self.remote_input_cleanup
            && key.raw() == EMERGENCY_EXIT_KEY
            && self.physical.len() == 4
            && self.physical.iter().any(|key| key.raw() == LEFT_ALT)
            && self
                .physical
                .iter()
                .any(|key| matches!(key.raw(), 37 | 105))
            && self.shift_held()
    }

    pub(crate) fn is_cancel_marker(&self, key: Keycode) -> bool {
        self.cancel_key
            .is_some_and(|code| key.raw() == code || key.raw() == u32::from(POINTER_CANCEL_KEY))
    }

    pub(crate) fn track_remote_input_cleanup(&mut self, key: Keycode, state: KeyState) {
        if self.cancel_key == Some(key.raw()) {
            self.remote_input_cleanup = state == KeyState::Pressed;
        }
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "physical_keys": self.physical.len(),
            "consumed_keys": self.consumed.len(),
            "pending_prefix": self.prefix.len(),
            "shortcut_only_prefix": self.prefix_scope != PrefixScope::Ordinary,
            "prefix_limit": PREFIX_LIMIT,
            "passthrough": self.passthrough,
            "gesture": self.gesture,
            "remote_cancel_key": self.cancel_key,
        })
    }

    pub(crate) fn claim_workspace_boundary(&mut self) {
        self.consumed.extend(self.physical.iter().copied());
        self.clear_prefix();
        self.passthrough = false;
        self.gesture = self.physical.iter().any(|key| prefix_modifier(*key));
    }

    pub(crate) fn claim_dock_exit(&mut self) {
        // Keep the real releases local without carrying a claimed prefix to
        // the returning application.
        self.consumed.extend(self.physical.iter().copied());
        self.clear_prefix();
        self.passthrough = false;
        self.gesture = false;
    }

    pub fn reset(&mut self) {
        self.physical.clear();
        self.consumed.clear();
        self.forwarded_shifts.clear();
        self.left_alt = None;
        self.dock_toggle = None;
        self.clear_prefix();
        self.passthrough = false;
        self.gesture = false;
        self.remote_input_cleanup = false;
    }

    fn clear_prefix(&mut self) {
        self.prefix.clear();
        self.prefix_scope = PrefixScope::Ordinary;
    }

    fn shift_first_prefix(&self) -> bool {
        !self.forwarded_shifts.is_empty()
            || self.prefix.first().is_some_and(|edge| shift(edge.code))
    }

    fn held_logo_prefix(&self) -> Option<KeyEvent> {
        self.prefix.iter().copied().find(|event| {
            event.state == KeyState::Pressed
                && logo(event.code)
                && self.physical.contains(&event.code)
        })
    }

    fn cancel_prefix(&mut self) {
        if !self.prefix.is_empty() {
            self.gesture = self.physical.iter().any(|key| prefix_modifier(*key));
            for pending in &self.prefix {
                if (control(pending.code) || pending.code.raw() == LEFT_ALT)
                    && self.physical.contains(&pending.code)
                {
                    self.consumed.insert(pending.code);
                }
            }
            self.clear_prefix();
        }
    }
}

impl Luma {
    pub(crate) fn set_activation_keyboard_focus(
        &mut self,
        focus: Option<KeyboardFocus>,
        launched: bool,
    ) {
        let origin = self.capture_shell_input_origin();
        let carry = launched
            && focus.is_some()
            && self
                .active_window
                .as_ref()
                .is_some_and(|window| self.is_dock(window))
            && self.system_keys.prefix_scope == PrefixScope::Ordinary
            && self.system_keys.held_logo_prefix().is_some()
            && self
                .system_keys
                .prefix
                .iter()
                .all(|edge| logo(edge.code) && self.shell_input.fresh_key_press(*edge, origin));
        // The accepted launch can finish between Super and the shortcut key.
        // Only the compositor may use those edges after focus leaves the Dock.
        let prefix = carry.then(|| std::mem::take(&mut self.system_keys.prefix));
        self.seat
            .get_keyboard()
            .unwrap()
            .set_focus(self, focus, SERIAL_COUNTER.next_serial());
        if let Some(prefix) = prefix {
            self.system_keys.prefix = prefix;
            self.system_keys.prefix_scope = PrefixScope::LaunchShellEntry;
        }
    }

    /// Safe inside a focus callback: never locks the seat or emits input.
    pub fn cancel_switcher_input(&mut self) {
        self.cancel_switcher();
        self.system_keys.cancel_prefix();
    }

    pub(crate) fn cancel_switcher_on_focus_change(&mut self, previous: Option<&Window>) {
        let modal_handoff = !self.system_keys.prefix.is_empty()
            && !self.system_keys.drag_lock_pending()
            && self.system_keys.prefix_scope != PrefixScope::DockToggle
            && previous
                .zip(self.active_window.as_ref())
                .is_some_and(|(previous, next)| {
                    self.mapped_windows.contains(previous) && self.modal_target(previous) == *next
                });
        if modal_handoff {
            self.cancel_switcher();
            self.system_keys.prefix_scope = PrefixScope::ModalHandoff;
        } else {
            self.cancel_switcher_input();
        }
    }

    pub fn flush_system_prefix(&mut self) {
        if matches!(
            self.system_keys.prefix_scope,
            PrefixScope::DragLock | PrefixScope::DockToggle
        ) {
            self.system_keys.prefix_scope = PrefixScope::Ordinary;
        } else if self.system_keys.prefix_scope != PrefixScope::Ordinary {
            self.system_keys.cancel_prefix();
            return;
        }
        let pending = std::mem::take(&mut self.system_keys.prefix);
        if pending.is_empty() {
            return;
        }
        self.system_keys.passthrough = self
            .system_keys
            .physical
            .iter()
            .any(|key| prefix_modifier(*key));
        for event in pending {
            self.forward_ordinary_key(event);
        }
    }

    pub fn receive_key(&mut self, event: KeyEvent) {
        if self.queue_after_copy(event) {
            return;
        }
        let alt_tiling_was_active = self.alt_tiling_active();
        // A keysym-based RFB keyboard can restore Shift after translating V.
        // Shift itself leaves the caret and selection in place.
        if event.state == KeyState::Pressed && !shift(event.code) {
            self.cancel_pending_protected_paste();
        }
        if !self.system_key(event) {
            self.forward_ordinary_key(event);
        }
        if alt_tiling_was_active != self.alt_tiling_active() {
            self.refresh_held_drag_preview();
        }
    }

    fn claim_shell_entry_key(&mut self, event: KeyEvent) -> bool {
        let origin = self.capture_shell_input_origin();
        let Some(kind) = ShellEntryTarget::shortcut(event.code.raw()).filter(|kind| {
            event.state == KeyState::Pressed
                && self.system_keys.held_logo_prefix().is_some()
                && self
                    .system_keys
                    .physical
                    .iter()
                    .all(|key| logo(*key) || *key == event.code)
                && self.shell_input.fresh_key_press(event, origin)
                && self.system_keys.prefix.iter().all(|prefix| {
                    logo(prefix.code) && self.shell_input.fresh_key_press(*prefix, origin)
                })
                && self.dock_entry_ready(*kind)
        }) else {
            return false;
        };
        // Claim before set_focus, whose synchronous callback cancels queues.
        self.system_keys.clear_prefix();
        self.system_keys.gesture = true;
        self.system_keys.consumed.insert(event.code);
        self.enter_dock_keyboard(event, kind, false);
        true
    }

    // Super gives the menu bar focus. The original Space pair then opens
    // Search through the normal popup-receipt path (never a synthetic click).
    fn start_panel_search(&mut self, event: KeyEvent) -> bool {
        if event.code.raw() != 65
            || event.state != KeyState::Pressed
            || self.system_keys.prefix_scope != PrefixScope::Ordinary
            || self.system_keys.prefix.len() != 1
            || self.system_keys.physical.len() != 2
            || self.remote_text_input.composing()
        {
            return false;
        }
        let Some(prefix) = self.system_keys.held_logo_prefix() else {
            return false;
        };
        let origin = self.capture_shell_input_origin();
        let panel = ShellEntryTarget::MenuBar;
        if !self.shell_input.fresh_key_press(prefix, origin)
            || !self.shell_input.fresh_key_press(event, origin)
            || !self.dock_entry_ready(panel)
        {
            return false;
        }
        self.system_keys.clear_prefix();
        self.enter_dock_keyboard(prefix, panel, true);
        if self.panel_keyboard_active(panel) && self.focused_dock_return().is_some() {
            self.system_keys.passthrough = true;
            self.forward_ordinary_key(prefix);
            self.forward_ordinary_key(event);
        } else {
            self.system_keys.consumed.extend([prefix.code, event.code]);
        }
        true
    }

    fn forward_ordinary_key(&mut self, event: KeyEvent) {
        if shift(event.code) {
            if event.state == KeyState::Pressed {
                self.system_keys.forwarded_shifts.insert(event.code);
            } else {
                self.system_keys.forwarded_shifts.remove(&event.code);
            }
        }
        self.receive_ime_key(event);
    }

    fn run_preview_shortcut(
        &mut self,
        event: KeyEvent,
        prefix: Option<KeyEvent>,
        action: Action,
    ) -> bool {
        let Some(prefix) = prefix else { return false };
        let origin = self.capture_shell_input_origin();
        if !self.system_keys.physical.contains(&prefix.code)
            || !self
                .system_keys
                .physical
                .iter()
                .all(|key| logo(*key) || *key == event.code)
            || !self.switcher_pointer_ready()
            || !self.shell_input.fresh_key_press(prefix, origin)
            || !self.shell_input.fresh_key_press(event, origin)
        {
            return false;
        }
        match action {
            Action::LockSession => self.start_session_lock(),
            Action::StopSharing => {
                self.system_keys.consumed.insert(event.code);
                self.retire_screencast();
                true
            }
            Action::ShowDesktop | Action::Overview(_) => false,
        }
    }

    fn dock_toggle_available(&self) -> bool {
        self.switcher_pointer_ready()
            && self.popup_grab.is_none()
            && self.active_shell_popup().is_none()
            && !self.remote_text_input.composing()
            && !self.system_keys.remote_input_cleanup
            && self.shell_identity.current().is_some()
    }

    fn finish_dock_toggle(&mut self, event: KeyEvent) -> bool {
        let origin = self.capture_shell_input_origin();
        let keys = &self.system_keys;
        let fresh = |edge| self.shell_input.fresh_key_press(edge, origin);
        if event.state == KeyState::Pressed
            && keys.physical.len() == 3
            && keys.held_logo_prefix().is_some()
            && keys.left_alt.is_some_and(fresh)
            && keys.prefix.iter().copied().all(fresh)
            && fresh(event)
            && self.dock_toggle_available()
            && self.shortcut_letter(event.code) == Some(b'd')
        {
            // Two toggles before the next control pump cancel each other.
            // Neither a new connection nor a later state snapshot can replay one.
            let owner = self.shell_identity.current();
            let keys = &mut self.system_keys;
            keys.dock_toggle = if keys.dock_toggle == owner {
                None
            } else {
                owner
            };
            keys.cancel_prefix();
            keys.consumed.insert(event.code);
            return true;
        }
        // Includes ordinary combinations such as Move Here (Super+Alt+V).
        self.flush_system_prefix();
        false
    }

    fn system_key(&mut self, event: KeyEvent) -> bool {
        let pressed = event.state == KeyState::Pressed;
        if self.system_keys.is_cancel_marker(event.code) {
            if pressed {
                if self.system_keys.drag_lock_pending() {
                    self.system_keys.cancel_prefix();
                }
                if event.code.raw() == u32::from(POINTER_CANCEL_KEY) {
                    if self.pressed_pointer_buttons.contains(&FIRST_BUTTON_CODE) {
                        // Withdraw the target before the browser's synthetic release.
                        if !self.cancel_held_dock_press(None) {
                            self.shell_input
                                .cancel_held(GestureKind::Button, FIRST_BUTTON_CODE);
                        }
                        // Preserve the last ordinary motion before the same-position cleanup release.
                        self.flush_xwayland_crossing();
                        self.retire_xwayland_file_drag_input(event.time);
                        self.cancel_client_drag(event.time);
                        self.cancel_interactive_resize();
                        self.cancel_interactive_move();
                        self.clear_dock_folder_release();
                    }
                } else {
                    self.screen_keyboard.cancel_pointer();
                    self.cancel_work_rail_keyboard();
                    self.cancel_switcher_input();
                    self.cancel_overview();
                }
            }
            return true;
        }
        if pressed {
            // Hardware repeats are handled by the focused client. Winit already
            // removes repeats; this also avoids duplicate prefix ownership.
            if !self.system_keys.physical.insert(event.code) {
                return true;
            }
            // Only fresh physical input in an unlocked seat reaches this path.
            // The supervisor closes ingress and drains the session while Core is live.
            if self.system_keys.emergency_exit_chord(event.code) && self.request_emergency_exit() {
                self.system_keys.consumed.insert(event.code);
                return true;
            }
        } else if !self.system_keys.physical.remove(&event.code) {
            // Focus loss already released this physical key.
            return true;
        } else if logo(event.code) {
            if let Some(scene) = self.overview.scene.as_mut() {
                scene.shortcut_prefix = scene
                    .shortcut_prefix
                    .filter(|prefix| prefix.code != event.code);
            }
            self.switcher.shortcut_prefix = self
                .switcher
                .shortcut_prefix
                .filter(|prefix| prefix.code != event.code);
        }
        let logo_down = self.system_keys.physical.iter().any(|key| logo(*key));
        let prefix_down = self
            .system_keys
            .physical
            .iter()
            .any(|key| prefix_modifier(*key));
        let reverse = self.system_keys.shift_held();
        if event.code.raw() == LEFT_ALT {
            self.system_keys.left_alt = pressed.then_some(event);
        }

        if self.system_keys.consumed.contains(&event.code) {
            if !pressed {
                self.system_keys.consumed.remove(&event.code);
                self.system_keys.forwarded_shifts.remove(&event.code);
                if !prefix_down {
                    self.system_keys.gesture = false;
                }
            }
            return true;
        }
        if !pressed && self.system_keys.forwarded_shifts.contains(&event.code) {
            // If Super is still undecided, preserve ordinary input order.
            self.flush_system_prefix();
            if !prefix_down {
                self.system_keys.gesture = false;
                self.system_keys.passthrough = false;
            }
            return false;
        }
        if self.system_keys.prefix_scope == PrefixScope::DockToggle {
            return self.finish_dock_toggle(event);
        }
        if pressed
            && event.code.raw() == 9
            && (self.cancel_interactive_resize() || self.cancel_interactive_move())
        {
            self.system_keys.consumed.insert(event.code);
            return true;
        }
        if self.system_keys.gesture && prefix_modifier(event.code) {
            if !pressed
                && logo(event.code)
                && !logo_down
                && self.switcher.active
                && self.switcher.keyboard
            {
                self.note_input_focus_choice(event.gesture);
                if !self.defer_switch_for_copy() {
                    self.confirm_switcher();
                }
            }
            if !prefix_down {
                self.system_keys.gesture = false;
            }
            return true;
        }
        let configured = if pressed
            && logo_down
            && !prefix_modifier(event.code)
            && (!self.system_keys.prefix.is_empty()
                || self.switcher.active
                || self.overview.scene.is_some())
        {
            self.configurable_shortcut(event.code)
        } else {
            None
        };
        let overview_scope = match configured {
            Some(Action::Overview(scope)) => Some(scope),
            _ => None,
        };
        let stop_sharing = configured == Some(Action::StopSharing)
            && self.screencast.active_generation().is_some();
        let preview_shortcut =
            configured.filter(|action| *action == Action::LockSession || stop_sharing);
        if let Some(scene) = self.overview.scene.as_mut() {
            if pressed {
                if logo(event.code) && self.system_keys.physical.iter().all(|key| logo(*key)) {
                    scene.shortcut_prefix = Some(event);
                }
                let prefix = scene.shortcut_prefix;
                // Lock may interrupt the opening chord. Stopping a share still
                // requires an independent chord after opening the overview.
                if preview_shortcut.is_some_and(|action| {
                    (action == Action::LockSession || !self.system_keys.gesture)
                        && self.run_preview_shortcut(event, prefix, action)
                }) {
                    return true;
                }
                let workspace_arrow = logo_down && matches!(event.code.raw(), 113 | 114);
                let close_window = logo_down && event.code.raw() == OVERVIEW_CLOSE_KEY;
                let move_display =
                    logo_down && reverse && event.code.raw() == OVERVIEW_MOVE_DISPLAY_KEY;
                if ((workspace_arrow || close_window) && !reverse) || move_display {
                    let origin = self.capture_shell_input_origin();
                    // Window commands require a fresh Super press after opening overview.
                    let owns_logo = (workspace_arrow && self.system_keys.gesture)
                        || prefix.is_some_and(|prefix| {
                            self.system_keys.physical.contains(&prefix.code)
                                && self.shell_input.fresh_key_press(prefix, origin)
                        });
                    if owns_logo
                        && (workspace_arrow || !self.system_keys.gesture)
                        && self.system_keys.physical.iter().all(|key| {
                            logo(*key) || *key == event.code || (move_display && shift(*key))
                        })
                        && self.switcher_pointer_ready()
                        && self.shell_input.fresh_key_press(event, origin)
                    {
                        if close_window {
                            self.close_overview_selection(event);
                        } else if move_display {
                            self.move_overview_selection_to_other_display(event);
                        } else {
                            self.select_overview_neighbor(event);
                        }
                    }
                } else if event.code.raw() == OVERVIEW_CLOSE_WORKSPACE_KEY {
                    if self.system_keys.physical.len() == 1
                        && self.switcher_pointer_ready()
                        && self
                            .shell_input
                            .fresh_key_press(event, self.capture_shell_input_origin())
                    {
                        self.close_overview_workspace_selection(event);
                    }
                } else {
                    if matches!(event.code.raw(), 36 | 104) || workspace_arrow {
                        self.note_input_focus_choice(event.gesture);
                    }
                    let overview_shortcut = overview_scope.is_some()
                        && self
                            .system_keys
                            .physical
                            .iter()
                            .all(|key| logo(*key) || *key == event.code);
                    self.overview_key(event, logo_down, reverse, overview_shortcut);
                }
                self.system_keys.consumed.insert(event.code);
                if self.overview.scene.is_none() {
                    self.refresh_modal_pointer();
                }
                return true;
            }
            return false;
        }
        if pressed && self.grouped_work.keyboard_active() {
            if logo(event.code) {
                // A fresh Super chord can still reach the global shortcuts.
                self.cancel_work_rail_keyboard();
            } else {
                self.system_keys.consumed.insert(event.code);
                if self
                    .shell_input
                    .fresh_key_press(event, self.capture_shell_input_origin())
                {
                    if let Some(key) = RailKey::from_code(event.code.raw()) {
                        if matches!(key, RailKey::Activate | RailKey::Combine) {
                            self.note_input_focus_choice(event.gesture);
                        }
                        self.work_rail_key(key);
                    }
                }
                return true;
            }
        }
        let control_down = self.system_keys.physical.iter().any(|&key| control(key));
        if self.system_keys.passthrough && !self.switcher.active {
            if pressed
                && logo(event.code)
                && reverse
                && self.system_keys.physical.iter().all(|key| {
                    *key == event.code
                        || control(*key)
                        || self.system_keys.forwarded_shifts.contains(key)
                })
                && self.switcher_pointer_ready()
                && ((self.shell_pid.is_none() && !control_down)
                    || self
                        .shell_input
                        .fresh_key_press(event, self.capture_shell_input_origin()))
            {
                // Keep the existing Shift press in the seat. Only buffer the
                // new Super press, and admit a switcher trigger below.
                self.system_keys.passthrough = false;
                self.system_keys.prefix.push(event);
                return true;
            }
            if !prefix_down {
                self.system_keys.passthrough = false;
            }
            return false;
        }

        if self.switcher.active {
            if !prefix_down {
                self.system_keys.passthrough = false;
            }
            if pressed {
                if !self.switcher.keyboard
                    && logo(event.code)
                    && self.system_keys.physical.iter().all(|key| logo(*key))
                {
                    self.switcher.shortcut_prefix = Some(event);
                }
                if preview_shortcut.is_some_and(|action| {
                    self.run_preview_shortcut(event, self.switcher.shortcut_prefix, action)
                }) {
                    return true;
                }
                let command = match event.code.raw() {
                    9 => "switcher_cancel",         // Escape
                    36 | 104 => "switcher_confirm", // Return / keypad Enter
                    23 | 49 | 111 | 113 | 114 | 116 => "switcher_cycle",
                    _ => "",
                };
                let backwards = reverse || matches!(event.code.raw(), 111 | 113);
                if !command.is_empty() {
                    if command == "switcher_confirm" {
                        self.note_input_focus_choice(event.gesture);
                    }
                    self.switcher_command(
                        command,
                        &serde_json::json!({
                            "generation": self.switcher.generation, "reverse": backwards,
                        }),
                    );
                }
                // Preview input never edits the still-focused application.
                self.system_keys.consumed.insert(event.code);
                return true;
            }
            // Ordinary keys pressed before preview still receive their release.
            return false;
        }
        if self.system_keys.gesture {
            if pressed {
                self.system_keys.consumed.insert(event.code);
                return true;
            }
            return false;
        }
        if self.system_keys.prefix_scope == PrefixScope::LaunchShellEntry && !logo(event.code) {
            if self.claim_shell_entry_key(event) {
                return true;
            }
            self.system_keys.cancel_prefix();
            if pressed {
                self.system_keys.consumed.insert(event.code);
            }
            return pressed;
        }

        if pressed && event.code.raw() == 9 {
            let hover = self
                .seat
                .get_pointer()
                .filter(|_| self.cursor.inside)
                .map(|pointer| pointer.current_location());
            if self.cancel_held_dock_press(hover) {
                self.system_keys.consumed.insert(event.code);
                return true;
            }
            self.note_menu_popup_escape(event);
            if self.dock_escape_ready(event) {
                self.system_keys.claim_dock_exit();
                self.leave_dock_keyboard(event);
                return true;
            }
        }

        let origin = self.capture_shell_input_origin();
        if configured == Some(Action::LockSession)
            && !reverse
            && self
                .system_keys
                .physical
                .iter()
                .all(|key| logo(*key) || *key == event.code)
            && self.shell_input.fresh_key_press(event, origin)
            && self
                .system_keys
                .prefix
                .iter()
                .all(|prefix| self.shell_input.fresh_key_press(*prefix, origin))
            && self.start_session_lock()
        {
            return true;
        }
        if self.system_keys.drag_lock_pending() {
            // No match. Forward the original Super before its release or
            // another ordinary key. Focus changes cancel the prefix instead.
            self.flush_system_prefix();
            return false;
        }
        if pressed
            && logo(event.code)
            && self.system_keys.physical.len() == 1
            && self.system_keys.prefix.is_empty()
            && self.session_lock_available()
            && self.pressed_pointer_buttons.contains(&FIRST_BUTTON_CODE)
            && (self.client_pointer_drag_active()
                || self.xwayland_file_drag_has_grab()
                || self.awaiting_xwayland_drag_owner())
            && self.shell_input.fresh_key_press(event, origin)
        {
            self.system_keys.prefix_scope = PrefixScope::DragLock;
            self.system_keys.prefix.push(event);
            return true;
        }
        if pressed
            && self.system_keys.physical.len() == 2
            && self.system_keys.prefix_scope == PrefixScope::Ordinary
            && ((event.code.raw() == LEFT_ALT
                && self.system_keys.prefix.len() == 1
                && self.system_keys.held_logo_prefix().is_some())
                || (logo(event.code)
                    && self.system_keys.prefix.is_empty()
                    && self.system_keys.left_alt.is_some_and(|alt| {
                        self.system_keys.physical_input_held(alt.code)
                            && self.shell_input.fresh_key_press(alt, origin)
                    })))
            && self.dock_toggle_available()
        {
            self.system_keys.prefix_scope = PrefixScope::DockToggle;
            self.system_keys.prefix.push(event);
            return true;
        }
        let fresh_logo = pressed
            && logo(event.code)
            && self
                .system_keys
                .physical
                .iter()
                .all(|&key| logo(key) || (control_down && (control(key) || shift(key))))
            && self.switcher_pointer_ready();
        // A bare Shift pair can toggle an active IME. Delay it until its
        // shortcut is known, or flush it in order for ordinary keyboard/pointer input.
        let fresh_ime_shift = pressed
            && shift(event.code)
            && self.system_keys.physical.len() == 1
            && self.switcher_pointer_ready()
            && self.ime_owns_focused_keyboard()
            && self
                .shell_input
                .fresh_key_press(event, self.capture_shell_input_origin());
        if fresh_logo
            || fresh_ime_shift
            || (!self.system_keys.prefix.is_empty()
                && (prefix_modifier(event.code) || (logo_down && control(event.code))))
        {
            self.system_keys.prefix.push(event);
            if self.system_keys.prefix.len() >= PREFIX_LIMIT
                || (!pressed && logo(event.code) && !logo_down)
                || (!pressed
                    && self
                        .system_keys
                        .prefix
                        .first()
                        .is_some_and(|first| shift(first.code) && first.code == event.code))
            {
                self.flush_system_prefix();
            }
            return true;
        }
        if pressed
            && logo_down
            && control_down
            && self.system_keys.held_logo_prefix().is_some()
            && self.switcher_pointer_ready()
            && self
                .system_keys
                .physical
                .iter()
                .all(|&key| prefix_modifier(key) || control(key) || key == event.code)
            && self.shell_input.fresh_key_press(event, origin)
            && self
                .system_keys
                .prefix
                .iter()
                .all(|prefix| self.shell_input.fresh_key_press(*prefix, origin))
            && self.apply_window_shortcut(event.code, reverse)
        {
            // Ctrl pressed before Super has already reached the app. Only
            // claim Ctrl releases for the presses still in the prefix queue.
            for prefix in &self.system_keys.prefix {
                if control(prefix.code) {
                    self.system_keys.consumed.insert(prefix.code);
                }
            }
            self.system_keys.clear_prefix();
            self.system_keys.gesture = true;
            self.system_keys.consumed.insert(event.code);
            self.note_input_focus_choice(event.gesture);
            return true;
        }
        let show_desktop = configured == Some(Action::ShowDesktop);
        if let Some(scope) = overview_scope.filter(|_| {
            !self.system_keys.prefix.is_empty()
                && self
                    .system_keys
                    .physical
                    .iter()
                    .all(|key| logo(*key) || *key == event.code)
                && self.shell_input.fresh_key_press(event, origin)
                && self
                    .system_keys
                    .prefix
                    .iter()
                    .all(|prefix| self.shell_input.fresh_key_press(*prefix, origin))
        }) {
            let prefix = self.system_keys.held_logo_prefix();
            if self.start_overview(scope, event.time) {
                if let Some(scene) = self.overview.scene.as_mut() {
                    scene.shortcut_prefix = prefix;
                }
                self.system_keys.clear_prefix();
                self.system_keys.gesture = true;
                self.system_keys.consumed.insert(event.code);
                self.note_input_focus_choice(event.gesture);
                return true;
            }
        }
        if self.start_panel_search(event) || self.claim_shell_entry_key(event) {
            return true;
        }
        if pressed
            && configured.is_none()
            && self.system_keys.physical.len() == 2
            && self.system_keys.prefix.len() == 1
            && self
                .system_keys
                .held_logo_prefix()
                .is_some_and(|edge| self.shell_input.fresh_key_press(edge, origin))
            && self.switcher_pointer_ready()
            && self.shell_input.fresh_key_press(event, origin)
            && self.minimize_shortcut(event.code)
        {
            self.system_keys.clear_prefix();
            self.system_keys.gesture = true;
            self.system_keys.consumed.insert(event.code);
            self.note_input_focus_choice(event.gesture);
            return true;
        }
        if pressed
            && logo_down
            && !self.system_keys.prefix.is_empty()
            && !self.system_keys.shift_first_prefix()
            && (matches!(event.code.raw(), 113 | 114)
                || (!reverse
                    && (stop_sharing
                        || show_desktop
                        || event.code.raw() == GROUPED_WORK_KEY
                        || (matches!(
                            event.code.raw(),
                            SEPARATE_WORK_APP_KEY | WORK_RAIL_SHORTCUT
                        ) && self.grouped_work.enabled))))
            && self.switcher_pointer_ready()
            && self
                .system_keys
                .physical
                .iter()
                .all(|key| prefix_modifier(*key) || *key == event.code)
            && self
                .shell_input
                .fresh_key_press(event, self.capture_shell_input_origin())
            && self.system_keys.prefix.iter().all(|prefix| {
                self.shell_input
                    .fresh_key_press(*prefix, self.capture_shell_input_origin())
            })
            && (event.code.raw() != WORK_RAIL_SHORTCUT || self.start_work_rail_keyboard())
        {
            self.system_keys.clear_prefix();
            self.system_keys.gesture = true;
            self.system_keys.consumed.insert(event.code);
            if stop_sharing {
                self.retire_screencast();
                return true;
            }
            self.note_input_focus_choice(event.gesture);
            if event.code.raw() == WORK_RAIL_SHORTCUT {
                return true;
            }
            if event.code.raw() == SEPARATE_WORK_APP_KEY {
                self.separate_focused_work_group();
            } else if event.code.raw() == GROUPED_WORK_KEY {
                self.toggle_grouped_work();
            } else if show_desktop {
                self.show_desktop(!self.workspaces.desktop_shown);
            } else {
                let destination = self.workspaces.neighbor(event.code.raw() == 113);
                if reverse {
                    if let Some(window) = self.active_window.clone().filter(|w| !self.is_shell(w)) {
                        self.move_window_workspace(&window, destination);
                    }
                } else {
                    self.select_workspace(destination);
                }
            }
            return true;
        }
        if pressed
            && logo_down
            && !self.system_keys.prefix.is_empty()
            && self
                .system_keys
                .prefix
                .iter()
                .all(|prefix| prefix_modifier(prefix.code))
            && matches!(event.code.raw(), 23 | 49)
        {
            if self.shell_pid.is_none() && !control_down {
                // No preview can be shown. Never forward a reserved chord
                // as text or focus traversal, or replay it after registration.
                self.system_keys.cancel_prefix();
                self.system_keys.consumed.insert(event.code);
                return true;
            }
            let eligible = (self.system_keys.prefix_scope == PrefixScope::Ordinary
                && !self.system_keys.shift_first_prefix())
                || (self.shell_input.fresh_key_press(event, origin)
                    && self
                        .system_keys
                        .prefix
                        .iter()
                        .all(|prefix| self.shell_input.fresh_key_press(*prefix, origin)));
            let mode = if event.code.raw() == 23 {
                "applications"
            } else {
                "windows"
            };
            let prefix = self.system_keys.held_logo_prefix();
            if eligible && self.start_switcher(mode, reverse, true) {
                self.switcher.shortcut_prefix = prefix;
                self.system_keys.clear_prefix();
                self.system_keys.gesture = true;
                self.system_keys.consumed.insert(event.code);
                return true;
            }
        }
        if self.system_keys.prefix_scope != PrefixScope::Ordinary {
            self.system_keys.cancel_prefix();
            if pressed {
                self.system_keys.consumed.insert(event.code);
            }
            return pressed;
        }
        // Preserve ordinary combinations in their original event order.
        self.flush_system_prefix();
        if prefix_modifier(event.code) && prefix_down {
            self.system_keys.passthrough = true;
        }
        false
    }
}
