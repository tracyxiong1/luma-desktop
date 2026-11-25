//! Bridge a completed native tap into the existing Shell pointer gesture path.
use smithay::{
    backend::input::ButtonState,
    backend::renderer::utils::{with_renderer_surface_state, CommitCounter},
    desktop::PopupUngrabStrategy,
    input::pointer::MotionEvent,
    utils::{Logical, Point, Serial, SERIAL_COUNTER},
};

use crate::{
    pointer_focus::PointerFocus, remote_input::InputSource, shell_input::InputOrigin, Luma,
};

const TAP_SLOP: f64 = 12.0;
const TAP_MILLIS: u32 = 700;
const PRIMARY_BUTTON: u32 = 0x110;

#[derive(PartialEq)]
enum Target {
    Surface(PointerFocus, Point<f64, Logical>, CommitCounter),
    OutsidePopup(Serial),
}

pub(crate) struct ShellTap {
    target: Target,
    start: Point<f64, Logical>,
    current: Point<f64, Logical>,
    time: u32,
    input: InputOrigin,
    focus_epoch: u64,
    input_order: u64,
    model_revision: u64,
}

impl Luma {
    fn shell_tap_target(&self, at: Point<f64, Logical>) -> Option<Target> {
        let pointer = self.seat.get_pointer()?;
        let popup = self.popup_grab.as_ref().filter(|grab| {
            !grab.has_ended() && self.has_shell_popup_grab() && pointer.has_grab(grab.serial())
        });
        if self.session_locked()
            || self.overview.scene.is_some()
            || self.switcher.active
            || !pointer.pressed_buttons().is_empty()
            || (pointer.is_grabbed() && popup.is_none())
        {
            return None;
        }
        if self
            .window_under(at)
            .is_some_and(|(window, _)| self.is_shell(window))
        {
            let (surface, offset) = self.surface_under(at)?;
            let commit =
                with_renderer_surface_state(&surface.surface, |state| state.current_commit())?;
            return Some(Target::Surface(surface, offset, commit));
        }
        popup.map(|grab| Target::OutsidePopup(grab.serial()))
    }

    pub(crate) fn begin_shell_tap(&mut self, at: Point<f64, Logical>, time: u32) -> bool {
        let Some(input) = self
            .capture_shell_input_origin()
            .filter(|input| input.source == InputSource::Native)
        else {
            return false;
        };
        let Some(target) = self.shell_tap_target(at) else {
            // A Shell contact that cannot start a tap must not fall back to
            // Qt's client-side synthesis of a second, unpaired mouse path.
            return self
                .window_under(at)
                .is_some_and(|(window, _)| self.is_shell(window));
        };
        let Some(control) = self.control.as_ref() else {
            return true;
        };
        self.touch_sequence.shell_tap = Some(ShellTap {
            target,
            start: at,
            current: at,
            time,
            input,
            focus_epoch: self.ime_gate.focus_epoch(),
            input_order: self.shell_input.last_order(),
            model_revision: control.revision(),
        });
        true
    }

    pub(crate) fn track_shell_tap(&mut self, at: Option<Point<f64, Logical>>) {
        if let Some(tap) = self.touch_sequence.shell_tap.as_mut() {
            if let Some(at) = at.filter(|at| {
                let delta = *at - tap.start;
                delta.x * delta.x + delta.y * delta.y <= TAP_SLOP * TAP_SLOP
            }) {
                tap.current = at;
            } else {
                self.cancel_shell_tap();
            }
        }
    }

    pub(crate) fn cancel_shell_tap(&mut self) {
        self.touch_sequence.shell_tap = None;
    }

    pub(crate) fn finish_shell_tap(&mut self, time: u32) {
        let Some(tap) = self.touch_sequence.shell_tap.take() else {
            return;
        };
        if time.wrapping_sub(tap.time) > TAP_MILLIS
            || self.capture_shell_input_origin() != Some(tap.input)
            || self.ime_gate.focus_epoch() != tap.focus_epoch
            || self.shell_input.last_order() != tap.input_order
            || self.control.as_ref().map(|control| control.revision()) != Some(tap.model_revision)
            || self.shell_tap_target(tap.start).as_ref() != Some(&tap.target)
            || self.shell_tap_target(tap.current).as_ref() != Some(&tap.target)
        {
            return;
        }
        match tap.target {
            Target::OutsidePopup(_) => {
                if let Some(grab) = self.popup_grab.as_mut() {
                    grab.ungrab(PopupUngrabStrategy::All);
                }
                self.cleanup_popup_grab();
            }
            Target::Surface(surface, offset, _) => {
                let pointer = self.seat.get_pointer().unwrap();
                let position = |location, time| MotionEvent {
                    location,
                    time,
                    serial: SERIAL_COUNTER.next_serial(),
                };
                let focus = Some((surface.clone(), offset));
                pointer.motion(self, focus.clone(), &position(tap.start, tap.time));
                pointer.frame(self);
                if pointer.current_focus().as_ref() != Some(&surface) {
                    return;
                }
                // Both events go through the actual PointerTarget delivery path.
                // Existing receipts bind them to this Shell, source and surface.
                self.route_pointer_button(
                    PRIMARY_BUTTON,
                    ButtonState::Pressed,
                    tap.time,
                    Some(tap.input),
                );
                if tap.start != tap.current {
                    pointer.motion(self, focus, &position(tap.current, time));
                    pointer.frame(self);
                }
                self.route_pointer_button(
                    PRIMARY_BUTTON,
                    ButtonState::Released,
                    time,
                    Some(tap.input),
                );
            }
        }
    }
}
