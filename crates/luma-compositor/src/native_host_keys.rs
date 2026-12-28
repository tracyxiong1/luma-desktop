//! Bookkeeping for one explicitly selected private Xvfb XTEST keyboard.
//! Observations never create input edges or authority. Only an ordered real up
//! may retire a captured cancelled slot; externally held keys remain blocked
//! across FocusIn. Losing the observation contract permanently fences keys.

use std::collections::{BTreeMap, BTreeSet};

use crate::shell_gestures::{CancelledKey, MAX_KEY_CODE};

pub struct NativeHostKeys<O> {
    expected_source: Option<u16>,
    invalidated: Option<String>,
    epoch: u64,
    focus_known: bool,
    focused: bool,
    raw_down: BTreeSet<u32>,
    blocked: BTreeSet<u32>,
    eligible: BTreeMap<u32, CancelledKey<O>>,
    cleanup_count: u64,
    blocked_presses: u64,
}

impl<O> Default for NativeHostKeys<O> {
    fn default() -> Self {
        Self {
            expected_source: None,
            invalidated: None,
            epoch: 0,
            focus_known: false,
            focused: false,
            raw_down: BTreeSet::new(),
            blocked: BTreeSet::new(),
            eligible: BTreeMap::new(),
            cleanup_count: 0,
            blocked_presses: 0,
        }
    }
}

impl<O: Copy + Eq> NativeHostKeys<O> {
    pub fn enable(&mut self, source: u16) {
        // Initialization only. It must never reset a failed observation fence.
        assert!(self.expected_source.is_none());
        self.expected_source = Some(source);
    }

    pub fn valid(&self) -> bool {
        self.expected_source.is_some() && self.invalidated.is_none()
    }

    pub fn invalidate(&mut self, reason: impl Into<String>) {
        if self.valid() {
            self.invalidated = Some(reason.into());
        }
    }

    pub fn invalidate_at(&mut self, epoch: u64, reason: impl Into<String>) {
        if self.current_event(epoch) {
            self.invalidate(reason);
        }
    }

    fn current_event(&mut self, epoch: u64) -> bool {
        if !self.valid() || epoch < self.epoch {
            return false;
        }
        if epoch != self.epoch {
            self.invalidate("unexpected_epoch");
            return false;
        }
        true
    }

    pub fn focus(&mut self, epoch: u64, focused: bool) {
        if !self.valid() || epoch < self.epoch {
            return;
        }
        if self.epoch.checked_add(1) != Some(epoch) || (self.focus_known && self.focused == focused)
        {
            self.invalidate("unexpected_focus_order");
            return;
        }
        self.epoch = epoch;
        self.focus_known = true;
        self.focused = focused;
        if !focused {
            self.blocked.extend(self.raw_down.iter().copied());
        }
        // FocusIn does not establish that any key went up.
    }

    /// Called after the ordinary Focus(false) handler has revoked authority.
    /// The preceding observer Focus(false) and this callback are adjacent in
    /// the same FIFO, so no raw observation can intervene before this capture.
    pub fn capture_cancelled(&mut self, keys: Vec<CancelledKey<O>>) {
        if !self.valid() || !self.focus_known || self.focused {
            return;
        }
        self.eligible = keys.into_iter().map(|key| (key.code(), key)).collect();
        self.blocked.extend(self.eligible.keys().copied());
    }

    pub fn focus_in_held(&mut self, epoch: u64, code: u32) {
        if !self.current_event(epoch) {
            return;
        }
        if !self.focused || code > MAX_KEY_CODE {
            self.invalidate("invalid_focus_in_key");
            return;
        }
        // This is deliberately one-way: a synthetic press may only prohibit.
        self.blocked.insert(code);
    }

    pub fn raw_key(
        &mut self,
        epoch: u64,
        focused: bool,
        source: u16,
        code: u32,
        pressed: bool,
    ) -> Option<CancelledKey<O>> {
        if !self.current_event(epoch) {
            return None;
        }
        if self.expected_source != Some(source) || code > MAX_KEY_CODE {
            self.invalidate("unexpected_source_or_key");
            return None;
        }
        if focused != self.focused {
            self.invalidate("unexpected_raw_focus");
            return None;
        }
        if pressed {
            self.raw_down.insert(code);
            if !focused {
                self.blocked.insert(code);
            }
            None
        } else if self.raw_down.remove(&code) {
            // This also works after FocusIn, but only for this still-current
            // source/epoch. A focused normal pair has no captured guard and
            // remains entirely owned by its ordinary WindowEvent release.
            self.blocked.remove(&code);
            self.eligible.remove(&code)
        } else {
            // Missing history is not evidence that a cancelled key is up.
            None
        }
    }

