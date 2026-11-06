//! Observe a button only after pointer grabs have chosen its actual recipient.
use std::borrow::Cow;

use smithay::{
    desktop::PopupKind,
    input::{
        pointer::{
            AxisFrame, ButtonEvent, GestureHoldBeginEvent, GestureHoldEndEvent,
            GesturePinchBeginEvent, GesturePinchEndEvent, GesturePinchUpdateEvent,
            GestureSwipeBeginEvent, GestureSwipeEndEvent, GestureSwipeUpdateEvent, MotionEvent,
            PointerTarget, RelativeMotionEvent,
        },
        Seat,
    },
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{IsAlive, Serial},
    wayland::seat::WaylandFocus,
};

use crate::{focus::KeyboardFocus, Luma};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PointerFocus(pub WlSurface);

impl IsAlive for PointerFocus {
    fn alive(&self) -> bool {
        self.0.alive()
    }
}

impl WaylandFocus for PointerFocus {
    fn wl_surface(&self) -> Option<Cow<'_, WlSurface>> {
        Some(Cow::Borrowed(&self.0))
    }
}

impl From<WlSurface> for PointerFocus {
    fn from(surface: WlSurface) -> Self {
        Self(surface)
    }
}

impl From<KeyboardFocus> for PointerFocus {
    fn from(focus: KeyboardFocus) -> Self {
        Self(focus.into())
    }
}

impl From<PopupKind> for PointerFocus {
    fn from(popup: PopupKind) -> Self {
        Self(popup.wl_surface().clone())
    }
}

impl PointerTarget<Luma> for PointerFocus {
    fn enter(&self, seat: &Seat<Luma>, data: &mut Luma, event: &MotionEvent) {
        PointerTarget::<Luma>::enter(&self.0, seat, data, event);
    }

    fn motion(&self, seat: &Seat<Luma>, data: &mut Luma, event: &MotionEvent) {
        PointerTarget::<Luma>::motion(&self.0, seat, data, event);
    }

    fn relative_motion(&self, seat: &Seat<Luma>, data: &mut Luma, event: &RelativeMotionEvent) {
        PointerTarget::<Luma>::relative_motion(&self.0, seat, data, event);
    }

    fn button(&self, seat: &Seat<Luma>, data: &mut Luma, event: &ButtonEvent) {
        // PointerTarget runs under Smithay's pointer lock. The receipt callback
        // must only inspect its captured origin and external resource metadata.
        data.issue_shell_button(seat, &self.0, event);
        PointerTarget::<Luma>::button(&self.0, seat, data, event);
    }

    fn axis(&self, seat: &Seat<Luma>, data: &mut Luma, frame: AxisFrame) {
        PointerTarget::<Luma>::axis(&self.0, seat, data, frame);
    }

    fn frame(&self, seat: &Seat<Luma>, data: &mut Luma) {
        PointerTarget::<Luma>::frame(&self.0, seat, data);
    }

    fn gesture_swipe_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureSwipeBeginEvent,
    ) {
        PointerTarget::<Luma>::gesture_swipe_begin(&self.0, seat, data, event);
    }

    fn gesture_swipe_update(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureSwipeUpdateEvent,
    ) {
        PointerTarget::<Luma>::gesture_swipe_update(&self.0, seat, data, event);
    }

    fn gesture_swipe_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GestureSwipeEndEvent) {
        PointerTarget::<Luma>::gesture_swipe_end(&self.0, seat, data, event);
    }

    fn gesture_pinch_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GesturePinchBeginEvent,
    ) {
        PointerTarget::<Luma>::gesture_pinch_begin(&self.0, seat, data, event);
    }

    fn gesture_pinch_update(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GesturePinchUpdateEvent,
    ) {
        PointerTarget::<Luma>::gesture_pinch_update(&self.0, seat, data, event);
    }

    fn gesture_pinch_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GesturePinchEndEvent) {
        PointerTarget::<Luma>::gesture_pinch_end(&self.0, seat, data, event);
    }

    fn gesture_hold_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureHoldBeginEvent,
    ) {
        PointerTarget::<Luma>::gesture_hold_begin(&self.0, seat, data, event);
    }

    fn gesture_hold_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GestureHoldEndEvent) {
        PointerTarget::<Luma>::gesture_hold_end(&self.0, seat, data, event);
    }

    fn leave(&self, seat: &Seat<Luma>, data: &mut Luma, serial: Serial, time: u32) {
        PointerTarget::<Luma>::leave(&self.0, seat, data, serial, time);
    }

    fn replace(
        &self,
        replaced: PointerFocus,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &MotionEvent,
    ) {
        PointerTarget::<Luma>::replace(&self.0, replaced, seat, data, event);
    }
}
