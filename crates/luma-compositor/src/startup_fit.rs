//! Bound the delay before presenting an oversized native Wayland window.
use std::time::{Duration, Instant};

use smithay::{
    desktop::Window,
    reexports::calloop::{
        timer::{TimeoutAction, Timer},
        RegistrationToken,
    },
    utils::{Logical, Rectangle, Serial, Size},
    wayland::{compositor::with_states, shell::xdg::XdgToplevelSurfaceData},
};

use crate::{tiling::fit_wayland_size, Luma};

const FIT_GRACE: Duration = Duration::from_millis(250);
const FRAME_INTERVAL: Duration = Duration::from_millis(16);

pub(crate) struct StartupFit {
    serial: Serial,
    requested: Size<i32, Logical>,
    target: Size<i32, Logical>,
    extra_extent: Size<i32, Logical>,
    timer: RegistrationToken,
}

impl Luma {
    pub(crate) fn defer_files_startup_bounds(&self, window: &Window) -> bool {
        let Some(top) = window.toplevel() else {
            return false;
        };
        if top.parent().is_some()
            || self.window_layouts.contains_key(window)
            || self.has_initial_window_placement(window)
        {
            return false;
        }
        // Qt applies initial bounds before committing the requested size.
        // Keep that request visible to startup fit for ordinary Files windows.
        with_states(top.wl_surface(), |states| {
            states
                .data_map
                .get::<XdgToplevelSurfaceData>()
                .is_some_and(|data| {
                    data.lock().unwrap().app_id.as_deref() == Some("org.luma.Files")
                })
        })
    }

    /// Keep an oversized window outside Space until the resize is drawn or times out.
    pub(crate) fn defer_startup_fit(&mut self, window: &Window) -> bool {
        let Some(top) = window.toplevel() else {
            return false;
        };
        let Some(&origin) = self.window_store.unmapped(window) else {
            return false;
        };
        if !self.window_has_buffer(window) {
            return false;
        }
        let other_layout = top.parent().is_some() || self.window_layouts.contains_key(window);
        if let Some(fit) = self.startup_fits.get(window) {
            let committed_serial = with_states(top.wl_surface(), |states| {
                states
                    .data_map
                    .get::<XdgToplevelSurfaceData>()
                    .unwrap()
                    .lock()
                    .unwrap()
                    .current_serial
            });
            let geometry = window.geometry().size;
            let extent = window.bbox().size;
            // An ack can commit a smaller geometry without replacing the old buffer.
            let ready = committed_serial.is_some_and(|serial| serial >= fit.serial)
                && within(geometry, fit.target)
                && within(extent, fit.target + fit.extra_extent);
            if !other_layout && !ready {
                return true;
            }
            if !other_layout && fit.requested != fit.target {
                let layout = self.window_layouts.entry(window.clone()).or_default();
                layout.floating = Some(Rectangle::new(origin, geometry));
                layout.before_output_fit = Some(fit.requested);
            }
            self.cancel_startup_fit(window);
            return false;
        }
        if other_layout
            || self.is_shell(window)
            || self.is_trusted_portal_window(window)
            || self.window_is_constrained(window)
            || self.has_initial_window_placement(window)
        {
            return false;
        }
        let Some(area) = self.window_work_area(window) else {
            return false;
        };
        let requested = window.geometry().size;
        let Some(target) = fit_wayland_size(window, requested, area.size) else {
            return false;
        };
        if target == requested {
            return false;
        }
        let extra_extent = window.bbox().size - requested;
        let waiting = window.clone();
        let deadline = Instant::now() + FIT_GRACE;
        let Ok(timer) = self
            .loop_handle
            .insert_source(Timer::immediate(), move |_, _, state| {
                if !state.startup_fits.contains_key(&waiting) {
                    return TimeoutAction::Drop;
                }
                let now = Instant::now();
                if now < deadline {
                    // Some clients advance past multiple stale buffers using frame callbacks.
                    if let Some(output) = state.window_output(&waiting) {
                        waiting.send_frame(
                            output,
                            state.start_time.elapsed(),
                            Some(Duration::ZERO),
                            |_, _| Some(output.clone()),
                        );
                    }
                    return TimeoutAction::ToInstant((now + FRAME_INTERVAL).min(deadline));
                }
                state.startup_fits.remove(&waiting);
                state.handle_first_map(&waiting);
                state.apply_window_layout(&waiting, false, None);
                state.needs_redraw = true;
                TimeoutAction::Drop
            })
        else {
            return false;
        };

        top.with_pending_state(|state| state.size = Some(target));
        let serial = crate::gtk_shell::send_configure(top);
        self.startup_fits.insert(
            window.clone(),
            StartupFit {
                serial,
                requested,
                target,
                extra_extent,
                timer,
            },
        );
        true
    }

    pub(crate) fn refresh_startup_fits(&mut self) {
        let waiting: Vec<_> = self.startup_fits.keys().cloned().collect();
        for window in waiting {
            self.update_window_scale(&window);
            let Some(area) = self.window_work_area(&window) else {
                continue;
            };
            let fit = self.startup_fits.get_mut(&window).unwrap();
            let Some(target) = fit_wayland_size(&window, fit.requested, area.size) else {
                continue;
            };
            if target == fit.target {
                continue;
            }
            let top = window.toplevel().unwrap();
            top.with_pending_state(|state| {
                state.size = Some(target);
                state.bounds = Some(area.size);
            });
            fit.serial = crate::gtk_shell::send_configure(top);
            fit.target = target;
        }
    }

    pub(crate) fn cancel_startup_fit(&mut self, window: &Window) {
        if let Some(fit) = self.startup_fits.remove(window) {
            self.loop_handle.remove(fit.timer);
        }
    }
}

fn within(size: Size<i32, Logical>, limit: Size<i32, Logical>) -> bool {
    size.w <= limit.w && size.h <= limit.h
}
