//! XFixes ownership, proxy mapping and outgoing release share the XWM
//! event queue. A fence only limits the wait. It never accepts a drop.
use crate::Luma;
use smithay::xwayland::xwm::LifecycleFenceCancel;
use std::time::{Duration, Instant};

pub(super) struct DragBarrier {
    pub(super) fence: u64,
    pub(super) deadline: Instant,
    yielded_redraw: bool,
    _cancel: LifecycleFenceCancel,
}

impl Luma {
    pub(crate) fn yield_xwayland_drag_redraw(&mut self) -> bool {
        self.outgoing.yield_redraw()
            || self
                .xwayland_drop_target
                .as_mut()
                .is_some_and(super::DropSite::yield_redraw)
    }

    pub(super) fn xwayland_drag_barrier(&mut self) -> Option<DragBarrier> {
        let deadline = Instant::now() + Duration::from_millis(125);
        let fence = self.next_xwm_fence()?;
        let cancel = self
            .xwm
            .as_mut()?
            .try_lifecycle_fence(fence, deadline)
            .inspect_err(|error| tracing::debug!(fence, ?error, "X11 drag barrier unavailable"))
            .ok()?;
        Some(DragBarrier {
            fence,
            deadline,
            yielded_redraw: false,
            _cancel: cancel,
        })
    }
}

impl DragBarrier {
    // One software redraw can consume the whole deadline before the
    // XWM reader delivers events that were already in its queue.
    pub(super) fn yield_redraw(&mut self) -> bool {
        if self.yielded_redraw || Instant::now() >= self.deadline {
            return false;
        }
        self.yielded_redraw = true;
        true
    }
}
