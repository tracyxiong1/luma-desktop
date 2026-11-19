// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use std::{
    cell::RefCell,
    collections::HashSet,
    rc::Rc,
    time::{Duration, Instant},
};

use smithay::{
    backend::{
        renderer::{
            damage::OutputDamageTracker,
            element::{
                render_elements, solid::SolidColorRenderElement,
                surface::WaylandSurfaceRenderElement, utils::CropRenderElement, AsRenderElements,
                Id, Kind,
            },
            gles::GlesRenderer,
        },
        winit::{self, WinitEvent},
    },
    output::{Mode, Output, PhysicalProperties, Scale, Subpixel},
    reexports::calloop::{
        timer::{TimeoutAction, Timer},
        EventLoop,
    },
    utils::{Physical, Rectangle, Size, Transform},
};

use crate::Luma;

render_elements! {
    DesktopElement<=GlesRenderer>;
    Surface=WaylandSurfaceRenderElement<GlesRenderer>,
    Tile=SolidColorRenderElement,
}

#[derive(Clone, Copy)]
pub struct OutputRequest {
    pub size: Size<i32, Physical>,
    pub scale: f64,
    pub serial: u64,
    pub submitted: bool,
}

impl Luma {
    pub fn configure_output(&mut self, width: i64, height: i64, scale: f64) -> Option<u64> {
        if self.space.outputs().nth(1).is_some() {
            return None;
        }
        // Four logical pixels keep all supported quarter scales integral.
        if ![1.0, 1.25, 1.5, 2.0].contains(&scale)
            || !(640..=3200).contains(&width)
            || !(480..=2400).contains(&height)
            || width % 4 != 0
            || height % 4 != 0
        {
            return None;
        }
        let size: Size<i32, Physical> = (
            (width as f64 * scale) as i32,
            (height as f64 * scale) as i32,
        )
            .into();
        if size.w > self.output_max_size.0 || size.h > self.output_max_size.1 {
            return None;
        }
        self.output_request_serial += 1;
        self.pending_output = Some(OutputRequest {
            size,
            scale,
            serial: self.output_request_serial,
            submitted: false,
        });
        Some(self.output_request_serial)
    }

    fn apply_output_size(&mut self, size: Size<i32, Physical>) {
        if size.w == 0 || size.h == 0 {
            return;
        }
        // Coalesced host resize events may describe a superseded request.
        if self
            .pending_output
            .is_some_and(|request| request.size != size)
        {
            return;
        }
        let Some(output) = self.space.outputs().next().cloned() else {
            return;
        };
        let right = self.space.outputs().nth(1).cloned();
        if let Some(right) = right {
            let new_x = size.w / 2;
            let old_x = self.space.output_geometry(&right).unwrap().loc.x;
            let shift = new_x - old_x;
            let relocate = self
                .space
                .elements()
                .filter(|w| !self.is_shell(w) && self.window_output(w) == Some(&right))
                .filter_map(|w| self.space.element_location(w).map(|p| (w.clone(), p)))
                .collect::<Vec<_>>();
            // Resolve retained rectangles against the old outputs. A window
            // spanning the seam follows the output with the larger overlap.
            let retained_right: HashSet<_> = self
                .minimized_windows
                .iter()
                .chain(self.unmapped_windows.iter())
                .chain(self.restoring_windows.iter())
                .filter(|(window, position)| {
                    self.output_for_rect(Rectangle::new(**position, window.geometry().size))
                        == Some(&right)
                })
                .filter_map(|(window, _)| self.window_ids.get(window).copied())
                .collect();
            let floating_right: HashSet<_> = self
                .window_layouts
                .iter()
                .filter_map(|(window, layout)| {
                    let rect = layout.floating?;
                    (self.output_for_rect(rect) == Some(&right))
                        .then(|| self.window_ids.get(window).copied())
                        .flatten()
                })
                .collect();
            update_mode(&output, (new_x, size.h).into(), 1.0, 0);
            update_mode(&right, (size.w - new_x, size.h).into(), 1.0, new_x);
            self.space.map_output(&right, (new_x, 0));
            for (window, mut position) in relocate {
                position.x += shift;
                self.relocate_window(&window, position);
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
                    .is_some_and(|id| retained_right.contains(id))
                {
                    position.x += shift;
                }
            }
            for (window, layout) in &mut self.window_layouts {
                if let Some(rect) = layout.floating.as_mut().filter(|_| {
                    self.window_ids
                        .get(window)
                        .is_some_and(|id| floating_right.contains(id))
                }) {
                    rect.loc.x += shift;
                }
            }
            self.refresh_output_surfaces();
            return;
        }
        let scale = self.pending_output.map_or_else(
            || output.current_scale().fractional_scale(),
            |request| request.scale,
        );
        // Publish physical mode and scale together, then reposition surfaces
        // against the resulting logical geometry exactly once.
        update_mode(&output, size, scale, 0);
        if let Some(request) = self.pending_output.take() {
            self.output_applied_serial = request.serial;
        }
        self.refresh_output_surfaces();
    }
}

