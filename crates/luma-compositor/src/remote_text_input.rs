//! Commit browser-composed text to the Wayland input context captured at open.
use crate::{focus::KeyboardFocus, remote_input::InputSource, Luma};
use serde_json::{json, Value};
use smithay::{
    reexports::{
        wayland_protocols::wp::text_input::zv3::server::zwp_text_input_v3::{
            ContentHint, ContentPurpose, Request, ZwpTextInputV3,
        },
        wayland_server::{backend::ObjectId, Resource, WEnum},
    },
    wayland::text_input::TextInputHandle,
};
use std::collections::HashMap;

const MAX_BYTES: usize = 2048;

#[derive(Default)]
struct ContextUpdate {
    enabled: Option<bool>,
    sensitive: Option<bool>,
}

struct Target {
    ticket: u64,
    source: InputSource,
    focus_epoch: u64,
    launcher: Option<u64>,
    input: ZwpTextInputV3,
}

#[derive(Default)]
pub(crate) struct RemoteTextInput {
    next_ticket: u64,
    target: Option<Target>,
    last_commit: Option<(u64, InputSource)>,
    pending: HashMap<ObjectId, ContextUpdate>,
    context: Option<(ObjectId, bool)>,
    native_preedit: bool,
    native_pending_preedit: Option<bool>,
    native_transaction: bool,
}

impl RemoteTextInput {
    pub(crate) fn ordinary_field(&self) -> Option<&ObjectId> {
        let (id, sensitive) = self.context.as_ref()?;
        (!sensitive && !self.composing()).then_some(id)
    }

    pub(crate) fn composing(&self) -> bool {
        self.native_preedit || self.native_transaction
    }
    pub(crate) fn retire_source(&mut self) {
        self.reset();
        self.last_commit = None;
    }

    pub(crate) fn reset(&mut self) {
        self.revoke();
        self.pending.clear();
        self.context = None;
        self.native_preedit = false;
        self.native_pending_preedit = None;
        self.native_transaction = false;
    }

    pub(crate) fn revoke(&mut self) {
        self.target = None;
    }

    pub(crate) fn observe_context(&mut self, id: ObjectId, request: &Request) {
        if !matches!(
            request,
            Request::Enable | Request::Disable | Request::SetContentType { .. }
        ) {
            return;
        }
        let update = self.pending.entry(id).or_default();
        match request {
            Request::Enable | Request::Disable => {
                *update = ContextUpdate {
                    enabled: Some(matches!(request, Request::Enable)),
                    sensitive: None,
                };
            }
            Request::SetContentType { hint, purpose } => {
                update.sensitive = Some(match (hint, purpose) {
                    (WEnum::Value(hint), WEnum::Value(purpose)) => {
                        hint.intersects(ContentHint::HiddenText | ContentHint::SensitiveData)
                            || matches!(purpose, ContentPurpose::Password | ContentPurpose::Pin)
                    }
                    _ => true,
                });
            }
            _ => {}
        }
    }

    pub(crate) fn finish_context(&mut self, id: ObjectId, active: bool) {
        let Some(update) = self.pending.remove(&id) else {
            return;
        };
        if active {
            let sensitive = update.sensitive.unwrap_or_else(|| {
                update.enabled.is_none()
                    && self
                        .context
                        .as_ref()
                        .is_some_and(|(current, sensitive)| *current == id && *sensitive)
            });
            self.context = Some((id, sensitive));
            self.revoke();
            if update.enabled == Some(true) {
                self.native_preedit = false;
                self.native_pending_preedit = None;
                self.native_transaction = false;
            }
        } else if self
            .context
            .as_ref()
            .is_some_and(|(current, _)| *current == id)
        {
            self.reset();
        }
    }

    pub(crate) fn native_edit(&mut self, preedit: Option<bool>) {
        if preedit.is_some() {
            self.native_pending_preedit = preedit;
        }
        self.native_transaction = true;
        self.revoke();
    }

    pub(crate) fn native_done(&mut self) {
        self.native_preedit = self.native_pending_preedit.take().unwrap_or(false);
        self.native_transaction = false;
    }

    pub(crate) fn destroyed(&mut self, id: &ObjectId) {
        self.pending.remove(id);
        if self
            .context
            .as_ref()
            .is_some_and(|(current, _)| current == id)
        {
            self.reset();
        }
    }
}

