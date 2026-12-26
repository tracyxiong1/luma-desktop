use smithay::{
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle},
};

use crate::Luma;

use super::resize_grab::ResizeEdge;

const SNAP_DISTANCE: i64 = 8;
const RELEASE_DISTANCE: i64 = 14;

#[derive(PartialEq, Eq)]
struct EdgeAlignment {
    neighbor: Window,
    moving_edge: usize,
    neighbor_edge: usize,
}

struct Candidate {
    edge: EdgeAlignment,
    delta: i64,
    retained: bool,
}

#[derive(Default)]
pub(crate) struct WindowAlignment {
    edges: [Option<EdgeAlignment>; 2],
}

impl WindowAlignment {
    pub(crate) fn active(&self) -> bool {
        self.edges.iter().any(Option::is_some)
    }

    pub(crate) fn clear(&mut self) {
        self.edges = [None, None];
    }

    pub(super) fn held_axes(&self) -> [bool; 2] {
        self.edges.each_ref().map(Option::is_some)
    }

    pub(super) fn retain_axes(&mut self, keep: [bool; 2]) {
        for (edge, keep) in self.edges.iter_mut().zip(keep) {
            if !keep {
                *edge = None;
            }
        }
    }

    pub(crate) fn offset(
        &mut self,
        state: &Luma,
        moving: &Window,
        pointer: Point<f64, Logical>,
        proposed: Rectangle<i32, Logical>,
        acquire: bool,
    ) -> Point<i32, Logical> {
        let Some(output) = state.output_at(pointer) else {
            self.clear();
            return Point::default();
        };
        self.edge_deltas(state, moving, output, proposed, None, acquire)
    }

    pub(super) fn resize_offset(
        &mut self,
        state: &Luma,
        moving: &Window,
        proposed: Rectangle<i32, Logical>,
        moving_edges: ResizeEdge,
        acquire: bool,
    ) -> Point<i32, Logical> {
        let Some(output) = state.window_store.resize_output(moving) else {
            self.clear();
            return Point::default();
        };
        self.edge_deltas(state, moving, output, proposed, Some(moving_edges), acquire)
    }

    fn edge_deltas(
        &mut self,
        state: &Luma,
        moving: &Window,
        output: &Output,
        proposed: Rectangle<i32, Logical>,
        resize: Option<ResizeEdge>,
        acquire: bool,
    ) -> Point<i32, Logical> {
        let Some(area) = state.output_work_area(output) else {
            self.clear();
            return Point::default();
        };
        if state.is_shell(moving)
            || state.window_store.parent(moving).is_some()
            || (resize.is_none()
                && (proposed.size.w > area.size.w || proposed.size.h > area.size.h))
        {
            // An output-fit transaction can still replace the moving buffer.
            self.clear();
            return Point::default();
        }

        let bounds = edges(area);
        let moving_edges = edges(proposed);
        let edge_flags = [
            [ResizeEdge::LEFT, ResizeEdge::RIGHT],
            [ResizeEdge::TOP, ResizeEdge::BOTTOM],
        ];
        let workspace = state.window_workspace(moving);
        let fullscreen = state.foreground_fullscreen_on(output);
        let mut best: [Option<Candidate>; 2] = [None, None];
        for neighbor in state.space.elements().rev() {
            if neighbor == moving
                || state.is_shell(neighbor)
                || state.window_store.parent(neighbor).is_some()
                || state.window_workspace(neighbor) != workspace
                || state.window_output(neighbor) != Some(output)
                || state.window_is_fullscreen(neighbor)
                || !state.window_is_presented_on(neighbor, output, fullscreen.as_ref())
                || neighbor
                    .x11_surface()
                    .is_some_and(|surface| surface.is_override_redirect())
            {
                continue;
            }
            let Some(rect) = state.space.element_geometry(neighbor) else {
                continue;
            };
            let rendered = state
                .presentation_fit(neighbor)
                .map_or(rect, |fit| fit.projected_rect(rect));
            let neighbor_edges = edges(rendered);
            for (axis, best) in best.iter_mut().enumerate() {
                let cross = 1 - axis;
                for (moving_edge, from) in moving_edges[axis].into_iter().enumerate() {
                    if resize.is_some_and(|sides| !sides.contains(edge_flags[axis][moving_edge])) {
                        continue;
                    }
                    for (neighbor_edge, to) in neighbor_edges[axis].into_iter().enumerate() {
                        let delta = to - from;
                        let retained = self.edges[axis].as_ref().is_some_and(|edge| {
                            &edge.neighbor == neighbor
                                && edge.moving_edge == moving_edge
                                && edge.neighbor_edge == neighbor_edge
                        });
                        let distance = if retained {
                            RELEASE_DISTANCE
                        } else {
                            SNAP_DISTANCE
                        };
                        let [mut lower, mut upper] = moving_edges[axis];
                        if resize.is_none() || moving_edge == 0 {
                            lower += delta;
                        }
                        if resize.is_none() || moving_edge == 1 {
                            upper += delta;
                        }
                        if (!acquire && !retained)
                            || delta.abs() > distance
                            || moving_edges[cross][1] + distance < neighbor_edges[cross][0]
                            || neighbor_edges[cross][1] + distance < moving_edges[cross][0]
                            || lower < bounds[axis][0]
                            || upper > bounds[axis][1]
                            || lower >= upper
                        {
                            continue;
                        }
                        // Prefer the held edge, then the closest edge. A tie keeps
                        // the window higher in the stack.
                        if best.as_ref().is_none_or(|current| {
                            (!retained, delta.abs()) < (!current.retained, current.delta.abs())
                        }) {
                            *best = Some(Candidate {
                                edge: EdgeAlignment {
                                    neighbor: neighbor.clone(),
                                    moving_edge,
                                    neighbor_edge,
                                },
                                delta,
                                retained,
                            });
                        }
                    }
                }
            }
        }
        let delta = best
            .each_ref()
            .map(|candidate| candidate.as_ref().map_or(0, |candidate| candidate.delta));
        self.edges = best.map(|candidate| candidate.map(|candidate| candidate.edge));
        (delta[0] as i32, delta[1] as i32).into()
    }
}

fn edges(rect: Rectangle<i32, Logical>) -> [[i64; 2]; 2] {
    let x = i64::from(rect.loc.x);
    let y = i64::from(rect.loc.y);
    [
        [x, x + i64::from(rect.size.w)],
        [y, y + i64::from(rect.size.h)],
    ]
}
