// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use std::{
    cell::RefCell,
    collections::HashMap,
    rc::Rc,
    time::{Duration, Instant},
};

use smithay::{
    backend::{
        renderer::{
            damage::OutputDamageTracker,
            element::{
                render_elements,
                solid::SolidColorRenderElement,
                surface::WaylandSurfaceRenderElement,
                utils::{CropRenderElement, Relocate, RelocateRenderElement, RescaleRenderElement},
                AsRenderElements, Id, Kind,
            },
            gles::GlesRenderer,
        },
        winit::{self, WinitEvent},
    },
    output::{Mode, Output, PhysicalProperties, Scale, Subpixel},
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            EventLoop,
        },
        wayland_server::{backend::GlobalId, DisplayHandle},
    },
    utils::{Logical, Physical, Point, Rectangle, Size, Transform},
};

use crate::{window_state::fit_window_origin, Luma};

mod virtual_secondary;
pub(crate) use virtual_secondary::VirtualSecondary;

pub(crate) const MIN_DUAL_CANVAS_WIDTH: i32 = 1280;
const SECONDARY_NAME: &str = "winit-right";

type CanvasSurface =
    RelocateRenderElement<RescaleRenderElement<WaylandSurfaceRenderElement<GlesRenderer>>>;

render_elements! {
    DesktopElement<=GlesRenderer>;
    Surface=CanvasSurface,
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
    /// The host framebuffer is in pixels. Its seam can differ from the
    /// Wayland logical seams when the two outputs have different scales.
    fn host_output_regions(&self) -> impl Iterator<Item = (&Output, Rectangle<i32, Physical>)> {
        self.space
            .outputs()
            .filter_map(|output| Some((output, output.current_mode()?.size)))
            .scan(0, |x, (output, size)| {
                let region = Rectangle::new((*x, 0).into(), size);
                *x += size.w;
                Some((output, region))
            })
    }

    pub(crate) fn host_canvas_size(&self) -> Option<Size<i32, Logical>> {
        self.host_output_regions()
            .map(|(_, region)| region)
            .reduce(Rectangle::merge)
            .map(|region| region.size.to_logical(1))
    }

    pub(crate) fn host_to_logical(
        &self,
        pixel: Point<f64, Physical>,
    ) -> Option<Point<f64, Logical>> {
        let (output, region) = self
            .host_output_regions()
            .find(|(_, region)| region.to_f64().contains(pixel))?;
        let logical = self.space.output_geometry(output)?.to_f64();
        let relative =
            (pixel - region.loc.to_f64()).to_logical(output.current_scale().fractional_scale());
        // A fractional conversion can round the advertised logical mode down.
        // Keep its final host pixel inside the associated logical output.
        Some(
            logical.loc
                + Point::from((
                    relative.x.min((logical.size.w - 0.001).max(0.0)),
                    relative.y.min((logical.size.h - 0.001).max(0.0)),
                )),
        )
    }

    pub fn configure_output(&mut self, width: i64, height: i64, scale: f64) -> Option<u64> {
        if self.virtual_secondary.is_some() && !self.remote_input.enabled() {
            return None;
        }
        let min_width = if self.virtual_secondary.is_some() {
            i64::from(MIN_DUAL_CANVAS_WIDTH)
        } else {
            640
        };
        // Four logical pixels keep all supported quarter scales integral.
        if ![1.0, 1.25, 1.5, 2.0].contains(&scale)
            || !(min_width..=3200).contains(&width)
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
        // Publish physical mode and scale together, then reposition surfaces
        // against the resulting logical geometry exactly once.
        let right = self.space.outputs().nth(1).cloned();
        if let Some(right) = right {
            let right_scale = if self.pending_output.is_some() {
                self.fixed_remote_secondary_scale.unwrap_or(scale)
            } else {
                right.current_scale().fractional_scale()
            };
            self.apply_virtual_modes(&output, &right, size, scale, right_scale);
        } else {
            update_mode(&output, size, scale, 0);
        }
        if let Some(request) = self.pending_output.take() {
            self.output_applied_serial = request.serial;
        }
        self.refresh_output_surfaces();
    }
    pub(crate) fn can_configure_virtual_scale(&self, output: &Output) -> bool {
        !self.remote_input.enabled() && self.space.outputs().nth(1) == Some(output)
    }

    pub fn configure_virtual_output_scale(&mut self, name: &str, scale: f64) -> Option<u64> {
        if ![1.0, 1.25, 1.5, 2.0].contains(&scale) || self.pending_output.is_some() {
            return None;
        }
        let left = self.space.outputs().next()?.clone();
        let right = self.space.outputs().nth(1)?.clone();
        if name != right.name() || !self.can_configure_virtual_scale(&right) {
            return None;
        }
        let mut size = left.current_mode()?.size;
        size.w += right.current_mode()?.size.w;
        let serial = self.output_request_serial.checked_add(1)?;
        if right.current_scale().fractional_scale() != scale {
            self.apply_virtual_modes(&left, &right, size, 1.0, scale);
            self.refresh_output_surfaces();
        }
        self.output_request_serial = serial;
        self.output_applied_serial = serial;
        Some(serial)
    }

    fn apply_virtual_modes(
        &mut self,
        left: &Output,
        right: &Output,
        size: Size<i32, Physical>,
        left_scale: f64,
        right_scale: f64,
    ) {
        let left_width = size.w / 2;
        let left_size: Size<i32, Physical> = (left_width, size.h).into();
        let new_x = left_size.to_f64().to_logical(left_scale).to_i32_ceil().w;
        let old_x = self.space.output_geometry(right).unwrap().loc.x;
        let shift = new_x - old_x;
        let left_scale_changed = left.current_scale().fractional_scale() != left_scale;
        let right_scale_changed = right.current_scale().fractional_scale() != right_scale;
        let remote = self.remote_input.enabled();
        let track_output = |output: Option<&Output>| match output {
            Some(output) if output == right => Some(true),
            Some(output) if output == left && remote => Some(false),
            _ => None,
        };
        let relocate = self
            .space
            .elements()
            .filter(|w| !self.is_shell(w))
            .filter_map(|w| {
                let use_right = track_output(self.window_output(w))?;
                self.space
                    .element_location(w)
                    .map(|p| (w.clone(), p, use_right))
            })
            .collect::<Vec<_>>();
        // Resolve retained rectangles against the old outputs. A window
        // spanning the seam follows the output with the larger overlap.
        let retained_sides: HashMap<_, _> = self
            .minimized_windows
            .iter()
            .chain(self.unmapped_windows.iter())
            .chain(self.restoring_windows.iter())
            .filter_map(|(window, position)| {
                let output =
                    self.output_for_rect(Rectangle::new(*position, window.geometry().size));
                Some((*self.window_ids.get(window)?, track_output(output)?))
            })
            .collect();
        let floating_sides: HashMap<_, _> = self
            .window_layouts
            .iter()
            .filter_map(|(window, layout)| {
                let rect = layout.floating?;
                Some((
                    *self.window_ids.get(window)?,
                    track_output(self.output_for_rect(rect))?,
                ))
            })
            .collect();
        for (window, _, use_right) in &relocate {
            if (*use_right && right_scale_changed) || (!*use_right && left_scale_changed) {
                self.cancel_window_interactions(window);
            }
        }
        update_mode(left, left_size, left_scale, 0);
        update_mode(
            right,
            (size.w - left_width, size.h).into(),
            right_scale,
            new_x,
        );
        self.space.map_output(right, (new_x, 0));
        let left_area = self.space.output_geometry(left).unwrap();
        let right_area = self.space.output_geometry(right).unwrap();
        let adjust = |mut rect: Rectangle<i32, Logical>, use_right: bool| {
            if use_right {
                rect.loc.x += shift;
                if right_scale_changed || remote {
                    return fit_window_origin(rect, right_area);
                }
            } else {
                return fit_window_origin(rect, left_area);
            }
            rect.loc
        };
        for (window, position, use_right) in relocate {
            self.relocate_window(
                &window,
                adjust(Rectangle::new(position, window.geometry().size), use_right),
            );
        }
        for (window, position) in self
            .minimized_windows
            .iter_mut()
            .chain(self.unmapped_windows.iter_mut())
            .chain(self.restoring_windows.iter_mut())
        {
            if let Some(&use_right) = self
                .window_ids
                .get(window)
                .and_then(|id| retained_sides.get(id))
            {
                *position = adjust(Rectangle::new(*position, window.geometry().size), use_right);
            }
        }
        for (window, layout) in &mut self.window_layouts {
            if let (Some(rect), Some(&use_right)) = (
                layout.floating.as_mut(),
                self.window_ids
                    .get(window)
                    .and_then(|id| floating_sides.get(id)),
            ) {
                rect.loc = adjust(*rect, use_right);
            }
        }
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

fn create_output(
    display: &DisplayHandle,
    name: &str,
    size: Size<i32, Physical>,
    scale: f64,
    x: i32,
) -> (Output, GlobalId) {
    let output = Output::new(
        name.into(),
        PhysicalProperties {
            size: (0, 0).into(),
            subpixel: Subpixel::Unknown,
            make: "Smithay".into(),
            model: "Winit".into(),
        },
    );
    update_mode(&output, size, scale, x);
    let global = output.create_global::<Luma>(display);
    (output, global)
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
    let secondary_scale = std::env::var("LUMA_VIRTUAL_SECONDARY_SCALE")
        .ok()
        .map(|value| value.parse::<f64>())
        .transpose()?;
    if secondary_scale.is_some_and(|scale| {
        ![1.0, 1.25, 1.5, 2.0].contains(&scale) || (!dual_output && scale != 1.0)
    }) {
        return Err("Invalid virtual secondary output scale".into());
    }
    if state.remote_input.enabled() {
        state.fixed_remote_secondary_scale = secondary_scale;
    }
    let mut attributes = smithay::reexports::winit::window::Window::default_attributes()
        .with_title("Luma Desktop")
        .with_inner_size(smithay::reexports::winit::dpi::LogicalSize::new(
            1280.0, 800.0,
        ));
    if dual_output {
        attributes = attributes.with_min_inner_size(
            smithay::reexports::winit::dpi::PhysicalSize::new(MIN_DUAL_CANVAS_WIDTH as u32, 480),
        );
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
    for (name, x, width, scale) in [
        ("winit", 0, split, 1.0),
        (
            SECONDARY_NAME,
            split,
            size.w - split,
            secondary_scale.unwrap_or(1.0),
        ),
    ] {
        if width == 0 {
            continue;
        }
        let (output, global) =
            create_output(&display_handle, name, (width, size.h).into(), scale, x);
        state.space.map_output(&output, (x, 0));
        if name == SECONDARY_NAME {
            state.virtual_secondary = Some(VirtualSecondary::new(global, scale));
        }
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
                        let tracker = canvas.get_or_insert_with(|| {
                            (size, OutputDamageTracker::new(size, 1.0, Transform::Flipped180))
                        });
                        if tracker.0 != size {
                            *tracker = (size, OutputDamageTracker::new(size, 1.0, Transform::Flipped180));
                        }
                        let mut elements = Vec::new();
                        for (output, clip) in state.host_output_regions() {
                            let logical = state.space.output_geometry(output).unwrap();
                            let scale = output.current_scale().fractional_scale();
                            let fullscreen = state.foreground_fullscreen_on(output);
                            if let Some(preview) =
                                state.tile_preview.as_ref().filter(|p| &p.output == output)
                            {
                                let mut rect = preview.rect;
                                rect.loc -= logical.loc;
                                let mut pixels = rect.to_physical_precise_round(scale);
                                pixels.loc += clip.loc;
                                let color = if preview.refusal.is_some() {
                                    [0.31, 0.04, 0.06, 0.34]
                                } else {
                                    [0.05, 0.18, 0.32, 0.34]
                                };
                                elements.extend(CropRenderElement::from_element(
                                    DesktopElement::Tile(SolidColorRenderElement::new(
                                        preview.id.clone(),
                                        pixels,
                                        smithay::backend::renderer::utils::CommitCounter::default(),
                                        color,
                                        Kind::Unspecified,
                                    )),
                                    1.0,
                                    clip,
                                ));
                            }
                            for window in presented.iter().rev().filter(|w| {
                                state.window_is_presented_on(w, output, fullscreen.as_ref())
                            }) {
                                let location = state.space.element_location(window).unwrap()
                                    - window.geometry().loc - logical.loc;
                                elements.extend(
                                    window.render_elements::<WaylandSurfaceRenderElement<GlesRenderer>>(
                                        renderer, location.to_physical(1), 1.0.into(), 1.0,
                                    ).into_iter().filter_map(|surface| {
                                        // Rasterize each logical surface into this output's
                                        // pixel region, then clip against the host seam.
                                        let scaled = RescaleRenderElement::from_element(surface, (0, 0).into(), scale);
                                        let translated = RelocateRenderElement::from_element(scaled, clip.loc, Relocate::Relative);
                                        CropRenderElement::from_element(DesktopElement::Surface(translated), 1.0, clip)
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
                                    1.0,
                                    clip,
                                ));
                            }
                        }
                        tracker
                            .1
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
                    if state.virtual_secondary.is_some()
                        && state.output_presented_serial != state.output_applied_serial
                        && presented.iter().all(|window| {
                            state.window_layouts.get(window).is_none_or(|layout| !layout.is_pending())
                        })
                    {
                        state.output_presented_serial = state.output_applied_serial;
                    }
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
