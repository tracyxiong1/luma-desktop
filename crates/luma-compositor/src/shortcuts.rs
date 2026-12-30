use std::path::PathBuf;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use smithay::input::keyboard::Keycode;

use crate::{
    overview::Scope,
    profile_storage::{self, Writer},
    tiling::Tile,
    Luma,
};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Action {
    ShowDesktop,
    LockSession,
    StopSharing,
    Overview(Scope),
}

const ACTIONS: [Action; 5] = [
    Action::ShowDesktop,
    Action::LockSession,
    Action::StopSharing,
    Action::Overview(Scope::Workspace),
    Action::Overview(Scope::Application),
];

#[derive(Clone, Copy, PartialEq, Eq)]
enum Key {
    Letter(u8),
    Function(u32),
}

// Fixed system chords use the other function keys. Letter choices refer to
// the unshifted symbol in the active layout.
const FUNCTION_KEYS: [(&str, u32); 6] = [
    ("F1", 67),
    ("F4", 70),
    ("F5", 71),
    ("F7", 73),
    ("F9", 75),
    ("F10", 76),
];

impl Key {
    fn parse(text: &str) -> Option<Self> {
        if let [letter @ b'a'..=b'z'] = text.as_bytes() {
            return Some(Self::Letter(*letter));
        }
        FUNCTION_KEYS
            .iter()
            .find(|(name, _)| *name == text)
            .map(|(_, code)| Self::Function(*code))
    }
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Record {
    version: u8,
    show_desktop: String,
    lock_session: String,
    stop_sharing: String,
    #[serde(default = "workspace_overview_default")]
    workspace_overview: String,
    #[serde(default = "application_overview_default")]
    application_overview: String,
}

fn workspace_overview_default() -> String {
    "F9".into()
}

fn application_overview_default() -> String {
    "F10".into()
}

impl Default for Record {
    fn default() -> Self {
        Self {
            version: 1,
            show_desktop: "d".into(),
            lock_session: "l".into(),
            stop_sharing: "F7".into(),
            workspace_overview: workspace_overview_default(),
            application_overview: application_overview_default(),
        }
    }
}

impl Record {
    fn choices(&self) -> Result<[Key; ACTIONS.len()], &'static str> {
        if self.version != 1 {
            return Err("invalid_shortcuts");
        }
        let mut keys = [Key::Letter(b'a'); ACTIONS.len()];
        for (index, binding) in [
            &self.show_desktop,
            &self.lock_session,
            &self.stop_sharing,
            &self.workspace_overview,
            &self.application_overview,
        ]
        .into_iter()
        .enumerate()
        {
            let key = Key::parse(binding).ok_or("invalid_shortcut_key")?;
            if keys[..index].contains(&key) {
                return Err("shortcut_conflict");
            }
            keys[index] = key;
        }
        Ok(keys)
    }
}

pub(crate) struct Shortcuts {
    record: Record,
    keys: [Key; ACTIONS.len()],
    revision: u64,
    writer: Option<Writer<Record>>,
    read_failed: bool,
    storage_unavailable: bool,
}

impl Default for Shortcuts {
    fn default() -> Self {
        let record = Record::default();
        Self {
            keys: record.choices().unwrap(),
            record,
            revision: 0,
            writer: None,
            read_failed: false,
            storage_unavailable: false,
        }
    }
}

impl Shortcuts {
    pub(crate) fn restore(&mut self, path: PathBuf) {
        match profile_storage::load::<Record>(&path, 512) {
            Ok(Some(record)) => match record.choices() {
                Ok(keys) => {
                    self.keys = keys;
                    self.record = record;
                }
                Err(reason) => {
                    self.read_failed = true;
                    tracing::warn!(reason, "Invalid shortcut record");
                }
            },
            Ok(None) => (),
            Err(error) => {
                self.read_failed = true;
                tracing::warn!(%error, "Could not restore shortcuts");
            }
        }
        match Writer::start(path) {
            Ok(writer) => self.writer = Some(writer),
            Err(error) => {
                self.storage_unavailable = true;
                tracing::warn!(%error, "Could not initialize shortcut storage");
            }
        }
    }

