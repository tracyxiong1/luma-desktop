//! Keep primary wallpaper clicks distinct from a real secondary-button menu.
use serde::{Deserialize, Serialize};
use smithay::{
    backend::input::ButtonState,
    desktop::WindowSurfaceType,
    output::Output,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{Logical, Point},
};

use crate::{
    pointer_focus::PointerFocus,
    shell_gestures::{GestureKind, FIRST_BUTTON_CODE},
    shell_input::InputOrigin,
    Luma,
};

const CLICK_SLOP: f64 = 5.0;
const SECONDARY: u32 = 0x111;

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Mode {
    #[default]
    Off,
    Always,
    GroupedWork,
}

#[derive(Default)]
pub(crate) struct WallpaperClick {
    pub(crate) mode: Mode,
    press: Option<Press>,
    captured: bool,
    menu: Option<(Press, WlSurface)>,
}

struct Press {
    start: Point<f64, Logical>,
    output: Output,
    output_revision: u64,
    workspace_revision: u64,
    focus_epoch: u64,
    focus_choice: u64,
    origin: InputOrigin,
}

impl Press {
    fn near(&self, position: Point<f64, Logical>) -> bool {
        let delta = position - self.start;
        delta.x * delta.x + delta.y * delta.y <= CLICK_SLOP * CLICK_SLOP
    }

    fn current(&self, state: &Luma, origin: Option<InputOrigin>) -> bool {
        origin == Some(self.origin)
            && self.output_revision == state.output_applied_serial
            && self.workspace_revision == state.workspaces.revision
            && self.focus_epoch == state.ime_gate.focus_epoch()
            && self.focus_choice == state.focus_choice_order()
            // The shell can be replaced independently of the input source.
            && state.capture_shell_input_origin() == origin
    }
}

impl Luma {
    pub(crate) fn set_wallpaper_click_mode(&mut self, mode: Mode) {
        if self.wallpaper_click.mode != mode {
            self.cancel_wallpaper_click();
            self.wallpaper_click.mode = mode;
        }
    }

    pub(crate) fn cancel_wallpaper_click(&mut self) {
        // The original press did not reach a client. Drain its matching release
        // even when the click can no longer change the desktop scene.
        self.wallpaper_click.press = None;
        if self.wallpaper_click.menu.take().is_some() {
            // The button still belongs to the original Wayland grab. Cancel
            // only its ability to authorize a menu, never swallow its release.
            self.shell_input.cancel_held(GestureKind::Button, SECONDARY);
        }
    }

    pub(crate) fn retire_wallpaper_click(&mut self) {
        self.cancel_wallpaper_click();
        if std::mem::take(&mut self.wallpaper_click.captured) {
            self.pressed_pointer_buttons.remove(&FIRST_BUTTON_CODE);
        }
    }

    pub(crate) fn wallpaper_click_motion(&mut self, point: Option<Point<f64, Logical>>) {
        if self
            .wallpaper_click
            .menu
            .as_ref()
            .is_some_and(|(press, _)| {
                !point.is_some_and(|p| {
                    press.near(p) && self.exposed_wallpaper(p, true) == Some(&press.output)
                })
            })
        {
            self.cancel_wallpaper_click();
        }
        if self.wallpaper_click.press.as_ref().is_some_and(|press| {
            !point.is_some_and(|point| {
                press.near(point) && self.wallpaper_click_output(point) == Some(&press.output)
            })
        }) {
            self.cancel_wallpaper_click();
        }
    }

    fn wallpaper_click_output(&self, point: Point<f64, Logical>) -> Option<&Output> {
        let configured = match self.wallpaper_click.mode {
            Mode::Off => false,
            Mode::Always => true,
            Mode::GroupedWork => self.grouped_work.enabled,
        };
        if !configured {
            return None;
        }
        self.exposed_wallpaper(point, false)
    }

