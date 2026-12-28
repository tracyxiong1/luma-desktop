//! Window action availability shared by the snapshot, owned title bars and dispatch.
//! A pending mode change can be superseded. A size-only configure cannot.
use crate::{placement_protocol::Control, Luma};
use smithay::desktop::Window;

#[derive(Clone, Copy, Default, PartialEq)]
pub(crate) struct Mode {
    pub axes: (bool, bool),
    pub fullscreen: bool,
}

pub(crate) struct WindowControls {
    pub applied: Mode,
    pub pending: bool,
    pub requested: Option<Mode>,
    pub available: Control,
}

impl WindowControls {
    fn resolve(&self, offered: Control, minimized: bool, restoring: bool) -> Control {
        let minimize = offered & Control::Minimize;
        if restoring {
            // A second minimize cancels an X11 restore before its first buffer.
            return minimize;
        }
        let mode = match (self.pending, self.requested) {
            (true, Some(mode)) => mode,
            (true, None) => return Control::empty(),
            _ => self.applied,
        };
        let mut allowed = Control::empty();
        if !minimized && !self.pending {
            allowed |= minimize;
        }
        if mode.fullscreen {
            allowed |= Control::Unfullscreen;
            if minimized || !self.pending {
                return allowed;
            }
        } else if !minimized {
            allowed |= offered & Control::Fullscreen;
        }
        if mode.axes.0 || mode.axes.1 {
            allowed |= Control::Unmaximize;
        }
        if !minimized && mode.axes != (true, true) {
            allowed |= offered & Control::Maximize;
        }
        allowed
    }
}

impl Luma {
    pub(crate) fn window_controls(&self, window: &Window, blocked: bool) -> WindowControls {
        let maximized = self.window_is_maximized(window);
        let applied = Mode {
            axes: if maximized {
                (true, true)
            } else {
                self.x11_applied_layout(window).0
            },
            fullscreen: self.window_is_fullscreen(window),
        };
        let pending = self
            .window_layouts
            .get(window)
            .filter(|layout| layout.is_pending());
        let requested = pending.and_then(|layout| {
            let mode = Mode {
                axes: layout.maximized,
                fullscreen: layout.fullscreen,
            };
            (layout.fullscreen_transfer || (layout.transfer_output.is_none() && mode != applied))
                .then_some(mode)
        });
        let mut controls = WindowControls {
            applied,
            requested,
            pending: pending.is_some(),
            available: Control::empty(),
        };
        if !blocked
            && self.mapped_windows.contains(window)
            && !self.is_shell(window)
            && !window
                .x11_surface()
                .is_some_and(|x| x.is_override_redirect())
        {
            controls.available = controls.resolve(
                Self::offered_controls(window),
                self.minimized_windows.contains_key(window),
                self.window_store.restoring(window).is_some(),
            );
        }
        controls
    }

    pub(crate) fn allows_control(&self, window: &Window, control: Control) -> bool {
        self.window_controls(window, self.modal_target(window) != *window)
            .available
            .contains(control)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn controls_follow_pending_transitions_and_preserve_restore() {
        let mut state = WindowControls {
            applied: Mode::default(),
            requested: None,
            pending: false,
            available: Control::empty(),
        };
        let all = Control::Minimize | Control::Maximize | Control::Fullscreen;
        assert_eq!(state.resolve(all, false, false), all);
        assert_eq!(
            state.resolve(Control::empty(), false, false),
            Control::empty()
        );
        state.applied.axes = (true, false);
        assert_eq!(state.resolve(all, false, false), all | Control::Unmaximize);
        state.pending = true;
        assert!(state.resolve(all, false, false).is_empty());
        state.requested = Some(Mode {
            axes: (true, true),
            fullscreen: true,
        });
        assert_eq!(
            state.resolve(all, false, false),
            Control::Unmaximize | Control::Unfullscreen
        );
        state.pending = false;
        state.applied = state.requested.take().unwrap();
        assert_eq!(
            state.resolve(Control::empty(), false, false),
            Control::Unfullscreen
        );
        assert_eq!(state.resolve(all, true, false), Control::Unfullscreen);
        assert_eq!(state.resolve(all, true, true), Control::Minimize);
    }
}