fn update_mode(output: &Output, size: Size<i32, Physical>, scale: f64, x: i32) {
    let mode = Mode {
        size,
        refresh: 60_000,
    };
    output.change_current_state(
        Some(mode),
        Some(Transform::Flipped180),
        Some(Scale::Fractional(scale)),
        Some((x, 0).into()),
    );
    output.set_preferred(mode);
    for old_mode in output.modes() {
        if old_mode != mode {
            output.delete_mode(old_mode);
        }
    }
}

pub fn init_winit(
    event_loop: &mut EventLoop<'static, Luma>,
    data: &mut Luma,
) -> Result<(), Box<dyn std::error::Error>> {
    let display_handle = data.display_handle.clone();
    let state = data;
    if let Ok(value) = std::env::var("LUMA_MAX_OUTPUT_SIZE") {
        let (width, height) = value.split_once('x').ok_or("Invalid maximum output size")?;
        state.output_max_size = (width.parse()?, height.parse()?);
    }

    let dual_output = std::env::var_os("LUMA_VIRTUAL_DUAL_OUTPUT").is_some();
    if dual_output && state.remote_input.enabled() {
        return Err("Virtual dual output requires a native session".into());
    }
    let mut attributes = smithay::reexports::winit::window::Window::default_attributes()
        .with_title("Luma Desktop")
        .with_inner_size(smithay::reexports::winit::dpi::LogicalSize::new(
            1280.0, 800.0,
        ));
    if dual_output {
        attributes = attributes
            .with_min_inner_size(smithay::reexports::winit::dpi::PhysicalSize::new(1280, 480));
    }
    let (mut backend, mut winit) = winit::init_from_attributes::<GlesRenderer>(attributes)?;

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
        winit.enable_private_x11_host_keyboard_observation(source)?;
        state.native_host_keys.enable(source);
    }

    let egl = backend.renderer().egl_context().display();
    state.render_backend = serde_json::json!({
        "kind": "winit",
        "damage_policy": "full_repaint",
        "egl_version": egl.get_egl_version(),
        "supports_damage": egl.supports_damage(),
        "damage_extensions": egl.extensions().iter().filter(|name| matches!(name.as_str(),
            "EGL_EXT_buffer_age" | "EGL_KHR_swap_buffers_with_damage" | "EGL_EXT_swap_buffers_with_damage"
        )).collect::<Vec<_>>(),
    });

    let size = backend.window_size();
    let split = if dual_output { size.w / 2 } else { size.w };
    for (name, x, width) in [("winit", 0, split), ("winit-right", split, size.w - split)] {
        if width == 0 {
            continue;
        }
        let output = Output::new(
            name.into(),
            PhysicalProperties {
                size: (0, 0).into(),
                subpixel: Subpixel::Unknown,
                make: "Smithay".into(),
                model: "Winit".into(),
            },
        );
        output.create_global::<Luma>(&display_handle);
        update_mode(&output, (width, size.h).into(), 1.0, x);
        state.space.map_output(&output, (x, 0));
    }
    let mut canvas = None;

    std::env::set_var("WAYLAND_DISPLAY", &state.socket_name);

    let backend = Rc::new(RefCell::new(backend));
    let frame_backend = backend.clone();
    event_loop.handle().insert_source(
        Timer::from_duration(Duration::from_millis(16)),
        move |_, _, data| {
            if let Some(request) = data.pending_output {
                let backend = frame_backend.borrow();
                if backend.window_size() == request.size {
                    data.apply_output_size(request.size);
                } else if !request.submitted {
                    data.pending_output.as_mut().unwrap().submitted = true;
                    let _ = backend.window().request_inner_size(
                        smithay::reexports::winit::dpi::PhysicalSize::new(
                            request.size.w as u32,
                            request.size.h as u32,
                        ),
                    );
                }
            }
            if data.needs_redraw {
                data.frame_trace.requested();
                frame_backend.borrow().window().request_redraw();
            }
            TimeoutAction::ToDuration(Duration::from_millis(16))
        },
    )?;

    event_loop
        .handle()
        .insert_source(winit, move |event, _, data| {
            let mut display = data.display_handle.clone();
            let state = data;

            match event {
                WinitEvent::Resized { size, .. } => {
                    state.needs_redraw = true;
                    state.apply_output_size(size);
                }
                WinitEvent::Input(event) => state.process_input_event(event),
                WinitEvent::HostKeyboard(event) => state.observe_native_host_keyboard(event),
                WinitEvent::Focus(false) => state.release_host_keys(),
                WinitEvent::Redraw => {
                    let trace = state.frame_trace.begin();
                    state.needs_redraw = false;
                    let mut backend = backend.borrow_mut();
                    let size = backend.window_size();
                    let damage = Rectangle::from_size(size);

                    let mut presented: Vec<_> = state
                        .space
                        .elements()
                        .filter(|w| state.window_is_presented(w))
                        .cloned()
                        .collect();
                    // Put the items behind regular windows and the wallpaper
                    // behind the items, regardless of when either mapped.
                    presented.sort_by_cached_key(|window| {
                        if state.is_wallpaper(window) {
                            0
                        } else if state.is_desktop_items(window) {
                            1
                        } else {
                            2
                        }
                    });
                    {
                        let (renderer, mut framebuffer) = backend.bind().unwrap();
                        let primary = state.space.outputs().next().unwrap();
                        let scale = primary.current_scale().fractional_scale();
                        let canvas_bounds = state.desktop_bounds().unwrap();
                        let tracker = canvas.get_or_insert_with(|| {
                            (
                                size,
                                scale,
                                OutputDamageTracker::new(size, scale, Transform::Flipped180),
                            )
                        });
                        if (tracker.0, tracker.1) != (size, scale) {
                            *tracker = (
                                size,
                                scale,
                                OutputDamageTracker::new(size, scale, Transform::Flipped180),
                            );
                        }
                        let mut elements = Vec::new();
                        for output in state.space.outputs() {
                            let mut geometry = state.space.output_geometry(output).unwrap();
                            geometry.loc -= canvas_bounds.loc;
                            let clip = geometry.to_physical_precise_round(scale);
                            let fullscreen = state.foreground_fullscreen_on(output);
                            if let Some(preview) =
                                state.tile_preview.as_ref().filter(|p| &p.output == output)
                            {
                                let mut rect = preview.rect;
                                rect.loc -= canvas_bounds.loc;
                                let color = if preview.refusal.is_some() {
                                    [0.31, 0.04, 0.06, 0.34]
                                } else {
                                    [0.05, 0.18, 0.32, 0.34]
                                };
                                elements.extend(CropRenderElement::from_element(
                                    DesktopElement::Tile(SolidColorRenderElement::new(
                                        preview.id.clone(),
                                        rect.to_physical_precise_round(scale),
                                        smithay::backend::renderer::utils::CommitCounter::default(),
                                        color,
                                        Kind::Unspecified,
                                    )),
                                    scale,
                                    clip,
                                ));
                            }
                            for window in presented.iter().rev().filter(|w| {
                                state.window_is_presented_on(w, output, fullscreen.as_ref())
                            }) {
                                let location = state.space.element_location(window).unwrap()
                                    - window.geometry().loc
                                    - canvas_bounds.loc;
                                elements.extend(
                                    window
                                        .render_elements::<DesktopElement>(
                                            renderer,
                                            location.to_physical_precise_round(scale),
                                            scale.into(),
                                            1.0,
                                        )
                                        .into_iter()
                                        .filter_map(|element| {
                                            CropRenderElement::from_element(element, scale, clip)
                                        }),
                                );
                            }
                            if fullscreen.is_some() {
                                elements.extend(CropRenderElement::from_element(
                                    DesktopElement::Tile(SolidColorRenderElement::new(
                                        Id::new(),
                                        clip,
                                        smithay::backend::renderer::utils::CommitCounter::default(),
                                        [0.0, 0.0, 0.0, 1.0],
                                        Kind::Unspecified,
                                    )),
                                    scale,
                                    clip,
                                ));
                            }
                        }
                        tracker
                            .2
                            .render_output(
                                renderer,
                                &mut framebuffer,
                                0,
                                &elements,
                                [0.1, 0.1, 0.1, 1.0],
                            )
                            .unwrap();
                    }
                    let render_done = trace.as_ref().map(|_| Instant::now());
                    backend.submit(Some(&[damage])).unwrap();
                    let submit_done = trace.as_ref().map(|_| Instant::now());
                    state.rendered_frames += 1;
                    state.presented_windows = presented
                        .iter()
                        .filter_map(|window| state.window_ids.get(window).copied())
                        .collect();

                    for window in &presented {
                        if let Some(output) = state.window_output(window) {
                            window.send_frame(
                                output,
                                state.start_time.elapsed(),
                                Some(Duration::ZERO),
                                |_, _| Some(output.clone()),
                            );
                        }
                    }

                    state.space.refresh();
                    state.popups.cleanup();
                    let _ = display.flush_clients();
                    if let Some(trace) = trace {
                        state.frame_trace.finish(
                            trace,
                            state.start_time,
                            render_done.unwrap(),
                            submit_done.unwrap(),
                            [size.w, size.h],
                        );
                    }
                }
                WinitEvent::CloseRequested => {
                    state.loop_signal.stop();
                }
                _ => (),
            };
        })?;

    Ok(())
}
