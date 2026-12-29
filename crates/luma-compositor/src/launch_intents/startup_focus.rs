//! Preserve the focus of a foreground application while it replaces its
//! startup UI. No activation token is issued or made reusable here.
use super::{x11_startup::accepts_startup_focus, InputOrigin, Luma, Window, HOST_TTL};
use std::time::{Duration, Instant};

#[derive(Clone, Copy)]
struct WindowClick {
    floor: u64,
    pid: i32,
    pending_x11: Option<u64>,
}

impl WindowClick {
    fn matches(self, window: u64, binding: Option<u64>) -> bool {
        window >= self.floor && (self.pending_x11.is_none() || self.pending_x11 == binding)
    }

    fn lifetime(self) -> Duration {
        // A new target must qualify during the original click. Only the
        // already verified XRes binding can finish worker registration later.
        if self.pending_x11.is_some() {
            crate::window_owners::CHALLENGE_TTL
        } else {
            Duration::from_secs(1)
        }
    }
}

pub(super) struct StartupFocus {
    instance: u64,
    first: u64,
    client: Option<u64>,
    x11_owner: Option<(u64, i32, u64)>,
    foreground: Option<u64>,
    selected: bool,
    click: Option<WindowClick>,
    workspace: u64,
    origin: InputOrigin,
    order: u64,
    started: Instant,
}

impl Luma {
    fn active_id(&self) -> Option<u64> {
        self.active_window
            .as_ref()
            .and_then(|w| self.window_ids.get(w))
            .copied()
    }

    pub(crate) fn remember_startup_focus(&mut self, id: u64) {
        self.launch_intents.startup_focus = None;
        let Some(launch) = self.launch_intents.launches.get(&id) else {
            return;
        };
        let Some(window) = self.active_window.as_ref() else {
            return;
        };
        let Some(first) = self.active_id() else {
            return;
        };
        if launch.foreground != "consumed"
            || launch.execution != "spawn_once"
            || launch.exec_action_owner.is_some()
            || self.launch_window_instance(window) != Some(launch.instance)
            || !self.launch_owns_connection(launch.instance)
            || self.window_store.parent(window).is_some()
            || self.window_is_fullscreen(window)
        {
            return;
        }
        self.launch_intents.startup_focus = Some(StartupFocus {
            instance: launch.instance,
            first,
            client: self.launch_window_client_generation(window),
            x11_owner: self.verified_x11_owner_process(window),
            foreground: Some(first),
            click: None,
            selected: launch.activation_window.is_some()
                || self.x11_window_startup_id(window).is_some(),
            workspace: self.workspaces.active,
            origin: launch.origin,
            order: self.shell_input.last_order(),
            started: launch.started,
        });
    }

    // A client may create a chooser on another connection in the same
    // process or destroy its setup window before the main role is created.
    pub(crate) fn remember_window_click(
        &mut self,
        next_window: u64,
        origin: InputOrigin,
        started: Instant,
    ) {
        let Some(window) = self.active_window.as_ref() else {
            return;
        };
        let (Some(instance), Some(first)) = (self.launch_window_instance(window), self.active_id())
        else {
            return;
        };
        let client = self.launch_window_client_generation(window);
        let x11_owner = self.verified_x11_owner_process(window);
        let Some(pid) = x11_owner
            .map(|(_, pid, _)| pid)
            .or_else(|| client.and_then(|_| self.window_pid(window)))
        else {
            return;
        };
        if !self.popup_return_target_valid(window) {
            return;
        }
        self.launch_intents.startup_focus = Some(StartupFocus {
            instance,
            first,
            client,
            x11_owner,
            foreground: Some(first),
            selected: false,
            click: Some(WindowClick {
                floor: next_window,
                pid,
                pending_x11: None,
            }),
            workspace: self.workspaces.active,
            origin,
            order: self.shell_input.last_order(),
            started,
        });
    }

    pub(crate) fn cancel_window_click(&mut self) {
        if self
            .launch_intents
            .startup_focus
            .as_ref()
            .is_some_and(|focus| focus.click.is_some())
        {
            self.launch_intents.startup_focus = None;
        }
    }

    // The first window may have disappeared before its successor is mapped.
    // Only follow the automatic fallback, never a subsequent user choice.
    pub(crate) fn startup_window_withdrawn(&mut self, window: &Window) {
        let active = self.active_id();
        if let Some(startup) = self.launch_intents.startup_focus.as_mut() {
            if self.window_ids.get(window) == Some(&startup.first) {
                startup.foreground = active;
            }
        }
    }

