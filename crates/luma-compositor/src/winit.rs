// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use std::{
    cell::RefCell,
    rc::Rc,
    time::{Duration, Instant},
};

use smithay::{
    backend::{
        renderer::{
            damage::OutputDamageTracker,
            element::{
                render_elements, solid::SolidColorRenderElement,
                surface::WaylandSurfaceRenderElement, AsRenderElements, Kind,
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
        let scale = self.pending_output.map_or_else(
            || output.current_scale().fractional_scale(),
            |request| request.scale,
        );
        let mode = Mode {
            size,
            refresh: 60_000,
        };
        // Publish physical mode and scale together, then reposition surfaces
        // against the resulting logical geometry exactly once.
        output.change_current_state(Some(mode), None, Some(Scale::Fractional(scale)), None);
        output.set_preferred(mode);
        for old_mode in output.modes() {
            if old_mode != mode {
                output.delete_mode(old_mode);
            }
        }
        if let Some(request) = self.pending_output.take() {
            self.output_applied_serial = request.serial;
        }
        self.refresh_output_surfaces();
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

    let (mut backend, mut winit) = winit::init_from_attributes::<GlesRenderer>(
        smithay::reexports::winit::window::Window::default_attributes()
            .with_title("Luma Desktop")
            .with_inner_size(smithay::reexports::winit::dpi::LogicalSize::new(
                1280.0, 800.0,
            )),
    )?;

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

    let mode = Mode {
        size: backend.window_size(),
        refresh: 60_000,
    };

    let output = Output::new(
        "winit".to_string(),
        PhysicalProperties {
            size: (0, 0).into(),
            subpixel: Subpixel::Unknown,
            make: "Smithay".into(),
            model: "Winit".into(),
        },
    );
    let _global = output.create_global::<Luma>(&display_handle);
    output.change_current_state(
        Some(mode),
        Some(Transform::Flipped180),
        None,
        Some((0, 0).into()),
    );
    output.set_preferred(mode);

    state.space.map_output(&output, (0, 0));

    let mut damage_tracker = OutputDamageTracker::from_output(&output);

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
                    for is_layer in [Luma::is_desktop_items, Luma::is_wallpaper] {
                        if let Some(layer) = presented.iter().position(|w| is_layer(state, w)) {
                            presented[..=layer].rotate_right(1);
                        }
                    }
                    {
                        let (renderer, mut framebuffer) = backend.bind().unwrap();
                        {
                            let scale = output.current_scale().fractional_scale();
                            let origin = state.space.output_geometry(&output).unwrap().loc;
                            let preview = state.tile_preview.as_ref().map(|preview| {
                                let mut rect = preview.rect;
                                rect.loc -= origin;
                                let color = if preview.refusal.is_some() {
                                    [0.31, 0.04, 0.06, 0.34]
                                } else {
                                    [0.05, 0.18, 0.32, 0.34]
                                };
                                DesktopElement::Tile(SolidColorRenderElement::new(
                                    preview.id.clone(),
                                    rect.to_physical_precise_round(scale),
                                    smithay::backend::renderer::utils::CommitCounter::default(),
                                    color,
                                    Kind::Unspecified,
                                ))
                            });
                            let elements: Vec<DesktopElement> = preview
                                .into_iter()
                                .chain(presented.iter().rev().flat_map(|window| {
                                    let location = state.space.element_location(window).unwrap()
                                        - window.geometry().loc
                                        - origin;
                                    window.render_elements::<DesktopElement>(
                                        renderer,
                                        location.to_physical_precise_round(scale),
                                        scale.into(),
                                        1.0,
                                    )
                                }))
                                .collect();
                            damage_tracker
                                .render_output(
                                    renderer,
                                    &mut framebuffer,
                                    0,
                                    &elements,
                                    if state.foreground_fullscreen().is_some() {
                                        [0.0, 0.0, 0.0, 1.0]
                                    } else {
                                        [0.1, 0.1, 0.1, 1.0]
                                    },
                                )
                                .unwrap();
                        }
                    }
                    let render_done = trace.as_ref().map(|_| Instant::now());
                    backend.submit(Some(&[damage])).unwrap();
                    let submit_done = trace.as_ref().map(|_| Instant::now());
                    state.rendered_frames += 1;
                    state.presented_windows = presented
                        .iter()
                        .filter_map(|window| state.window_ids.get(window).copied())
                        .collect();

                    presented.iter().for_each(|window| {
                        window.send_frame(
                            &output,
                            state.start_time.elapsed(),
                            Some(Duration::ZERO),
                            |_, _| Some(output.clone()),
                        )
                    });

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
