//! Choose a buffer density at gesture boundaries. All samples here are local:
//! a delayed RFB pull is not evidence that the client needs cheaper buffers.
use std::time::{Duration, Instant};

use serde::Serialize;

// Ignore isolated repaints, caret blinks and time spent idle.
const RECENT: Duration = Duration::from_millis(450);
const REUSE: Duration = Duration::from_secs(5);
const MIN_SAMPLES: u8 = 3;

#[derive(Clone, Copy, Default, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Renderer {
    Software,
    Device,
    #[default]
    Unknown,
}

#[derive(Default)]
pub(crate) struct Profile {
    pub renderer: Renderer,
    pub parallelism: Option<usize>,
    // Time spent rendering and reading back large frames. Exclude network
    // delivery, tiny cursor updates and frames for which no pull was pending.
    render: Option<(Instant, f64)>,
}

impl Profile {
    pub(super) fn new(renderer: Renderer, parallelism: Option<usize>) -> Self {
        Self {
            renderer,
            parallelism,
            render: None,
        }
    }

    pub fn rendered(&mut self, now: Instant, elapsed: Duration) {
        let ms = elapsed.as_secs_f64() * 1000.0;
        let smooth = self
            .render_ms(now)
            .map_or(ms, |prior| 0.75 * prior + 0.25 * ms);
        self.render = Some((now, smooth));
    }

    pub fn render_ms(&self, now: Instant) -> Option<f64> {
        self.render
            .filter(|(at, _)| now.duration_since(*at) <= RECENT)
            .map(|(_, ms)| ms)
    }

    // A device-backed compositor does not guarantee accelerated rendering in
    // the application. Bias the initial estimate, then use observed cadence.
    fn budget_ms(&self, now: Instant) -> f64 {
        match self.renderer {
            Renderer::Software
                if self.parallelism.is_some_and(|n| n <= 2)
                    || self.render_ms(now).is_some_and(|ms| ms >= 32.0) =>
            {
                75.0
            }
            Renderer::Software => 90.0,
            Renderer::Device => 105.0,
            Renderer::Unknown => 95.0,
        }
    }
}

// Wayland fractional-scale accepts all quarter steps. Never change the
// scale of the output or ask for supersampling above the original density.
const STEPS: [f64; 5] = [2.0, 1.75, 1.5, 1.25, 1.0];

fn highest_fitting(native: f64, interval_ms: f64, budget_ms: f64) -> f64 {
    STEPS
        .into_iter()
        .find(|&scale| {
            scale <= native && interval_ms * scale * scale <= budget_ms * native * native
        })
        .unwrap_or(1.0)
}

#[derive(Default)]
pub(super) struct Cadence {
    last: Option<Instant>,
    last_pixel: Option<Instant>,
    intervals: u8,
    mean_ms: f64,
    fast: u8,
    hint: Option<Hint>,
}

struct Hint {
    native: f64,
    scale: f64,
    since: Instant,
}

pub(super) struct Decision {
    pub scale: f64,
    step: f64,
    software: bool,
    // A fast reversal may see just the previous low-resolution buffers.
    // Reusing the decision alone must not start a new five-second lease.
    since: Instant,
}

impl Cadence {
    pub fn commit(&mut self, now: Instant) {
        let Some(last) = self.last.replace(now) else {
            return;
        };
        let gap = now.duration_since(last);
        if gap < Duration::from_millis(80) || gap > RECENT {
            self.intervals = 0;
            self.fast = if gap < Duration::from_millis(80) {
                self.fast.saturating_add(1)
            } else {
                0
            };
            if self.fast >= MIN_SAMPLES {
                self.hint = None;
            }
            return;
        }
        let ms = gap.as_secs_f64() * 1000.0;
        self.fast = 0;
        self.mean_ms = if self.intervals == 0 {
            ms
        } else {
            (self.mean_ms + ms) / 2.0
        };
        self.intervals = self.intervals.saturating_add(1);
    }

    pub fn pixel_input(&mut self, now: Instant) {
        self.last_pixel = Some(now);
    }