    fn take_startup_focus(&mut self, window: &Window) -> bool {
        let Some(startup) = self.launch_intents.startup_focus.as_ref() else {
            return false;
        };
        if startup.order != self.shell_input.last_order()
            || startup.workspace != self.workspaces.active
            || startup.started.elapsed() >= startup.click.map_or(HOST_TTL, WindowClick::lifetime)
            || Some(startup.origin) != self.capture_shell_input_origin()
        {
            self.launch_intents.startup_focus = None;
            return false;
        }
        if startup.foreground != self.active_id()
            || (startup.selected && startup.foreground == Some(startup.first))
            || self
                .window_ids
                .get(window)
                .is_none_or(|id| *id <= startup.first)
            || self
                .launch_intents
                .instances
                .get(&startup.instance)
                .is_none_or(|slot| slot.retired)
            || !self.window_workspace_admitted(window)
            || !self.on_current_workspace(window)
            || !accepts_startup_focus(window)
            || self.window_is_fullscreen(window)
        {
            return false;
        }
        // All X11 clients share the same Wayland connection, so require the
        // process proven by XRes and the original worker-held launch instance.
        let instance = self.launch_window_instance(window);
        if let Some(mut click) = startup.click {
            let binding = self.window_owners.x11_binding_id(window);
            if !click.matches(self.window_ids[window], binding) {
                return false;
            }
            if startup.x11_owner.is_some() {
                if startup.foreground == Some(startup.first)
                    || self.verified_x11_owner_process(window) != startup.x11_owner
                {
                    return false;
                }
                // XRes admission and worker_bind_window use separate requests.
                // Pin the verified role without granting focus or renewing the
                // click. Recheck the full decision when the worker binds it.
                if instance.is_none()
                    && self.workspace_owner_instance(window) == Some(startup.instance)
                {
                    click.pending_x11 = binding;
                    self.launch_intents.startup_focus.as_mut().unwrap().click = Some(click);
                    return false;
                }
            } else if window.toplevel().is_none() || self.window_pid(window) != Some(click.pid) {
                return false;
            }
        }
        if instance != Some(startup.instance) {
            return false;
        }
        if startup.click.is_some() {
            self.note_focus_choice_without_receipt();
            return true;
        }
        let same = match (startup.client, startup.x11_owner) {
            (Some(client), None) => self.launch_window_client_generation(window) == Some(client),
            (None, Some(owner)) => self.verified_x11_owner_process(window) == Some(owner),
            _ => false,
        };
        if same {
            let startup = self.launch_intents.startup_focus.as_mut().unwrap();
            startup.first = self.window_ids[window];
            startup.foreground = Some(startup.first);
            startup.selected = true;
        }
        same
    }

    pub(crate) fn take_new_window_focus(&mut self, window: &Window) -> bool {
        self.take_gesture_focus(window)
            || self.take_startup_focus(window)
            || self.foreground_embedded_dialog(window)
    }

    pub(crate) fn resume_mapped_window_focus(&mut self, window: &Window) {
        if !self.mapped_windows.contains(window)
            || self.active_window.as_ref() == Some(window)
            || !self.window_has_buffer(window)
            || !self.window_workspace_admitted(window)
            || self.minimized_windows.contains_key(window)
            || self.window_store.restoring(window).is_some()
            || !self.on_current_workspace(window)
            || !accepts_startup_focus(window)
        {
            return;
        }
        // A first buffer can precede either proof. Apply the same transient
        // policy as first map once the owner is admitted.
        if let Some(parent) = self.window_store.parent(window) {
            if self.active_window.as_ref() == Some(parent)
                && self.trusted_transient_relation(window, parent)
            {
                self.activate(window);
            }
        } else if self.take_startup_focus(window) || self.foreground_embedded_dialog(window) {
            self.activate(window);
        } else {
            self.resume_gesture_focus(window);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_reserved_x11_binding_can_finish_after_the_click_deadline() {
        let mut click = WindowClick {
            floor: 5,
            pid: 42,
            pending_x11: None,
        };
        assert!(!click.matches(4, Some(7)));
        assert!(click.matches(5, None));
        assert_eq!(click.lifetime(), Duration::from_secs(1));
        click.pending_x11 = Some(7);
        assert!(click.matches(5, Some(7)));
        assert!(!click.matches(5, None));
        assert!(!click.matches(5, Some(8)));
        assert!(!click.matches(6, Some(8)));
        assert_eq!(click.lifetime(), Duration::from_secs(2));
    }
}
