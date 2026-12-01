// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use crate::{pointer_focus::PointerFocus, Luma};
use smithay::{
    desktop::Window,
    input::pointer::{
        AxisFrame, ButtonEvent, CursorIcon, GestureHoldBeginEvent, GestureHoldEndEvent,
        GesturePinchBeginEvent, GesturePinchEndEvent, GesturePinchUpdateEvent,
        GestureSwipeBeginEvent, GestureSwipeEndEvent, GestureSwipeUpdateEvent,
        GrabStartData as PointerGrabStartData, MotionEvent, PointerGrab, PointerInnerHandle,
        RelativeMotionEvent,
    },
    reexports::{
        wayland_protocols::xdg::shell::server::xdg_toplevel,
        wayland_server::protocol::wl_surface::WlSurface,
    },
    utils::{Logical, Point, Rectangle, Serial, Size},
    wayland::{
        compositor,
        shell::xdg::{SurfaceCachedState, XdgToplevelSurfaceData},
    },
};
use std::cell::RefCell;

bitflags::bitflags! {
    #[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
    pub struct ResizeEdge: u32 {
        const TOP          = 0b0001;
        const BOTTOM       = 0b0010;
        const LEFT         = 0b0100;
        const RIGHT        = 0b1000;

        const TOP_LEFT     = Self::TOP.bits() | Self::LEFT.bits();
        const BOTTOM_LEFT  = Self::BOTTOM.bits() | Self::LEFT.bits();

        const TOP_RIGHT    = Self::TOP.bits() | Self::RIGHT.bits();
        const BOTTOM_RIGHT = Self::BOTTOM.bits() | Self::RIGHT.bits();
    }
}

impl From<xdg_toplevel::ResizeEdge> for ResizeEdge {
    #[inline]
    fn from(x: xdg_toplevel::ResizeEdge) -> Self {
        Self::from_bits(x as u32).unwrap()
    }
}

impl ResizeEdge {
    pub(crate) fn cursor(self) -> CursorIcon {
        match self {
            Self::TOP | Self::BOTTOM => CursorIcon::NsResize,
            Self::LEFT | Self::RIGHT => CursorIcon::EwResize,
            Self::TOP_LEFT | Self::BOTTOM_RIGHT => CursorIcon::NwseResize,
            Self::TOP_RIGHT | Self::BOTTOM_LEFT => CursorIcon::NeswResize,
            _ => CursorIcon::Default,
        }
    }
}

pub struct ResizeSurfaceGrab {
    start_data: PointerGrabStartData<Luma>,
    window: Window,

    edges: ResizeEdge,

    initial_rect: Rectangle<i32, Logical>,
    presentation_scale: f64,
    last_window_size: Size<i32, Logical>,
}

impl Luma {
    pub(crate) fn cancel_x11_resize(&mut self) -> bool {
        let Some(pointer) = self.seat.get_pointer() else {
            return false;
        };
        let Some((window, original)) = pointer
            .with_grab(|_, grab| {
                let resize = grab.downcast_ref::<ResizeSurfaceGrab>()?;
                resize.window.x11_surface()?;
                let original = (resize.last_window_size != resize.initial_rect.size)
                    .then_some(resize.initial_rect);
                Some((resize.window.clone(), original))
            })
            .flatten()
        else {
            return false;
        };
        // The cancelled grab drains the old press with no client focus.
        self.cancel_window_interactions(&window);
        if let Some(original) = original {
            self.restore_cancelled_x11_resize(&window, original);
        }
        true
    }
}

impl ResizeSurfaceGrab {
    pub fn window(&self) -> &Window {
        &self.window
    }

    fn x11_rect(&self) -> Rectangle<i32, Logical> {
        let mut location = self.initial_rect.loc;
        if self.edges.intersects(ResizeEdge::LEFT) {
            location.x += self.initial_rect.size.w - self.last_window_size.w;
        }
        if self.edges.intersects(ResizeEdge::TOP) {
            location.y += self.initial_rect.size.h - self.last_window_size.h;
        }
        Rectangle::new(location, self.last_window_size)
    }

    pub fn start(
        start_data: PointerGrabStartData<Luma>,
        window: Window,
        edges: ResizeEdge,
        initial_window_rect: Rectangle<i32, Logical>,
        presentation_scale: f64,
    ) -> Self {
        let initial_rect = initial_window_rect;

        if let Some(top) = window.toplevel() {
            ResizeSurfaceState::with(top.wl_surface(), |state| {
                *state = ResizeSurfaceState::Resizing {
                    edges,
                    initial_rect,
                };
            });
        }

        Self {
            start_data,
            window,
            edges,
            initial_rect,
            presentation_scale,
            last_window_size: initial_rect.size,
        }
    }
}

