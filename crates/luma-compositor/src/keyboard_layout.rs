use serde_json::{json, Value};
use smithay::{input::keyboard::XkbConfig, wayland::input_method::InputMethodSeat};

use crate::Luma;

pub(crate) struct KeyboardLayout {
    layout: String,
    variant: String,
    revision: u64,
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
            "live": !self.remote_input.enabled(),
        })
    }

    pub(crate) fn change_keyboard_layout(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        if self.remote_input.enabled() {
            return Err("remote_keyboard_layout_requires_restart");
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
        {
            return Err("keyboard_input_busy");
        }

        let next = KeyboardLayout {
            layout: layout.to_owned(),
            variant: variant.to_owned(),
            revision: self.keyboard_layout.revision + 1,
        };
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
}
