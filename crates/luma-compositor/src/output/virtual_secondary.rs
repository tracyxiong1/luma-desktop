use std::{
    collections::{HashMap, HashSet},
    time::Duration,
};

use smithay::{
    desktop::Window,
    reexports::{
        calloop::timer::{TimeoutAction, Timer},
        wayland_server::backend::GlobalId,
    },
    utils::{Physical, Point, Rectangle, Size, Transform},
};

use super::{create_output, update_mode, virtual_output_seam, SECONDARY_NAME};
use crate::{grabs::resize_grab, window_state::fit_window_origin, Luma};

const OUTPUT_GLOBAL_GRACE: Duration = Duration::from_secs(5);
const MAX_RETIRED_GLOBALS: usize = 32;

pub(crate) struct VirtualSecondary {
    global: Option<GlobalId>,
    scale: f64,
    transform: Transform,
    retired: usize,
}

impl VirtualSecondary {
    pub(super) fn new(global: Option<GlobalId>, scale: f64, transform: Transform) -> Self {
        Self {
            global,
            scale,
            transform,
            retired: 0,
        }
    }

    pub(crate) fn connected(&self) -> bool {
        self.global.is_some()
    }

    pub(super) fn remembered_mode(&self) -> (f64, Transform) {
        (self.scale, self.transform)
    }
}

