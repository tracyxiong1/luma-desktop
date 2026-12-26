//! The source sees wl_pointer motion, the XWM sees XFixes and sends MapWindow.
//! The two sockets have no common delivery order. Keep the original crossing
//! sample until the XWM has drained the owner change and published the proxy.
use super::{XdndImportTarget, XwmId};
use crate::{remote_input::InputSource, Luma};
use smithay::{
    input::pointer::{MotionEvent, PointerTarget},
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    utils::{Logical, Point, Serial},
    xwayland::xwm::LifecycleFenceCancel,
};
use std::time::{Duration, Instant};

pub(crate) struct DropSite {
    target: XdndImportTarget,
    xwm: XwmId,
    source: WlSurface,
    grab: Serial,
    input: InputSource,
    pub(super) published: bool,
    pending: Option<Barrier>,
    motion: Option<MotionEvent>,
}

struct Barrier {
    fence: u64,
    deadline: Instant,
    _cancel: LifecycleFenceCancel,
}

impl DropSite {
    // This identity also guards cleanup after the input lease is fenced.
    // The caller checks input permission separately for normal dispatch.
    fn grabbed_location(&self, state: &Luma) -> Option<Point<f64, Logical>> {
        let wm = state.xwm.as_ref()?;
        if wm.id() != self.xwm || (self.published && wm.xdnd_import_held() != Some(self.grab)) {
            return None;
        }
        let (source, grab, point) = state.xwayland_click_origin()?;
        (grab == self.grab && source.wl_surface().as_ref() == Some(&self.source)).then_some(point)
    }

    fn still_over(&self, state: &Luma) -> bool {
        self.grabbed_location(state)
            .and_then(|point| state.xwayland_drop_site(point))
            .is_some_and(|(site, _)| site == self.target)
    }

    fn deliver(&mut self, state: &mut Luma) {
        if let Some(event) = self.motion.take() {
            let seat = state.seat.clone();
            PointerTarget::<Luma>::motion(&self.source, &seat, state, &event);
            PointerTarget::<Luma>::frame(&self.source, &seat, state);
        }
    }
}

impl Luma {
    // A completed owner check without a drag is an ordinary button hold.
    pub(crate) fn awaiting_xwayland_drag_owner(&self) -> bool {
        self.xwayland_drop_target
            .as_ref()
            .is_some_and(|site| !site.published && site.pending.is_some())
    }

    pub(super) fn check_xwayland_crossing(&mut self, location: Point<f64, Logical>) {
        if self.xwm.is_none() || !self.pressed_pointer_buttons.contains(&0x110) {
            return;
        }
        // The input and XFixes sources may be ready in the same dispatch.
        // Only an X11 left-button implicit grab may need a pending owner.
        if self.xwayland_drag_origin().is_none() {
            self.xwayland_drop_target = None;
            return;
        }
        let target = self.xwayland_drop_site(location);
        self.track_xwayland_drop_site(target.as_ref().map(|(target, _)| target), false);
    }

    pub(super) fn track_xwayland_drop_site(
        &mut self,
        target: Option<&XdndImportTarget>,
        published: bool,
    ) {
        let Some(target) = target else {
            self.xwayland_drop_target = None;
            return;
        };
        let mut site = match self
            .xwayland_drop_target
            .take()
            .filter(|s| &s.target == target)
        {
            Some(site) if site.published == published => {
                self.xwayland_drop_target = Some(site);
                return;
            }
            // An owner arriving after the crossing advances the same sample
            // to the map barrier. Never borrow motion from an earlier grab.
            Some(site)
                if published
                    && site.still_over(self)
                    && self.remote_input.input_source() == Some(site.input) =>
            {
                site
            }
            _ => {
                let Some((source, grab, _)) = self.xwayland_drag_origin() else {
                    return;
                };
                let (Some(wm), Some(source), Some(input)) = (
                    &self.xwm,
                    source.wl_surface(),
                    self.remote_input.input_source(),
                ) else {
                    return;
                };
                DropSite {
                    target: target.clone(),
                    xwm: wm.id(),
                    source,
                    grab,
                    input,
                    published,
                    pending: None,
                    motion: None,
                }
            }
        };
        site.published = published;
        site.pending = self.xwayland_crossing_barrier();
        tracing::debug!(
            published,
            waiting = site.pending.is_some(),
            "tracking X11 drag crossing"
        );
        if site.pending.is_none() && site.motion.is_some() && site.still_over(self) {
            site.deliver(self);
        }
        self.xwayland_drop_target = Some(site);
    }