    fn apply(&mut self, request: &Value) -> Result<(), &'static str> {
        if request["revision"].as_u64() != Some(self.revision) {
            return Err("shortcuts_changed");
        }
        let record: Record =
            serde_json::from_value(request["bindings"].clone()).map_err(|_| "invalid_shortcuts")?;
        let keys = record.choices()?;
        self.revision += 1;
        self.keys = keys;
        self.record = record;
        self.read_failed = false;
        if let Some(writer) = &self.writer {
            writer.submit(self.revision, self.record.clone());
        }
        Ok(())
    }

    pub(crate) fn model(&self) -> Value {
        let mut model = Value::Null;
        self.update_model(&mut model);
        model
    }

    pub(crate) fn update_model(&self, model: &mut Value) -> bool {
        // Valid keys and defaults never change. Check every dynamic field,
        // including asynchronous storage completion at the same revision.
        let storage = self.writer.as_ref().map(Writer::model).unwrap_or_default();
        let bindings = json!(self.record);
        if model["revision"] == self.revision
            && model["read_failed"] == self.read_failed
            && model["storage_unavailable"] == self.storage_unavailable
            && model["bindings"] == bindings
            && model["storage"] == storage
        {
            return false;
        }
        let keys: Vec<String> = (b'a'..=b'z')
            .map(|letter| char::from(letter).to_string())
            .chain(FUNCTION_KEYS.iter().map(|(key, _)| (*key).into()))
            .collect();
        *model = json!({"defaults":Record::default(), "keys":keys, "revision":self.revision,
                       "read_failed":self.read_failed, "storage_unavailable":self.storage_unavailable});
        model["bindings"] = bindings;
        model["storage"] = storage;
        true
    }
}