    pub fn input_blocked(&mut self, code: u32, pressed: bool) -> bool {
        let blocked = self.expected_source.is_some()
            && (!self.valid() || !self.focused || self.blocked.contains(&code));
        if blocked && pressed {
            self.blocked_presses = self.blocked_presses.saturating_add(1);
        }
        blocked
    }

    pub fn note_cleanup(&mut self, removed: bool) {
        if removed {
            self.cleanup_count = self.cleanup_count.saturating_add(1);
        }
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "enabled": self.expected_source.is_some(),
            "valid": self.valid(),
            "expected_source": self.expected_source,
            "invalidated": self.invalidated,
            "epoch": self.epoch.to_string(),
            "focused": self.focused,
            "focus_known": self.focus_known,
            "raw_down": self.raw_down.len(),
            "blocked_keys": self.blocked.len(),
            "eligible_cancelled": self.eligible.len(),
            "cleanup_count": self.cleanup_count,
            "blocked_presses": self.blocked_presses,
        })
    }
}

impl crate::Luma {
    pub fn observe_native_host_keyboard(
        &mut self,
        event: smithay::backend::winit::HostKeyboardObservation,
    ) {
        use smithay::backend::winit::HostKeyboardObservation;
        // Remote source boundaries remain exclusively owned by the exporter.
        if self.remote_input.enabled() {
            return;
        }
        let was_valid = self.native_host_keys.valid();
        match event {
            HostKeyboardObservation::Focus { epoch, focused } => {
                self.native_host_keys.focus(epoch, focused);
                if !focused {
                    self.ssd_input = Default::default();
                    self.x11_caption_press = None;
                    self.x11_title_clicks = Default::default();
                }
            }
            HostKeyboardObservation::RawKey {
                epoch,
                focused,
                source,
                code,
                pressed,
            } => {
                if let Some(guard) = self
                    .native_host_keys
                    .raw_key(epoch, focused, source, code, pressed)
                {
                    let removed = self.shell_input.release_cancelled_host_key(guard);
                    self.native_host_keys.note_cleanup(removed);
                }
            }
            HostKeyboardObservation::FocusInHeld { epoch, code } => {
                self.native_host_keys.focus_in_held(epoch, code);
            }
            HostKeyboardObservation::Invalidated { epoch, reason } => {
                self.native_host_keys
                    .invalidate_at(epoch, format!("{reason:?}"));
            }
        }
        if was_valid && !self.native_host_keys.valid() {
            self.launch_intents.revoke_foreground();
            // A stopped observer may not silently fall back to accepting keys.
            // Drain with no focus so a pending Space/IME release cannot trigger
            // a control while we permanently fence this private host keyboard.
            self.cancel_dock_keyboard();
            self.shell_input.revoke();
            self.shell_input_delivery = None;
            self.cancel_pending_activation();
            self.cancel_switcher_input();
            self.cancel_overview();
            if let Some(grab) = self.popup_grab.as_mut() {
                grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
            }
            self.release_popup_grab();
            self.drain_dock_keyboard_seat(self.start_time.elapsed().as_millis() as u32);
            self.system_keys.reset();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::shell_gestures::{EdgePhase, GestureError, GestureKind, GestureTracker};
    use std::time::Instant;

    #[test]
    fn outside_release_allows_first_fresh_pair_without_reviving_old_edges() {
        let now = Instant::now();
        let mut keys = NativeHostKeys::<u8>::default();
        let mut gestures = GestureTracker::new();
        keys.enable(5);
        keys.focus(1, true);
        keys.raw_key(1, true, 5, 125, true);
        let old = gestures
            .observe(Some(1), GestureKind::Key, 125, true, now)
            .unwrap();
        keys.focus(2, false);
        gestures.cancel_all();
        keys.capture_cancelled(gestures.cancelled_keys());
        let guard = keys.raw_key(2, false, 5, 125, false).unwrap();
        keys.note_cleanup(gestures.release_cancelled_key(guard));
        keys.focus(3, true);
        keys.raw_key(3, true, 5, 125, true);
        assert!(!keys.input_blocked(125, true));
        let fresh = gestures
            .observe(Some(1), GestureKind::Key, 125, true, now)
            .unwrap();
        assert_eq!(fresh.phase(), EdgePhase::Press);
        assert!(gestures.inspect(fresh, Some(1), now).is_ok());
        assert_eq!(
            gestures.inspect(old, Some(1), now),
            Err(GestureError::Cancelled)
        );
        assert_eq!(keys.cleanup_count, 1);
    }

    #[test]
    fn outside_repress_and_focus_in_synthetic_can_only_block_until_matching_up() {
        let mut keys = NativeHostKeys::<u8>::default();
        keys.enable(5);
        keys.focus(1, true);
        keys.raw_key(1, true, 5, 64, true);
        keys.focus(2, false);
        keys.raw_key(2, false, 5, 64, false);
        keys.raw_key(2, false, 5, 64, true);
        keys.focus(3, true);
        keys.focus_in_held(3, 64);
        assert!(keys.input_blocked(64, true)); // Even a repeat=false WindowEvent.
        assert!(keys.input_blocked(64, false)); // A WindowEvent cannot unblock it.
        keys.raw_key(2, false, 5, 64, false); // Old epoch cannot clear current hold.
        assert!(keys.input_blocked(64, true));
        keys.raw_key(3, true, 5, 64, false);
        assert!(!keys.input_blocked(64, true));
        // Absence of a later synthetic press never clears a different key.
        keys.focus_in_held(3, 57);
        assert!(keys.input_blocked(57, true));
        keys.raw_key(3, true, 5, 57, false); // No matching raw down history.
        assert!(keys.input_blocked(57, true));
    }

    #[test]
    fn held_across_focus_in_releases_only_the_captured_cancelled_identity() {
        let now = Instant::now();
        let mut keys = NativeHostKeys::<u8>::default();
        let mut gestures = GestureTracker::new();
        keys.enable(5);
        keys.focus(1, true);
        keys.raw_key(1, true, 5, 125, true);
        gestures.observe(Some(1), GestureKind::Key, 125, true, now);
        keys.focus(2, false);
        gestures.cancel_all();
        keys.capture_cancelled(gestures.cancelled_keys());
        keys.focus(3, true);
        keys.focus_in_held(3, 125);
        assert!(keys.input_blocked(125, true));
        let guard = keys.raw_key(3, true, 5, 125, false).unwrap();
        assert!(gestures.release_cancelled_key(guard));
        assert!(!keys.input_blocked(125, true));
        assert_eq!(gestures.held_count(), 0);
    }

    #[test]
    fn focused_raw_release_does_not_take_the_ordinary_live_pair() {
        let now = Instant::now();
        let mut keys = NativeHostKeys::<u8>::default();
        let mut gestures = GestureTracker::new();
        keys.enable(5);
        keys.focus(1, true);
        keys.raw_key(1, true, 5, 57, true);
        let down = gestures
            .observe(Some(1), GestureKind::Key, 57, true, now)
            .unwrap();
        assert!(keys.raw_key(1, true, 5, 57, false).is_none());
        assert_eq!(gestures.held_count(), 1);
        let up = gestures
            .observe(Some(1), GestureKind::Key, 57, false, now)
            .unwrap();
        assert!(gestures.consume_pair(down, up, Some(1), now).is_ok());
        assert_eq!(keys.cleanup_count, 0);
    }

    #[test]
    fn missing_opt_in_is_inert_and_observation_failure_never_falls_back() {
        let mut keys = NativeHostKeys::<u8>::default();
        keys.focus(1, true);
        keys.raw_key(1, true, 5, 57, true);
        assert!(!keys.input_blocked(57, true));
        keys.enable(5);
        keys.focus(1, true);
        keys.raw_key(1, true, 6, 57, false);
        assert!(!keys.valid());
        keys.focus(2, false);
        keys.focus(3, true);
        keys.raw_key(3, true, 5, 57, true);
        keys.raw_key(3, true, 5, 57, false);
        assert!(keys.input_blocked(57, true));
        assert!(keys.input_blocked(125, true));
        assert_eq!(keys.raw_down.len(), 0);
    }
}
