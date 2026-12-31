//! A dense page on a CPU-rendered remote desktop can spend hundreds of
//! milliseconds painting a single 2x buffer. Negotiate a cheaper buffer
//! for that surface only. Output geometry and input coordinates stay fixed.
use std::cell::RefCell;
use std::time::{Duration, Instant};

use smithay::{
    backend::{
        egl::{EGLDevice, EGLDisplay},
        input::AxisSource,
        renderer::utils::{CommitCounter, RendererSurfaceStateUserData},
    },
    input::pointer::AxisFrame,
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            RegistrationToken,
        },
        wayland_server::protocol::wl_surface::WlSurface,
    },
    utils::IsAlive,
    wayland::{compositor::with_states, fractional_scale::with_fractional_scale},
};

use crate::{focus::KeyboardFocus, ime_gate::chromium_window, Luma};

pub(crate) mod policy;
use policy::{Cadence, Decision, Motion, Profile, Renderer};

// A key or button press can overtake the last wheel repaint. Allow it to
// finish at the gesture's density even if another input arrives meanwhile.
const SETTLE: Duration = Duration::from_millis(300);

#[derive(Default)]
struct History {
    previous: Option<CommitCounter>,
    cadence: Cadence,
}

// Measure in buffer pixels after Smithay applies the viewport and transform.
// A small animated banner in a large window should not lower text quality.
fn large_update(width: i32, height: i32, buffer_pixels: i64) -> bool {
    let area = i64::from(width) * i64::from(height);
    area >= 65_536 && area >= buffer_pixels / 4
}

pub(super) struct Preview {
    surface: WlSurface,
    native: f64,
    decision: Decision,
    motion: Motion,
    pending_damage: bool,
    last_input: Instant,
    last_pixel: Option<Instant>,
    timer: RegistrationToken,
}

// A binding to wp_fractional_scale is required for per-surface hints.
// Store history on the surface so destroying it also discards the samples.
pub(crate) fn watch(surface: &WlSurface) {
    with_states(surface, |states| {
        states.data_map.get_or_insert(RefCell::<History>::default);
    });
}

fn preview_input(frame: &AxisFrame, onset: bool, active: bool) -> bool {
    matches!(frame.source, Some(AxisSource::Wheel | AxisSource::Finger))
        && frame.axis != (0.0, 0.0)
        // Precise input never starts a preview. Keep the last pixel time
        // current even when a native gesture outlives the feedback window.
        && (active || onset || frame.source == Some(AxisSource::Finger))
}

impl super::Scrolling {
    pub(crate) fn handles_preview_input(&self, onset: bool, frame: &AxisFrame) -> bool {
        self.profile.is_some() && preview_input(frame, onset, self.preview.is_some())
    }

    // A late notch can warrant a fresh redraw while Chromium is still
    // animating the preceding notch. Use the same quiet interval for
    // entering a new density as for returning to native density.
    pub(crate) fn preview_settled(&self, now: Instant) -> bool {
        self.last_remote_axis
            .is_none_or(|last| now.duration_since(last) >= SETTLE)
    }

    pub(crate) fn enable_preview(&mut self, display: &EGLDisplay) {
        // A Devbox may have a /dev/dri entry but only a software EGL context.
        let renderer = match EGLDevice::device_for_display(display) {
            Ok(device) if device.is_software() => Renderer::Software,
            Ok(device)
                if device.render_device_path().is_ok() || device.drm_device_path().is_ok() =>
            {
                Renderer::Device
            }
            _ => Renderer::Unknown,
        };
        self.profile = Some(Profile::new(
            renderer,
            std::thread::available_parallelism().ok().map(|n| n.get()),
        ));
    }

    pub(crate) fn note_buffer(&mut self, surface: &WlSurface) {
        with_states(surface, |states| {
            let Some(history) = states.data_map.get::<RefCell<History>>() else {
                return;
            };
            let mut history = history.borrow_mut();
            let Some(renderer) = states.data_map.get::<RendererSurfaceStateUserData>() else {
                return;
            };
            let renderer = renderer.lock().unwrap();
            let Some(size) = renderer.buffer_size() else {
                return;
            };
            let scale = i64::from(renderer.buffer_scale());
            let pixels = i64::from(size.w) * i64::from(size.h) * scale * scale;
            let previous = history.previous.replace(renderer.current_commit());
            if !renderer
                .damage_since(previous)
                .iter()
                .any(|d| large_update(d.size.w, d.size.h, pixels))
            {
                return;
            }
            let now = Instant::now();
            if let Some(active) = self.preview.as_mut().filter(|p| p.surface == *surface) {
                active.motion.commit(now, active.last_input);
                active.pending_damage = true;
            } else {
                history.cadence.commit(now);
            }
        });
    }