    fn xwayland_crossing_barrier(&mut self) -> Option<Barrier> {
        let deadline = Instant::now() + Duration::from_millis(125);
        let fence = self.next_xwm_fence()?;
        let cancel = self
            .xwm
            .as_mut()?
            .try_lifecycle_fence(fence, deadline)
            .map_err(|error| {
                tracing::debug!(fence, ?error, "X11 drag barrier unavailable");
            })
            .ok()?;
        Some(Barrier {
            fence,
            deadline,
            _cancel: cancel,
        })
    }

    // Called under the pointer lock, after ClickGrab updated its location
    // and chose the recipient. Do not reenter the seat or stall other clients.
    pub(crate) fn hold_x11_drag_motion(
        &mut self,
        surface: &WlSurface,
        event: &MotionEvent,
    ) -> bool {
        let Some(site) = self
            .xwayland_drop_target
            .as_mut()
            .filter(|site| site.pending.is_some() && &site.source == surface)
        else {
            return false;
        };
        site.motion = Some(event.clone());
        true
    }

    // A source can close without a completion. Use the existing maintenance
    // tick rather than scheduling timers for every boundary crossed.
    pub(super) fn expire_xwayland_crossing(&mut self) {
        if let Some(site) = self.xwayland_drop_target.as_ref() {
            if let Some(p) = site
                .pending
                .as_ref()
                .filter(|p| Instant::now() >= p.deadline)
            {
                self.finish_xwayland_drop_site(site.xwm, p.fence, false);
            }
        }
    }

    pub(crate) fn flush_xwayland_crossing(&mut self) {
        if let Some(site) = self.xwayland_drop_target.as_ref().filter(|s| !s.published) {
            if let Some(p) = &site.pending {
                self.finish_xwayland_drop_site(site.xwm, p.fence, false);
            }
        }
    }

    pub(super) fn finish_xwayland_drop_site(
        &mut self,
        xwm: XwmId,
        fence: u64,
        confirmed: bool,
    ) -> bool {
        let Some(mut site) = self.xwayland_drop_target.take_if(|site| {
            site.xwm == xwm && site.pending.as_ref().is_some_and(|p| p.fence == fence)
        }) else {
            return false;
        };
        site.pending = None;
        tracing::debug!(
            fence,
            confirmed,
            motion = site.motion.is_some(),
            "finished X11 drag barrier"
        );
        // A failure only resumes ordinary delivery. It cannot accept a drop.
        if self.session_locked() || self.remote_input.input_source() != Some(site.input) {
            return true;
        }
        let Some(point) = site.grabbed_location(self) else {
            return true;
        };
        if self
            .xwayland_drop_site(point)
            .is_some_and(|(target, _)| target == site.target)
        {
            site.deliver(self);
            self.xwayland_drop_target = Some(site);
        } else if site.motion.is_some()
            && !site.published
            && self
                .xwm
                .as_ref()
                .is_some_and(|wm| wm.xdnd_import_held().is_none())
            && self
                .seat
                .get_pointer()
                .and_then(|p| p.current_focus())
                .is_some_and(|focus| focus.surface == site.source)
        {
            // A disappearing target invalidates the drop site, not the
            // ordinary motion already addressed to this exact ClickGrab.
            // An up at the previous location could click the source widget.
            tracing::debug!("resuming ordinary X11 motion after target changed");
            site.deliver(self);
        }
        true
    }

    // Called only by seat quarantine, before the original implicit grab is
    // removed. Finish the crossing of an ordinary drag before its paired up.
    // Escape remains reserved for an owner already validated by the XWM.
    pub(crate) fn retire_xwayland_crossing(&mut self) -> bool {
        let Some(mut site) = self.xwayland_drop_target.take() else {
            return false;
        };
        if !self.remote_input.same_cleanup_source(site.input) || !site.still_over(self) {
            return false;
        }
        tracing::debug!(
            published = site.published,
            motion = site.motion.is_some(),
            "retiring X11 crossing"
        );
        if !site.published {
            site.deliver(self);
        }
        true
    }
}
