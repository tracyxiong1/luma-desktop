use std::{collections::HashSet, time::Duration};

use smithay::{
    input::pointer::MotionEvent,
    reexports::{
        calloop::timer::{TimeoutAction, Timer},
        wayland_server::backend::GlobalId,
    },
    utils::{Physical, Point, Rectangle, Size, SERIAL_COUNTER},
};

use super::{create_output, update_mode, SECONDARY_NAME};
use crate::{window_state::fit_window_origin, Luma};

const OUTPUT_GLOBAL_GRACE: Duration = Duration::from_secs(5);
const MAX_RETIRED_GLOBALS: usize = 32;

pub(crate) struct VirtualSecondary {
    global: Option<GlobalId>,
    scale: f64,
    retired: usize,
}

impl VirtualSecondary {
    pub(crate) fn new(global: GlobalId, scale: f64) -> Self {
        Self {
            global: Some(global),
            scale,
            retired: 0,
        }
    }

    pub(crate) fn connected(&self) -> bool {
        self.global.is_some()
    }
}

impl Luma {
    pub(crate) fn set_virtual_secondary_connected(&mut self, connected: bool) -> Option<u64> {
        let secondary = self.virtual_secondary.as_ref()?;
        if self.pending_output.is_some() {
            return None;
        }
        let serial = self.output_request_serial.checked_add(1)?;
        if secondary.connected() == connected {
            self.output_request_serial = serial;
            self.output_applied_serial = serial;
            self.needs_redraw = true;
            return Some(serial);
        }
        let primary = self.space.outputs().next()?.clone();
        let primary_scale = primary.current_scale().fractional_scale();
        let right = self.space.outputs().nth(1).cloned();
        let size = self.host_canvas_size()?.to_physical(1);
        let pointer = self.seat.get_pointer()?;
        let position = pointer.current_location();
        let host_position = self.host_output_regions().find_map(|(output, region)| {
            let area = self.space.output_geometry(output)?.to_f64();
            area.contains(position).then(|| {
                region.loc.to_f64()
                    + (position - area.loc).to_physical(output.current_scale().fractional_scale())
            })
        });
        let origin = right
            .as_ref()
            .and_then(|output| self.space.output_geometry(output))
            .map_or(0, |area| area.loc.x);
        let scale = if self.remote_input.enabled() {
            self.fixed_remote_secondary_scale.unwrap_or(primary_scale)
        } else {
            secondary.scale
        };
        let retiring = secondary.global.clone();
        if let Some(global) = &retiring {
            if secondary.retired >= MAX_RETIRED_GLOBALS {
                return None;
            }
            let global = global.clone();
            // Keep late registry binds valid while clients handle global_remove.
            self.loop_handle
                .insert_source(
                    Timer::from_duration(OUTPUT_GLOBAL_GRACE),
                    move |_, _, state| {
                        state.display_handle.remove_global::<Self>(global.clone());
                        if let Some(secondary) = state.virtual_secondary.as_mut() {
                            secondary.retired -= 1;
                        }
                        TimeoutAction::Drop
                    },
                )
                .ok()?;
        }
        let affected: Vec<_> = self
            .window_ids
            .iter()
            .filter(|(window, _)| {
                !self.is_shell(window)
                    && right.as_ref().is_none_or(|output| {
                        self.window_output(window) == Some(output)
                            || self.unmapped_windows.get(window).is_some_and(|location| {
                                self.output_for_rect(Rectangle::new(
                                    *location,
                                    window.geometry().size,
                                )) == Some(output)
                            })
                    })
            })
            .map(|(window, &id)| (window.clone(), id))
            .collect();
        let affected_ids: HashSet<_> = affected.iter().map(|(_, id)| *id).collect();
        let floating: HashSet<_> = self
            .window_layouts
            .iter()
            .filter_map(|(window, layout)| {
                let rect = layout.floating?;
                let id = *self.window_ids.get(window)?;
                right
                    .as_ref()
                    .is_none_or(|output| self.output_for_rect(rect) == Some(output))
                    .then_some(id)
            })
            .collect();
        for (window, _) in &affected {
            self.cancel_window_interactions(window);
        }

        let secondary = self.virtual_secondary.as_mut().unwrap();
        if let Some((right, global)) = right.as_ref().zip(retiring) {
            secondary.global = None;
            secondary.scale = right.current_scale().fractional_scale();
            secondary.retired += 1;
            self.space.unmap_output(right);
            update_mode(&primary, size, primary_scale, 0);
            self.display_handle.disable_global::<Self>(global);
        } else {
            let half = size.w / 2;
            let left: Size<i32, Physical> = (half, size.h).into();
            let seam = left.to_f64().to_logical(primary_scale).to_i32_ceil().w;
            update_mode(&primary, left, primary_scale, 0);
            let (output, global) = create_output(
                &self.display_handle,
                SECONDARY_NAME,
                (size.w - half, size.h).into(),
                scale,
                seam,
            );
            self.space.map_output(&output, (seam, 0));
            secondary.global = Some(global);
        }
        let work_area = self.output_work_area(&primary).unwrap();
        let fit = |mut rect: Rectangle<_, _>| {
            rect.loc -= Point::from((origin, 0));
            fit_window_origin(rect, work_area)
        };
        for (window, _) in &affected {
            if let Some(position) = self.space.element_location(window) {
                self.relocate_window(
                    window,
                    fit(Rectangle::new(position, window.geometry().size)),
                );
            }
        }
        for (window, position) in self
            .minimized_windows
            .iter_mut()
            .chain(self.unmapped_windows.iter_mut())
            .chain(self.restoring_windows.iter_mut())
        {
            if self
                .window_ids
                .get(window)
                .is_some_and(|id| affected_ids.contains(id))
            {
                *position = fit(Rectangle::new(*position, window.geometry().size));
            }
        }
        for (window, layout) in &mut self.window_layouts {
            let Some(id) = self.window_ids.get(window) else {
                continue;
            };
            if right.is_some() && affected_ids.contains(id) {
                layout.output = Some(primary.clone());
                layout.fullscreen = false;
                layout.drag_restore = None;
            }
            if let Some(rect) = layout.floating.as_mut().filter(|_| floating.contains(id)) {
                rect.loc = fit(*rect);
            }
        }
        self.output_request_serial = serial;
        self.output_applied_serial = serial;
        self.refresh_output_surfaces();
        if let Some(location) = host_position.and_then(|position| self.host_to_logical(position)) {
            pointer.motion(
                self,
                self.surface_under(location),
                &MotionEvent {
                    location,
                    serial: SERIAL_COUNTER.next_serial(),
                    time: self.start_time.elapsed().as_millis() as u32,
                },
            );
            pointer.frame(self);
        }
        Some(serial)
    }
}
