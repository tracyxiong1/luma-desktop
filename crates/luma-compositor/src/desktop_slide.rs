//! Render-only Show Desktop offsets. Never move the client's input geometry.
use crate::Luma;
use smithay::{
    desktop::Window,
    output::Output,
    utils::{Logical, Rectangle},
};
use std::{collections::HashMap, time::Instant};

#[derive(Default)]
pub(crate) struct DesktopSlide {
    pub enabled: bool,
    run: Option<Run>,
}

struct Run {
    started: Instant,
    revision: u64,
    outputs: u64,
    start: f64,
    fraction: f64,
    travel: HashMap<u64, WindowTravel>,
}

pub(crate) struct WindowTravel {
    dx: i32,
    // Only outputs where the window was visible before hiding (or after restoring).
    outputs: Vec<Output>,
}

fn progress(start: f64, showing: bool, elapsed: f64) -> f64 {
    let end = if showing { 1.0 } else { 0.0 };
    end + (start - end) * (1.0 - elapsed.clamp(0.0, 1.0)).powi(3)
}

fn exit_offset(rect: Rectangle<i32, Logical>, area: Rectangle<i32, Logical>) -> i32 {
    // Include the full shadow when the last visible edge leaves the output.
    const SHADOW: i32 = 48;
    let left = rect.loc.x + rect.size.w - area.loc.x;
    let right = area.loc.x + area.size.w - rect.loc.x;
    if left <= right {
        -left - SHADOW
    } else {
        right + SHADOW
    }
}

impl Luma {
    fn desktop_motion_allowed(&self) -> bool {
        self.desktop_slide.enabled
            && !self.session_locked()
            && self.screencast.active_generation().is_none()
            && self.overview.scene.is_none()
            && !self.grouped_work.enabled
    }

    pub(crate) fn desktop_travel(&self) -> HashMap<u64, WindowTravel> {
        let mut travel = HashMap::new();
        if !self.desktop_motion_allowed() {
            return travel;
        }
        let outputs: Vec<_> = self
            .space
            .outputs()
            .filter(|o| self.foreground_fullscreen_on(o).is_none())
            .filter_map(|o| Some((o, self.space.output_geometry(o)?)))
            .collect();
        for w in self.space.elements() {
            if self.is_shell(w)
                || self.is_trusted_portal_window(w)
                || self.presentation_fit(w).is_some()
            {
                continue;
            }
            let (Some(id), Some(rect)) = (self.window_ids.get(w), self.space.element_bbox(w))
            else {
                continue;
            };
            // A spanning window has one logical position. Choose its exit
            // against the outer edges of the outputs on which it is visible,
            // then let each output apply its own scale to the same offset.
            let visible = outputs
                .iter()
                .filter(|(o, _)| self.window_is_presented_on(w, o, None));
            let Some(area) = visible
                .clone()
                .map(|(_, area)| *area)
                .reduce(|a, b| a.merge(b))
            else {
                continue;
            };
            let dx = exit_offset(rect, area);
            let outputs = visible.map(|(output, _)| (*output).clone()).collect();
            travel.insert(*id, WindowTravel { dx, outputs });
        }
        travel
    }

    pub(crate) fn begin_desktop_slide(&mut self, travel: HashMap<u64, WindowTravel>) {
        let old = self.desktop_slide.run.take();
        if travel.is_empty() {
            return;
        }
        let start = old
            .filter(|run| {
                run.revision.checked_add(1) == Some(self.workspaces.revision)
                    && run.outputs == self.output_applied_serial
            })
            .map_or(
                if self.workspaces.desktop_shown {
                    0.0
                } else {
                    1.0
                },
                |run| run.fraction,
            );
        self.desktop_slide.run = Some(Run {
            started: Instant::now(),
            revision: self.workspaces.revision,
            outputs: self.output_applied_serial,
            start,
            fraction: start,
            travel,
        });
        self.needs_redraw = true;
    }

    pub(crate) fn advance_desktop_slide(&mut self) -> bool {
        let Some(mut run) = self.desktop_slide.run.take() else {
            return false;
        };
        let elapsed = run.started.elapsed().as_secs_f64() / 0.24;
        if elapsed >= 1.0
            || !self.desktop_motion_allowed()
            || run.revision != self.workspaces.revision
            || run.outputs != self.output_applied_serial
        {
            return false;
        }
        run.fraction = progress(run.start, self.workspaces.desktop_shown, elapsed);
        self.desktop_slide.run = Some(run);
        self.needs_redraw = true;
        true
    }

    pub(crate) fn slide_offset(&self, w: &Window, output: &Output) -> Option<i32> {
        let run = self.desktop_slide.run.as_ref()?;
        let travel = run.travel.get(self.window_ids.get(w)?)?;
        if !travel.outputs.contains(output)
            || !self.window_workspace_admitted(w)
            || !self.on_current_workspace(w)
            || !self.mapped_windows.contains(w)
            || self.minimized_windows.contains_key(w)
            || !self.window_has_buffer(w)
            || self.fullscreen_ancestor(w).is_some()
            || self.presentation_fit(w).is_some()
        {
            return None;
        }
        Some((travel.dx as f64 * run.fraction).round() as i32)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stacked_outputs_use_the_outer_edge_even_when_their_widths_differ() {
        let above = Rectangle::new((-240, -720).into(), (1280, 720).into());
        let below = Rectangle::new((0, 0).into(), (800, 600).into());
        let area = above.merge(below);
        for (x, expected) in [(-100, -588), (370, 718)] {
            let rect = Rectangle::new((x, -160).into(), (400, 320).into());
            assert!(rect.overlaps(above) && rect.overlaps(below));
            let offset = exit_offset(rect, area);
            assert_eq!(offset, expected);
            let moved = Rectangle::new((x + offset, -160).into(), rect.size);
            assert!(!moved.overlaps(above) && !moved.overlaps(below));
        }
    }

    #[test]
    fn reversing_preserves_drawn_position() {
        let middle = progress(0.0, true, 0.35);
        assert!(middle > 0.35 && middle < 1.0);
        assert_eq!(progress(middle, false, 0.0), middle);
        assert_eq!(progress(middle, false, 1.0), 0.0);
        assert_eq!(progress(middle, true, 1.0), 1.0);
    }
}