impl Luma {
    pub(crate) fn apply_shortcuts(&mut self, request: &Value) -> Result<(), &'static str> {
        if self.session_locked() || !self.remote_input.allows_input() {
            return Err("shortcuts_unavailable");
        }
        let keyboard = self.seat.get_keyboard().unwrap();
        if !self.system_keys.physical_idle()
            || !keyboard.pressed_keys().is_empty()
            || !keyboard.forwarded_pressed_keys().is_empty()
            || !self.ime_gate.keyboard_idle()
        {
            return Err("keyboard_input_busy");
        }
        self.shortcuts.apply(request)
    }

    pub(crate) fn configurable_shortcut(&mut self, code: Keycode) -> Option<Action> {
        let key = if FUNCTION_KEYS
            .iter()
            .any(|(_, function)| *function == code.raw())
        {
            Key::Function(code.raw())
        } else {
            // Keep fixed application/workspace entries even if a layout puts
            // a Latin letter on one of those physical keys.
            let raw = code.raw();
            if matches!(
                raw,
                9 | 23 | 49 | 113 | 114 | 95 | 96 | crate::grouped_work::WORK_RAIL_SHORTCUT
            ) || crate::dock_keyboard::ShellEntryTarget::shortcut(raw).is_some()
            {
                return None;
            }
            Key::Letter(self.shortcut_letter(code)?)
        };
        let matched = self
            .shortcuts
            .keys
            .iter()
            .position(|candidate| *candidate == key)?;
        Some(ACTIONS[matched])
    }

    pub(crate) fn shortcut_letter(&mut self, code: Keycode) -> Option<u8> {
        let keyboard = self.seat.get_keyboard()?;
        let symbol = keyboard.with_xkb_state(self, |context| {
            let xkb = context.xkb().lock().unwrap();
            xkb.raw_syms_for_key_in_layout(code, xkb.active_layout())
                .first()
                .map(|sym| sym.raw())
        })?;
        let letter = u8::try_from(symbol).ok()?.to_ascii_lowercase();
        letter.is_ascii_lowercase().then_some(letter)
    }

    pub(crate) fn minimize_shortcut(&mut self, code: Keycode) -> bool {
        if self.shortcut_letter(code) != Some(b'm')
            || self.active_shell_popup().is_some()
            || self.popup_grab.is_some()
            || self.remote_text_input.composing()
        {
            return false;
        }
        let Some(window) = self.active_window.clone() else {
            return false;
        };
        let focused = self
            .seat
            .get_keyboard()
            .and_then(|k| k.current_focus())
            .and_then(|focus| self.window_for_keyboard_focus(&focus));
        focused.as_ref() == Some(&window)
            && self.allows_control(&window, crate::placement_protocol::Control::Minimize)
            && self.minimize_window(&window)
    }

    pub(crate) fn apply_window_shortcut(&mut self, code: Keycode, paired: bool) -> bool {
        // The active application may still be recorded while the Shell borrows focus.
        if self.active_shell_popup().is_some()
            || self
                .popup_grab
                .as_ref()
                .is_some_and(|grab| !grab.has_ended())
        {
            return false;
        }
        let Some(window) = self.active_window.clone() else {
            return false;
        };
        if !self.can_center_window(&window)
            || self
                .seat
                .get_keyboard()
                .and_then(|keyboard| keyboard.current_focus())
                .and_then(|focus| self.window_for_keyboard_focus(&focus))
                .as_ref()
                != Some(&window)
        {
            return false;
        }
        let tiles = match code.raw() {
            113 => Some((Tile::Left, Tile::Right)),
            114 => Some((Tile::Right, Tile::Left)),
            111 => Some((Tile::Top, Tile::Bottom)),
            116 => Some((Tile::Bottom, Tile::Top)),
            _ => None,
        };
        if let Some((first, second)) = tiles {
            return if paired {
                self.arrange_window_pair(&window, first, second, None)
            } else {
                self.set_window_layout(&window, first.command())
            };
        }
        if paired {
            return false;
        }
        let operation = match self.shortcut_letter(code) {
            Some(b'c') => "center",
            Some(b'f')
                if self.allows_control(&window, crate::placement_protocol::Control::Maximize) =>
            {
                "maximize"
            }
            Some(b'r') if self.window_tile(&window).is_some() => "untile",
            Some(b'r')
                if self.window_is_maximized(&window)
                    || self.x11_applied_layout(&window).0 != (false, false) =>
            {
                "unmaximize"
            }
            _ => return false,
        };
        self.set_window_layout(&window, operation)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unchanged_choices_reuse_keys_and_observe_status_changes() {
        let mut shortcuts = Shortcuts::default();
        let mut model = shortcuts.model();
        let keys = model["keys"].as_array().unwrap().as_ptr();
        assert!(!shortcuts.update_model(&mut model));
        assert_eq!(model["keys"].as_array().unwrap().as_ptr(), keys);
        shortcuts.read_failed = true;
        assert!(shortcuts.update_model(&mut model));
        shortcuts.storage_unavailable = true;
        assert!(shortcuts.update_model(&mut model));
        assert_eq!(model, shortcuts.model());
        assert!(!shortcuts.update_model(&mut model));
    }

    #[test]
    fn saving_can_finish_without_a_new_shortcut_revision() {
        let mut shortcuts = Shortcuts::default();
        let (save, permission) = std::sync::mpsc::channel();
        shortcuts.writer = Some(
            Writer::start_retrying_with(PathBuf::new(), move |_, _| {
                let _ = permission.recv();
                Ok(())
            })
            .unwrap(),
        );
        let mut model = shortcuts.model();
        let mut bindings = model["bindings"].clone();
        bindings["show_desktop"] = json!("a");
        shortcuts
            .apply(&json!({"revision":0, "bindings":bindings}))
            .unwrap();
        assert!(shortcuts.update_model(&mut model));
        assert_eq!(model["bindings"], bindings);
        assert_eq!(model["storage"]["status"], "saving");
        assert_eq!(model["revision"], 1);
        save.send(()).unwrap();
        shortcuts
            .writer
            .as_ref()
            .unwrap()
            .barrier(1)
            .wait()
            .unwrap();
        assert!(shortcuts.update_model(&mut model));
        assert_eq!(model["storage"]["status"], "saved");
        assert_eq!(model["revision"], 1);
        assert_eq!(model, shortcuts.model());
        assert!(!shortcuts.update_model(&mut model));
    }
}
