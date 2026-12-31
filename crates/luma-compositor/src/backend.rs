// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
//! Coordinate the presentation target, scene and Wayland event loop.
use crate::{output::InitialOutputs, render, Luma};
use smithay::{
    backend::winit::WinitEvent,
    desktop::Window,
    input::pointer::CursorIcon,
    output::Output,
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            EventLoop, RegistrationToken,
        },
        wayland_server::protocol::wl_surface::WlSurface,
        winit::raw_window_handle::{HasWindowHandle, RawWindowHandle},
    },
    utils::Rectangle,
};
use std::{
    cell::{Cell, RefCell},
    rc::Rc,
    time::{Duration, Instant},
};
mod cadence;
mod frame_export;
mod input_redraw;
mod redraw_order;
mod scene_renderer;
mod target;
mod thumbnails;

pub(crate) use input_redraw::RemoteInputRedraw;
pub(crate) use scene_renderer::SceneRenderer;
use target::{Events, OutputBackend};
pub(crate) use thumbnails::DockThumbnailCache;
const FRAME_INTERVAL: Duration = Duration::from_millis(16);
const INPUT_REDRAW_MIN_INTERVAL: Duration = Duration::from_millis(2);
struct RedrawScheduler {
    backend: Rc<RefCell<OutputBackend>>,
    next_frame: Cell<Option<Instant>>,
    timer: Cell<Option<RegistrationToken>>,
    requested: Cell<bool>,
    expedited_input_this_tick: Cell<bool>,
}

impl RedrawScheduler {
    fn schedule(self: &Rc<Self>, state: &mut Luma, min_interval: Duration) {
        if !state.needs_redraw || self.requested.get() || self.timer.get().is_some() {
            return;
        }

        let earliest = self
            .next_frame
            .get()
            .map(|deadline| deadline - (FRAME_INTERVAL - min_interval));
        if let Some(deadline) = earliest.filter(|time| *time > Instant::now()) {
            let scheduler = self.clone();
            match state.loop_handle.insert_source(
                Timer::from_deadline(deadline),
                move |_, _, state| {
                    scheduler.timer.set(None);
                    if state.needs_redraw && !scheduler.requested.get() {
                        scheduler.request(state);
                    }
                    TimeoutAction::Drop
                },
            ) {
                Ok(token) => {
                    self.timer.set(Some(token));
                    return;
                }
                Err(error) => tracing::warn!(%error, "Unable to pace the redraw"),
            }
        }

        self.request(state);
    }

    fn request(&self, state: &mut Luma) {
        self.requested.set(true);
        state.frame_trace.requested();
        self.backend.borrow().request_redraw();
    }

    fn begin(&self, state: &Luma) {
        if let Some(token) = self.timer.take() {
            state.loop_handle.remove(token);
        }
        self.requested.set(false);
        self.next_frame.set(Some(Instant::now() + FRAME_INTERVAL));
    }
}

