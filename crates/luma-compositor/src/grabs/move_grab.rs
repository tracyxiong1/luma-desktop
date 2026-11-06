// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use crate::Luma;
use smithay::{
    desktop::Window,
    input::pointer::{
        AxisFrame, ButtonEvent, GestureHoldBeginEvent, GestureHoldEndEvent, GesturePinchBeginEvent,
        GesturePinchEndEvent, GesturePinchUpdateEvent, GestureSwipeBeginEvent,
        GestureSwipeEndEvent, GestureSwipeUpdateEvent, GrabStartData as PointerGrabStartData,
        MotionEvent, PointerGrab, PointerInnerHandle, RelativeMotionEvent,
    },
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{Logical, Point},
};

pub struct MoveSurfaceGrab {
    pub start_data: PointerGrabStartData<Luma>,
    /// None drains a cancelled press sequence until all buttons are released.
    pub window: Option<Window>,
    pub initial_window_location: Point<i32, Logical>,
}

impl PointerGrab<Luma> for MoveSurfaceGrab {
    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _focus: Option<(WlSurface, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        // While the grab is active, no client has pointer focus
        handle.motion(data, None, event);

        if self
            .window
            .as_ref()
            .is_some_and(|w| !data.mapped_windows.contains(w))
        {
            self.window = None;
        }
        let Some(window) = self.window.as_ref() else {
            return;
        };

        let delta = event.location - self.start_data.location;
        let new_location = self.initial_window_location.to_f64() + delta;
        if let Some(x11) = window.x11_surface() {
            let _ = x11.configure(smithay::utils::Rectangle::new(
                new_location.to_i32_round(),
                window.geometry().size,
            ));
        }
        data.space
            .map_element(window.clone(), new_location.to_i32_round(), false);
    }

    fn relative_motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        focus: Option<(WlSurface, Point<f64, Logical>)>,
        event: &RelativeMotionEvent,
    ) {
        handle.relative_motion(data, focus, event);
    }

    fn button(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &ButtonEvent,
    ) {
        handle.button(data, event);

        // The button is a button code as defined in the
        // Linux kernel's linux/input-event-codes.h header file, e.g. BTN_LEFT.
        const BTN_LEFT: u32 = 0x110;

        if (self.window.is_none() && handle.current_pressed().is_empty())
            || (self.window.is_some() && !handle.current_pressed().contains(&BTN_LEFT))
        {
            // No more buttons are pressed, release the grab.
            handle.unset_grab(self, data, event.serial, event.time, true);
        }
    }

    fn axis(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        details: AxisFrame,
    ) {
        handle.axis(data, details)
    }

    fn frame(&mut self, data: &mut Luma, handle: &mut PointerInnerHandle<'_, Luma>) {
        handle.frame(data);
    }

    fn gesture_swipe_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeBeginEvent,
    ) {
        handle.gesture_swipe_begin(data, event)
    }

    fn gesture_swipe_update(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeUpdateEvent,
    ) {
        handle.gesture_swipe_update(data, event)
    }

    fn gesture_swipe_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureSwipeEndEvent,
    ) {
        handle.gesture_swipe_end(data, event)
    }

    fn gesture_pinch_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchBeginEvent,
    ) {
        handle.gesture_pinch_begin(data, event)
    }

    fn gesture_pinch_update(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchUpdateEvent,
    ) {
        handle.gesture_pinch_update(data, event)
    }

    fn gesture_pinch_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GesturePinchEndEvent,
    ) {
        handle.gesture_pinch_end(data, event)
    }

    fn gesture_hold_begin(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureHoldBeginEvent,
    ) {
        handle.gesture_hold_begin(data, event)
    }

    fn gesture_hold_end(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        event: &GestureHoldEndEvent,
    ) {
        handle.gesture_hold_end(data, event)
    }

    fn start_data(&self) -> &PointerGrabStartData<Luma> {
        &self.start_data
    }

    fn unset(&mut self, _data: &mut Luma) {}
}