    pub(crate) fn take_preview_damage(&mut self) -> bool {
        self.preview
            .as_mut()
            .is_some_and(|p| std::mem::take(&mut p.pending_damage))
    }

    pub(crate) fn preview_metrics(&self) -> Option<serde_json::Value> {
        let profile = self.profile.as_ref()?;
        Some(serde_json::json!({
            "renderer": profile.renderer,
            "parallelism": profile.parallelism,
            "render_ms": profile.render_ms(Instant::now()),
            "active_scale": self.preview.as_ref().map(|p| p.decision.scale),
            "last_scale": self.last_preview_scale,
        }))
    }
}

impl Luma {
    pub(crate) fn stop_scroll_preview(&mut self) {
        if let Some(preview) = self.scrolling.preview.take() {
            self.loop_handle.remove(preview.timer);
            self.restore_scroll_scale(preview, false);
        }
    }

    fn restore_scroll_scale(&self, preview: Preview, settled: bool) {
        if !preview.surface.alive() {
            return;
        }
        with_states(&preview.surface, |states| {
            if let Some(history) = states.data_map.get::<RefCell<History>>() {
                let cadence = &mut history.borrow_mut().cadence;
                if settled {
                    if let Some(at) = preview.last_pixel {
                        cadence.pixel_input(at);
                    }
                    cadence.finished(preview.native, preview.decision, &preview.motion);
                } else {
                    *cadence = Cadence::default();
                }
            }
        });
        // Re-evaluate the output in case the window moved between displays.
        self.send_scale(&preview.surface);
    }

    pub(crate) fn preview_browser_scroll(
        &mut self,
        root: &WlSurface,
        onset: bool,
        frame: &mut AxisFrame,
    ) {
        if !self.pressed_pointer_buttons.is_empty()
            || self.seat.get_keyboard().is_some_and(|k| {
                let m = k.modifier_state();
                m.ctrl || m.alt || m.logo || m.shift
            })
        {
            return;
        }
        let now = Instant::now();
        let pixel = frame.source == Some(AxisSource::Finger);
        if let Some(active) = self
            .scrolling
            .preview
            .as_mut()
            .filter(|p| p.surface == *root)
        {
            // Reversals and turns share the buffer scale. Restoring it
            // during a horizontal repaint rescales the pending delta.
            if now.duration_since(active.last_input) >= super::REMOTE_SCROLL_IDLE {
                active.motion.resume();
            }
            active.last_input = now;
            if pixel {
                active.last_pixel = Some(now);
            }
        } else {
            // Changing scale inside an existing Chromium scroll animation
            // can reapply a physical-pixel offset in the new coordinate space.
            if !chromium_window(&KeyboardFocus::Wayland(root.clone())) {
                return;
            }
            let Some((native, decision)) = with_states(root, |states| {
                let native = with_fractional_scale(states, |s| s.preferred_scale())?;
                let history = states.data_map.get::<RefCell<History>>()?;
                let cadence = &mut history.borrow_mut().cadence;
                if pixel {
                    cadence.pixel_input(now);
                }
                if frame.axis.0 != 0.0 || !starts_preview(onset, frame.source) {
                    return None;
                }
                let decision = cadence.choose(now, native, self.scrolling.profile.as_ref()?)?;
                Some((native, decision))
            }) else {
                return;
            };
            self.stop_scroll_preview();
            let Ok(timer) = self.loop_handle.insert_source(
                Timer::from_deadline(now + SETTLE),
                |_, _, state| {
                    if let Some(active) = &state.scrolling.preview {
                        let deadline = active.last_input + SETTLE;
                        if deadline > Instant::now() {
                            return TimeoutAction::ToInstant(deadline);
                        }
                    }
                    if let Some(preview) = state.scrolling.preview.take() {
                        state.restore_scroll_scale(preview, true);
                    }
                    TimeoutAction::Drop
                },
            ) else {
                return;
            };
            self.scrolling.last_preview_scale = Some(decision.scale);
            with_states(root, |states| {
                with_fractional_scale(states, |s| s.set_preferred_scale(decision.scale))
            });
            self.scrolling.preview = Some(Preview {
                surface: root.clone(),
                native,
                decision,
                motion: Motion::default(),
                pending_damage: false,
                last_input: now,
                last_pixel: pixel.then_some(now),
                timer,
            });
        }
        continuous_wheel(frame);
    }
}

// A precise gesture already carries pixel distances. Chromium can apply
// the new buffer density to just the first continuous deltas, before its
// viewport catches up. Retain any active preview until it settles, but
// only negotiate a new density on the first discrete wheel event.
fn starts_preview(onset: bool, source: Option<AxisSource>) -> bool {
    onset && source == Some(AxisSource::Wheel)
}

