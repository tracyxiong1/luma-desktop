//! A native button release can run before an already readable XWM channel.
//! Consume the physical release once. The marker drains earlier XWM events,
//! but only finish_xdnd can authorize a drop or notify the source of success.
use super::{X11Surface, XwmId};
use crate::{
    shell_gestures::GestureEdge,
    shell_input::{InputKind, InputOrigin},
    Luma,
};
use smithay::{
    reexports::wayland_server::{
        protocol::{wl_data_source::WlDataSource, wl_surface::WlSurface},
        Resource,
    },
    utils::{Clock, Logical, Monotonic, Point, Rectangle},
    xwayland::xwm::LifecycleFenceCancel,
};
use std::time::{Duration, Instant};

pub(crate) enum OutgoingRelease {
    Immediate,
    Deferred,
    Cancel,
}

#[derive(Default)]
pub(crate) struct Outgoing {
    press: Option<Press>,
    site: Option<Site>,
    pending: Option<Pending>,
}

struct Press {
    source: WlDataSource,
    surface: WlSurface,
    input: InputOrigin,
    xwm: XwmId,
    generation: u64,
}

struct Site {
    window: X11Surface,
    surface: WlSurface,
    geometry: Rectangle<i32, Logical>,
    point: Point<f64, Logical>,
}

struct Pending {
    press: Press,
    site: Site,
    edge: GestureEdge<InputOrigin>,
    fence: u64,
    deadline: Instant,
    yielded_redraw: bool,
    _cancel: LifecycleFenceCancel,
}

impl Outgoing {
    pub(crate) fn yield_redraw(&mut self) -> bool {
        let Some(pending) = self.pending.as_mut() else {
            return false;
        };
        if pending.yielded_redraw || Instant::now() >= pending.deadline {
            return false;
        }
        pending.yielded_redraw = true;
        true
    }

    pub(crate) fn clear_motion(&mut self) {
        self.press = None;
        self.site = None;
    }

    pub(crate) fn motion(&mut self, window: Option<&X11Surface>, point: Point<f64, Logical>) {
        // DnDGrab updates the seat location with this same motion. Matching
        // the last handled target keeps a native Wayland offer out of here.
        self.site = window.and_then(|window| {
            self.press.as_ref()?;
            Some(Site {
                window: window.clone(),
                surface: window.wl_surface()?,
                geometry: window.geometry(),
                point,
            })
        });
    }
}

impl Luma {
    pub(crate) fn begin_outgoing(&mut self) {
        self.cancel_pending_outgoing();
        self.outgoing.site = None;
        self.outgoing.press = self.outgoing_press();
    }

    // Called before Smithay replaces the implicit pointer grab. Never take
    // the pointer lock from external_drag_motion or external_drag_finish.
    fn outgoing_press(&self) -> Option<Press> {
        let source = self.dock_file_drag_source.as_ref()?.upgrade().ok()?;
        let start = self.seat.get_pointer()?.grab_start_data()?;
        let surface = start.focus?.0.surface;
        if start.button != 0x110 || !surface.id().same_client_as(&source.id()) {
            return None;
        }
        Some(Press {
            source,
            surface,
            input: self.capture_shell_input_origin()?,
            xwm: self.xwm.as_ref()?.id(),
            generation: self.xwayland_generation,
        })
    }

    fn outgoing_valid(&self, press: &Press, site: &Site, edge: GestureEdge<InputOrigin>) -> bool {
        !self.session_locked()
            && !self.system_keys.remote_input_cleanup
            && self.remote_input.allows_input()
            && self.capture_shell_input_origin() == Some(press.input)
            && self.shell_input.valid_drag_release(edge, press.input)
            && self.xwayland_generation == press.generation
            && self.xwm.as_ref().is_some_and(|wm| wm.id() == press.xwm)
            && press.surface.is_alive()
            && press.source.is_alive()
            && site.window.xwm_id() == Some(press.xwm)
            && site.window.alive()
            && site.window.geometry() == site.geometry
            && site.surface.is_alive()
            && site.window.wl_surface().as_ref() == Some(&site.surface)
            && self
                .surface_under(site.point)
                .is_some_and(|(hit, _)| hit.surface == site.surface)
            && self
                .window_under(site.point)
                .and_then(|(window, _)| window.x11_surface())
                .is_some_and(|window| site.window.same_window_instance(window))
    }

