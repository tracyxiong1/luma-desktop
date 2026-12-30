//! Typed intents from the authenticated active remote input owner only.
//! Window IDs are scoped to a Core epoch. The owner channel supplies that epoch.
use crate::{placement_protocol::Control, shell_actions::ActionState, Luma};
use serde::Deserialize;
use serde_json::Value;
use smithay::desktop::Window;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Intent {
    revision: u64,
    lock: u64,
    configuration: u64,
    active: Value,
    operation: Operation,
}

#[derive(Deserialize)]
#[serde(tag = "action", deny_unknown_fields)]
enum Operation {
    #[serde(rename = "window.activate")]
    Activate { window: u64 },
    #[serde(rename = "window.close")]
    Close { window: u64 },
    #[serde(rename = "window.minimize")]
    Minimize { window: u64 },
    #[serde(rename = "window.maximize")]
    Maximize { window: u64 },
    #[serde(rename = "window.unmaximize")]
    Unmaximize { window: u64 },
    #[serde(rename = "window.move")]
    Move { window: u64, workspace: u64 },
    #[serde(rename = "window.position")]
    Position { window: u64, x: u16, y: u16 },
    #[serde(rename = "workspace.activate")]
    Select { workspace: u64 },
    #[serde(rename = "workspace.create")]
    Create {},
}

impl Luma {
    fn remote_window(&self, id: u64) -> Result<Window, &'static str> {
        self.window_ids
            .iter()
            .find(|(_, n)| **n == id)
            .map(|(w, _)| w)
            .filter(|w| {
                self.can_relocate_window_group(w)
                    && !self.is_trusted_portal_window(w)
                    && self.window_workspace_admitted(w)
                    && self.window_store.restoring(w).is_none()
                    && !self.modal_hint(w)
                    && self.modal_target(w) == **w
            })
            .cloned()
            .ok_or("target_unavailable")
    }

    pub(crate) fn remote_window_action(
        &mut self,
        intent: &Value,
        revision: u64,
    ) -> Result<(), &'static str> {
        if !self.remote_input.enabled()
            || !self.remote_input.allows_input()
            || self.session_locked()
        {
            return Err("remote_input_not_active");
        }
        let intent: Intent =
            serde_json::from_value(intent.clone()).map_err(|_| "invalid_intent")?;
        let active = self.active_window.as_ref();
        if intent.revision != revision
            || intent.lock != self.session_lock.generation
            || intent.configuration != self.output_applied_serial
            || self.pending_output.is_some()
            || self.output_applied_serial != self.output_presented_serial
            || self.space.outputs().count() != 1
            || intent.active != serde_json::json!(active.and_then(|w| self.window_ids.get(w)))
        {
            return Err("inspect_again");
        }
        if self.shell_pid.is_none()
            || self.switcher.active
            || self.overview.scene.is_some()
            || self.workspaces.desktop_shown
            || self.has_shell_popup_grab()
            || self.shell_popup_focus.is_some()
            || !self.seat_ready_for_focus_change()
            || self
                .seat
                .get_keyboard()
                .is_none_or(|k| !k.pressed_keys().is_empty())
            || active.is_some_and(|w| {
                self.modal_hint(w)
                    || self.modal_target(w) != *w
                    || self.is_trusted_portal_window(w)
                    || self.is_content_dialog(w)
            })
        {
            return Err("desktop_busy");
        }
        let applied = match intent.operation {
            Operation::Create {} => self.create_workspace(),
            Operation::Select { workspace } => self.select_workspace(workspace),
            Operation::Move { window, workspace } => {
                let w = self.remote_window(window)?;
                self.move_window_workspace(&w, workspace)
            }
            Operation::Activate { window } => {
                let w = self.remote_window(window)?;
                if !self.enter_window_workspace(&w) {
                    return Err("target_unavailable");
                }
                self.note_focus_choice_without_receipt();
                return match self.activate_with_authority(&w, None) {
                    ActionState::Applied | ActionState::Deferred => Ok(()),
                    _ => Err("target_unavailable"),
                };
            }
            Operation::Close { window } => {
                // Only ask the app to close. A save dialog requires a new decision.
                let w = self.remote_window(window)?;
                self.request_window_close(&w)
            }
            Operation::Minimize { window } => {
                let w = self.remote_window(window)?;
                self.allows_control(&w, Control::Minimize) && self.request_minimize_window(&w)
            }
            Operation::Maximize { window } => {
                let w = self.remote_window(window)?;
                self.allows_control(&w, Control::Maximize) && self.set_window_layout(&w, "maximize")
            }
            Operation::Unmaximize { window } => {
                let w = self.remote_window(window)?;
                self.allows_control(&w, Control::Unmaximize)
                    && self.set_window_layout(&w, "unmaximize")
            }
            Operation::Position { window, x, y } => {
                let w = self.remote_window(window)?;
                let point = (i32::from(x), i32::from(y)).into();
                if self.window_is_constrained(&w)
                    || self.window_controls(&w, false).pending
                    || self.window_group(&w).len() != 1
                    || self.space.element_location(&w).is_none()
                    || self.minimized_windows.contains_key(&w)
                    || !self.on_current_workspace(&w)
                    || self.clamp_window_location(&w, point) != point
                {
                    return Err("position_unavailable");
                }
                self.relocate_window(&w, point);
                self.save_moved_window_placement(&w);
                self.refresh_modal_pointer();
                self.needs_redraw = true;
                true
            }
        };
        applied.then_some(()).ok_or("target_unavailable")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn only_explicit_window_and_workspace_operations() {
        for command in [
            json!({"action":"window.activate"}),
            json!({"action":"window.position", "window":1, "x":-1, "y":0}),
            json!({"action":"window.close", "window":1, "force":true}),
            json!({"action":"workspace.create", "workspace":2}),
            json!({"action":"shell_action", "window":1}),
        ] {
            assert!(serde_json::from_value::<Operation>(command).is_err());
        }
        let mut intent = json!({"revision":1,"configuration":0,"lock":0,"active":null,
                               "operation":{"action":"window.move","window":2,"workspace":1}});
        assert!(serde_json::from_value::<Intent>(intent.clone()).is_ok());
        intent.as_object_mut().unwrap().remove("active");
        assert!(serde_json::from_value::<Intent>(intent).is_err());
    }
}
