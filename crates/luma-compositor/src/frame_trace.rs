//! Opt-in bounded CPU wall-time observations, not GPU/presentation timestamps.
use std::{collections::VecDeque, time::Instant};

use serde::Serialize;

const CAPACITY: usize = 128;

#[derive(Serialize)]
pub struct FrameSample {
    index: u64,
    start_us: u64,
    interval_us: Option<u64>,
    pending_commits: u64,
    surface_commits: SurfaceCommits,
    oldest_commit_wait_us: Option<u64>,
    redraw_request_wait_us: Option<u64>,
    bind_render_us: u64,
    submit_us: u64,
    post_submit_us: u64,
    total_us: u64,
    physical_size: [i32; 2],
    #[serde(flatten)]
    render: FrameRender,
}

pub(crate) enum CommitSource {
    MenuBar,
    Dock,
    OtherShell,
    Application,
    Unattributed,
}

#[derive(Default, Serialize)]
struct SurfaceCommits {
    #[serde(skip_serializing_if = "is_zero")]
    menu_bar: u64,
    #[serde(skip_serializing_if = "is_zero")]
    dock: u64,
    #[serde(skip_serializing_if = "is_zero")]
    other_shell: u64,
    #[serde(skip_serializing_if = "is_zero")]
    application: u64,
    #[serde(skip_serializing_if = "is_zero")]
    unattributed: u64,
}

fn is_zero(count: &u64) -> bool {
    *count == 0
}

impl SurfaceCommits {
    fn total(&self) -> u64 {
        self.menu_bar + self.dock + self.other_shell + self.application + self.unattributed
    }
}

#[derive(Default, Serialize)]
pub(crate) struct FrameRender {
    #[serde(skip)]
    pub output_damage: Option<smithay::utils::Rectangle<i32, smithay::utils::Physical>>,
    #[serde(skip)]
    pub bands: Option<[smithay::utils::Rectangle<i32, smithay::utils::Physical>; 2]>,
    #[serde(skip)]
    pub damage_areas: Option<(u64, u64)>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub headless_export: Option<ExportTiming>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub headless_skip: Option<ExportSkip>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rotated_damage: Option<DamagePixels>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub retained_host_damage: Option<DamagePixels>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub host_shm_pixels: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub backdrop_filters: Option<BackdropFilters>,
}

#[derive(Default, Serialize)]
pub(crate) struct BackdropFilters {
    pub refreshed: usize,
    pub reused: usize,
    pub direct_layers: usize,
}

#[derive(Serialize)]
pub(crate) struct DamagePixels {
    pub target_pixels: u64,
    pub damaged_pixels: u64,
}

#[derive(Default, Serialize)]
struct DamageSummary {
    frames: usize,
    rect_pixels: u64,
    bounds_pixels: u64,
    expanded_frames: usize,
}

pub struct FrameStart {
    instant: Instant,
    interval_us: Option<u64>,
    surface_commits: SurfaceCommits,
    oldest_commit_wait_us: Option<u64>,
    redraw_request_wait_us: Option<u64>,
}

#[derive(Default)]
pub struct FrameTrace {
    enabled: bool,
    generation: u64,
    total: u64,
    exported_frames: u64,
    exported_pixels: u64,
    samples: VecDeque<FrameSample>,
    first_dock_enter: Option<Instant>,
    first_dock_commit: Option<Instant>,
    previous: Option<Instant>,
    oldest_commit: Option<Instant>,
    surface_commits: SurfaceCommits,
    redraw_request: Option<Instant>,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ExportSkip {
    NoDamage,
    AwaitingRequest,
    DeliveryFailed,
}

#[derive(Serialize)]
pub(crate) struct ExportTiming {
    pub readback_us: u64,
    pub copy_framebuffer_us: u64,
    pub publish_us: u64,
    pub reversed: bool,
    pub pixels: u64,
}

pub(crate) fn micros(duration: std::time::Duration) -> u64 {
    duration.as_micros().min(u64::MAX as u128) as u64
}

impl FrameTrace {
    pub fn configure(&mut self, enabled: bool) {
        *self = Self {
            enabled,
            generation: self.generation + 1,
            samples: VecDeque::with_capacity(if enabled { CAPACITY } else { 0 }),
            ..Default::default()
        };
    }

    pub(crate) fn tracing(&self) -> bool {
        self.enabled
    }

    pub(crate) fn dock_enter(&mut self) {
        if self.enabled {
            self.first_dock_enter.get_or_insert_with(Instant::now);
        }
    }

    pub(crate) fn commit_start(&self) -> Option<Instant> {
        self.enabled.then(Instant::now)
    }

    pub(crate) fn commit(&mut self, started: Instant, source: CommitSource) {
        self.oldest_commit.get_or_insert(started);
        let counter = match source {
            CommitSource::MenuBar => &mut self.surface_commits.menu_bar,
            CommitSource::Dock => {
                if self.first_dock_enter.is_some() {
                    self.first_dock_commit.get_or_insert(started);
                }
                &mut self.surface_commits.dock
            }
            CommitSource::OtherShell => &mut self.surface_commits.other_shell,
            CommitSource::Application => &mut self.surface_commits.application,
            CommitSource::Unattributed => &mut self.surface_commits.unattributed,
        };
        *counter += 1;
    }