    // Smithay has validated the live origin and source at the physical up.
    // Only the external bridge owns completion from here. Ordinary pointer
    // motion after release is independent of the frozen destination.
    pub(crate) fn take_outgoing_release(
        &mut self,
        source: &WlDataSource,
        allowed: bool,
    ) -> OutgoingRelease {
        let (Some(press), Some(site)) = (self.outgoing.press.take(), self.outgoing.site.take())
        else {
            return OutgoingRelease::Immediate;
        };
        let arm = || {
            let delivery = self.shell_input_delivery?;
            let edge = delivery.gesture?;
            if !allowed
                || press.source != *source
                || !self.cursor.inside
                || !self.pressed_pointer_buttons.is_empty()
                || self.outgoing.pending.is_some()
                || delivery.origin != Some(press.input)
                || delivery.event.kind != InputKind::Button
                || delivery.event.code != 0x110
                || delivery.event.state != 0
                || !self.outgoing_valid(&press, &site, edge)
            {
                return None;
            }
            let deadline = Instant::now() + Duration::from_millis(125);
            let fence = self.next_xwm_fence()?;
            let cancel = self
                .xwm
                .as_mut()?
                .try_lifecycle_fence(fence, deadline)
                .inspect_err(|error| tracing::debug!(fence, ?error, "X11 drop fence unavailable"))
                .ok()?;
            tracing::trace!(target: "luma_compositor::xwayland::outgoing",
                monotonic_us = Clock::<Monotonic>::new().now().as_micros(), fence,
                session_us = self.start_time.elapsed().as_micros(),
                xid = site.window.window_id(), "file drag release queued");
            Some(Pending {
                press,
                site,
                edge,
                fence,
                deadline,
                yielded_redraw: false,
                _cancel: cancel,
            })
        };
        let Some(pending) = arm() else {
            return OutgoingRelease::Cancel;
        };
        self.outgoing.pending = Some(pending);
        OutgoingRelease::Deferred
    }

    pub(super) fn outgoing_fence(&mut self, xwm: XwmId, fence: u64, ok: bool) -> bool {
        let Some(pending) = self
            .outgoing
            .pending
            .take_if(|p| p.press.xwm == xwm && p.fence == fence)
        else {
            return false;
        };
        self.complete_outgoing(pending, ok);
        true
    }

    pub(crate) fn cancel_pending_outgoing(&mut self) -> bool {
        let Some(pending) = self.outgoing.pending.take() else {
            return false;
        };
        self.complete_outgoing(pending, false);
        true
    }

    pub(super) fn expire_pending_outgoing(&mut self) {
        if self
            .outgoing
            .pending
            .as_ref()
            .is_some_and(|p| Instant::now() >= p.deadline)
        {
            self.cancel_pending_outgoing();
        }
    }

    pub(super) fn retire_outgoing_window(&mut self, window: &X11Surface) {
        if self
            .outgoing
            .pending
            .as_ref()
            .is_some_and(|p| p.site.window.same_window_instance(window))
        {
            self.cancel_pending_outgoing();
        }
    }

    fn complete_outgoing(&mut self, pending: Pending, ok: bool) {
        let allowed = ok
            && self.outgoing_valid(&pending.press, &pending.site, pending.edge)
            && Instant::now() < pending.deadline;
        let source = &pending.press.source;
        let same_generation = self.xwayland_generation == pending.press.generation;
        let handled = self
            .xwm
            .as_mut()
            .filter(|wm| same_generation && wm.id() == pending.press.xwm)
            .is_some_and(|wm| wm.finish_xdnd(source, allowed, &self.loop_handle));
        // Before submission the XWM only withdraws the selection. Smithay
        // already left its grab, so we owe this source exactly one terminal.
        if !handled && source.is_alive() {
            source.cancelled();
        }
        tracing::trace!(target: "luma_compositor::xwayland::outgoing",
            monotonic_us = Clock::<Monotonic>::new().now().as_micros(),
            session_us = self.start_time.elapsed().as_micros(),
            fence = pending.fence, released = true, allowed, handled, "file drag finish");
    }
}
