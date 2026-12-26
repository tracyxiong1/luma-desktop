//! A client commit may request one early redraw for an active remote input source.
use crate::remote_input::InputSource;
use smithay::reexports::wayland_server::protocol::wl_surface::WlSurface;
use std::time::{Duration, Instant};

const INPUT_REDRAW_VALIDITY: Duration = Duration::from_millis(48);
#[derive(Default)]
pub(crate) struct RemoteInputRedraw {
    pub(crate) enabled: bool,
    pending: Option<InputResponse>,
    pub(super) empty_frame: bool,
    pub requests: u64,
}

struct InputResponse {
    surface: WlSurface,
    source: InputSource,
    expires: Instant,
    committed: bool,
    kind: ResponseKind,
}

#[derive(Clone, Copy, PartialEq)]
enum ResponseKind {
    Press,
    ScrollStart,
    ScrollContinuation,
}

impl RemoteInputRedraw {
    pub fn pressed(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        self.arm(surface, origin, ResponseKind::Press);
    }

    pub fn scroll_started(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        self.arm(surface, origin, ResponseKind::ScrollStart);
    }

    pub fn scroll_continued(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        if self.pending.is_none() {
            self.arm(surface, origin, ResponseKind::ScrollContinuation);
        }
    }

    fn arm(&mut self, surface: &WlSurface, origin: Option<InputSource>, kind: ResponseKind) {
        if !self.enabled {
            return;
        }
        if let Some(source @ InputSource::Remote { .. }) = origin {
            self.pending = Some(InputResponse {
                surface: surface.clone(),
                source,
                expires: Instant::now() + INPUT_REDRAW_VALIDITY,
                committed: false,
                kind,
            });
        }
    }

    pub fn scrolling(&self) -> bool {
        self.pending
            .as_ref()
            .is_some_and(|response| response.kind != ResponseKind::Press)
    }

    pub fn committed(&mut self, surface: &WlSurface) {
        if let Some(response) = self
            .pending
            .as_mut()
            .filter(|entry| entry.surface == *surface)
        {
            response.committed = true;
        }
    }

    pub fn waiting(&self) -> bool {
        self.pending.is_some()
    }

    pub(super) fn take_ready(&mut self, source: Option<InputSource>) -> Option<WlSurface> {
        let response = self.pending.as_ref()?;
        if Some(response.source) != source || Instant::now() >= response.expires {
            self.pending = None;
            None
        } else if response.committed {
            // A periodic redraw with no damage can run just before the
            // client commits a scroll. Only recover that missed refresh.
            self.pending
                .take()
                .filter(|ready| ready.kind != ResponseKind::ScrollContinuation || self.empty_frame)
                .map(|ready| ready.surface)
        } else {
            None
        }
    }
}
