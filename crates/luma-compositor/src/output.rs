// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
//! Logical outputs, coordinate mapping and transactional display configuration.
use crate::{window_state::fit_window_origin, Luma};
use smithay::{
    desktop::Window,
    input::pointer::MotionEvent,
    output::{Mode, Output, PhysicalProperties, Scale, Subpixel},
    reexports::wayland_server::{backend::GlobalId, DisplayHandle},
    utils::{Logical, Physical, Point, Rectangle, Size, Transform, SERIAL_COUNTER},
};
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};
mod display_profile;
mod virtual_secondary;
use display_profile::DisplayMode;
pub(crate) use display_profile::DisplayProfile;
pub(crate) use virtual_secondary::VirtualSecondary;

pub(crate) const MIN_DUAL_CANVAS_WIDTH: i32 = 1280;
const OUTPUT_SCALES: [f64; 4] = [1.0, 1.25, 1.5, 2.0];
pub(crate) const SECONDARY_NAME: &str = "winit-right";
const OUTPUT_PREVIEW_START_TIMEOUT: Duration = Duration::from_secs(10);
const OUTPUT_PREVIEW_CONFIRM_TIMEOUT: Duration = Duration::from_secs(15);

/// Geometry policy is selected once for the session. An absent or expired
/// viewer lease never grants local configuration rights. Individual requests
/// still need the live owner's authorization in the control protocol.
#[derive(Clone, Copy)]
pub(crate) enum OutputControl {
    Local,
    Remote { secondary_scale: Option<f64> },
}

impl OutputControl {
    pub fn is_remote(self) -> bool {
        matches!(self, Self::Remote { .. })
    }

    fn secondary_scale(self, primary: f64, remembered: f64) -> f64 {
        match self {
            Self::Local => remembered,
            Self::Remote { secondary_scale } => secondary_scale.unwrap_or(primary),
        }
    }
}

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

#[derive(Clone, Copy)]
pub struct OutputRequest {
    pub size: Size<i32, Physical>,
    pub scale: f64,
    pub serial: u64,
    pub submitted: bool,
    pub(crate) force_submit: bool,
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
        if self.virtual_secondary.is_some() && !self.output_control.is_remote() {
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
            && !self.output_control.is_remote()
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

    pub(crate) fn expire_output_preview(&mut self) {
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

    pub(crate) fn apply_output_size(&mut self, size: Size<i32, Physical>) {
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
                self.output_control
                    .secondary_scale(scale, right.current_scale().fractional_scale())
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
        !self.output_control.is_remote() && self.space.outputs().nth(1) == Some(output)
    }

    pub(crate) fn configure_virtual_output(
        &mut self,
        name: &str,
        scale: f64,
        rotation: Option<u64>,
    ) -> Option<u64> {
        if self.output_control.is_remote() {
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
        if !self.output_control.is_remote() {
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
        let remote = self.output_control.is_remote();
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
            .window_store
            .unmapped_positions()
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
            .window_store
            .unmapped_positions_mut()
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
    model: &str,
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
            model: model.into(),
        },
    );
    update_mode(&output, size, scale, x, transform);
    let global = output.create_global::<Luma>(display);
    (output, global)
}

/// A session selects its initial topology once, before the target is created.
pub(crate) struct InitialOutputs {
    pub saved_size: Option<Size<i32, Physical>>,
    pub dual_output: bool,
    primary_scale: f64,
    secondary_connected: bool,
    secondary_scale: f64,
    rotation: Transform,
}

impl InitialOutputs {
    pub fn load(state: &mut Luma) -> Result<Self, Box<dyn std::error::Error>> {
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
        let mut saved_mode = None;
        if state.remote_input.enabled() {
            state.output_control = OutputControl::Remote { secondary_scale };
        } else {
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

        Ok(Self {
            saved_size,
            dual_output,
            primary_scale,
            secondary_connected,
            secondary_scale: secondary_scale.unwrap_or(saved_secondary_scale),
            rotation,
        })
    }
    pub fn map(self, state: &mut Luma, size: Size<i32, Physical>, model: &str) {
        let display_handle = state.display_handle.clone();
        let Self {
            primary_scale,
            dual_output,
            secondary_connected,
            secondary_scale,
            rotation,
            ..
        } = self;
        let split = if secondary_connected {
            size.w / 2
        } else {
            size.w
        };
        let primary_size = (split, size.h).into();
        let (primary, _) = create_output(
            &display_handle,
            model,
            "winit",
            primary_size,
            primary_scale,
            0,
            Transform::Normal,
        );
        state.space.map_output(&primary, (0, 0));
        if dual_output {
            let scale = secondary_scale;
            let global = secondary_connected.then(|| {
                let seam = virtual_output_seam(primary_size, primary_scale);
                let (output, global) = create_output(
                    &display_handle,
                    model,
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
    }
}
impl Luma {
    /// Do not confirm a mode until every presented window has completed its layout.
    pub(crate) fn output_frame_presented(&mut self, presented: &[Window]) {
        let applied_serial = self.output_applied_serial;
        let pending_output_frame = self.output_presented_serial != applied_serial;
        let pending_preview = self.output_preview.as_mut().filter(|preview| {
            preview.serial == applied_serial && preview.frame != PreviewFrame::Presented
        });
        if (pending_output_frame || pending_preview.is_some())
            && presented.iter().all(|window| {
                self.window_layouts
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
                self.output_presented_serial = applied_serial;
                let mode = self.current_display_mode();
                self.display_profile.presented(applied_serial, mode);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::OutputControl;

    #[test]
    fn secondary_density_follows_the_session_policy_across_reconnects() {
        let local = OutputControl::Local;
        let follow = OutputControl::Remote {
            secondary_scale: None,
        };
        let fixed = OutputControl::Remote {
            secondary_scale: Some(1.25),
        };
        assert!(!local.is_remote() && follow.is_remote() && fixed.is_remote());
        for primary in [1.0, 2.0, 1.5] {
            assert_eq!(local.secondary_scale(primary, 1.5), 1.5);
            assert_eq!(follow.secondary_scale(primary, 1.5), primary);
            assert_eq!(fixed.secondary_scale(primary, 1.5), 1.25);
        }
    }
}
