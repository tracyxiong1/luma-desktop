//! Observe a button only after pointer grabs have chosen its actual recipient.
use std::borrow::Cow;

use smithay::{
    backend::input::{AxisSource, ButtonState},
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
    utils::{IsAlive, Logical, Point, Serial},
    wayland::{compositor::get_parent, seat::WaylandFocus},
};

use crate::{
    focus::KeyboardFocus, pointer_gestures::BrowserPinch, remote_input::InputSource,
    scrolling::Scrolling, shell_input::InputEvent, Luma,
};

#[derive(Clone, Debug)]
pub struct PointerFocus {
    pub(crate) surface: WlSurface,
    projection: Option<SurfaceProjection>,
}

#[derive(Clone, Debug)]
struct SurfaceProjection {
    origin: Point<f64, Logical>,
    delta: Point<f64, Logical>,
    scale: f64,
}

impl PartialEq for PointerFocus {
    fn eq(&self, other: &Self) -> bool {
        self.surface == other.surface
    }
}

impl Eq for PointerFocus {}

impl PointerFocus {
    /// Supply an origin that also works for Smithay's data-device drag path,
    /// which translates each event by its current hit-test origin.
    pub(crate) fn fitted(
        surface: WlSurface,
        point: Point<f64, Logical>,
        origin: Point<f64, Logical>,
        scale: f64,
    ) -> (Self, Point<f64, Logical>) {
        let event_origin = point - (point - origin).downscale(scale);
        (
            Self {
                surface,
                projection: Some(SurfaceProjection {
                    origin,
                    delta: origin - event_origin,
                    scale,
                }),
            },
            event_origin,
        )
    }

    pub(crate) fn displayed_origin(
        &self,
        event_origin: Point<f64, Logical>,
    ) -> Point<f64, Logical> {
        self.projection
            .as_ref()
            .map_or(event_origin, |fit| fit.origin)
    }

    pub(crate) fn touch_position(
        &self,
        point: Point<f64, Logical>,
        event_origin: Point<f64, Logical>,
    ) -> Point<f64, Logical> {
        self.projection.as_ref().map_or(point, |fit| {
            event_origin + (point - fit.origin).downscale(fit.scale)
        })
    }

    fn local_motion(&self, event: &MotionEvent) -> MotionEvent {
        // An implicit click grab retains its initial origin on later motions.
        MotionEvent {
            location: self.projection.as_ref().map_or(event.location, |fit| {
                (event.location - fit.delta).downscale(fit.scale)
            }),
            ..event.clone()
        }
    }

    fn local_delta(&self, delta: Point<f64, Logical>) -> Point<f64, Logical> {
        self.projection
            .as_ref()
            .map_or(delta, |fit| delta.downscale(fit.scale))
    }

    fn finish_browser_pinch(&self, seat: &Seat<Luma>, data: &mut Luma, time: u32, cancelled: bool) {
        let pinch = data
            .browser_pinch
            .take_if(|pinch| pinch.matches(&self.surface));
        if cancelled {
            if let Some(event) = pinch.and_then(|pinch| pinch.reset(time)) {
                // Apply the neutral transform before delivering the cancellation
                // to browsers that keep applied viewport changes on pinch end.
                PointerTarget::<Luma>::gesture_pinch_update(&self.surface, seat, data, &event);
            }
        }
    }
}

impl IsAlive for PointerFocus {
    fn alive(&self) -> bool {
        self.surface.alive()
    }
}

impl WaylandFocus for PointerFocus {
    fn wl_surface(&self) -> Option<Cow<'_, WlSurface>> {
        Some(Cow::Borrowed(&self.surface))
    }
}

impl From<WlSurface> for PointerFocus {
    fn from(surface: WlSurface) -> Self {
        Self {
            surface,
            projection: None,
        }
    }
}

impl From<KeyboardFocus> for PointerFocus {
    fn from(focus: KeyboardFocus) -> Self {
        WlSurface::from(focus).into()
    }
}

impl From<PopupKind> for PointerFocus {
    fn from(popup: PopupKind) -> Self {
        popup.wl_surface().clone().into()
    }
}

