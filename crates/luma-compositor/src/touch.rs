use std::collections::HashSet;

use smithay::{
    backend::input::TouchSlot,
    desktop::Window,
    input::touch::{DownEvent, MotionEvent, UpEvent},
    utils::{IsAlive, Logical, Point, SERIAL_COUNTER},
};

use crate::{pointer_focus::PointerFocus, window_layout::WindowFit, Luma};

struct TouchTarget {
    window: Window,
    focus: PointerFocus,
    origin: Point<f64, Logical>,
    fit: Option<WindowFit>,
}

impl TouchTarget {
    fn event_position(&self, position: Point<f64, Logical>) -> Point<f64, Logical> {
        self.focus.touch_position(position, self.origin)
    }
}

#[derive(Default)]
pub(crate) struct TouchSequence {
    slots: HashSet<TouchSlot>,
    target: Option<TouchTarget>,
    pub(crate) caption: Option<crate::xwayland::CaptionTouch>,
    pub(crate) shell_tap: Option<crate::shell_tap::ShellTap>,
    pub(crate) workspace_swipe: Option<crate::touch_workspace::TouchWorkspaceSwipe>,
}

impl TouchSequence {
    pub(crate) fn is_idle(&self) -> bool {
        self.slots.is_empty()
    }
}

impl Luma {
    pub(crate) fn validate_touch_target(&mut self) {
        if !self.x11_caption_touch_valid()
            || self.touch_sequence.target.as_ref().is_some_and(|target| {
                !target.focus.alive()
                    || !self.window_is_presented(&target.window)
                    || self.modal_target(&target.window) != target.window
                    || self.presentation_fit(&target.window) != target.fit
                    || self.overview.scene.is_some()
                    || self.popup_grab.is_some()
            })
        {
            self.cancel_touch_sequence();
        }
    }

    pub(crate) fn touch_down(
        &mut self,
        slot: TouchSlot,
        position: Option<Point<f64, Logical>>,
        time: u32,
    ) {
        self.cancel_wallpaper_click();
        self.cancel_hot_corner_dwell();
        self.validate_touch_target();
        let first = self.touch_sequence.slots.is_empty();
        if !self.touch_sequence.slots.insert(slot) {
            return;
        }
        if !first {
            self.cancel_shell_tap();
            self.cancel_x11_caption_touch();
        }
        let Some(location) = position else {
            self.cancel_touch_sequence();
            return;
        };
        if first
            && (self.screen_keyboard_touch_down(slot, location)
                || self.begin_shell_tap(location, time)
                || self.begin_x11_caption_touch(slot, location, time)
                || self.begin_touch_workspace(slot, location))
        {
            return;
        }
        if !first {
            self.extend_touch_workspace(slot, location);
        }
        let mut focus = None;
        if first && self.overview.scene.is_none() && self.popup_grab.is_none() {
            if let Some(window) = self
                .window_under(location)
                .map(|(window, _)| window.clone())
            {
                // Resolve the target before activation changes stacking. A tap
                // on a blocked parent may focus the modal, but must not become
                // a touch on a dialog that moves in front of the contact.
                let under = self.surface_under(location);
                if under.is_none() && self.modal_target(&window) == window {
                    return;
                }
                self.focus_touched_window(&window);
                if let Some((target, origin)) = under {
                    focus = Some((target.surface.clone(), origin));
                    self.touch_sequence.target = Some(TouchTarget {
                        fit: self.presentation_fit(&window),
                        window,
                        focus: target,
                        origin,
                    });
                }
            }
        }
        if let Some(target) = self.touch_sequence.target.as_ref() {
            let location = target.event_position(location);
            let touch = self.seat.get_touch().unwrap();
            // The implicit touch grab keeps later contacts on the original surface.
            touch.down(
                self,
                focus,
                &DownEvent {
                    slot,
                    location,
                    time,
                    serial: SERIAL_COUNTER.next_serial(),
                },
            );
            touch.frame(self);
        }
    }

    pub(crate) fn focus_touched_window(&mut self, window: &Window) {
        if !self.is_shell(window) {
            self.cancel_ime_gate_for_pointer();
            self.flush_system_prefix();
            self.cancel_switcher_input();
            self.claim_window_workspace(window);
            self.note_focus_choice_without_receipt();
            self.activate(window);
        }
    }

    pub(crate) fn touch_motion(
        &mut self,
        slot: TouchSlot,
        position: Option<Point<f64, Logical>>,
        time: u32,
    ) {
        self.validate_touch_target();
        self.screen_keyboard_touch_motion(slot, position);
        if !self.touch_sequence.slots.contains(&slot) {
            return;
        }
        self.track_shell_tap(position);
        self.update_x11_caption_touch(slot, position);
        self.update_touch_workspace(slot, position);
        if let Some((location, target)) = position.zip(self.touch_sequence.target.as_ref()) {
            let location = target.event_position(location);
            let touch = self.seat.get_touch().unwrap();
            touch.motion(
                self,
                None,
                &MotionEvent {
                    slot,
                    location,
                    time,
                },
            );
            touch.frame(self);
        }
    }

    pub(crate) fn touch_up(&mut self, slot: TouchSlot, time: u32) {
        self.validate_touch_target();
        if !self.touch_sequence.slots.remove(&slot) {
            return;
        }
        self.screen_keyboard_touch_up(slot, time);
        self.finish_shell_tap(time);
        self.finish_x11_caption_touch(slot, time);
        self.release_touch_workspace(self.touch_sequence.slots.is_empty());
        if self.touch_sequence.target.is_some() {
            let touch = self.seat.get_touch().unwrap();
            touch.up(
                self,
                &UpEvent {
                    slot,
                    time,
                    serial: SERIAL_COUNTER.next_serial(),
                },
            );
            touch.frame(self);
        }
        if self.touch_sequence.slots.is_empty() {
            self.touch_sequence.target = None;
        }
    }

    pub(crate) fn cancel_touch_sequence(&mut self) {
        self.screen_keyboard.cancel_touch();
        self.cancel_shell_tap();
        self.cancel_x11_caption_touch();
        self.cancel_touch_workspace();
        self.touch_sequence.slots.clear();
        if self.touch_sequence.target.take().is_some() {
            self.seat.get_touch().unwrap().cancel(self);
        }
    }

    pub(crate) fn cancel_window_touch(&mut self, window: &Window) {
        if self
            .touch_sequence
            .caption
            .as_ref()
            .is_some_and(|touch| touch.targets(window))
        {
            self.cancel_touch_sequence();
            return;
        }
        if self
            .touch_sequence
            .target
            .as_ref()
            .is_some_and(|target| &target.window == window)
        {
            self.cancel_touch_sequence();
        }
    }
}