impl PointerGrab<Luma> for ResizeSurfaceGrab {
    fn motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        _focus: Option<(PointerFocus, Point<f64, Logical>)>,
        event: &MotionEvent,
    ) {
        // While the grab is active, no client has pointer focus
        handle.motion(data, None, event);
        if !data.mapped_windows.contains(&self.window) {
            return;
        }

        let mut delta =
            (event.location - self.start_data.location).downscale(self.presentation_scale);

        let mut new_window_width = self.initial_rect.size.w;
        let mut new_window_height = self.initial_rect.size.h;

        if self.edges.intersects(ResizeEdge::LEFT | ResizeEdge::RIGHT) {
            if self.edges.intersects(ResizeEdge::LEFT) {
                delta.x = -delta.x;
            }

            new_window_width = (self.initial_rect.size.w as f64 + delta.x) as i32;
        }

        if self.edges.intersects(ResizeEdge::TOP | ResizeEdge::BOTTOM) {
            if self.edges.intersects(ResizeEdge::TOP) {
                delta.y = -delta.y;
            }

            new_window_height = (self.initial_rect.size.h as f64 + delta.y) as i32;
        }

        let (min_size, max_size) = if let Some(top) = self.window.toplevel() {
            compositor::with_states(top.wl_surface(), |states| {
                let mut guard = states.cached_state.get::<SurfaceCachedState>();
                let data = guard.current();
                (data.min_size, data.max_size)
            })
        } else {
            let caption = self
                .window
                .x11_surface()
                .map_or(0, |x| x.server_caption_height());
            let hints = self
                .window
                .x11_surface()
                .and_then(|x| x.size_hints())
                .unwrap_or_default();
            (
                hints
                    .min_size
                    .map(|(w, h)| (w, h.saturating_add(caption)).into())
                    .unwrap_or_else(|| (0, caption + 1).into()),
                hints
                    .max_size
                    .map(|(w, h)| (w, if h > 0 { h.saturating_add(caption) } else { h }).into())
                    .unwrap_or_default(),
            )
        };

        let min_width = min_size.w.max(1);
        let min_height = min_size.h.max(1);

        let max_width = if max_size.w == 0 {
            i32::MAX
        } else {
            max_size.w
        };
        let max_height = if max_size.h == 0 {
            i32::MAX
        } else {
            max_size.h
        };

        self.last_window_size = Size::from((
            new_window_width.max(min_width).min(max_width),
            new_window_height.max(min_height).min(max_height),
        ));

        if let Some(x11) = self.window.x11_surface() {
            let rect = self.x11_rect();
            let _ = x11.configure(rect);
            data.map_window_with_scale(&self.window, rect.loc);
            return;
        }
        let xdg = self.window.toplevel().unwrap();
        xdg.with_pending_state(|state| {
            state.states.set(xdg_toplevel::State::Resizing);
            state.size = Some(self.last_window_size);
        });

        crate::gtk_shell::send_pending_configure(xdg);
    }

    fn relative_motion(
        &mut self,
        data: &mut Luma,
        handle: &mut PointerInnerHandle<'_, Luma>,
        focus: Option<(PointerFocus, Point<f64, Logical>)>,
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

        if !handle.current_pressed().contains(&BTN_LEFT) {
            // No more buttons are pressed, release the grab.
            handle.unset_grab(self, data, event.serial, event.time, true);

            let Some(xdg) = self.window.toplevel() else {
                if self.last_window_size != self.initial_rect.size {
                    data.checkpoint_x11_document_resize(&self.window, self.x11_rect());
                }
                return;
            };
            xdg.with_pending_state(|state| {
                state.states.unset(xdg_toplevel::State::Resizing);
                state.size = Some(self.last_window_size);
            });

            let final_configure = crate::gtk_shell::send_configure(xdg);

            ResizeSurfaceState::with(xdg.wl_surface(), |state| {
                *state = ResizeSurfaceState::WaitingForLastCommit {
                    edges: self.edges,
                    initial_rect: self.initial_rect,
                    final_configure,
                };
            });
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

    fn unset(&mut self, data: &mut Luma) {
        data.set_operation_cursor(None);
        if let Some(top) = self.window.toplevel() {
            cancel(top.wl_surface());
            top.with_pending_state(|state| {
                state.states.unset(xdg_toplevel::State::Resizing);
            });
        }
    }
}

pub fn cancel(surface: &WlSurface) {
    ResizeSurfaceState::with(surface, |state| *state = ResizeSurfaceState::Idle);
}

pub(crate) fn in_progress(surface: &WlSurface) -> bool {
    compositor::with_states(surface, |states| {
        states
            .data_map
            .get::<RefCell<ResizeSurfaceState>>()
            .is_some_and(|state| *state.borrow() != ResizeSurfaceState::Idle)
    })
}

/// State of the resize operation.
///
/// It is stored inside of WlSurface,
/// and can be accessed using [`ResizeSurfaceState::with`]
#[derive(Debug, Clone, Copy, Eq, PartialEq, Default)]
enum ResizeSurfaceState {
    #[default]
    Idle,
    Resizing {
        edges: ResizeEdge,
        /// The initial window size and location.
        initial_rect: Rectangle<i32, Logical>,
    },
    /// The pointer was released, but the client may still commit earlier sizes.
    WaitingForLastCommit {
        edges: ResizeEdge,
        initial_rect: Rectangle<i32, Logical>,
        final_configure: Serial,
    },
}

impl ResizeSurfaceState {
    fn with<F, T>(surface: &WlSurface, cb: F) -> T
    where
        F: FnOnce(&mut Self) -> T,
    {
        compositor::with_states(surface, |states| {
            states.data_map.insert_if_missing(RefCell::<Self>::default);
            let state = states.data_map.get::<RefCell<Self>>().unwrap();

            cb(&mut state.borrow_mut())
        })
    }

    fn commit(
        &mut self,
        committed: Option<Serial>,
    ) -> Option<(ResizeEdge, Rectangle<i32, Logical>)> {
        match *self {
            Self::Resizing {
                edges,
                initial_rect,
            } => Some((edges, initial_rect)),
            Self::WaitingForLastCommit {
                edges,
                initial_rect,
                final_configure,
            } => {
                // A client can skip configures. Keep the opposite edge anchored
                // until the release configure or a newer one actually commits.
                if committed.is_some_and(|serial| serial >= final_configure) {
                    *self = Self::Idle;
                }

                Some((edges, initial_rect))
            }
            Self::Idle => None,
        }
    }
}

/// Should be called on `WlSurface::commit`
pub fn handle_commit(data: &mut Luma, surface: &WlSurface) -> Option<()> {
    let window = data
        .space
        .elements()
        .find(|w| w.toplevel().is_some_and(|top| top.wl_surface() == surface))
        .cloned()?;

    let location = data.space.element_location(&window)?;
    let committed = compositor::with_states(surface, |states| {
        states
            .data_map
            .get::<XdgToplevelSurfaceData>()
            .unwrap()
            .lock()
            .unwrap()
            .current_serial
    });
    let ((edges, initial_rect), finished) = ResizeSurfaceState::with(surface, |state| {
        let geometry = state.commit(committed)?;
        Some((geometry, *state == ResizeSurfaceState::Idle))
    })?;

    let size = window.geometry().size;
    let mut anchored = location;
    if edges.contains(ResizeEdge::LEFT) {
        anchored.x = initial_rect.loc.x + initial_rect.size.w - size.w;
    }
    if edges.contains(ResizeEdge::TOP) {
        anchored.y = initial_rect.loc.y + initial_rect.size.h - size.h;
    }
    if anchored != location {
        data.relocate_window(&window, anchored);
    }
    if finished && size != initial_rect.size {
        data.save_window_placement(&window);
    }

    Some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn release_retains_anchor_until_the_final_or_newer_serial_commits() {
        let initial_rect = Rectangle::new((10, 20).into(), (640, 480).into());
        let waiting = ResizeSurfaceState::WaitingForLastCommit {
            edges: ResizeEdge::TOP_LEFT,
            initial_rect,
            final_configure: Serial::from(1),
        };
        // Include an earlier commit across the serial counter wrap.
        for final_commit in [1, 2] {
            let mut state = waiting;
            for older in [None, Some(Serial::from(u32::MAX)), Some(Serial::from(0))] {
                assert_eq!(
                    state.commit(older),
                    Some((ResizeEdge::TOP_LEFT, initial_rect))
                );
                assert_eq!(state, waiting);
            }
            assert_eq!(
                state.commit(Some(Serial::from(final_commit))),
                Some((ResizeEdge::TOP_LEFT, initial_rect))
            );
            assert_eq!(state.commit(Some(Serial::from(3))), None);
        }
    }
}
