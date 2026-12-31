//! A client commit may request one early redraw for an active remote input source.
use crate::{remote_input::InputSource, shell_gestures::EdgePhase, shell_input::InputEvent, Luma};
use smithay::backend::input::ButtonState;
use smithay::input::pointer::ButtonEvent;
use smithay::reexports::wayland_server::protocol::wl_surface::WlSurface;
use smithay::utils::{Logical, Point};
use std::time::{Duration, Instant};

const INPUT_REDRAW_VALIDITY: Duration = Duration::from_millis(48);
#[derive(Default)]
pub(crate) struct RemoteInputRedraw {
    pub(crate) enabled: bool,
    pending: Option<InputResponse>,
    held: Option<HeldClick>,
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
    Release(ClickContext),
    ScrollStart,
    ScrollContinuation,
}

#[derive(Clone, Copy, PartialEq)]
struct ClickContext {
    focus: u64,
    output: u64,
}

struct HeldClick {
    gesture: u64,
    context: ClickContext,
    after: Instant,
}

impl HeldClick {
    fn matches(&self, gesture: u64, context: ClickContext, now: Instant) -> bool {
        self.gesture == gesture && self.context == context && now >= self.after
    }
}

// The scan runs on the dispatch thread. Protect the earlier of the two
// redraw deadlines, including any response already waiting to be dispatched.
fn scan_deadline(now: Instant, deadlines: [Option<Instant>; 2]) -> Option<Instant> {
    let finish = now + Duration::from_millis(6);
    (finish < deadlines.into_iter().flatten().min()?).then_some(finish)
}

impl Luma {
    #[inline]
    pub(crate) fn damage_now(&self) -> Instant {
        #[cfg(test)]
        if let Some(clock) = &self.damage_clock {
            return clock();
        }
        Instant::now()
    }

    // Consider only the first response of a focused application. Scroll,
    // shell, resize and session transitions use the original damage path.
    pub(crate) fn input_damage_deadline(&self, surface: &WlSurface) -> Option<Instant> {
        let waiting = |redraw: &RemoteInputRedraw| {
            redraw.pending.as_ref().is_some_and(|r| {
                !r.committed
                    && r.surface == *surface
                    && matches!(r.kind, ResponseKind::Press | ResponseKind::Release(_))
                    && Some(r.source) == self.remote_input.input_source()
            })
        };
        let eligible = self.narrow_headless_input
            && !self.remote_pointer_redraw.scrolling()
            && (waiting(&self.remote_key_redraw) || waiting(&self.remote_pointer_redraw))
            && !self.scrolling.awaiting_scroll_damage(self.damage_now())
            && self.pending_output.is_none()
            && self.output_preview.is_none()
            && !self.session_locked()
            && self.active_window.as_ref().is_some_and(|window| {
                !self.is_shell(window)
                    && window
                        .toplevel()
                        .is_some_and(|top| top.wl_surface() == surface)
            });
        if !eligible {
            return None;
        }
        scan_deadline(
            self.damage_now(),
            [&self.remote_key_redraw, &self.remote_pointer_redraw]
                .map(|redraw| redraw.pending.as_ref().map(|r| r.expires)),
        )
    }

    fn click_context(&self) -> ClickContext {
        ClickContext {
            focus: self.ime_gate.focus_epoch(),
            output: self.output_applied_serial,
        }
    }

    // Called before remote delivery, outside the pointer lock. Any intervening
    // movement, chord, key, scroll or replacement of the click grab disqualifies it.
    pub(crate) fn retain_held_click(&mut self, release: Option<Point<f64, Logical>>) {
        let Some(held) = self.remote_pointer_redraw.held.as_ref() else {
            return;
        };
        // A quick release is still inside the press response window. Do not
        // walk Space or repeat hit testing for an ineligible second redraw.
        let hit = release.is_some_and(|position| {
            if Instant::now() < held.after {
                return false;
            }
            self.left_button_click_grab()
                .is_some_and(|(window, first)| {
                    first == 0x110
                        && Some(window) == self.active_window.as_ref()
                        && self.surface_under(position).is_some_and(|(hit, _)| {
                            window
                                .toplevel()
                                .is_some_and(|top| top.wl_surface() == &hit.surface)
                        })
                })
        });
        if !hit {
            self.remote_pointer_redraw.held = None;
        }
    }

