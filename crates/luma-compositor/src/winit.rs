// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use std::{
    cell::{Cell, RefCell},
    collections::{HashMap, VecDeque},
    rc::Rc,
    time::{Duration, Instant},
};

use smithay::{
    backend::{
        renderer::{element::texture::TextureBuffer, gles::GlesTexture},
        winit::WinitEvent,
    },
    desktop::Window,
    input::pointer::{CursorIcon, MotionEvent},
    output::{Mode, Output, PhysicalProperties, Scale, Subpixel},
    reexports::{
        calloop::{
            timer::{TimeoutAction, Timer},
            EventLoop, RegistrationToken,
        },
        wayland_server::{backend::GlobalId, protocol::wl_surface::WlSurface, DisplayHandle},
        winit::raw_window_handle::{HasWindowHandle, RawWindowHandle},
    },
    utils::{Logical, Physical, Point, Rectangle, Size, Transform, SERIAL_COUNTER},
};

use crate::{remote_input::InputSource, window_state::fit_window_origin, Luma};

mod backend;
mod display_profile;
mod frame_export;
mod render;
mod shm_present;
mod virtual_secondary;
use backend::{Events, OutputBackend};
use display_profile::DisplayMode;
pub(crate) use display_profile::DisplayProfile;
pub(crate) use virtual_secondary::VirtualSecondary;

pub(crate) const MIN_DUAL_CANVAS_WIDTH: i32 = 1280;
const OUTPUT_SCALES: [f64; 4] = [1.0, 1.25, 1.5, 2.0];
pub(crate) const SECONDARY_NAME: &str = "winit-right";
const MAX_RETAINED_THUMBNAILS: usize = 32;
const FRAME_INTERVAL: Duration = Duration::from_millis(16);
const INPUT_REDRAW_MIN_INTERVAL: Duration = Duration::from_millis(2);
const INPUT_REDRAW_VALIDITY: Duration = Duration::from_millis(48);
const OUTPUT_PREVIEW_START_TIMEOUT: Duration = Duration::from_secs(10);
const OUTPUT_PREVIEW_CONFIRM_TIMEOUT: Duration = Duration::from_secs(15);

pub(crate) struct OutputPreview {
    peer: u64,
    serial: u64,
    previous: PreviewMode,
    deadline: Instant,
    frame: PreviewFrame,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PreviewFrame {
    Initial,
    Presented,
    Resizing,
}

enum PreviewMode {
    Single {
        size: Size<i32, Physical>,
        scale: f64,
    },
    Virtual(VirtualOutputMode),
}

#[derive(Clone, Copy)]
struct VirtualOutputMode {
    primary_scale: f64,
    secondary: Option<(f64, Transform)>,
}

struct RedrawScheduler {
    backend: Rc<RefCell<OutputBackend>>,
    next_frame: Cell<Option<Instant>>,
    timer: Cell<Option<RegistrationToken>>,
    requested: Cell<bool>,
    expedited_input_this_tick: Cell<bool>,
}

#[derive(Default)]
pub(crate) struct RemoteInputRedraw {
    pub(crate) enabled: bool,
    pending: Option<InputResponse>,
    empty_frame: bool,
    pub requests: u64,
}

struct InputResponse {
    surface: WlSurface,
    source: InputSource,
    expires: Instant,
    committed: bool,
    kind: ResponseKind,
}

#[derive(Clone, Copy, PartialEq)]
enum ResponseKind {
    Press,
    ScrollStart,
    ScrollContinuation,
}

impl RemoteInputRedraw {
    pub fn pressed(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        self.arm(surface, origin, ResponseKind::Press);
    }

    pub fn scroll_started(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        self.arm(surface, origin, ResponseKind::ScrollStart);
    }

    pub fn scroll_continued(&mut self, surface: &WlSurface, origin: Option<InputSource>) {
        if self.pending.is_none() {
            self.arm(surface, origin, ResponseKind::ScrollContinuation);
        }
    }

    fn arm(&mut self, surface: &WlSurface, origin: Option<InputSource>, kind: ResponseKind) {
        if !self.enabled {
            return;
        }
        if let Some(source @ InputSource::Remote { .. }) = origin {
            self.pending = Some(InputResponse {
                surface: surface.clone(),
                source,
                expires: Instant::now() + INPUT_REDRAW_VALIDITY,
                committed: false,
                kind,
            });
        }
    }

    pub fn scrolling(&self) -> bool {
        self.pending
            .as_ref()
            .is_some_and(|response| response.kind != ResponseKind::Press)
    }

    pub fn committed(&mut self, surface: &WlSurface) {
        if let Some(response) = self
            .pending
            .as_mut()
            .filter(|entry| entry.surface == *surface)
        {
            response.committed = true;
        }
    }

    pub fn waiting(&self) -> bool {
        self.pending.is_some()
    }