    pub fn choose(&self, now: Instant, native: f64, profile: &Profile) -> Option<Decision> {
        if !matches!(native, 2.0 | 1.5 | 1.25) {
            return None;
        }
        let hint = self
            .hint
            .as_ref()
            .filter(|h| h.native == native && now.duration_since(h.since) < REUSE);
        let software = profile.renderer == Renderer::Software;
        // Chromium snaps the scroll offset to buffer pixels. At 1.5x an
        // odd CSS offset lands between pixels and can remain half a CSS
        // pixel off on return to 2x. Preserve the integer grid for pixel
        // gestures, including a switch to notches within the feedback window.
        let pixel = self
            .last_pixel
            .is_some_and(|t| now.duration_since(t) < REUSE);
        let step = if native == 2.0 && pixel { 1.0 } else { 0.25 };
        let decision = |scale: f64, since| Decision {
            scale: (scale / step).floor() * step,
            step,
            software,
            since,
        };
        let need = if software { 2 } else { MIN_SAMPLES };
        if self.intervals >= need && self.last.is_some_and(|at| now.duration_since(at) <= RECENT) {
            // If Luma itself dominates the gap, reducing the client's buffer
            // cannot remove the cost of the unchanged full-size output.
            if profile
                .render_ms(now)
                .is_some_and(|ms| ms * 2.0 >= self.mean_ms)
            {
                return None;
            }
            let mut scale = highest_fitting(native, self.mean_ms, profile.budget_ms(now));
            if scale == native {
                return None;
            }
            // Prefer feedback from the real scroll over small fluctuations
            // in passive animation speed. A large change starts a fresh probe.
            if let Some(h) = hint.filter(|h| (h.scale - scale).abs() <= 0.25) {
                scale = h.scale;
            }
            return (scale < native).then(|| decision(scale, now));
        }
        hint.filter(|h| h.scale < native)
            .map(|h| decision(h.scale, h.since))
    }

    pub fn finished(&mut self, native: f64, decision: Decision, motion: &Motion) {
        // A long scroll can outlive the original estimate. Preserve evidence
        // of expensive rendering through a quick reversal before enough new
        // native buffers arrive. Don't treat preview frames as native samples.
        *self = Self {
            last_pixel: self.last_pixel,
            hint: Some(Hint {
                native,
                since: motion
                    .pressure_at(decision.scale, native)
                    .unwrap_or(decision.since),
                scale: motion.next(decision.scale, native, decision.software, decision.step),
            }),
            ..Self::default()
        };
    }
}

#[derive(Default)]
pub(super) struct Motion {
    last: Option<Instant>,
    last_sample: Option<Instant>,
    samples: u32,
    total: Duration,
}

impl Motion {
    pub fn resume(&mut self) {
        // Keep the feedback, but don't count a pause as a slow frame.
        self.last = None;
    }

    pub fn commit(&mut self, now: Instant, last_input: Instant) {
        // Exclude the first handoff, pauses, and the final smooth-scroll tail.
        if now.duration_since(last_input) >= super::super::REMOTE_SCROLL_IDLE {
            return;
        }
        if let Some(last) = self.last.replace(now) {
            let gap = now.duration_since(last);
            if gap <= RECENT {
                self.last_sample = Some(now);
                self.samples += 1;
                self.total += gap;
            }
        }
    }

    fn mean_ms(&self) -> Option<f64> {
        (self.samples >= 4).then(|| self.total.as_secs_f64() * 1000.0 / f64::from(self.samples))
    }

    fn pressure_at(&self, scale: f64, native: f64) -> Option<Instant> {
        // Require sustained slow drawing even at the cheaper density (20 Hz
        // or slower), and at least 120 ms per native frame by pixel count.
        // Date this from the last actual sample, never from the settle timer.
        let ms = self.mean_ms()?;
        self.last_sample
            .filter(|_| ms >= 50.0 && ms * native * native >= 120.0 * scale * scale)
    }