    pub fn requested(&mut self) {
        if self.enabled {
            self.redraw_request.get_or_insert_with(Instant::now);
        }
    }

    pub fn begin(&mut self) -> Option<FrameStart> {
        if !self.enabled {
            return None;
        }
        let instant = Instant::now();
        let frame = FrameStart {
            instant,
            interval_us: self.previous.map(|previous| micros(instant - previous)),
            surface_commits: std::mem::take(&mut self.surface_commits),
            oldest_commit_wait_us: self.oldest_commit.take().map(|time| micros(instant - time)),
            redraw_request_wait_us: self
                .redraw_request
                .take()
                .map(|time| micros(instant - time)),
        };
        self.previous = Some(instant);
        Some(frame)
    }

    pub(crate) fn finish(
        &mut self,
        frame: FrameStart,
        session_start: Instant,
        render_done: Instant,
        submit_done: Instant,
        physical_size: [i32; 2],
        render: FrameRender,
    ) {
        let done = Instant::now();
        self.total += 1;
        // A long measurement can outlive the per-frame ring. These totals
        // cover the entire trace generation, including evicted samples.
        if let Some(export) = &render.headless_export {
            self.exported_frames += 1;
            self.exported_pixels += export.pixels;
        }
        if self.samples.len() == CAPACITY {
            self.samples.pop_front();
        }
        self.samples.push_back(FrameSample {
            index: self.total,
            start_us: micros(frame.instant - session_start),
            interval_us: frame.interval_us,
            pending_commits: frame.surface_commits.total(),
            surface_commits: frame.surface_commits,
            oldest_commit_wait_us: frame.oldest_commit_wait_us,
            redraw_request_wait_us: frame.redraw_request_wait_us,
            bind_render_us: micros(render_done - frame.instant),
            submit_us: micros(submit_done - render_done),
            post_submit_us: micros(done - submit_done),
            total_us: micros(done - frame.instant),
            physical_size,
            render,
        });
    }

    pub fn snapshot(&self, session_start: Instant) -> serde_json::Value {
        let mut snapshot = serde_json::json!({"enabled":self.enabled, "generation":self.generation,
            "capacity":CAPACITY, "total":self.total,
            "headless_totals":{"frames":self.exported_frames, "pixels":self.exported_pixels},
            "overwritten":self.total - self.samples.len() as u64, "samples":self.samples});
        // Keep the bounded control reply small even with a full trace ring.
        let mut damage = DamageSummary::default();
        for (rects, bounds) in self.samples.iter().filter_map(|f| f.render.damage_areas) {
            damage.frames += 1;
            damage.rect_pixels += rects;
            damage.bounds_pixels += bounds;
            damage.expanded_frames += usize::from(bounds > rects);
        }
        if damage.frames > 0 {
            snapshot["damage"] = serde_json::json!(damage);
        }
        // Map session-relative samples to an external clock only on request.
        if self.enabled {
            if let Some(enter) = self.first_dock_enter {
                snapshot["dock_enter_us"] = micros(enter.duration_since(session_start)).into();
                if let Some(commit) = self.first_dock_commit {
                    snapshot["dock_enter_to_commit_us"] =
                        micros(commit.duration_since(enter)).into();
                }
            }
            if let Ok(now) = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
                snapshot["session_epoch_us"] =
                    micros(now.saturating_sub(session_start.elapsed())).into();
            }
        }
        snapshot
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn export_totals_survive_eviction_and_reset_with_the_trace() {
        let mut trace = FrameTrace::default();
        let start = Instant::now();
        trace.configure(true);
        for index in 0..=CAPACITY {
            let frame = trace.begin().unwrap();
            let now = Instant::now();
            let render = FrameRender {
                headless_export: (index != 1).then_some(ExportTiming {
                    readback_us: 1,
                    copy_framebuffer_us: 1,
                    publish_us: 1,
                    reversed: false,
                    pixels: 42,
                }),
                ..Default::default()
            };
            trace.finish(frame, start, now, now, [7, 6], render);
        }
        let snapshot = trace.snapshot(start);
        assert_eq!(snapshot["overwritten"], 1);
        assert_eq!(snapshot["samples"][0]["index"], 2);
        assert_eq!(snapshot["headless_totals"]["frames"], CAPACITY);
        assert_eq!(snapshot["headless_totals"]["pixels"], 42 * CAPACITY);
        trace.configure(true);
        let reset = trace.snapshot(start);
        assert_eq!(reset["generation"], 2);
        assert_eq!(reset["headless_totals"]["frames"], 0);
        assert_eq!(reset["headless_totals"]["pixels"], 0);
        assert_eq!(reset["total"], 0);
    }
}