    fn take_ready(&mut self, source: Option<InputSource>) -> Option<WlSurface> {
        let response = self.pending.as_ref()?;
        if Some(response.source) != source || Instant::now() >= response.expires {
            self.pending = None;
            None
        } else if response.committed {
            // A periodic redraw with no damage can run just before the
            // client commits a scroll. Only recover that missed refresh.
            self.pending
                .take()
                .filter(|ready| ready.kind != ResponseKind::ScrollContinuation || self.empty_frame)
                .map(|ready| ready.surface)
        } else {
            None
        }
    }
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

/// XWayland may destroy a window's wl_surface when the XWM iconifies it.
/// Copy the last available frame before that request can retire the buffer.
pub(crate) struct DockThumbnailCache {
    backend: Rc<RefCell<OutputBackend>>,
    images: VecDeque<(Window, RetainedDockThumbnail)>,
}

pub(crate) struct RetainedDockThumbnail {
    size: Size<i32, Physical>,
    texture: TextureBuffer<GlesTexture>,
}

impl DockThumbnailCache {
    pub(crate) fn capture(&self, window: &Window) -> Option<RetainedDockThumbnail> {
        render::capture_thumbnail(self.backend.borrow_mut().renderer(), window)
    }

    pub(crate) fn remember(&mut self, window: &Window, image: RetainedDockThumbnail) {
        self.forget(window);
        if self.images.len() == MAX_RETAINED_THUMBNAILS {
            self.images.pop_front();
        }
        self.images.push_back((window.clone(), image));
    }

    pub(crate) fn forget(&mut self, window: &Window) {
        self.images.retain(|(owner, _)| owner != window);
    }

    fn get(&self, window: &Window) -> Option<&RetainedDockThumbnail> {
        self.images
            .iter()
            .find_map(|(owner, image)| (owner == window).then_some(image))
    }
}

#[derive(Clone, Copy)]
pub struct OutputRequest {
    pub size: Size<i32, Physical>,
    pub scale: f64,
    pub serial: u64,
    pub submitted: bool,
    force_submit: bool,
}

fn checked_output_size(
    width: i64,
    height: i64,
    scale: f64,
    min_width: i64,
    maximum: (i32, i32),
) -> Option<Size<i32, Physical>> {
    // Four logical pixels keep all supported quarter scales integral.
    if !OUTPUT_SCALES.contains(&scale)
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
    (size.w <= maximum.0 && size.h <= maximum.1).then_some(size)
}

fn secondary_transform(rotation: u64) -> Option<Transform> {
    // Wayland maps physical output into logical space; the UI rotates the image.
    match rotation {
        0 => Some(Transform::Normal),
        90 => Some(Transform::_270),
        180 => Some(Transform::_180),
        270 => Some(Transform::_90),
        _ => None,
    }
}

fn virtual_output_seam(primary_size: Size<i32, Physical>, primary_scale: f64) -> i32 {
    primary_size
        .to_f64()
        .to_logical(primary_scale)
        .to_i32_ceil()
        .w
}

pub(crate) fn host_delta_to_logical(
    delta: (f64, f64),
    host_scale: f64,
    output_scale: f64,
    transform: Transform,
) -> Point<f64, Logical> {
    let physical = Point::<f64, Logical>::from(delta).to_physical(host_scale);
    // A displacement uses only the linear part of the output transform.
    transform
        .transform_point_in(physical, &(0.0, 0.0).into())
        .to_logical(output_scale)
}

impl Luma {
    pub(crate) fn retained_dock_thumbnail(
        &self,
        window: &Window,
    ) -> Option<&RetainedDockThumbnail> {
        if !self.minimized_windows.contains_key(window) {
            return None;
        }
        self.dock_thumbnail_cache.as_ref()?.get(window)
    }