    fn next(&self, scale: f64, native: f64, software: bool, step: f64) -> f64 {
        let Some(ms) = self.mean_ms() else {
            return scale;
        };
        let higher = (scale + step).min(native);
        // Separate thresholds prevent 1x/1.25x oscillation at the boundary.
        // On software rendering, a full second of slow motion is stronger
        // evidence than a few frames of passive animation. Only step back
        // up if the projected cost at the higher density leaves headroom.
        let (slow, fast) = if software && self.total >= Duration::from_secs(1) && self.samples >= 8
        {
            (80.0, 65.0)
        } else {
            (110.0, 85.0)
        };
        if ms > slow {
            (scale - step).max(1.0)
        } else if ms * higher * higher < fast * scale * scale {
            higher
        } else {
            scale
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn software() -> Profile {
        Profile {
            renderer: Renderer::Software,
            parallelism: Some(8),
            ..Profile::default()
        }
    }

    fn paced(interval_ms: u64, count: u32) -> (Cadence, Instant) {
        let now = Instant::now();
        let mut c = Cadence::default();
        for i in 0..=count {
            c.commit(now + Duration::from_millis(interval_ms) * i);
        }
        (c, now + Duration::from_millis(interval_ms) * count)
    }

    #[test]
    fn choose_highest_affordable_density_without_supersampling() {
        for (gap, expected) in [
            (80, None),
            (100, Some(1.75)),
            (140, Some(1.5)),
            (200, Some(1.25)),
            (300, Some(1.0)),
        ] {
            let (c, now) = paced(gap, 2);
            let scale = |n| c.choose(now, n, &software()).map(|d| d.scale);
            assert_eq!(scale(2.0), expected);
            for native in [1.25, 1.5] {
                assert!(scale(native).is_none_or(|s| s < native && s >= 1.0));
            }
            for native in [1.0, 1.2, 3.0] {
                assert_eq!(scale(native), None);
            }
        }
    }

    #[test]
    fn pixel_motion_keeps_whole_css_offsets_across_preview_and_recovery() {
        for gap in [100, 140, 200, 300] {
            let (mut c, now) = paced(gap, 3);
            let p = software();
            let original = c.choose(now, 2.0, &p).unwrap().scale;
            c.pixel_input(now);
            let decision = c.choose(now, 2.0, &p).unwrap();
            assert!(decision.scale <= original);
            for offset in [6.0, 20.0, 15.0, 135.0] {
                assert_eq!((offset * decision.scale).fract(), 0.0);
            }
            c.finished(2.0, decision, &Motion::default());
            let later = now + Duration::from_millis(350);
            assert_eq!(c.choose(later, 2.0, &p).unwrap().scale, 1.0);
            assert!(c.choose(now + REUSE, 2.0, &p).is_none());
        }
    }

    #[test]
    fn fast_pixel_motion_can_go_back_to_native_density_in_one_step() {
        let (mut c, now) = paced(140, 3);
        c.pixel_input(now);
        let decision = c.choose(now, 2.0, &software()).unwrap();
        let mut motion = Motion::default();
        for i in 0..=4 {
            let t = now + Duration::from_millis(16 * i);
            motion.commit(t, t);
        }
        c.finished(2.0, decision, &motion);
        let later = now + Duration::from_millis(400);
        assert!(c.choose(later, 2.0, &software()).is_none());
    }

    #[test]
    fn pixel_alignment_is_local_to_recent_motion_on_an_integer_output() {
        let (mut c, now) = paced(100, 3);
        c.pixel_input(now);
        let p = software();
        assert_eq!(c.choose(now, 1.5, &p).unwrap().scale, 1.25);
        assert!(c.choose(now, 1.0, &p).is_none());
        for i in 0..=3 {
            c.commit(now + REUSE + Duration::from_millis(100 * i));
        }
        let later = now + REUSE + Duration::from_millis(300);
        assert_eq!(c.choose(later, 2.0, &p).unwrap().scale, 1.75);
    }

    #[test]
    fn require_recent_repeated_slow_draws() {
        for (gap, count) in [(33, 20), (500, 4), (160, 1)] {
            let (c, at) = paced(gap, count);
            assert!(c.choose(at, 2.0, &software()).is_none());
        }
        let (mut c, at) = paced(180, 3);
        assert!(c
            .choose(at + RECENT + Duration::from_millis(1), 2.0, &software())
            .is_none());
        c.commit(at + Duration::from_millis(33));
        assert!(c
            .choose(at + Duration::from_millis(33), 2.0, &software())
            .is_none());
    }

    #[test]
    fn hardware_bias_does_not_override_observed_slow_drawing() {
        let device = Profile {
            renderer: Renderer::Device,
            ..Profile::default()
        };
        let (c, at) = paced(120, 2);
        assert!(c.choose(at, 2.0, &device).is_none());
        assert!(c.choose(at, 2.0, &Profile::default()).is_none());
        let (c, at) = paced(120, 3);
        assert_eq!(c.choose(at, 2.0, &device).unwrap().scale, 1.75);
        assert_eq!(c.choose(at, 2.0, &software()).unwrap().scale, 1.5);
        let (c, at) = paced(110, 3);
        let mut p = software();
        assert_eq!(c.choose(at, 2.0, &p).unwrap().scale, 1.75);
        p.parallelism = Some(2);
        assert_eq!(c.choose(at, 2.0, &p).unwrap().scale, 1.5);
    }

    #[test]
    fn do_not_blame_application_for_slow_compositor() {
        let (c, at) = paced(110, 3);
        let mut p = software();
        p.rendered(at, Duration::from_millis(60));
        assert!(c.choose(at, 2.0, &p).is_none());
        p.rendered(at, Duration::from_millis(20));
        assert_eq!(p.render_ms(at), Some(50.0));
        assert_eq!(c.choose(at, 2.0, &p).unwrap().scale, 1.5);
        let later = at + Duration::from_secs(1);
        assert_eq!(p.render_ms(later), None);
        p.rendered(later, Duration::from_millis(12));
        assert_eq!(p.render_ms(later), Some(12.0));
    }

    #[test]
    fn gesture_feedback_moves_one_step_only_after_enough_samples() {
        for (ms, next) in [(40, 1.75), (70, 1.5), (115, 1.25)] {
            let (mut c, at) = paced(140, 3);
            let decision = c.choose(at, 2.0, &software()).unwrap();
            let mut m = Motion::default();
            let mut t = at;
            for _ in 0..4 {
                t += Duration::from_millis(ms);
                m.commit(t, t);
            }
            assert_eq!(m.next(1.5, 2.0, true, 0.25), 1.5);
            t += Duration::from_millis(ms);
            m.commit(t, t);
            m.commit(t + Duration::from_millis(250), t);
            assert_eq!(m.samples, 4);
            c.finished(2.0, decision, &m);
            assert_eq!(c.choose(t, 2.0, &software()).unwrap().scale, next);
            assert!(c.choose(t, 1.5, &software()).is_none());
        }
    }

    #[test]
    fn sustained_software_motion_uses_measured_cost_with_headroom() {
        let motion = |ms, samples| Motion {
            samples,
            total: Duration::from_millis(ms) * samples,
            ..Motion::default()
        };
        // Short gestures and device-backed compositors keep the original thresholds.
        assert_eq!(motion(90, 11).next(1.25, 2.0, true, 0.25), 1.25);
        assert_eq!(motion(90, 12).next(1.25, 2.0, false, 0.25), 1.25);
        assert_eq!(motion(90, 12).next(1.25, 2.0, true, 0.25), 1.0);
        assert_eq!(motion(80, 15).next(1.25, 2.0, true, 0.25), 1.25);
        // Don't bounce up to 1.25x until the cost there is likely below 65 ms.
        assert_eq!(motion(50, 24).next(1.0, 2.0, true, 0.25), 1.0);
        assert_eq!(motion(40, 30).next(1.0, 2.0, true, 0.25), 1.25);
    }

    #[test]
    fn only_confirmed_pressure_extends_the_hint() {
        for (gap, scale, expected) in [
            (49, 1.0, false), // fast enough despite a large scale ratio
            (50, 1.0, true),
            (67, 1.5, false), // projected native cost just under 120 ms
            (68, 1.5, true),
        ] {
            let mut motion = Motion::default();
            let mut t = Instant::now();
            for _ in 0..4 {
                motion.commit(t, t);
                t += Duration::from_millis(gap);
            }
            assert!(motion.pressure_at(scale, 2.0).is_none());
            motion.resume();
            t += Duration::from_millis(180);
            motion.commit(t, t);
            assert_eq!(motion.samples, 3);
            t += Duration::from_millis(gap);
            motion.commit(t, t);
            assert_eq!(motion.samples, 4);
            motion.commit(t + Duration::from_millis(230), t);
            assert_eq!(motion.pressure_at(scale, 2.0), expected.then_some(t));
        }
    }

    #[test]
    fn a_long_scroll_can_reverse_before_native_samples_arrive() {
        let (mut c, at) = paced(300, 3);
        let mut now = at;
        for _ in 0..3 {
            let decision = c.choose(now, 2.0, &software()).unwrap();
            assert_eq!(decision.scale, 1.0);
            let mut motion = Motion::default();
            for _ in 0..36 {
                now += Duration::from_millis(70);
                motion.commit(now, now);
            }
            c.finished(2.0, decision, &motion);
            now += Duration::from_millis(360);
        }
        // A genuinely fast new page still invalidates a freshly renewed hint.
        for i in 0..=3 {
            c.commit(now + Duration::from_millis(i * 25));
        }
        assert!(c
            .choose(now + Duration::from_millis(100), 2.0, &software())
            .is_none());
    }

    #[test]
    fn reversals_do_not_renew_a_stale_hint_and_fast_frames_clear_it() {
        let (mut c, at) = paced(190, 3);
        let decision = c.choose(at, 2.0, &software()).unwrap();
        c.finished(2.0, decision, &Motion::default());
        let reversal = c
            .choose(at + Duration::from_secs(4), 2.0, &software())
            .unwrap();
        c.finished(2.0, reversal, &Motion::default());
        assert!(c.choose(at + REUSE, 2.0, &software()).is_none());
        for i in 0..=3 {
            c.commit(at + Duration::from_millis(4100 + i * 30));
        }
        assert!(c
            .choose(at + Duration::from_millis(4200), 2.0, &software())
            .is_none());
    }
}
