//! Keep a cancelled X11 press away from the next focused window.
use crate::{pointer_focus::PointerFocus, Luma};
use smithay::{
    backend::input::ButtonState,
    input::pointer::{
        AxisFrame, ButtonEvent, Focus, GestureHoldBeginEvent, GestureHoldEndEvent,
        GesturePinchBeginEvent, GesturePinchEndEvent, GesturePinchUpdateEvent,
        GestureSwipeBeginEvent, GestureSwipeEndEvent, GestureSwipeUpdateEvent, GrabStartData,
        MotionEvent, PointerGrab, PointerHandle, PointerInnerHandle, RelativeMotionEvent,
    },
    reexports::wayland_server::{protocol::wl_pointer::WlPointer, Resource},
    utils::{Logical, Point, SERIAL_COUNTER},
};

// Rootless XWayland keeps held buttons on leave. A later enter releases
// them at the new location, which can activate the old widget. Clear focus
// first, then pair just the downs that this surface actually received.
struct CancelledClick {
    start: GrabStartData<Luma>,
    recipients: Vec<WlPointer>,
    remaining: Vec<u32>,
}

impl Luma {
    pub(crate) fn draining_xwayland_click(pointer: &PointerHandle<Self>) -> bool {
        pointer.with_grab(|_, grab| grab.is::<CancelledClick>()) == Some(true)
    }

    /// Browser reconciliation can release only one lost button. Quarantine
    /// releases the rest, including a grab already being drained.
    pub(crate) fn cancel_xwayland_click(&mut self, time: u32, released: Option<u32>) -> bool {
        if self.pressed_pointer_buttons.is_empty() || self.xwayland_file_drag_has_grab() {
            return false;
        }
        let Some(pointer) = self.seat.get_pointer() else {
            return false;
        };
        let held = pointer.pressed_buttons();
        if held.len() != self.pressed_pointer_buttons.len()
            || !self
                .pressed_pointer_buttons
                .iter()
                .all(|b| held.contains(b))
            || released.is_some_and(|b| !held.contains(&b))
        {
            return false;
        }
        if !Self::draining_xwayland_click(&pointer) {
            let Some((window, _, mut start)) = self.xwayland_implicit_grab() else {
                return false;
            };
            let Some(source) = window.wl_surface() else {
                return false;
            };
            if !pointer
                .current_focus()
                .is_some_and(|focus| focus.surface == source)
            {
                return false;
            }
            // The pointer belongs to XWayland and can outlive the X11
            // window. Keep only the original seat resources. No new binding
            // or replacement X server can receive an orphaned release.
            let Some(client) = source.client() else {
                return false;
            };
            let recipients = pointer.client_pointers(&client).collect();
            start.focus = None;
            pointer.set_grab(
                self,
                CancelledClick {
                    start,
                    recipients,
                    remaining: held.clone(),
                },
                SERIAL_COUNTER.next_serial(),
                Focus::Clear,
            );
        }
        for button in held {
            if released.is_some_and(|requested| button != requested) {
                continue;
            }
            self.pressed_pointer_buttons.remove(&button);
            pointer.button(
                self,
                &ButtonEvent {
                    button,
                    state: ButtonState::Released,
                    serial: SERIAL_COUNTER.next_serial(),
                    time,
                },
            );
        }
        pointer.frame(self);
        true
    }
}

// No application has pointer focus while the cancelled sequence drains.
macro_rules! ignore_gesture {
    ($name:ident, $event:ty) => {
        fn $name(&mut self, _: &mut Luma, _: &mut PointerInnerHandle<'_, Luma>, _: &$event) {}
    };
}

impl PointerGrab<Luma> for CancelledClick {
    fn start_data(&self) -> &GrabStartData<Luma> {
        &self.start
    }

    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        handle.motion(data, None, event);
    }

    fn button(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &ButtonEvent,
    ) {
        if event.state == ButtonState::Released {
            if let Some(index) = self
                .remaining
                .iter()
                .position(|button| *button == event.button)
            {
                self.remaining.swap_remove(index);
                for pointer in &self.recipients {
                    if pointer.is_alive() {
                        pointer.button(
                            event.serial.into(),
                            event.time,
                            event.button,
                            event.state.into(),
                        );
                        if pointer.version() >= 5 {
                            pointer.frame();
                        }
                    }
                }
            }
        }
        if handle.current_pressed().is_empty() {
            // Let the next real motion decide focus. Restoring cached focus
            // here could race the releases in the X server.
            handle.unset_grab(self, data, event.serial, event.time, false);
        }
    }

    fn relative_motion(
        &mut self,
        _: &mut Luma,
        _: &mut PointerInnerHandle<'_, Luma>,
        _: Option<(PointerFocus, Point<f64, Logical>)>,
        _: &RelativeMotionEvent,
    ) {
    }

    fn axis(&mut self, _: &mut Luma, _: &mut PointerInnerHandle<'_, Luma>, _: AxisFrame) {}
    fn frame(&mut self, _: &mut Luma, _: &mut PointerInnerHandle<'_, Luma>) {}
    fn unset(&mut self, _: &mut Luma) {}
    ignore_gesture!(gesture_swipe_begin, GestureSwipeBeginEvent);
    ignore_gesture!(gesture_swipe_update, GestureSwipeUpdateEvent);
    ignore_gesture!(gesture_swipe_end, GestureSwipeEndEvent);
    ignore_gesture!(gesture_pinch_begin, GesturePinchBeginEvent);
    ignore_gesture!(gesture_pinch_update, GesturePinchUpdateEvent);
    ignore_gesture!(gesture_pinch_end, GesturePinchEndEvent);
    ignore_gesture!(gesture_hold_begin, GestureHoldBeginEvent);
    ignore_gesture!(gesture_hold_end, GestureHoldEndEvent);
}