pub fn init_output(
    event_loop: &mut EventLoop<'static, Luma>,
    data: &mut Luma,
) -> Result<impl Fn(&mut Luma), Box<dyn std::error::Error>> {
    let state = data;
    let initial = InitialOutputs::load(state)?;
    let (mut backend, mut events) = OutputBackend::init(initial.saved_size, initial.dual_output)?;

    // The listener has not yet been dispatched. Clients can select their
    // native frame on seeing the global, so an unusable shader must keep
    // the capability hidden for the entire session.
    state.system_caption_ready = render::caption_available(backend.renderer());
    if state.ssd_enabled {
        state.ssd_enabled = state.system_caption_ready;
        if state.ssd_enabled {
            smithay::wayland::shell::xdg::decoration::XdgDecorationState::new::<Luma>(
                &state.display_handle,
            );
        }
    }

    // The owned-session launcher selects one XTEST keyboard on its new Xvfb.
    // This opt-in is a launcher contract, not a client-provided input receipt.
    // Direct/shared-display launches and every remote mode remain unchanged.
    if let Some(source) = std::env::var_os("LUMA_PRIVATE_X11_KEYBOARD_SOURCE") {
        if state.remote_input.enabled() {
            return Err(
                "Private Native host keyboard observation cannot be enabled remotely".into(),
            );
        }
        let source: u16 = source
            .to_str()
            .ok_or("Invalid private host keyboard source")?
            .parse()?;
        if source == 0 {
            return Err("Invalid private host keyboard source".into());
        }
        let Events::Windowed(winit) = &mut events else {
            return Err("Headless output has no host keyboard".into());
        };
        winit.enable_private_x11_host_keyboard_observation(source)?;
        state.native_host_keys.enable(source);
    }

    let capabilities = backend.capabilities();
    let retain_host = capabilities.damage_policy == target::DamagePolicy::RetainedScene;
    let exporter = frame_export::FrameExport::install(state, capabilities.frame_export)?;
    state.cursor.viewer_local =
        exporter.is_some() && std::env::var_os("LUMA_HEADLESS_CURSOR").is_some();
    // External locks and supervisor retire/EOF use separate event sources.
    // Let the ordinary loop order those transitions before audio queries.
    let audio_progress = state.remote_input.uses_control_events()
        && std::env::var_os("LUMA_LOGIND_LOCK_FD").is_none()
        && std::env::var_os("LUMA_HEADLESS_RECOVERY_FD").is_none();
    state.render_backend = backend.report(&capabilities);
    initial.map(state, backend.size(), capabilities.model);
    let presenter = backend
        .window()
        .filter(|_| {
            retain_host
                && std::env::var_os("LUMA_PRIVATE_SHM_PRESENT").as_deref()
                    == Some(std::ffi::OsStr::new("1"))
        })
        .map(render::Presenter::new)
        .and_then(|presenter| {
            presenter
            .map_err(
                |error| tracing::warn!(%error, "Cannot initialize private Xvfb SHM presentation"),
            )
            .ok()
        });
    let remote_redraw_available =
        (presenter.is_some() || exporter.is_some()) && state.remote_input.enabled();
    let key_redraw_enabled = remote_redraw_available
        && std::env::var_os("LUMA_REMOTE_KEY_REDRAW").as_deref() != Some(std::ffi::OsStr::new("0"));
    let pointer_redraw_enabled = remote_redraw_available
        && std::env::var_os("LUMA_REMOTE_POINTER_REDRAW")
            .as_deref()
            .is_none_or(|value| value == "1");
    if exporter.is_some() && pointer_redraw_enabled && state.remote_input.uses_control_events() {
        state
            .scrolling
            .enable_preview(backend.renderer().egl_context().display());
    }
    let input_redraw_enabled = key_redraw_enabled || pointer_redraw_enabled;
    let mut canvas = render::Canvas::new(retain_host, presenter);

    std::env::set_var("WAYLAND_DISPLAY", &state.socket_name);

    let backend = Rc::new(RefCell::new(backend));
    // Per-dispatch redraws increased tail latency in the software RFB workload.
    let schedule_after_dispatch = !state.output_control.is_remote();
    state.remote_key_redraw.enabled = key_redraw_enabled;
    state.remote_pointer_redraw.enabled = pointer_redraw_enabled;
    let redraw = Rc::new(RedrawScheduler {
        backend: backend.clone(),
        next_frame: Cell::new(None),
        timer: Cell::new(None),
        requested: Cell::new(false),
        expedited_input_this_tick: Cell::new(false),
    });

    state.dock_thumbnail_cache = Some(DockThumbnailCache::new(backend.clone()));
    let frame_backend = backend.clone();
    let periodic_redraw = redraw.clone();
    let allow_quiet = exporter.is_some()
        && input_redraw_enabled
        && state.remote_input.uses_control_events()
        && !schedule_after_dispatch;
    let quiet_redraw = redraw.clone();
    let resume = cadence::install(
        event_loop,
        move |data| {
            periodic_redraw.expedited_input_this_tick.set(false);
            data.refresh_session_lock();
            data.refresh_screencast();
            data.expire_output_preview();
            data.refresh_dock_thumbnail();
            if let Some(xwm) = data.xwm.as_mut() {
                xwm.expire_xdnd(&data.loop_handle);
                xwm.expire_outgoing_selections(&data.loop_handle);
            }
            data.expire_xwayland_file_drag();
            data.discard_finished_fullscreen_dock_drag();
            if let Some(request) = data.pending_output {
                let mut backend = frame_backend.borrow_mut();
                if !request.submitted && (request.force_submit || backend.size() != request.size) {
                    data.pending_output.as_mut().unwrap().submitted = true;
                    match backend.request_size(request.size) {
                        Ok(true) => {
                            drop(backend);
                            data.apply_output_size(request.size);
                        }
                        Ok(false) => {}
                        Err(error) => {
                            tracing::error!(%error, "Cannot resize headless output");
                            data.loop_signal.stop();
                        }
                    }
                } else if backend.size() == request.size {
                    drop(backend);
                    data.apply_output_size(request.size);
                }
            }
            if !schedule_after_dispatch && data.needs_redraw {
                if input_redraw_enabled {
                    if !periodic_redraw.requested.get() {
                        periodic_redraw.request(data);
                    }
                } else {
                    data.frame_trace.requested();
                    frame_backend.borrow().request_redraw();
                }
            }
        },
        move |data| {
            const SETTLE: Duration = Duration::from_millis(750);
            allow_quiet
                && !data.needs_redraw
                && quiet_redraw
                    .next_frame
                    .get()
                    .is_some_and(|at| at.elapsed() >= SETTLE)
                && data
                    .last_user_activity
                    .is_none_or(|at| at.elapsed() >= SETTLE)
                && data.pending_output.is_none()
                && data.output_preview.is_none()
                && !data.session_locked()
                && !data.screencast.needs_tick()
                && data.dock_thumbnail.is_none()
                && data.file_drag_start.is_none()
                && data.file_drop_flush.is_none()
                && data.xwayland_drop_target.is_none()
        },
    )?;

    events.register(event_loop, {
        let redraw_event = redraw.clone();
        let mut applied_cursor = Some(CursorIcon::Default);
        let wayland_host = backend
            .borrow()
            .window()
            .and_then(|window| window.window_handle().ok())
            .is_some_and(|handle| matches!(handle.as_raw(), RawWindowHandle::Wayland(_)));
        let mut host_scale = backend.borrow().window().map_or(1.0, |w| w.scale_factor());
        let handle = move |event, data: &mut Luma| {
            let state = data;

            match event {
                WinitEvent::Resized { size, scale_factor } => {
                    if scale_factor != host_scale {
                        state.cancel_pointer_gestures_for_output_change();
                        host_scale = scale_factor;
                    }
                    state.needs_redraw = true;
                    state.apply_output_size(size);
                }
                WinitEvent::Input(event) if !state.remote_input.uses_control_events() => {
                    // Wayland axis values are surface-local. X11 pixel deltas are already physical.
                    state.process_input_event(event, if wayland_host { host_scale } else { 1.0 });
                }
                WinitEvent::PointerGesture(event) if !state.remote_input.uses_control_events() => {
                    state.host_pointer_gesture(event, host_scale)
                }
                WinitEvent::CursorLeft if !state.remote_input.uses_control_events() => {
                    state.clear_tile_preview();
                    state.cancel_wallpaper_click();
                    state.reset_hot_corner_visit();
                    state.retire_dock_pointer();
                    state.needs_redraw |= state.cursor.scene_surface().is_some();
                    state.cursor.inside = false;
                    state.cancel_host_pointer_gesture_with_recovery();
                    state.end_finger_scroll_delivery();
                    state.scrolling.cancel_sequence();
                    state.grouped_work.cancel_rail_input();
                }
                WinitEvent::HostKeyboard(event) => state.observe_native_host_keyboard(event),
                WinitEvent::Focus(false) if !state.remote_input.uses_control_events() => {
                    state.cancel_wallpaper_click();
                    state.reset_hot_corner_visit();
                    state.retire_dock_pointer();
                    state.screen_keyboard.cancel_pointer();
                    state.cancel_work_rail_keyboard();
                    state.grouped_work.cancel_rail_input();
                    state.cancel_host_pointer_gesture_with_recovery();
                    state.interrupt_finger_scroll();
                    state.cancel_touch_sequence();
                    state.cancel_interactive_resize();
                    // Remote moves follow the authenticated input lease.
                    if !state.remote_input.enabled() {
                        state.cancel_interactive_move();
                    }
                    state.needs_redraw |= state.dock_thumbnail.take().is_some();
                    state.clear_dock_folder_release();
                    state.retire_xwayland_file_drag_input(
                        state.start_time.elapsed().as_millis() as u32
                    );
                    state.cancel_client_drag(state.start_time.elapsed().as_millis() as u32);
                    if let Some(xwm) = state.xwm.as_mut() {
                        xwm.cancel_xdnd(&state.loop_handle);
                    }
                    state.release_host_keys();
                }
                WinitEvent::Redraw => {
                    if schedule_after_dispatch || input_redraw_enabled {
                        redraw_event.begin(state);
                    }
                    // Input and a software redraw can share one Winit dispatch.
                    // Give a pending XWM reply one turn first. Keep the damage
                    // for the regular scheduler and never delay an expose or lock.
                    if state.needs_redraw
                        && !state.session_locked()
                        && state.yield_xwayland_drag_redraw()
                    {
                        return;
                    }
                    let force_upload = !state.needs_redraw;
                    let trace = state.frame_trace.begin();
                    state.needs_redraw = false;
                    let sliding = state.advance_desktop_slide();
                    let was_overview = state.overview.scene.is_some();
                    state.refresh_overview();
                    if was_overview && state.overview.scene.is_none() {
                        state.refresh_modal_pointer();
                    }
                    let mut backend = backend.borrow_mut();
                    let locked = state.session_locked();
                    let mut full_frame_owner = None;
                    let icon = if locked {
                        None
                    } else {
                        state.host_cursor_icon()
                    };
                    if let Some(exporter) = exporter.as_ref().filter(|_| state.cursor.viewer_local)
                    {
                        if applied_cursor != icon || exporter.full_requested() {
                            exporter.cursor(icon.unwrap_or(CursorIcon::Default).name());
                        }
                    }
                    if applied_cursor != icon {
                        if let Some(window) = backend.window() {
                            if let Some(icon) = icon {
                                window.set_cursor(icon);
                            }
                            window.set_cursor_visible(icon.is_some());
                        }
                        applied_cursor = icon;
                    }
                    let size = backend.size();
                    let damage = Rectangle::from_size(size);

                    let mut presented: Vec<_> = state
                        .space
                        .elements()
                        .filter(|w| !locked && state.window_is_presented(w))
                        .cloned()
                        .collect();
                    // Put the items behind regular windows and the wallpaper
                    // behind the items, regardless of when either mapped.
                    // A grabbed Shell popup is drawn with its parent panel.
                    // Activating an app must not leave that popup behind it.
                    let popup_root = state.active_shell_popup().map(|(root, _)| root.clone());
                    let scene_order = |state: &Luma, window: &Window| {
                        if state.is_screencast_indicator(window) {
                            5
                        } else if state.is_notification(window) {
                            4
                        } else if (state.is_dock(window) || state.is_menu_bar(window))
                            && window
                                .toplevel()
                                .is_some_and(|top| Some(top.wl_surface()) == popup_root.as_ref())
                        {
                            3
                        } else if state.is_wallpaper(window) {
                            0
                        } else if state.is_desktop_items(window) {
                            1
                        } else {
                            2
                        }
                    };
                    presented.sort_by_cached_key(|window| scene_order(state, window));
                    let screenshot = state.take_screenshot_request();
                    let mut screencast = screenshot
                        .is_none()
                        .then(|| state.take_screencast_frame(&presented, size))
                        .flatten();
                    let (window_screenshot, mut screenshot) = match screenshot {
                        Some(request) if request.window().is_some() => (Some(request), None),
                        other => (None, other),
                    };
                    let window_screenshot = window_screenshot
                        .or_else(|| screencast.take_if(|request| request.window().is_some()));
                    let intermediate = screenshot
                        .take_if(|request| !request.omitted_clients().is_empty())
                        .or_else(|| screencast.take_if(|_| state.cursor.scene_surface().is_some()));
                    let mut sent_window_frames = false;
                    let send_window_frames = |state: &Luma, elapsed: Duration| {
                        for window in &presented {
                            if let Some(output) = state.window_output(window) {
                                window.send_frame(output, elapsed, Some(Duration::ZERO), |_, _| {
                                    Some(output.clone())
                                });
                            }
                        }
                    };
                    let (capture, frame_render) = {
                        let previous_frame = backend.has_previous_frame();
                        let (renderer, mut framebuffer) = backend.bind().unwrap();
                        let mut capture = None;
                        if let Some(request) = intermediate {
                            // The capture can omit the pointer or the requester.
                            // Only the ordinary scene below reaches the host.
                            let omitted_clients = request.omitted_clients();
                            let mut capture_windows;
                            let windows = if omitted_clients.is_empty() {
                                presented.as_slice()
                            } else {
                                // Some candidates are suppressed only by the ordinary
                                // fullscreen window. Evaluate each output during capture.
                                capture_windows =
                                    state.space.elements().cloned().collect::<Vec<_>>();
                                capture_windows
                                    .sort_by_cached_key(|window| scene_order(state, window));
                                &capture_windows
                            };
                            canvas.render(
                                state,
                                render::Scene {
                                    windows,
                                    omitted_clients,
                                },
                                renderer,
                                &mut framebuffer,
                                size,
                                render::HostFrame {
                                    between_passes: None,
                                    trace: false,
                                    copy_to_egl: true,
                                    force_upload: false,
                                    draw_cursor: false,
                                    previous_frame: false,
                                },
                            );
                            capture = Some(request.read(renderer, &framebuffer, size));
                        }
                        let screenshot = screenshot.or(screencast);
                        // Outgoing windows only participate in host painting.
                        // Input, frame callbacks and capture admission retain the new scene.
                        let mut moving;
                        let drawn =
                            if sliding && state.workspaces.desktop_shown && screenshot.is_none() {
                                moving = state
                                    .space
                                    .elements()
                                    .filter(|w| {
                                        state.window_is_presented(w)
                                            || state
                                                .space
                                                .outputs()
                                                .any(|o| state.slide_offset(w, o).is_some())
                                    })
                                    .cloned()
                                    .collect::<Vec<_>>();
                                moving.sort_by_cached_key(|w| scene_order(state, w));
                                &moving
                            } else {
                                &presented
                            };
                        let render_started =
                            state.scrolling.profile.as_ref().map(|_| Instant::now());
                        let mut frame_render = draw_with_progress(
                            state,
                            exporter.as_deref().filter(|_| audio_progress),
                            |state, between_passes| {
                                canvas.render(
                                    state,
                                    render::Scene {
                                        windows: drawn,
                                        omitted_clients: &[],
                                    },
                                    renderer,
                                    &mut framebuffer,
                                    size,
                                    render::HostFrame {
                                        between_passes,
                                        trace: trace.is_some(),
                                        copy_to_egl: screenshot.is_some(),
                                        // The capture pass may have updated the retained scene
                                        // without publishing any of those pixels to the host.
                                        force_upload: force_upload || capture.is_some(),
                                        draw_cursor: true,
                                        previous_frame: previous_frame
                                            && !force_upload
                                            && capture.is_none(),
                                    },
                                )
                            },
                        );
                        if let Some(exporter) = &exporter {
                            // Frame callbacks let clients start drawing their next buffer.
                            // The current scene is already rendered. Overlap client work
                            // with the blocking readback without releasing buffers early.
                            if !locked
                                && state.overview.scene.is_none()
                                && frame_render.output_damage.is_some()
                                && screenshot.is_none()
                                && window_screenshot.is_none()
                                && capture.is_none()
                            {
                                send_window_frames(state, state.start_time.elapsed());
                                sent_window_frames = true;
                                state.flush_desktop_clients();
                            }
                            match exporter.present(
                                renderer,
                                &framebuffer,
                                size,
                                frame_render.output_damage,
                                frame_render.bands,
                                trace.is_some(),
                            ) {
                                Ok((timing, owner)) => {
                                    if let (Some(start), Some(profile), Some(rect)) = (
                                        render_started,
                                        &mut state.scrolling.profile,
                                        frame_render.output_damage,
                                    ) {
                                        if i64::from(rect.size.w) * i64::from(rect.size.h)
                                            >= 256 * 1024
                                        {
                                            let now = Instant::now();
                                            profile.rendered(now, now.duration_since(start));
                                        }
                                    }
                                    frame_render.headless_export = timing;
                                    full_frame_owner = owner;
                                }
                                Err(reason) => {
                                    if matches!(
                                        reason,
                                        crate::frame_trace::ExportSkip::DeliveryFailed
                                    ) {
                                        let effect = state.remote_input.capture_closed();
                                        state.apply_remote_input_effect(effect);
                                    }
                                    frame_render.headless_skip = Some(reason);
                                }
                            }
                        }
                        (
                            capture.or_else(|| {
                                screenshot.map(|request| request.read(renderer, &framebuffer, size))
                            }),
                            frame_render,
                        )
                    };
                    state.remote_pointer_redraw.empty_frame = matches!(
                        frame_render.headless_skip,
                        Some(crate::frame_trace::ExportSkip::NoDamage)
                    );
                    if !canvas.backdrop_available() {
                        state.needs_redraw |= state.background_effects.renderer_failed();
                    }
                    let render_done = trace.as_ref().map(|_| Instant::now());
                    if frame_render.host_shm_pixels.is_none() {
                        backend.submit(&[damage]).unwrap();
                    }
                    if state.overview.scene.is_none() {
                        state.observe_screencast_review(&presented);
                    }
                    if let Some(capture) = capture {
                        capture.deliver(backend.renderer());
                    }
                    if let Some(request) = window_screenshot {
                        let scale = request
                            .window()
                            .and_then(|window| state.window_output(window))
                            .map_or(1.0, |output| output.current_scale().fractional_scale());
                        render::capture_screenshot_window(backend.renderer(), request, scale);
                    }
                    state.confirm_session_lock_frame(locked);
                    if let Some(owner) = full_frame_owner {
                        state.remote_input.capture_full_frame(
                            owner,
                            state.session_lock.generation,
                            locked,
                        );
                    }

                    state.output_frame_presented(&presented);
                    let submit_done = trace.as_ref().map(|_| Instant::now());
                    state.rendered_frames += 1;
                    let elapsed = state.start_time.elapsed();
                    if let Some((surface, output)) = (!locked)
                        .then(|| state.cursor.surface())
                        .flatten()
                        .zip(state.cursor_output())
                    {
                        state.send_scale(surface);
                        smithay::desktop::utils::send_frames_surface_tree(
                            surface,
                            output,
                            elapsed,
                            Some(Duration::ZERO),
                            |_, _| Some(output.clone()),
                        );
                    }
                    let send_frame = |window: &Window, output: &Output| {
                        window.send_frame(output, elapsed, Some(Duration::ZERO), |_, _| {
                            Some(output.clone())
                        });
                    };
                    state.presented_windows = if locked {
                        for output in state.space.outputs() {
                            // The protected fallback frame also gives the locker
                            // a chance to replace a buffer from the old mode.
                            if let Some(surface) = state.lock_role_surface(output) {
                                smithay::desktop::utils::send_frames_surface_tree(
                                    surface,
                                    output,
                                    elapsed,
                                    Some(Duration::ZERO),
                                    |_, _| Some(output.clone()),
                                );
                            }
                        }
                        Vec::new()
                    } else if let Some(scene) = state.overview.scene.as_ref() {
                        if let Some(primary) = scene.boards.first() {
                            for status in presented.iter().filter(|window| {
                                state.is_overview_status(window)
                                    || state.is_notification(window)
                                    || state.is_screencast_indicator(window)
                            }) {
                                send_frame(status, &primary.output);
                            }
                        }
                        for window in presented.iter().filter(|window| {
                            state
                                .window_layouts
                                .get(*window)
                                .is_some_and(|layout| layout.is_pending())
                                && !scene
                                    .slots
                                    .iter()
                                    .flatten()
                                    .any(|card| card.window == **window)
                        }) {
                            // A window outside the overview's scope can still
                            // be waiting to draw its new layout for this output.
                            if let Some(output) = state.window_output(window) {
                                send_frame(window, output);
                            }
                        }
                        scene
                            .boards
                            .iter()
                            .flat_map(|board| {
                                board.slots.iter().filter_map(|&slot| {
                                    Some((scene.slots[slot].as_ref()?, &board.output))
                                })
                            })
                            .filter_map(|(card, output)| {
                                send_frame(&card.window, output);
                                state.window_ids.get(&card.window).copied()
                            })
                            .collect()
                    } else {
                        if let Some((primary, rail)) =
                            state.space.outputs().next().and_then(|primary| {
                                state.grouped_work_rail(primary).map(|rail| (primary, rail))
                            })
                        {
                            for card in rail.cards {
                                send_frame(&card.window, primary);
                            }
                        }
                        if !sent_window_frames {
                            send_window_frames(state, elapsed);
                        }
                        presented
                            .iter()
                            .filter_map(|window| state.window_ids.get(window).copied())
                            .collect()
                    };

                    state.space.refresh();
                    state.popups.cleanup();
                    state.flush_desktop_clients();
                    if let Some(trace) = trace {
                        state.frame_trace.finish(
                            trace,
                            state.start_time,
                            render_done.unwrap(),
                            submit_done.unwrap(),
                            [size.w, size.h],
                            frame_render,
                        );
                    }
                }
                WinitEvent::CloseRequested => {
                    state.loop_signal.stop();
                }
                _ => (),
            };
        };
        // A held crossing can be waiting on another source in this very
        // dispatch. Leave expose events and locked scenes synchronous.
        redraw_order::after_ready_sources(handle, |state| {
            (state.needs_redraw
                && state
                    .xwayland_drop_target
                    .as_ref()
                    .is_some_and(|site| site.waiting_for_motion())
                && !state.session_locked())
            .then_some(&state.loop_handle)
        })
    })?;

    Ok(move |state: &mut Luma| {
        resume(state);
        if schedule_after_dispatch {
            redraw.schedule(state, FRAME_INTERVAL);
            return;
        }
        if !input_redraw_enabled {
            return;
        }
        // A slow browser can commit well after the initial input response
        // expires. Draw its new buffer now if a full frame interval has
        // already elapsed. Keep the periodic tick for all other damage.
        if state.scrolling.take_preview_damage()
            && !state.session_locked()
            && redraw
                .next_frame
                .get()
                .is_none_or(|at| at <= Instant::now())
        {
            redraw.schedule(state, FRAME_INTERVAL);
        }
        let source = state.remote_input.input_source();
        let key = state.remote_key_redraw.take_ready(source);
        let scroll = state.remote_pointer_redraw.scrolling();
        let pointer = state.take_pointer_redraw(source);
        if key.is_none() && pointer.is_none() {
            return;
        }
        let focus = state
            .seat
            .get_keyboard()
            .and_then(|keyboard| keyboard.current_focus());
        let focused = |target: Option<WlSurface>| {
            target.is_some_and(|surface| {
                focus
                    .as_ref()
                    .is_some_and(|focus| *focus.surface() == surface)
            })
        };
        let key = focused(key);
        // Scrolling an inactive window does not transfer keyboard focus.
        // Match the actual pointer recipient, including child surfaces.
        let pointer_target = pointer.as_ref().is_some_and(|surface| {
            state
                .seat
                .get_pointer()
                .and_then(|p| p.current_focus())
                .is_some_and(|target| {
                    let mut root = target.surface;
                    while let Some(parent) = smithay::wayland::compositor::get_parent(&root) {
                        root = parent;
                    }
                    &root == surface
                })
                && (scroll
                    || state.space.elements().any(|window| {
                        window
                            .toplevel()
                            .is_some_and(|top| top.wl_surface() == surface)
                            && state.is_dock(window)
                    }))
        });
        let pointer = pointer_target || focused(pointer);
        if (key || pointer)
            && state.needs_redraw
            && !state.session_locked()
            && !redraw.requested.get()
            && redraw.timer.get().is_none()
            && !redraw.expedited_input_this_tick.replace(true)
        {
            // A matching client commit gets one early redraw. Periodic redraws
            // continue to handle animations and commits unrelated to input.
            state.remote_key_redraw.requests += u64::from(key);
            state.remote_pointer_redraw.requests += u64::from(pointer);
            // A commit just after the last frame still gets its early redraw
            // when the minimum spacing expires, instead of losing a full tick.
            redraw.schedule(state, INPUT_REDRAW_MIN_INTERVAL);
        }
    })
}

// The canvas only sees an immutable scene. Temporarily take the control
// transport, as in the ordinary pump, without dispatching any mutations.
fn draw_with_progress<T>(
    state: &mut Luma,
    exporter: Option<&frame_export::FrameExport>,
    draw: impl FnOnce(&Luma, Option<&mut dyn FnMut()>) -> T,
) -> T {
    let Some(exporter) =
        exporter.filter(|_| !state.session_locked() && state.remote_input.allows_input())
    else {
        return draw(state, None);
    };
    let Some(mut control) = state.control.take_if(|c| c.recent_audio()) else {
        return draw(state, None);
    };
    let mut progress = || {
        control.try_audio(&state.remote_input, state.session_lock.generation, || {
            exporter.channel_quiet()
        })
    };
    progress();
    let result = draw(state, Some(&mut progress));
    progress();
    state.control = Some(control);
    result
}
