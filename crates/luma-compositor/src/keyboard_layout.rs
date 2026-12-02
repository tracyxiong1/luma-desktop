use serde_json::{json, Value};
use smithay::{
    input::keyboard::{xkb, XkbConfig},
    wayland::input_method::InputMethodSeat,
};

use crate::Luma;

pub(crate) struct KeyboardLayout {
    layout: String,
    variant: String,
    revision: u64,
    reverted: bool,
}

pub(crate) struct PendingKeyboardLayout {
    next: KeyboardLayout,
    keymap: String,
}

fn xkb_name(value: &str) -> bool {
    let mut bytes = value.bytes();
    value.len() <= 32
        && bytes
            .next()
            .is_some_and(|b| b.is_ascii_alphanumeric() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'+' | b'-'))
}

impl KeyboardLayout {
    pub(crate) fn startup() -> Self {
        Self {
            layout: std::env::var("LUMA_INITIAL_KEYBOARD_LAYOUT").unwrap_or_default(),
            variant: std::env::var("LUMA_INITIAL_KEYBOARD_VARIANT").unwrap_or_default(),
            revision: 0,
            reverted: false,
        }
    }

    pub(crate) fn config(&self) -> XkbConfig<'_> {
        if self.layout.is_empty() {
            XkbConfig::default()
        } else {
            XkbConfig {
                rules: "evdev",
                model: "pc105",
                layout: &self.layout,
                variant: &self.variant,
                options: Some(String::new()),
            }
        }
    }
}

impl Luma {
    pub(crate) fn keyboard_layout_model(&self) -> Value {
        json!({
            "layout": self.keyboard_layout.layout,
            "variant": self.keyboard_layout.variant,
            "revision": self.keyboard_layout.revision,
            "live": !self.remote_input.enabled() || self.remote_input.layout_changes_enabled(),
            "remote": self.remote_input.enabled(),
            "pending": self.pending_keyboard_layout.is_some() && self.remote_input.layout_changing(),
            "reverted": self.keyboard_layout.reverted,
        })
    }

    pub(crate) fn change_keyboard_layout(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        let remote = self.remote_input.enabled();
        if remote && !self.remote_input.layout_changes_enabled() {
            return Err("remote_keyboard_layout_requires_restart");
        }
        if remote && !self.remote_input.allows_input() {
            return Err("remote_input_not_active");
        }
        if self.session_locked() {
            return Err("session_locked");
        }
        let layout = request["layout"]
            .as_str()
            .ok_or("invalid_keyboard_layout")?;
        let variant = request["variant"]
            .as_str()
            .ok_or("invalid_keyboard_layout")?;
        if (!layout.is_empty() && !xkb_name(layout))
            || (!variant.is_empty() && (layout.is_empty() || !xkb_name(variant)))
        {
            return Err("invalid_keyboard_layout");
        }
        if layout == self.keyboard_layout.layout && variant == self.keyboard_layout.variant {
            return Ok(self.keyboard_layout_model());
        }

        let keyboard = self.seat.get_keyboard().unwrap();
        if !self.system_keys.physical_idle()
            || !keyboard.pressed_keys().is_empty()
            || !keyboard.forwarded_pressed_keys().is_empty()
            || keyboard.is_grabbed()
            || self.seat.input_method().keyboard_grabbed()
            || !self.ime_gate.keyboard_idle()
            || self.switcher.active
            || self.dock_keyboard_active()
            || self.overview.scene.is_some()
            || (remote
                && (!self.pressed_pointer_buttons.is_empty()
                    || keyboard.modifier_state().serialized.locked != 0
                    || keyboard.modifier_state().serialized.latched != 0))
        {
            return Err("keyboard_input_busy");
        }

        let next = KeyboardLayout {
            layout: layout.to_owned(),
            variant: variant.to_owned(),
            revision: self.keyboard_layout.revision + 1,
            reverted: false,
        };
        if remote {
            let config = next.config();
            let keymap = keyboard
                .with_xkb_state(self, |ctx| {
                    let xkb = ctx.xkb().lock().unwrap();
                    // The temporary keymap is serialized and dropped before the
                    // seat's XKB context can be released or reused.
                    let context = unsafe { xkb.context() };
                    xkb::Keymap::new_from_names(
                        context,
                        config.rules,
                        config.model,
                        config.layout,
                        config.variant,
                        config.options.clone(),
                        xkb::KEYMAP_COMPILE_NO_FLAGS,
                    )
                    .map(|map| map.get_as_string(xkb::KEYMAP_FORMAT_TEXT_V1))
                })
                .ok_or("keyboard_layout_unavailable")?;
            let effect = self.remote_input.begin_layout_change()?;
            self.pending_keyboard_layout = Some(PendingKeyboardLayout { next, keymap });
            self.apply_remote_input_effect(effect);
            return Ok(self.keyboard_layout_model());
        }
        keyboard
            .set_xkb_config(self, next.config())
            .map_err(|_| "keyboard_layout_unavailable")?;
        self.keyboard_layout = next;
        // The current focus stays put. Invalidate presses or one-shot modifiers
        // captured by the screen keyboard under the previous map.
        self.ime_gate.focus_changed();
        self.needs_redraw = true;
        Ok(self.keyboard_layout_model())
    }

    pub(crate) fn remote_keyboard_layout(
        &mut self,
        peer: u64,
        pid: i32,
        commit: bool,
        request: &Value,
    ) -> Result<Value, &'static str> {
        self.remote_input
            .authorize_layout_supervisor(peer, pid, request)?;
        if !commit {
            return Ok(json!({
                "current": self.keyboard_layout_model(),
                "next": self.pending_keyboard_layout.as_ref().filter(|_| self.remote_input.layout_changing())
                    .map(|change| json!({"layout":change.next.layout,"variant":change.next.variant,
                                         "revision":change.next.revision})),
            }));
        }
        let source = request["next_source"]
            .as_str()
            .ok_or("invalid_remote_input_source")?;
        self.remote_input.check_layout_source(source)?;
        let pending = self
            .pending_keyboard_layout
            .as_ref()
            .ok_or("no_pending_keyboard_layout")?;
        if request["revision"].as_u64() != Some(pending.next.revision) {
            return Err("keyboard_layout_request_mismatch");
        }
        let applied = request["applied"]
            .as_bool()
            .ok_or("invalid_keyboard_layout_result")?;
        if applied {
            let keyboard = self.seat.get_keyboard().unwrap();
            let keymap = pending.keymap.clone();
            keyboard
                .set_keymap_from_string(self, keymap)
                .map_err(|_| "keyboard_layout_unavailable")?;
        }
        let pending = self.pending_keyboard_layout.take().unwrap();
        if applied {
            self.keyboard_layout = pending.next;
        } else {
            self.keyboard_layout.revision = pending.next.revision;
            self.keyboard_layout.reverted = true;
        }
        self.remote_input.finish_layout_change(source.to_owned());
        self.ime_gate.focus_changed();
        self.needs_redraw = true;
        Ok(self.keyboard_layout_model())
    }
}