impl Luma {
    pub(crate) fn set_virtual_secondary_connected(&mut self, connected: bool) -> Option<u64> {
        let secondary = self.virtual_secondary.as_ref()?;
        if self.pending_output.is_some() {
            return None;
        }
        let previous_preview = self.virtual_before_preview();
        let serial = self.output_request_serial.checked_add(1)?;
        if secondary.connected() == connected {
            if previous_preview.is_some() {
                return Some(self.output_applied_serial);
            }
            self.output_request_serial = serial;
            self.output_applied_serial = serial;
            self.needs_redraw = true;
            self.remember_virtual_display(serial);
            return Some(serial);
        }
        let primary = self.space.outputs().next()?.clone();
        let primary_scale = previous_preview.map_or_else(
            || primary.current_scale().fractional_scale(),
            |mode| mode.primary_scale,
        );
        let right = self.space.outputs().nth(1).cloned();
        let size = self.host_canvas_size()?.to_physical(1);
        let scale_changed = primary.current_scale().fractional_scale() != primary_scale;
        let primary_resize = self
            .held_resize_window()
            .filter(|window| self.window_output(window) == Some(&primary));
        let cancel_resize = scale_changed && primary_resize.is_some();
        let host_position = self.pointer_host_position();
        let previous_work_origin = self
            .output_work_area(right.as_ref().unwrap_or(&primary))?
            .loc;
        let origin = right
            .as_ref()
            .and_then(|output| self.space.output_geometry(output))
            .map_or(0, |area| area.loc.x);
        let scale = self
            .output_control
            .secondary_scale(primary_scale, secondary.scale);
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
        // Roll back a floating preview before choosing which windows belong to
        // the disappearing display. Migrate the committed placement instead.
        let cancel_move = self.with_held_floating_move(|grab, window| {
            scale_changed
                || right.as_ref().is_some_and(|output| {
                    grab.initial_output.as_ref() == Some(output)
                        || self.window_output(window) == Some(output)
                })
        }) == Some(true);
        if cancel_move {
            self.cancel_interactive_move();
        }
        // Keep a primary resize through the refresh so its original extent can
        // be restored after a scale change. An unaffected move can continue.
        let held_window = primary_resize
            .clone()
            .or_else(|| self.with_held_floating_move(|_, window| window.clone()));
        let affected: Vec<_> = self
            .window_ids
            .iter()
            .filter(|(window, _)| {
                !self.is_shell(window)
                    && held_window.as_ref() != Some(*window)
                    && right.as_ref().is_none_or(|output| {
                        self.window_output(window) == Some(output)
                            || self.window_store.unmapped(window).is_some_and(|location| {
                                self.output_for_window_rect(
                                    window,
                                    Rectangle::new(*location, window.geometry().size),
                                ) == Some(output)
                            })
                    })
            })
            .map(|(window, &id)| (window.clone(), id))
            .collect();
        let affected_ids: HashSet<_> = affected.iter().map(|(_, id)| *id).collect();
        let floating: HashMap<_, _> = self
            .window_layouts
            .iter()
            .filter(|(window, _)| held_window.as_ref() != Some(*window))
            .filter_map(|(window, layout)| {
                let rect = layout.floating?;
                let id = *self.window_ids.get(window)?;
                let saved = self.has_saved_floating_position(window, layout);
                let from = if saved {
                    self.window_output(window)
                } else {
                    self.output_for_window_rect(window, rect)
                };
                right
                    .as_ref()
                    .is_none_or(|output| from == Some(output))
                    .then_some((id, saved))
            })
            .collect();
        for (window, _) in &affected {
            self.cancel_window_interactions_for_output_change(window);
        }

        self.cancel_pointer_gestures_for_output_change();
        self.cancel_touch_sequence();
        self.output_preview = None;
        let secondary = self.virtual_secondary.as_mut().unwrap();
        if let Some((right, global)) = right.as_ref().zip(retiring) {
            secondary.global = None;
            let (scale, transform) = previous_preview
                .and_then(|mode| mode.secondary)
                .unwrap_or_else(|| {
                    (
                        right.current_scale().fractional_scale(),
                        right.current_transform(),
                    )
                });
            secondary.scale = scale;
            secondary.transform = transform;
            secondary.retired += 1;
            self.space.unmap_output(right);
            update_mode(&primary, size, primary_scale, 0, Transform::Normal);
            self.display_handle.disable_global::<Self>(global);
        } else {
            let half = size.w / 2;
            let left: Size<i32, Physical> = (half, size.h).into();
            let seam = virtual_output_seam(left, primary_scale);
            update_mode(&primary, left, primary_scale, 0, Transform::Normal);
            let (output, global) = create_output(
                &self.display_handle,
                &primary.physical_properties().model,
                SECONDARY_NAME,
                (size.w - half, size.h).into(),
                scale,
                seam,
                secondary.transform,
            );
            self.space.map_output(&output, (seam, 0));
            secondary.global = Some(global);
        }
        let work_area = self.output_work_area(&primary).unwrap();
        let work_area_shift = work_area.loc - previous_work_origin;
        let fit = |mut rect: Rectangle<_, _>| {
            rect.loc -= Point::from((origin, 0));
            fit_window_origin(rect, work_area)
        };
        let fit_window = |state: &mut Self, window: &Window, position| {
            let floating = state.can_restore_floating_position(window);
            let displacement = if floating {
                work_area_shift
            } else {
                Point::from((-origin, 0))
            };
            let rect = Rectangle::new(position + displacement, window.geometry().size);
            // Move the painted frame and its resize anchor by the same output offset.
            if window.toplevel().is_some_and(|top| {
                resize_grab::defer_released_resize_reflow(top.wl_surface(), displacement)
            }) {
                state.resize_outputs.insert(window.clone(), primary.clone());
                rect.loc
            } else if floating {
                state.restore_floating_position(window, rect, work_area)
            } else {
                fit_window_origin(rect, work_area)
            }
        };
        for (window, _) in &affected {
            if let Some(position) = self.space.element_location(window) {
                let location = fit_window(self, window, position);
                self.relocate_window(window, location);
            } else if let Some(position) = self.minimized_windows.get(window).copied() {
                let location = fit_window(self, window, position);
                self.minimized_windows.insert(window.clone(), location);
            }
        }
        for (window, position) in self
            .window_store
            .unmapped_positions_mut()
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
            if right
                .as_ref()
                .is_some_and(|disconnected| layout.transfer_output.as_ref() == Some(disconnected))
            {
                layout.transfer_output = None;
                layout.fullscreen_transfer = false;
            }
            if right.is_some() && affected_ids.contains(id) {
                layout.output = layout.before_output_fit.is_none().then(|| primary.clone());
                // Preserve a user's explicit fullscreen transfer to the surviving output.
                layout.fullscreen &= layout.transfer_output.as_ref() == Some(&primary);
                layout.drag_restore = None;
            }
            if let (Some(rect), Some(&saved)) = (layout.floating.as_mut(), floating.get(id)) {
                rect.loc = if saved {
                    rect.loc + work_area_shift
                } else {
                    fit(*rect)
                };
            }
        }
        self.output_request_serial = serial;
        self.output_applied_serial = serial;
        self.refresh_output_surfaces();
        if cancel_resize {
            self.cancel_resize_for_output_change();
        } else if let Some(pointer) = host_position.and_then(|pixel| self.host_to_logical(pixel)) {
            // The held pointer can be over the portion of the canvas whose
            // scale or rotation changed even when the window's output did not.
            if let Some(window) = primary_resize.as_ref() {
                self.rebase_held_resize(window, Point::default(), Some(pointer));
            } else if held_window.is_some() {
                self.rebase_held_floating_move(pointer);
            }
        }
        if connected {
            self.restore_reopened_secondary_windows();
        }
        self.restore_pointer_at_host_position(host_position);
        self.remember_virtual_display(serial);
        Some(serial)
    }
}