impl PointerTarget<Luma> for PointerFocus {
    fn enter(&self, seat: &Seat<Luma>, data: &mut Luma, event: &MotionEvent) {
        PointerTarget::<Luma>::enter(&self.surface, seat, data, &self.local_motion(event));
        // Arm only the first Dock commit on entry, never the motion stream.
        // This callback runs under the pointer lock; recheck focus at dispatch.
        if (data.remote_pointer_redraw.enabled || data.frame_trace.tracing())
            && seat == &data.seat
            && data.space.elements().any(|window| {
                window
                    .toplevel()
                    .is_some_and(|top| top.wl_surface() == &self.surface)
                    && data.is_dock(window)
            })
        {
            data.frame_trace.dock_enter();
            if data.remote_pointer_redraw.enabled {
                data.remote_pointer_redraw
                    .pressed(&self.surface, data.remote_input.input_source());
            }
        }
    }

    fn motion(&self, seat: &Seat<Luma>, data: &mut Luma, event: &MotionEvent) {
        let event = self.local_motion(event);
        if seat != &data.seat || !data.hold_x11_drag_motion(&self.surface, &event) {
            PointerTarget::<Luma>::motion(&self.surface, seat, data, &event);
        }
    }

    fn relative_motion(&self, seat: &Seat<Luma>, data: &mut Luma, event: &RelativeMotionEvent) {
        PointerTarget::<Luma>::relative_motion(
            &self.surface,
            seat,
            data,
            &RelativeMotionEvent {
                delta: self.local_delta(event.delta),
                ..event.clone()
            },
        );
    }

    fn button(&self, seat: &Seat<Luma>, data: &mut Luma, event: &ButtonEvent) {
        // PointerTarget runs under Smithay's pointer lock. The receipt callback
        // must only inspect its captured origin and external resource metadata.
        data.issue_shell_button(seat, &self.surface, event);
        if event.state == ButtonState::Pressed || event.button == 0x111 {
            data.observe_clipboard_menu_input(
                seat,
                &self.surface,
                event.serial,
                event.button == 0x111,
            );
        }
        PointerTarget::<Luma>::button(&self.surface, seat, data, event);
        if data.remote_pointer_redraw.enabled
            && event.state == ButtonState::Pressed
            && seat == &data.seat
            && self.surface.alive()
        {
            let source = data
                .shell_input_delivery
                .filter(|delivery| delivery.event == InputEvent::from(event))
                .and_then(|delivery| delivery.origin)
                .map(|origin| origin.source);
            if matches!(source, Some(InputSource::Remote { .. })) {
                let mut surface = self.surface.clone();
                while let Some(parent) = get_parent(&surface) {
                    surface = parent;
                }
                data.remote_pointer_redraw.pressed(&surface, source);
            }
        }
        if event.button == 0x110
            && data.remote_pointer_redraw.enabled
            && seat == &data.seat
            && data.remote_input.uses_control_events()
            && self.surface.alive()
        {
            data.note_primary_redraw(&self.surface, event);
        }
    }

    fn axis(&self, seat: &Seat<Luma>, data: &mut Luma, mut frame: AxisFrame) {
        if Scrolling::uses_surface_units(&frame) {
            frame.axis = self.local_delta(frame.axis.into()).into();
        }
        let remote = data.remote_input.uses_control_events();
        let finger = remote && frame.source == Some(AxisSource::Finger);
        let input = (remote
            && data.remote_pointer_redraw.enabled
            && seat == &data.seat
            && frame.axis != (0.0, 0.0))
            .then(std::time::Instant::now);
        // Read the previous axis before recording this one for redraw.
        let settled = input.is_some_and(|now| data.scrolling.preview_settled(now));
        let onset = input.is_some_and(|now| data.scrolling.remote_scroll_started(now));
        let preview =
            remote && seat == &data.seat && data.scrolling.handles_preview_input(onset, &frame);
        if finger || onset || preview {
            let mut root = self.surface.clone();
            while let Some(parent) = get_parent(&root) {
                root = parent;
            }
            if preview {
                data.preview_browser_scroll(&root, onset && settled, &mut frame);
            }
            if onset {
                data.remote_pointer_redraw
                    .scroll_started(&root, data.remote_input.input_source());
            } else if finger && seat == &data.seat && frame.axis != (0.0, 0.0) {
                data.remote_pointer_redraw
                    .scroll_continued(&root, data.remote_input.input_source());
            }
            // Chromium maps a continuous Wayland unit to twelve CSS pixels.
            // DOM wheel events already include momentum. Avoid a second fling.
            if finger && crate::ime_gate::chromium_window(&KeyboardFocus::Wayland(root)) {
                frame.source = Some(AxisSource::Continuous);
                frame.axis = (frame.axis.0 / 12.0, frame.axis.1 / 12.0);
            }
        }
        data.scrolling.record_finger_delivery(&self.surface, &frame);
        PointerTarget::<Luma>::axis(&self.surface, seat, data, frame);
    }