    // Called for the actual primary button recipient under the pointer lock.
    // Only the next content commit may expedite a frame, never the edge itself.
    pub(crate) fn note_primary_redraw(&mut self, surface: &WlSurface, event: &ButtonEvent) {
        let held = self.remote_pointer_redraw.held.take();
        if (event.state == ButtonState::Released && held.is_none())
            || self.session_locked()
            || self.system_keys.remote_input_cleanup
            || !self.active_window.as_ref().is_some_and(|window| {
                !self.is_shell(window)
                    && window
                        .toplevel()
                        .is_some_and(|top| top.wl_surface() == surface)
            })
        {
            return;
        }
        let Some(delivery) = self
            .shell_input_delivery
            .filter(|d| d.event == InputEvent::from(event))
        else {
            return;
        };
        let (Some(origin), Some(edge)) = (delivery.origin, delivery.gesture) else {
            return;
        };
        let Some(gesture) = edge.id() else {
            return;
        };
        if self.capture_shell_input_origin() != Some(origin) {
            return;
        }
        let context = self.click_context();
        if event.state == ButtonState::Pressed
            && edge.phase() == EdgePhase::Press
            && self.pressed_pointer_buttons.len() == 1
        {
            self.remote_pointer_redraw.held = Some(HeldClick {
                gesture,
                context,
                after: Instant::now() + INPUT_REDRAW_VALIDITY,
            });
        } else if event.state == ButtonState::Released
            && self.pressed_pointer_buttons.is_empty()
            && held.is_some_and(|click| click.matches(gesture, context, Instant::now()))
            && self.shell_input.valid_drag_release(edge, origin)
            && !self.remote_pointer_redraw.waiting()
        {
            self.remote_pointer_redraw.arm(
                surface,
                Some(origin.source),
                ResponseKind::Release(context),
            );
        }
    }

    pub(super) fn take_pointer_redraw(&mut self, source: Option<InputSource>) -> Option<WlSurface> {
        if self.remote_pointer_redraw.pending.as_ref().is_some_and(
            |r| matches!(r.kind, ResponseKind::Release(context) if context != self.click_context()),
        ) {
            self.remote_pointer_redraw.pending = None;
        }
        self.remote_pointer_redraw.take_ready(source)
    }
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
        self.pending.as_ref().is_some_and(|response| {
            matches!(
                response.kind,
                ResponseKind::ScrollStart | ResponseKind::ScrollContinuation
            )
        })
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scan_needs_more_than_six_milliseconds_before_either_deadline() {
        let now = Instant::now();
        let close = now + Duration::from_millis(6);
        let later = now + INPUT_REDRAW_VALIDITY;
        assert_eq!(scan_deadline(now, [None, None]), None);
        assert_eq!(scan_deadline(now, [Some(close), Some(later)]), None);
        assert_eq!(scan_deadline(now, [Some(later), Some(close)]), None);
        assert_eq!(scan_deadline(later, [Some(close), None]), None);
        assert_eq!(
            scan_deadline(now, [None, Some(close + Duration::from_nanos(1))]),
            Some(close)
        );
        assert_eq!(scan_deadline(now, [Some(later), None]), Some(close));
    }

    #[test]
    fn release_requires_same_gesture_focus_and_output_after_press_window() {
        let now = Instant::now();
        let context = ClickContext {
            focus: 7,
            output: 3,
        };
        let after = now + INPUT_REDRAW_VALIDITY;
        let click = HeldClick {
            gesture: 5,
            context,
            after,
        };
        assert!(!click.matches(5, context, after - Duration::from_nanos(1)));
        assert!(click.matches(5, context, after));
        assert!(!click.matches(6, context, after));
        assert!(!click.matches(
            5,
            ClickContext {
                focus: 8,
                ..context
            },
            after
        ));
        assert!(!click.matches(
            5,
            ClickContext {
                output: 4,
                ..context
            },
            after
        ));
    }
}