    fn exposed_wallpaper(&self, point: Point<f64, Logical>, held: bool) -> Option<&Output> {
        if !self.cursor.inside
            || self.session_locked()
            || self.system_keys.remote_input_cleanup
            || !self.system_keys.physical_idle()
            || self.switcher.active
            || self.overview.scene.is_some()
            || self.screen_keyboard_visible()
            || self.popup_grab.is_some()
            || self.active_shell_popup().is_some()
            || !self.touch_sequence.is_idle()
            || self.host_pointer_gesture.is_some()
            || self.has_deferred_pointer_motion()
            || self
                .seat
                .get_pointer()
                .is_none_or(|pointer| !held && pointer.is_grabbed())
        {
            return None;
        }
        let output = self.output_at(point)?;
        (self.foreground_fullscreen_on(output).is_none()
            && self.grouped_work_card_at(point).is_none()
            && self.window_under(point).is_none()
            && self.frame_resize_border_at(point).is_none())
        .then_some(output)
    }

    // Called before the input ledger observes this edge. Only the actual
    // secondary press can target the backdrop. Ordinary pointer focus,
    // wheel, drag and primary-button hit testing never see this root.
    pub(crate) fn wallpaper_menu_target(
        &mut self,
        button: u32,
        pressed: bool,
        point: Point<f64, Logical>,
        origin: Option<InputOrigin>,
    ) -> Option<(PointerFocus, Point<f64, Logical>)> {
        if let Some((press, surface)) = self.wallpaper_click.menu.take() {
            if pressed
                || button != SECONDARY
                || !press.current(self, origin)
                || self.pressed_pointer_buttons.len() != 1
                || !press.near(point)
                || self.exposed_wallpaper(point, true) != Some(&press.output)
                || self
                    .seat
                    .get_pointer()
                    .and_then(|p| p.current_focus())
                    .is_none_or(|f| f.surface != surface)
            {
                self.shell_input.cancel_held(GestureKind::Button, SECONDARY);
            }
            return None;
        }
        let origin = origin?;
        if !pressed
            || button != SECONDARY
            || !self.pressed_pointer_buttons.is_empty()
            || Some(origin) != self.capture_shell_input_origin()
        {
            return None;
        }
        let output = self.exposed_wallpaper(point, false)?.clone();
        let window = self
            .space
            .elements()
            .rev()
            .find(|w| self.is_wallpaper(w) && self.window_is_presented_on(w, &output, None))?;
        let location = self.space.element_location(window)? - window.geometry().loc;
        let (surface, offset) =
            window.surface_under(point - location.to_f64(), WindowSurfaceType::TOPLEVEL)?;
        if window.toplevel()?.wl_surface() != &surface {
            return None;
        }
        let press = self.wallpaper_press(point, output, origin);
        self.wallpaper_click.menu = Some((press, surface.clone()));
        Some((surface.into(), (location + offset).to_f64()))
    }

    fn wallpaper_press(
        &self,
        start: Point<f64, Logical>,
        output: Output,
        origin: InputOrigin,
    ) -> Press {
        Press {
            start,
            output,
            output_revision: self.output_applied_serial,
            workspace_revision: self.workspaces.revision,
            focus_epoch: self.ime_gate.focus_epoch(),
            focus_choice: self.focus_choice_order(),
            origin,
        }
    }

    pub(crate) fn wallpaper_click_button(
        &mut self,
        button: u32,
        state: ButtonState,
        point: Point<f64, Logical>,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != FIRST_BUTTON_CODE {
            self.wallpaper_click.press = None;
            return false;
        }
        if state == ButtonState::Released {
            if !std::mem::take(&mut self.wallpaper_click.captured) {
                return false;
            }
            if self.wallpaper_click.press.take().is_some_and(|press| {
                press.current(self, origin)
                    && self.pressed_pointer_buttons.is_empty()
                    && press.near(point)
                    && self.wallpaper_click_output(point) == Some(&press.output)
            }) {
                self.note_host_pointer_focus_choice();
                self.show_desktop(!self.workspaces.desktop_shown);
            }
            return true;
        }
        if self.wallpaper_click.captured {
            self.cancel_wallpaper_click();
            return true;
        }
        let Some(origin) = origin.filter(|_| self.pressed_pointer_buttons.len() == 1) else {
            return false;
        };
        let Some(output) = self.wallpaper_click_output(point).cloned() else {
            return false;
        };
        self.wallpaper_click.press = Some(self.wallpaper_press(point, output, origin));
        self.wallpaper_click.captured = true;
        true
    }
}