    fn frame(&self, seat: &Seat<Luma>, data: &mut Luma) {
        PointerTarget::<Luma>::frame(&self.surface, seat, data);
    }

    fn gesture_swipe_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureSwipeBeginEvent,
    ) {
        PointerTarget::<Luma>::gesture_swipe_begin(&self.surface, seat, data, event);
    }

    fn gesture_swipe_update(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureSwipeUpdateEvent,
    ) {
        PointerTarget::<Luma>::gesture_swipe_update(
            &self.surface,
            seat,
            data,
            &GestureSwipeUpdateEvent {
                delta: self.local_delta(event.delta),
                ..event.clone()
            },
        );
    }

    fn gesture_swipe_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GestureSwipeEndEvent) {
        PointerTarget::<Luma>::gesture_swipe_end(&self.surface, seat, data, event);
    }

    fn gesture_pinch_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GesturePinchBeginEvent,
    ) {
        data.browser_pinch = BrowserPinch::for_surface(&self.surface);
        PointerTarget::<Luma>::gesture_pinch_begin(&self.surface, seat, data, event);
    }

    fn gesture_pinch_update(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GesturePinchUpdateEvent,
    ) {
        let local = GesturePinchUpdateEvent {
            delta: self.local_delta(event.delta),
            ..event.clone()
        };
        if let Some(pinch) = data
            .browser_pinch
            .as_mut()
            .filter(|pinch| pinch.matches(&self.surface))
        {
            pinch.update(&local);
        }
        PointerTarget::<Luma>::gesture_pinch_update(&self.surface, seat, data, &local);
    }

    fn gesture_pinch_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GesturePinchEndEvent) {
        self.finish_browser_pinch(seat, data, event.time, event.cancelled);
        PointerTarget::<Luma>::gesture_pinch_end(&self.surface, seat, data, event);
    }

    fn gesture_hold_begin(
        &self,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &GestureHoldBeginEvent,
    ) {
        PointerTarget::<Luma>::gesture_hold_begin(&self.surface, seat, data, event);
    }

    fn gesture_hold_end(&self, seat: &Seat<Luma>, data: &mut Luma, event: &GestureHoldEndEvent) {
        PointerTarget::<Luma>::gesture_hold_end(&self.surface, seat, data, event);
    }

    fn leave(&self, seat: &Seat<Luma>, data: &mut Luma, serial: Serial, time: u32) {
        data.finish_deferred_pinch_end(Some((&self.surface, serial)));
        self.finish_browser_pinch(seat, data, time, true);
        data.interrupt_finger_scroll_for_surface(&self.surface);
        PointerTarget::<Luma>::leave(&self.surface, seat, data, serial, time);
    }

    fn replace(
        &self,
        replaced: PointerFocus,
        seat: &Seat<Luma>,
        data: &mut Luma,
        event: &MotionEvent,
    ) {
        if replaced.surface != self.surface {
            data.interrupt_finger_scroll_for_surface(&replaced.surface);
        }
        PointerTarget::<Luma>::replace(
            &self.surface,
            replaced,
            seat,
            data,
            &self.local_motion(event),
        );
    }
}
