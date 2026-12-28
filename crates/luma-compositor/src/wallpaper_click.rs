//! Recognize a complete primary click on the exposed desktop.
use serde::{Deserialize, Serialize};
use smithay::{
    backend::input::ButtonState,
    output::Output,
    utils::{Logical, Point},
};

use crate::{shell_gestures::FIRST_BUTTON_CODE, shell_input::InputOrigin, Luma};

const CLICK_SLOP: f64 = 5.0;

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
    }

    pub(crate) fn retire_wallpaper_click(&mut self) {
        self.cancel_wallpaper_click();
        if std::mem::take(&mut self.wallpaper_click.captured) {
            self.pressed_pointer_buttons.remove(&FIRST_BUTTON_CODE);
        }
    }

    pub(crate) fn wallpaper_click_motion(&mut self, point: Option<Point<f64, Logical>>) {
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
        if !configured
            || !self.cursor.inside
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
                .is_none_or(|pointer| pointer.is_grabbed())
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

    pub(crate) fn wallpaper_click_button(
        &mut self,
        button: u32,
        state: ButtonState,
        point: Point<f64, Logical>,
        origin: Option<InputOrigin>,
    ) -> bool {
        if button != FIRST_BUTTON_CODE {
            self.cancel_wallpaper_click();
            return false;
        }
        if state == ButtonState::Released {
            if !std::mem::take(&mut self.wallpaper_click.captured) {
                return false;
            }
            if let Some(press) = self.wallpaper_click.press.take().filter(|press| {
                origin == Some(press.origin)
                    && self.pressed_pointer_buttons.is_empty()
                    && press.near(point)
                    && press.output_revision == self.output_applied_serial
                    && press.workspace_revision == self.workspaces.revision
                    && press.focus_epoch == self.ime_gate.focus_epoch()
                    && press.focus_choice == self.focus_choice_order()
                    && self.wallpaper_click_output(point) == Some(&press.output)
            }) {
                // The Shell can be replaced independently of the input source.
                if self.capture_shell_input_origin() == Some(press.origin) {
                    self.note_host_pointer_focus_choice();
                    self.show_desktop(!self.workspaces.desktop_shown);
                }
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
        self.wallpaper_click.press = Some(Press {
            start: point,
            output,
            output_revision: self.output_applied_serial,
            workspace_revision: self.workspaces.revision,
            focus_epoch: self.ime_gate.focus_epoch(),
            focus_choice: self.focus_choice_order(),
            origin,
        });
        self.wallpaper_click.captured = true;
        true
    }
}