fn continuous_wheel(frame: &mut AxisFrame) {
    // Continuous input avoids starting a wheel animation across the scale
    // transition. Chromium maps one continuous unit to twelve CSS pixels.
    if let Some((x, y)) = frame.v120.take() {
        frame.source = Some(AxisSource::Continuous);
        frame.axis = (f64::from(x) / 12.0, f64::from(y) / 12.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use smithay::backend::input::Axis;

    #[test]
    fn ignore_caret_icons_and_banners_relative_to_the_window() {
        let pixels = 1920 * 1280;
        assert!(!large_update(0, 0, pixels));
        assert!(!large_update(20, 20, 32 * 32));
        assert!(!large_update(4, 40, pixels));
        assert!(!large_update(1040, 440, pixels));
        assert!(large_update(960, 640, pixels));
        assert!(large_update(1040, 440, 1280 * 720));
        assert!(large_update(i32::MAX, i32::MAX, pixels));
    }

    #[test]
    fn a_turn_within_a_scroll_prolongs_the_preview_but_axis_stop_does_not() {
        for source in [AxisSource::Finger, AxisSource::Wheel] {
            let turn = AxisFrame::new(123)
                .source(source)
                .value(Axis::Horizontal, 12.0);
            assert!(preview_input(&turn, false, true));
            assert_eq!(
                preview_input(&turn, false, false),
                source == AxisSource::Finger
            );
            assert!(!starts_preview(false, turn.source));
            let diagonal = turn.value(Axis::Vertical, -5.0);
            assert!(preview_input(&diagonal, false, true));
            let stop = AxisFrame::new(124).source(source).stop(Axis::Vertical);
            assert!(!preview_input(&stop, false, true));
        }
    }

    #[test]
    fn a_long_native_pixel_gesture_protects_the_next_notch() {
        let mut scrolling = crate::scrolling::Scrolling {
            profile: Some(Profile::new(Renderer::Software, Some(8))),
            ..Default::default()
        };
        let mut cadence = Cadence::default();
        let start = Instant::now();
        let finger = AxisFrame::new(123)
            .source(AxisSource::Finger)
            .value(Axis::Vertical, 5.0);
        // Only the first event is a redraw onset. The final event is at
        // 4760 ms, with large commits 140 ms apart at native density.
        for i in 0..=68 {
            let t = start + Duration::from_millis(i * 70);
            let onset = scrolling.remote_scroll_started(t);
            assert_eq!(onset, i == 0);
            assert!(scrolling.handles_preview_input(onset, &finger));
            assert!(!starts_preview(onset, finger.source));
            cadence.pixel_input(t);
            if i % 2 == 0 {
                cadence.commit(t);
            }
        }
        let now = start + Duration::from_millis(5100);
        assert!(scrolling.preview_settled(now));
        assert!(scrolling.remote_scroll_started(now));
        let profile = scrolling.profile.as_ref().unwrap();
        assert_eq!(cadence.choose(now, 2.0, profile).unwrap().scale, 1.0);
    }

    #[test]
    fn a_redraw_after_a_late_notch_need_not_change_density() {
        let mut scrolling = crate::scrolling::Scrolling::default();
        let mut at = Instant::now();
        assert!(scrolling.preview_settled(at));
        assert!(scrolling.remote_scroll_started(at));
        for ms in [124, 213, 299, 300] {
            at += Duration::from_millis(ms);
            assert_eq!(scrolling.preview_settled(at), ms >= 300);
            assert!(scrolling.remote_scroll_started(at));
        }
    }

    #[test]
    fn precise_input_does_not_start_a_scale_change() {
        for onset in [false, true] {
            assert!(!starts_preview(onset, Some(AxisSource::Finger)));
            assert!(!starts_preview(onset, Some(AxisSource::Continuous)));
            assert!(!starts_preview(onset, None));
        }
        assert!(!starts_preview(false, Some(AxisSource::Wheel)));
        assert!(starts_preview(true, Some(AxisSource::Wheel)));
    }

    #[test]
    fn wheel_distance_is_signed_and_finger_units_stay_intact() {
        for ticks in [-240, -120, 120, 240] {
            let mut frame = AxisFrame::new(123)
                .source(AxisSource::Wheel)
                .v120(Axis::Vertical, ticks);
            continuous_wheel(&mut frame);
            assert_eq!(frame.source, Some(AxisSource::Continuous));
            assert_eq!(frame.time, 123);
            assert_eq!(frame.v120, None);
            assert_eq!(frame.axis, (0.0, f64::from(ticks) / 12.0));
        }
        let mut finger = AxisFrame::new(234)
            .source(AxisSource::Finger)
            .value(Axis::Vertical, -0.75);
        continuous_wheel(&mut finger);
        assert_eq!(finger.axis, (0.0, -0.75));
        assert_eq!(finger.source, Some(AxisSource::Finger));
    }
}
