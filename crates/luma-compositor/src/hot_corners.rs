//! Dwell on an exposed output corner using the current seat and Shell authority.
use std::time::Duration;

use serde::{Deserialize, Serialize};
use smithay::{
    output::Output,
    reexports::calloop::{
        timer::{TimeoutAction, Timer},
        RegistrationToken,
    },
    utils::{Logical, Point},
};

use crate::{overview::Scope, shell_input::InputOrigin, Luma};

const CORNER_DWELL: Duration = Duration::from_millis(400);
const CORNER_SIZE: f64 = 4.0;

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    #[default]
    Off,
    ShowDesktop,
    WindowOverview,
    ApplicationOverview,
}

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Modifier {
    #[default]
    None,
    Super,
    Control,
    Shift,
    Alt,
}

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    action: Action,
    modifier: Modifier,
}

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Bindings {
    top_left: Binding,
    top_right: Binding,
    bottom_left: Binding,
    bottom_right: Binding,
}

#[derive(PartialEq, Eq)]
struct Corner {
    output: Output,
    right: bool,
    bottom: bool,
}

#[derive(Default)]
pub(crate) struct HotCorners {
    pub(crate) bindings: Bindings,
    visit: Option<Corner>,
    timer: Option<RegistrationToken>,
}

impl Bindings {
    fn at(self, corner: &Corner) -> Binding {
        match (corner.right, corner.bottom) {
            (false, false) => self.top_left,
            (true, false) => self.top_right,
            (false, true) => self.bottom_left,
            (true, true) => self.bottom_right,
        }
    }
}

impl Luma {
    pub(crate) fn set_hot_corners(&mut self, bindings: Bindings) {
        if self.hot_corners.bindings != bindings {
            self.cancel_hot_corner_dwell();
            self.hot_corners.bindings = bindings;
        }
    }

    pub(crate) fn reset_hot_corner_visit(&mut self) {
        self.cancel_hot_corner_dwell();
        self.hot_corners.visit = None;
    }

    pub(crate) fn cancel_hot_corner_dwell(&mut self) {
        if let Some(timer) = self.hot_corners.timer.take() {
            self.loop_handle.remove(timer);
        }
    }

    pub(crate) fn hot_corner_motion(&mut self, position: Option<Point<f64, Logical>>) {
        if self.hot_corners.bindings == Bindings::default() && self.hot_corners.visit.is_none() {
            return;
        }
        let corner = position.and_then(|point| self.exposed_corner(point));
        if self.hot_corners.visit == corner {
            return;
        }
        self.cancel_hot_corner_dwell();
        self.hot_corners.visit = corner;
        let Some(binding) = self.current_hot_corner_binding() else {
            return;
        };
        let Some(origin) = self.capture_shell_input_origin() else {
            return;
        };
        if self.hot_corner_input_ready(binding) {
            self.hot_corners.timer = self
                .loop_handle
                .insert_source(Timer::from_duration(CORNER_DWELL), move |_, _, state| {
                    state.finish_hot_corner_dwell(origin);
                    TimeoutAction::Drop
                })
                .ok();
        }
    }

    fn exposed_corner(&self, point: Point<f64, Logical>) -> Option<Corner> {
        let (output, area) = self.space.outputs().find_map(|output| {
            let area = self.space.output_geometry(output)?.to_f64();
            area.contains(point).then_some((output, area))
        })?;
        let right = point.x - area.loc.x >= area.size.w / 2.0;
        let bottom = point.y - area.loc.y >= area.size.h / 2.0;
        let x = if right {
            area.loc.x + area.size.w
        } else {
            area.loc.x
        };
        let y = if bottom {
            area.loc.y + area.size.h
        } else {
            area.loc.y
        };
        if (point.x - x).abs() > CORNER_SIZE || (point.y - y).abs() > CORNER_SIZE {
            return None;
        }
        let across_x = if right { x + 0.5 } else { x - 0.5 };
        let across_y = if bottom { y + 0.5 } else { y - 0.5 };
        let neighbors = [
            (across_x, point.y),
            (point.x, across_y),
            (across_x, across_y),
        ];
        let at_seam = self.space.outputs().any(|other| {
            other != output
                && self.space.output_geometry(other).is_some_and(|other| {
                    neighbors
                        .iter()
                        .any(|&neighbor| other.to_f64().contains(neighbor))
                })
        });
        (!at_seam).then(|| Corner {
            output: output.clone(),
            right,
            bottom,
        })
    }

    fn current_hot_corner_binding(&self) -> Option<Binding> {
        let binding = self
            .hot_corners
            .bindings
            .at(self.hot_corners.visit.as_ref()?);
        (binding.action != Action::Off).then_some(binding)
    }

    fn hot_corner_input_ready(&self, binding: Binding) -> bool {
        self.fullscreen_edge_input_ready(false)
            && self.active_shell_popup().is_none()
            && self.touch_sequence.is_idle()
            && self
                .system_keys
                .matches_hot_corner_modifier(binding.modifier)
    }

    fn finish_hot_corner_dwell(&mut self, origin: InputOrigin) {
        self.hot_corners.timer = None;
        let Some(binding) = self.current_hot_corner_binding() else {
            return;
        };
        if !self.cursor.inside
            || self.capture_shell_input_origin() != Some(origin)
            || !self.hot_corner_input_ready(binding)
            || self
                .seat
                .get_pointer()
                .and_then(|pointer| self.exposed_corner(pointer.current_location()))
                != self.hot_corners.visit
        {
            return;
        }
        match binding.action {
            Action::Off => {}
            Action::ShowDesktop => {
                self.show_desktop(!self.workspaces.desktop_shown);
            }
            Action::WindowOverview => {
                self.start_overview_from_corner(Scope::Workspace);
            }
            Action::ApplicationOverview => {
                self.start_overview_from_corner(Scope::Application);
            }
        }
    }
}