    /// The host framebuffer is in pixels. Its seam can differ from the
    /// Wayland logical seams when the two outputs have different scales.
    pub(crate) fn host_output_regions(
        &self,
    ) -> impl Iterator<Item = (&Output, Rectangle<i32, Physical>)> {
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
        let relative = output
            .current_transform()
            .transform_point_in(pixel - region.loc.to_f64(), &region.size.to_f64())
            .to_logical(output.current_scale().fractional_scale());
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

    pub(crate) fn pointer_host_position(&self) -> Option<Point<f64, Physical>> {
        let position = self.seat.get_pointer()?.current_location();
        self.host_output_regions().find_map(|(output, region)| {
            let area = self.space.output_geometry(output)?.to_f64();
            let transform = output.current_transform();
            area.contains(position).then(|| {
                let relative =
                    (position - area.loc).to_physical(output.current_scale().fractional_scale());
                let extent = transform.transform_size(region.size.to_f64());
                let pixel = transform.invert().transform_point_in(relative, &extent);
                region.loc.to_f64()
                    + Point::from((
                        pixel.x.clamp(0.0, f64::from(region.size.w) - 0.001),
                        pixel.y.clamp(0.0, f64::from(region.size.h) - 0.001),
                    ))
            })
        })
    }

    fn restore_pointer_at_host_position(&mut self, position: Option<Point<f64, Physical>>) {
        if let Some((pointer, location)) = self
            .seat
            .get_pointer()
            .zip(position.and_then(|point| self.host_to_logical(point)))
        {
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
        let size = checked_output_size(width, height, scale, min_width, self.output_max_size)?;
        let serial = self.queue_output(size, scale, false)?;
        self.output_preview = None;
        self.display_profile.prepare(
            serial,
            DisplayMode::Single {
                width,
                height,
                scale,
            },
        );
        Some(serial)
    }

    pub fn set_scale(&mut self, scale: f64) -> bool {
        if !OUTPUT_SCALES.contains(&scale)
            || self.pending_output.is_some()
            || self.virtual_secondary.is_some()
            || self.space.outputs().nth(1).is_some()
        {
            return false;
        }
        let Some(output) = self.space.outputs().next().cloned() else {
            return false;
        };
        if let Some(OutputPreview {
            previous: PreviewMode::Single { size, .. },
            ..
        }) = &self.output_preview
        {
            // A scale-only request supersedes the trial without adopting
            // the trial's unconfirmed physical dimensions.
            if self.queue_output(*size, scale, false).is_none() {
                return false;
            }
            self.output_preview = None;
            return true;
        }
        let scale_changed = output.current_scale().fractional_scale() != scale;
        if scale_changed {
            self.cancel_pointer_gestures_for_output_change();
        }
        output.change_current_state(None, None, Some(Scale::Fractional(scale)), None);
        self.refresh_output_surfaces();
        if scale_changed {
            self.cancel_resize_for_output_change();
        }
        true
    }

    fn queue_output(
        &mut self,
        size: Size<i32, Physical>,
        scale: f64,
        force_submit: bool,
    ) -> Option<u64> {
        self.output_request_serial = self.output_request_serial.checked_add(1)?;
        self.pending_output = Some(OutputRequest {
            size,
            scale,
            serial: self.output_request_serial,
            submitted: false,
            force_submit,
        });
        Some(self.output_request_serial)
    }

    pub(crate) fn preview_output(
        &mut self,
        peer: u64,
        width: i64,
        height: i64,
        scale: f64,
    ) -> Option<u64> {
        if self.virtual_secondary.is_some() || !self.can_preview_output() {
            return None;
        }
        let size = checked_output_size(width, height, scale, 640, self.output_max_size)?;
        let output = self.space.outputs().next()?;
        let previous = PreviewMode::Single {
            size: output.current_mode()?.size,
            scale: output.current_scale().fractional_scale(),
        };
        let serial = self.queue_output(size, scale, false)?;
        self.begin_output_preview(peer, serial, previous);
        Some(serial)
    }

    fn can_preview_output(&self) -> bool {
        !self.session_locked()
            && !self.remote_input.enabled()
            && self.output_preview.is_none()
            && self.pending_output.is_none()
            && self.output_presented_serial == self.output_applied_serial
    }

    fn begin_output_preview(&mut self, peer: u64, serial: u64, previous: PreviewMode) {
        self.output_preview = Some(OutputPreview {
            peer,
            serial,
            previous,
            deadline: Instant::now() + OUTPUT_PREVIEW_START_TIMEOUT,
            frame: PreviewFrame::Initial,
        });
    }

    pub(crate) fn confirm_output_preview(
        &mut self,
        peer: u64,
        serial: u64,
    ) -> Result<(), &'static str> {
        self.expire_output_preview();
        let preview = self
            .output_preview
            .as_ref()
            .filter(|preview| preview.peer == peer && preview.serial == serial)
            .ok_or("stale_output_preview")?;
        if preview.frame != PreviewFrame::Presented {
            return Err("output_preview_not_presented");
        }
        let mode = self.current_display_mode().ok_or("stale_output_preview")?;
        self.output_preview = None;
        self.display_profile.prepare(serial, mode);
        self.display_profile.presented(serial, Some(mode));
        Ok(())
    }

    pub(crate) fn revert_output_preview(&mut self, peer: u64, serial: u64) -> Option<u64> {
        self.output_preview
            .as_ref()
            .filter(|preview| preview.peer == peer && preview.serial == serial)?;
        self.restore_output_preview()
    }

    pub(crate) fn output_preview_peer_closed(&mut self, peer: u64) {
        if self
            .output_preview
            .as_ref()
            .is_some_and(|preview| preview.peer == peer)
        {
            self.restore_output_preview();
        }
    }

    fn expire_output_preview(&mut self) {
        if self
            .output_preview
            .as_ref()
            .is_some_and(|preview| Instant::now() >= preview.deadline)
        {
            self.restore_output_preview();
        }
    }

    pub(crate) fn restore_output_preview(&mut self) -> Option<u64> {
        let preview = self.output_preview.take()?;
        match preview.previous {
            PreviewMode::Single { size, scale } => {
                // Order restoration after a resize already queued by the host.
                let force_submit = self.pending_output.is_some_and(|request| request.submitted);
                self.queue_output(size, scale, force_submit)
            }
            PreviewMode::Virtual(mode) => self.apply_virtual_output_mode(mode),
        }
    }

    fn virtual_before_preview(&self) -> Option<VirtualOutputMode> {
        match self.output_preview.as_ref()?.previous {
            PreviewMode::Virtual(mode) => Some(mode),
            PreviewMode::Single { .. } => None,
        }
    }

    pub(crate) fn output_preview_model(&self) -> serde_json::Value {
        self.output_preview
            .as_ref()
            .map_or(serde_json::Value::Null, |preview| {
                let remaining = preview.deadline.saturating_duration_since(Instant::now());
                serde_json::json!({
                    "configuration_id": preview.serial,
                    "presented": preview.frame == PreviewFrame::Presented,
                    "seconds": remaining.as_millis().div_ceil(1000) as u64,
                })
            })
    }

    fn apply_output_size(&mut self, size: Size<i32, Physical>) {
        if size.w == 0 || size.h == 0 {
            return;
        }
        // Coalesced host resize events may describe a superseded request.
        if self.pending_output.is_some_and(|request| {
            request.size != size || (request.force_submit && !request.submitted)
        }) {
            return;
        }
        let Some(output) = self.space.outputs().next().cloned() else {
            return;
        };
        let mut scale = self.pending_output.map_or_else(
            || output.current_scale().fractional_scale(),
            |request| request.scale,
        );
        let canvas_changed =
            self.host_canvas_size().map(|canvas| canvas.to_physical(1)) != Some(size);
        if self.pending_output.is_none() && canvas_changed {
            if let Some(preview) = self.output_preview.as_mut() {
                match preview.previous {
                    PreviewMode::Single {
                        scale: previous, ..
                    } => {
                        // The host chose a size without confirming the trial scale.
                        scale = previous;
                        self.output_preview = None;
                    }
                    PreviewMode::Virtual(_) => {
                        // The virtual modes survive a host resize. Wait for the
                        // resized scene before allowing Keep at the same deadline.
                        if preview.frame == PreviewFrame::Presented {
                            preview.frame = PreviewFrame::Resizing;
                        }
                    }
                }
            }
        }
        let right = self.space.outputs().nth(1).cloned();
        if canvas_changed || output.current_scale().fractional_scale() != scale {
            // Finish the old stream before changing the coordinate space of client deltas.
            self.cancel_pointer_gestures_for_output_change();
        }
        let resizing = self.held_resize_window().is_some();
        // A cancelled resize drains its old press. For a drag that continues,
        // keep the host cursor without injecting motion into the gesture.
        let position = self
            .seat
            .get_pointer()
            .filter(|pointer| self.cursor.inside && (resizing || !pointer.is_grabbed()))
            .and_then(|_| self.pointer_host_position());
        // Publish physical mode and scale together, then reposition surfaces
        // against the resulting logical geometry exactly once.
        self.cancel_touch_sequence();
        let cancel_resize = if let Some(right) = right {
            let right_scale = if self.pending_output.is_some() {
                self.fixed_remote_secondary_scale.unwrap_or(scale)
            } else {
                right.current_scale().fractional_scale()
            };
            self.apply_virtual_modes(
                &output,
                &right,
                size,
                scale,
                right_scale,
                right.current_transform(),
            )
        } else {
            self.apply_single_output_mode(&output, size, scale)
        };
        if let Some(request) = self.pending_output.take() {
            self.output_applied_serial = request.serial;
        }
        self.refresh_output_surfaces();
        if cancel_resize {
            self.cancel_resize_for_output_change();
        }
        if cancel_resize || !resizing {
            self.restore_pointer_at_host_position(position);
        }
    }
    pub(crate) fn can_configure_virtual_scale(&self, output: &Output) -> bool {
        !self.remote_input.enabled() && self.space.outputs().nth(1) == Some(output)
    }

    pub(crate) fn configure_virtual_output(
        &mut self,
        name: &str,
        scale: f64,
        rotation: Option<u64>,
    ) -> Option<u64> {
        if self.remote_input.enabled() {
            return None;
        }
        let old = self
            .virtual_before_preview()
            .or_else(|| self.virtual_output_mode())?;
        let mode = self.changed_virtual_output_mode(old, name, scale, rotation, None)?;
        let serial = self.apply_virtual_output_mode(mode)?;
        self.output_preview = None;
        self.remember_virtual_display(serial);
        Some(serial)
    }

    pub(crate) fn preview_virtual_output(
        &mut self,
        peer: u64,
        name: &str,
        scale: f64,
        rotation: Option<u64>,
        primary_scale: Option<f64>,
    ) -> Option<u64> {
        if !self.can_preview_output()
            || (self.space.outputs().nth(1).is_some() && rotation.is_none())
        {
            return None;
        }
        let previous = self.virtual_output_mode()?;
        let mode =
            self.changed_virtual_output_mode(previous, name, scale, rotation, primary_scale)?;
        let serial = self.apply_virtual_output_mode(mode)?;
        self.begin_output_preview(peer, serial, PreviewMode::Virtual(previous));
        Some(serial)
    }

    fn changed_virtual_output_mode(
        &self,
        mut mode: VirtualOutputMode,
        name: &str,
        scale: f64,
        rotation: Option<u64>,
        primary_scale: Option<f64>,
    ) -> Option<VirtualOutputMode> {
        if let Some(right) = self.space.outputs().nth(1) {
            if name != right.name() {
                return None;
            }
            let (_, previous) = mode.secondary?;
            mode.primary_scale = primary_scale.unwrap_or(mode.primary_scale);
            mode.secondary = Some((scale, rotation.map_or(Some(previous), secondary_transform)?));
        } else {
            if name != self.space.outputs().next()?.name()
                || rotation.is_some()
                || primary_scale.is_some()
            {
                return None;
            }
            mode.primary_scale = scale;
        }
        Some(mode)
    }

    pub(crate) fn set_virtual_secondary_rotation(&mut self, rotation: u64) -> Option<u64> {
        if !self.remote_input.enabled() {
            return None;
        }
        let mut mode = self.virtual_output_mode()?;
        let (scale, _) = mode.secondary?;
        mode.secondary = Some((scale, secondary_transform(rotation)?));
        self.apply_virtual_output_mode(mode)
    }

    fn virtual_output_mode(&self) -> Option<VirtualOutputMode> {
        self.virtual_secondary.as_ref()?;
        let mut outputs = self.space.outputs();
        let primary_scale = outputs.next()?.current_scale().fractional_scale();
        let secondary = outputs.next().map(|output| {
            (
                output.current_scale().fractional_scale(),
                output.current_transform(),
            )
        });
        Some(VirtualOutputMode {
            primary_scale,
            secondary,
        })
    }

    fn apply_virtual_output_mode(&mut self, mode: VirtualOutputMode) -> Option<u64> {
        if !OUTPUT_SCALES.contains(&mode.primary_scale)
            || mode
                .secondary
                .is_some_and(|(scale, _)| !OUTPUT_SCALES.contains(&scale))
            || self.pending_output.is_some()
        {
            return None;
        }
        let previous = self.virtual_output_mode()?;
        let left = self.space.outputs().next()?.clone();
        let serial = self.output_request_serial.checked_add(1)?;
        if mode.primary_scale != previous.primary_scale || mode.secondary != previous.secondary {
            let size = self.host_canvas_size()?.to_physical(1);
            self.cancel_pointer_gestures_for_output_change();
            self.cancel_touch_sequence();
            let position = self.pointer_host_position();
            let cancel_resize = if let Some((scale, transform)) = mode.secondary {
                let right = self.space.outputs().nth(1)?.clone();
                self.apply_virtual_modes(&left, &right, size, mode.primary_scale, scale, transform)
            } else {
                self.apply_single_output_mode(&left, size, mode.primary_scale)
            };
            self.refresh_output_surfaces();
            if cancel_resize {
                self.cancel_resize_for_output_change();
            }
            self.restore_pointer_at_host_position(position);
        }
        self.output_request_serial = serial;
        self.output_applied_serial = serial;
        self.needs_redraw = true;
        Some(serial)
    }

    fn remember_virtual_display(&mut self, serial: u64) {
        if let Some(mode) = self.current_display_mode() {
            self.display_profile.prepare(serial, mode);
        }
    }

    fn current_display_mode(&self) -> Option<DisplayMode> {
        if let Some(secondary) = &self.virtual_secondary {
            let mode = self.virtual_output_mode()?;
            let (scale, transform) = mode
                .secondary
                .unwrap_or_else(|| secondary.remembered_mode());
            Some(DisplayMode::Virtual {
                connected: secondary.connected(),
                primary_scale: mode.primary_scale,
                scale,
                rotation: u64::from(transform.invert().degrees()),
            })
        } else {
            let output = self.space.outputs().next()?;
            let size = output.current_mode()?.size;
            let scale = output.current_scale().fractional_scale();
            let width = (f64::from(size.w) / scale) as i64;
            let height = (f64::from(size.h) / scale) as i64;
            (checked_output_size(width, height, scale, 640, self.output_max_size) == Some(size))
                .then_some(DisplayMode::Single {
                    width,
                    height,
                    scale,
                })
        }
    }

    fn apply_single_output_mode(
        &mut self,
        output: &Output,
        size: Size<i32, Physical>,
        scale: f64,
    ) -> bool {
        let scale_changed = output.current_scale().fractional_scale() != scale;
        update_mode(output, size, scale, 0, Transform::Normal);
        scale_changed
    }

    fn apply_virtual_modes(
        &mut self,
        left: &Output,
        right: &Output,
        size: Size<i32, Physical>,
        left_scale: f64,
        right_scale: f64,
        right_transform: Transform,
    ) -> bool {
        let left_width = size.w / 2;
        let left_size: Size<i32, Physical> = (left_width, size.h).into();
        let new_x = virtual_output_seam(left_size, left_scale);
        let old_x = self.space.output_geometry(right).unwrap().loc.x;
        let shift = new_x - old_x;
        let left_scale_changed = left.current_scale().fractional_scale() != left_scale;
        let left_changed = left_scale_changed
            || left
                .current_mode()
                .is_some_and(|mode| mode.size != left_size);
        let right_changed = right.current_scale().fractional_scale() != right_scale
            || right.current_transform() != right_transform;
        let remote = self.remote_input.enabled();
        let track_output = |output: Option<&Output>| match output {
            Some(output) if output == right => Some(true),
            Some(output) if output == left && (left_scale_changed || (remote && left_changed)) => {
                Some(false)
            }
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
        let minimized: Vec<_> = self
            .minimized_windows
            .iter()
            .filter_map(|(window, position)| {
                let output = self.window_output(window);
                let use_right = if output == Some(left) && left_changed {
                    false
                } else {
                    track_output(output)?
                };
                Some((window.clone(), *position, use_right))
            })
            .collect();
        // Resolve retained rectangles against the old outputs before changing the modes.
        let retained_sides: HashMap<_, _> = self
            .unmapped_windows
            .iter()
            .chain(self.restoring_windows.iter())
            .filter_map(|(window, position)| {
                let output = self.output_for_window_rect(
                    window,
                    Rectangle::new(*position, window.geometry().size),
                );
                Some((*self.window_ids.get(window)?, track_output(output)?))
            })
            .collect();
        let floating_sides: HashMap<_, _> = self
            .window_layouts
            .iter()
            .filter_map(|(window, layout)| {
                let rect = layout.floating?;
                // A constrained window's saved rectangle describes where it
                // should return. Only its live geometry needs to fit the mode.
                let saved = self.has_saved_floating_position(window, layout);
                let output = if saved {
                    self.window_output(window)
                } else {
                    self.output_for_window_rect(window, rect)
                };
                Some((
                    *self.window_ids.get(window)?,
                    (track_output(output)?, saved),
                ))
            })
            .collect();
        let held_resize = self.held_resize_window();
        let coordinates_changed = |use_right| {
            if use_right {
                right_changed
            } else {
                left_scale_changed
            }
        };
        let cancel_resize = held_resize.as_ref().is_some_and(|window| {
            track_output(self.window_output(window)).is_some_and(coordinates_changed)
        });
        for (window, _, use_right) in &relocate {
            if coordinates_changed(*use_right) && held_resize.as_ref() != Some(window) {
                self.cancel_window_interactions_for_output_change(window);
            }
        }
        let held_window = self.with_held_floating_move(|_, window| window.clone());
        let resize_displacement = held_resize.as_ref().map(|window| {
            Point::from((
                if self.window_output(window) == Some(right) {
                    shift
                } else {
                    0
                },
                0,
            ))
        });
        let resize_pointer = held_resize
            .as_ref()
            .and_then(|_| self.pointer_host_position())
            .map(|pixel| {
                Point::from((
                    pixel.x.min(f64::from(size.w) - 0.001),
                    pixel.y.min(f64::from(size.h) - 0.001),
                ))
            });
        update_mode(left, left_size, left_scale, 0, Transform::Normal);
        update_mode(
            right,
            (size.w - left_width, size.h).into(),
            right_scale,
            new_x,
            right_transform,
        );
        self.space.map_output(right, (new_x, 0));
        if let Some((window, displacement)) = held_resize.as_ref().zip(resize_displacement) {
            // Translate the frame with its output and keep the last physical
            // pointer position from altering the drag delta in the new mode.
            let remapped = resize_pointer
                .filter(|_| !cancel_resize)
                .and_then(|pixel| self.host_to_logical(pixel));
            self.rebase_held_resize(window, displacement, remapped);
        }
        let left_area = self.space.output_geometry(left).unwrap();
        let right_area = self.space.output_geometry(right).unwrap();
        let adjust = |mut rect: Rectangle<i32, Logical>, use_right: bool| {
            if use_right {
                rect.loc.x += shift;
                if right_changed || remote || right_transform != Transform::Normal {
                    return fit_window_origin(rect, right_area);
                }
            } else {
                return fit_window_origin(rect, left_area);
            }
            rect.loc
        };
        let adjust_window = |state: &mut Self, window: &Window, position, use_right| {
            let mut rect = Rectangle::new(position, window.geometry().size);
            if state.can_restore_floating_position(window) {
                let output = if use_right { right } else { left };
                if use_right {
                    rect.loc.x += shift;
                }
                state.restore_floating_position(
                    window,
                    rect,
                    state.output_work_area(output).unwrap(),
                )
            } else {
                adjust(rect, use_right)
            }
        };
        for (window, position, use_right) in relocate {
            if held_window.as_ref() == Some(&window) || held_resize.as_ref() == Some(&window) {
                continue;
            }
            let displacement = Point::from((if use_right { shift } else { 0 }, 0));
            if window.toplevel().is_some_and(|top| {
                crate::grabs::resize_grab::defer_released_resize_reflow(
                    top.wl_surface(),
                    displacement,
                )
            }) {
                self.relocate_window(&window, position + displacement);
                continue;
            }
            let location = adjust_window(self, &window, position, use_right);
            self.relocate_window(&window, location);
        }
        for (window, position, use_right) in minimized {
            let location = adjust_window(self, &window, position, use_right);
            self.minimized_windows.insert(window, location);
        }
        for (window, position) in self
            .unmapped_windows
            .iter_mut()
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
            if let (Some(rect), Some(&(use_right, saved))) = (
                layout.floating.as_mut(),
                self.window_ids
                    .get(window)
                    .and_then(|id| floating_sides.get(id)),
            ) {
                if saved {
                    if use_right {
                        rect.loc.x += shift;
                    }
                } else {
                    rect.loc = adjust(*rect, use_right);
                }
            }
        }
        // For an incompatible change, leave the resize active through the
        // output refresh so it cannot fit the abandoned preview as a new layout.
        if !cancel_resize {
            self.restore_pointer_at_host_position(resize_pointer);
        }
        cancel_resize
    }
}

fn update_mode(
    output: &Output,
    size: Size<i32, Physical>,
    scale: f64,
    x: i32,
    transform: Transform,
) {
    let mode = Mode {
        size,
        refresh: 60_000,
    };
    output.change_current_state(
        Some(mode),
        Some(transform),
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
    transform: Transform,
) -> (Output, GlobalId) {
    let output = Output::new(
        name.into(),
        PhysicalProperties {
            size: (0, 0).into(),
            subpixel: Subpixel::Unknown,
            make: "Smithay".into(),
            model: if std::env::var_os("LUMA_HEADLESS").is_some() {
                "Headless"
            } else {
                "Winit"
            }
            .into(),
        },
    );
    update_mode(&output, size, scale, x, transform);
    let global = output.create_global::<Luma>(display);
    (output, global)
}

pub fn init_output(
    event_loop: &mut EventLoop<'static, Luma>,
    data: &mut Luma,
) -> Result<impl Fn(&mut Luma), Box<dyn std::error::Error>> {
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
    if secondary_scale
        .is_some_and(|scale| !OUTPUT_SCALES.contains(&scale) || (!dual_output && scale != 1.0))
    {
        return Err("Invalid virtual secondary output scale".into());
    }
    if state.remote_input.enabled() {
        state.fixed_remote_secondary_scale = secondary_scale;
    }
    let mut saved_mode = None;
    if !state.remote_input.enabled() {
        if let Some(directory) = std::env::var_os("LUMA_DISPLAY_PROFILE_DIR") {
            (state.display_profile, saved_mode) =
                DisplayProfile::open(directory.into(), dual_output, state.output_max_size);
        }
    }
    let mut saved_size = None;
    let mut primary_scale = 1.0;
    let (mut secondary_connected, mut saved_secondary_scale, mut rotation) =
        (dual_output, 1.0, Transform::Normal);
    match saved_mode {
        Some(DisplayMode::Single {
            width,
            height,
            scale,
        }) => {
            saved_size = checked_output_size(width, height, scale, 640, state.output_max_size);
            primary_scale = scale;
        }
        Some(DisplayMode::Virtual {
            connected,
            primary_scale: saved_primary_scale,
            scale,
            rotation: degrees,
        }) => {
            secondary_connected = connected;
            primary_scale = saved_primary_scale;
            saved_secondary_scale = scale;
            rotation = secondary_transform(degrees).unwrap();
        }
        None => {}
    }
    let (mut backend, mut events) = OutputBackend::init(saved_size, dual_output)?;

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

    let rgba_host = match &backend {
        OutputBackend::Windowed(host) => {
            let color = host.egl_surface().pixel_format();
            (color.color_bits, color.alpha_bits) == (24, 8)
        }
        OutputBackend::Headless { .. } => false,
    };
    let headless = backend.window().is_none();
    let export_cursor = std::env::var_os("LUMA_HEADLESS_CURSOR").is_some();
    let exporter = frame_export::FrameExport::install(&state.loop_handle, headless)?;
    let egl = backend.renderer().egl_context().display();
    let retain_host = !egl.supports_damage()
        && rgba_host
        && std::env::var_os("LIBGL_ALWAYS_SOFTWARE").as_deref() == Some(std::ffi::OsStr::new("1"));
    state.render_backend = serde_json::json!({
        "kind": if headless { "headless" } else { "winit" },
        "damage_policy": if headless { "persistent_target" } else if retain_host { "retained_scene" } else { "full_repaint" },
        "egl_version": egl.get_egl_version(),
        "supports_damage": egl.supports_damage(),
        "damage_extensions": egl.extensions().iter().filter(|name| matches!(name.as_str(),
            "EGL_EXT_buffer_age" | "EGL_KHR_swap_buffers_with_damage" | "EGL_EXT_swap_buffers_with_damage"
        )).collect::<Vec<_>>(),
    });

    let size = backend.size();
    let split = if secondary_connected {
        size.w / 2
    } else {
        size.w
    };
    let primary_size = (split, size.h).into();
    let (primary, _) = create_output(
        &display_handle,
        "winit",
        primary_size,
        primary_scale,
        0,
        Transform::Normal,
    );
    state.space.map_output(&primary, (0, 0));
    if dual_output {
        let scale = secondary_scale.unwrap_or(saved_secondary_scale);
        let global = secondary_connected.then(|| {
            let seam = virtual_output_seam(primary_size, primary_scale);
            let (output, global) = create_output(
                &display_handle,
                SECONDARY_NAME,
                (size.w - split, size.h).into(),
                scale,
                seam,
                rotation,
            );
            state.space.map_output(&output, (seam, 0));
            global
        });
        state.virtual_secondary = Some(VirtualSecondary::new(global, scale, rotation));
    }
    let presenter = backend
        .window()
        .filter(|_| {
            retain_host
                && std::env::var_os("LUMA_PRIVATE_SHM_PRESENT").as_deref()
                    == Some(std::ffi::OsStr::new("1"))
        })
        .map(shm_present::Presenter::new)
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
    let input_redraw_enabled = key_redraw_enabled || pointer_redraw_enabled;
    let mut canvas = render::Canvas::new(retain_host, presenter);

    std::env::set_var("WAYLAND_DISPLAY", &state.socket_name);

    let backend = Rc::new(RefCell::new(backend));
    // Per-dispatch redraws increased tail latency in the software RFB workload.
    let schedule_after_dispatch = !state.remote_input.enabled();
    state.remote_key_redraw.enabled = key_redraw_enabled;
    state.remote_pointer_redraw.enabled = pointer_redraw_enabled;
    let redraw = Rc::new(RedrawScheduler {
        backend: backend.clone(),
        next_frame: Cell::new(None),
        timer: Cell::new(None),
        requested: Cell::new(false),
        expedited_input_this_tick: Cell::new(false),
    });
    state.dock_thumbnail_cache = Some(DockThumbnailCache {
        backend: backend.clone(),
        images: VecDeque::new(),
    });
    let frame_backend = backend.clone();
    let periodic_redraw = redraw.clone();
    event_loop.handle().insert_source(
        Timer::from_duration(Duration::from_millis(16)),
        move |_, _, data| {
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
            TimeoutAction::ToDuration(Duration::from_millis(16))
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
        move |event, data| {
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
                    state.needs_redraw |= state.cursor.surface().is_some();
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
                    let icon = if locked {
                        None
                    } else {
                        state.host_cursor_icon()
                    };
                    if applied_cursor != icon {
                        if let Some(exporter) = exporter.as_ref().filter(|_| export_cursor) {
                            exporter.cursor(icon.unwrap_or(CursorIcon::Default).name());
                        }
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
                        .or_else(|| screencast.take_if(|_| state.cursor.surface().is_some()));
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
                        let mut frame_render = canvas.render(
                            state,
                            render::Scene {
                                windows: drawn,
                                omitted_clients: &[],
                            },
                            renderer,
                            &mut framebuffer,
                            size,
                            render::HostFrame {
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
                                Ok(timing) => frame_render.headless_export = timing,
                                Err(reason) => frame_render.headless_skip = Some(reason),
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
                    let applied_serial = state.output_applied_serial;
                    let pending_output_frame = state.output_presented_serial != applied_serial;
                    let pending_preview = state.output_preview.as_mut().filter(|preview| {
                        preview.serial == applied_serial && preview.frame != PreviewFrame::Presented
                    });
                    if (pending_output_frame || pending_preview.is_some())
                        && presented.iter().all(|window| {
                            state
                                .window_layouts
                                .get(window)
                                .is_none_or(|layout| !layout.is_pending())
                        })
                    {
                        if let Some(preview) = pending_preview {
                            if preview.frame == PreviewFrame::Initial {
                                preview.deadline = Instant::now() + OUTPUT_PREVIEW_CONFIRM_TIMEOUT;
                            }
                            preview.frame = PreviewFrame::Presented;
                        }
                        if pending_output_frame {
                            state.output_presented_serial = applied_serial;
                            let mode = state.current_display_mode();
                            state.display_profile.presented(applied_serial, mode);
                        }
                    }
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
        }
    })?;

    Ok(move |state: &mut Luma| {
        if schedule_after_dispatch {
            redraw.schedule(state, FRAME_INTERVAL);
            return;
        }
        if !input_redraw_enabled {
            return;
        }
        let source = state.remote_input.input_source();
        let key = state.remote_key_redraw.take_ready(source);
        let scroll = state.remote_pointer_redraw.scrolling();
        let pointer = state.remote_pointer_redraw.take_ready(source);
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