impl Luma {
    // An ordinary app must be eligible for focus restoration. A Shell surface
    // is never such a target. Only the registered, currently grabbed search
    // popup may borrow the text path, for this particular opening.
    fn remote_text_target(
        &self,
        handle: &TextInputHandle,
    ) -> Option<(ZwpTextInputV3, Option<u64>)> {
        let focused = self.seat.get_keyboard()?.current_focus()?;
        let KeyboardFocus::Wayland(surface) = &focused else {
            return None;
        };
        let window = self.window_for_keyboard_focus(&focused)?;
        let launcher = if self.popup_return_target_valid(&window) {
            None
        } else if self.is_dock(&window) || self.is_menu_bar(&window) {
            Some(self.launcher_input_context()?)
        } else {
            return None;
        };
        let mut current = None;
        handle.with_active_text_input(|input, focus| {
            if focus == surface
                && self.remote_text_input.context.as_ref() == Some(&(input.id(), false))
            {
                current = Some((input.clone(), launcher));
            }
        });
        current
    }

    pub(crate) fn remote_launcher_search(&self) -> Option<u64> {
        if !self.input_method_connected
            || self.session_locked()
            || self.remote_text_input.composing()
        {
            return None;
        }
        let handle = self.seat.user_data().get::<TextInputHandle>()?;
        self.remote_text_target(handle)?.1
    }

    pub(crate) fn remote_text_input_command(
        &mut self,
        request: &Value,
    ) -> Result<Value, &'static str> {
        if !self.remote_input.enabled() || !self.input_method_connected {
            return Err("text_input_disabled");
        }
        if self.session_locked() {
            return Err("text_input_locked");
        }
        let source = self
            .remote_input
            .input_source()
            .ok_or("text_input_changed")?;
        let operation = request["operation"].as_str();
        let ticket = request["ticket"]
            .as_str()
            .and_then(|value| value.parse::<u64>().ok());
        if operation == Some("receipt") {
            let ticket = ticket
                .filter(|ticket| *ticket > 0)
                .ok_or("text_input_invalid")?;
            return Ok(
                json!({"committed": self.remote_text_input.last_commit == Some((ticket, source))}),
            );
        }
        if operation == Some("cancel") {
            if self
                .remote_text_input
                .target
                .as_ref()
                .is_some_and(|target| Some(target.ticket) == ticket && target.source == source)
            {
                self.remote_text_input.revoke();
            }
            return Ok(json!({}));
        }
        if self.remote_text_input.composing() {
            return Err("text_input_busy");
        }
        let handle = self
            .seat
            .user_data()
            .get::<TextInputHandle>()
            .ok_or("text_input_unavailable")?;
        let (input, launcher) = self
            .remote_text_target(handle)
            .ok_or("text_input_unavailable")?;
        let focus_epoch = self.ime_gate.focus_epoch();
        match operation {
            Some("prepare") => {
                let state = &mut self.remote_text_input;
                state.next_ticket = state
                    .next_ticket
                    .checked_add(1)
                    .ok_or("text_input_unavailable")?;
                let ticket = state.next_ticket;
                state.target = Some(Target {
                    ticket,
                    source,
                    focus_epoch,
                    launcher,
                    input,
                });
                Ok(json!({"ticket": ticket.to_string()}))
            }
            Some("commit") => {
                let text = request["text"]
                    .as_str()
                    .filter(|text| {
                        !text.is_empty()
                            && text.len() <= MAX_BYTES
                            && text
                                .chars()
                                .all(|ch| !ch.is_control() || matches!(ch, '\n' | '\r' | '\t'))
                    })
                    .ok_or("text_input_invalid")?;
                let ticket = ticket.ok_or("text_input_changed")?;
                if !self
                    .remote_text_input
                    .target
                    .as_ref()
                    .is_some_and(|target| {
                        target.ticket == ticket
                            && target.source == source
                            && target.focus_epoch == focus_epoch
                            && target.launcher == launcher
                            && target.input == input
                    })
                {
                    return Err("text_input_changed");
                }
                self.remote_text_input.revoke();
                input.commit_string(Some(text.to_owned()));
                handle.done(false);
                self.cancel_pending_protected_paste();
                self.remote_text_input.last_commit = Some((ticket, source));
                self.note_user_activity();
                Ok(json!({}))
            }
            _ => Err("text_input_invalid"),
        }
    }
}
