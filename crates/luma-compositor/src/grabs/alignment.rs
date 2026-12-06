use smithay::{
    desktop::Window,
    utils::{Logical, Point, Rectangle},
};

use crate::Luma;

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
        let Some(area) = state.output_work_area(output) else {
            self.clear();
            return Point::default();
        };
        if state.is_shell(moving)
            || state.window_parents.contains_key(moving)
            || proposed.size.w > area.size.w
            || proposed.size.h > area.size.h
        {
            // An output-fit transaction can still replace the moving buffer.
            self.clear();
            return Point::default();
        }

        let bounds = edges(area);
        let moving_edges = edges(proposed);
        let workspace = state.window_workspace(moving);
        let fullscreen = state.foreground_fullscreen_on(output);
        let mut best: [Option<Candidate>; 2] = [None, None];
        for neighbor in state.space.elements().rev() {
            if neighbor == moving
                || state.is_shell(neighbor)
                || state.window_parents.contains_key(neighbor)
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
                        if (!acquire && !retained)
                            || delta.abs() > distance
                            || moving_edges[cross][1] + distance < neighbor_edges[cross][0]
                            || neighbor_edges[cross][1] + distance < moving_edges[cross][0]
                            || moving_edges[axis][0] + delta < bounds[axis][0]
                            || moving_edges[axis][1] + delta > bounds[axis][1]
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
