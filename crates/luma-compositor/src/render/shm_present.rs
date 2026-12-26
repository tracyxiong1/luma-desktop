use std::{error::Error, ptr::NonNull};

use rustix::{
    fs::fstat,
    mm::{mmap, munmap, MapFlags, ProtFlags},
};
use smithay::{
    backend::{
        allocator::Fourcc,
        renderer::{
            gles::{GlesRenderer, GlesTarget},
            ExportMem,
        },
    },
    reexports::winit::{
        raw_window_handle::{HasWindowHandle, RawWindowHandle},
        window::Window,
    },
    utils::{Physical, Rectangle, Size},
};
use x11rb::{
    connection::Connection,
    protocol::{
        shm::ConnectionExt as ShmConnectionExt,
        xproto::{ConnectionExt as CoreConnectionExt, CreateGCAux, ImageFormat, ImageOrder},
    },
    rust_connection::RustConnection,
};

const BUFFER_BYTES: usize = 3200 * 2400 * 4;
type Region = Rectangle<i32, Physical>;

pub(super) fn upload_regions(
    pixels: Size<i32, Physical>,
    split: Option<i32>,
    damage: &[Region],
    full: bool,
) -> [Option<Region>; 2] {
    let canvas = Rectangle::from_size(pixels);
    if full {
        return [Some(canvas), None];
    }
    let bounding = |region| {
        damage
            .iter()
            .filter_map(|rect| rect.intersection(region))
            .reduce(Rectangle::merge)
    };
    let Some(split) = split.filter(|x| (1..pixels.w).contains(x)) else {
        return [bounding(canvas), None];
    };
    let left = bounding(Rectangle::from_size((split, pixels.h).into()));
    let right = bounding(Rectangle::new(
        (split, 0).into(),
        (pixels.w - split, pixels.h).into(),
    ));
    if let (Some(left), Some(right)) = (left, right) {
        // Adjacent rectangles with equal heights can share one request.
        if left.loc.x + left.size.w == right.loc.x
            && left.loc.y == right.loc.y
            && left.size.h == right.size.h
        {
            return [Some(left.merge(right)), None];
        }
    }
    [left, right]
}

struct Upload {
    width: u16,
    height: u16,
    x: i16,
    y: i16,
    offset: u32,
}

struct Mapping(NonNull<u8>);

impl Drop for Mapping {
    fn drop(&mut self) {
        // Created with this fixed extent and still owned by this Mapping.
        let _ = unsafe { munmap(self.0.as_ptr().cast(), BUFFER_BYTES) };
    }
}

pub(crate) struct Presenter {
    connection: RustConnection,
    window: u32,
    gc: u32,
    segment: u32,
    mapping: Mapping,
}

impl Presenter {
    pub(crate) fn new(window: &Window) -> Result<Self, Box<dyn Error>> {
        let window = match window.window_handle()?.as_raw() {
            RawWindowHandle::Xlib(handle) => u32::try_from(handle.window)?,
            RawWindowHandle::Xcb(handle) => handle.window.get(),
            _ => return Err("a private X11 window is required".into()),
        };
        let (connection, screen) = x11rb::connect(None)?;
        let info = connection.get_window_attributes(window)?.reply()?;
        let geometry = connection.get_geometry(window)?.reply()?;
        let setup = connection.setup();
        let supported = setup.roots[screen]
            .allowed_depths
            .iter()
            .find(|depth| depth.depth == 24)
            .and_then(|depth| {
                depth
                    .visuals
                    .iter()
                    .find(|visual| visual.visual_id == info.visual)
            })
            .is_some_and(|visual| {
                (visual.red_mask, visual.green_mask, visual.blue_mask)
                    == (0xff0000, 0x00ff00, 0x0000ff)
            })
            && setup.pixmap_formats.iter().any(|format| {
                format.depth == 24 && format.bits_per_pixel == 32 && format.scanline_pad == 32
            });
        if geometry.root != setup.roots[screen].root
            || geometry.depth != 24
            || setup.image_byte_order != ImageOrder::LSB_FIRST
            || !supported
        {
            return Err("the private Xvfb window must use BGRX8888".into());
        }
        let gc = connection.generate_id()?;
        connection
            .create_gc(gc, window, &CreateGCAux::new().graphics_exposures(0))?
            .check()?;
        let segment = connection.generate_id()?;
        let reply = connection
            .shm_create_segment(segment, BUFFER_BYTES as u32, false)?
            .reply()?;
        if fstat(&reply.shm_fd)?.st_size < BUFFER_BYTES as i64 {
            return Err("the Xvfb SHM segment is too small".into());
        }
        // The server shares a file of the requested extent. Present waits for
        // the server to consume its request before the buffer is written again.
        let ptr = unsafe {
            mmap(
                std::ptr::null_mut(),
                BUFFER_BYTES,
                ProtFlags::READ | ProtFlags::WRITE,
                MapFlags::SHARED,
                &reply.shm_fd,
                0,
            )?
        };
        let mapping = Mapping(NonNull::new(ptr.cast()).ok_or("null shared mapping")?);
        tracing::info!("Luma private Xvfb SHM presentation active");
        Ok(Self {
            connection,
            window,
            gc,
            segment,
            mapping,
        })
    }

    pub(super) fn present(
        &mut self,
        renderer: &mut GlesRenderer,
        target: &GlesTarget<'_>,
        regions: [Option<Region>; 2],
        canvas: Size<i32, Physical>,
    ) -> Result<u64, Box<dyn Error>> {
        if regions == [None, None] {
            return Ok(0);
        }
        let mut offset = 0;
        let mut uploads = Vec::with_capacity(regions.len());
        for region in regions.into_iter().flatten() {
            let (upload, len) = self.prepare_upload(renderer, target, region, canvas, offset)?;
            uploads.push(upload);
            offset += len;
        }
        let requests = uploads
            .into_iter()
            .map(|upload| {
                self.connection.shm_put_image(
                    self.window,
                    self.gc,
                    upload.width,
                    upload.height,
                    0,
                    0,
                    upload.width,
                    upload.height,
                    upload.x,
                    upload.y,
                    24,
                    u8::from(ImageFormat::Z_PIXMAP),
                    false,
                    self.segment,
                    upload.offset,
                )
            })
            .collect::<Result<Vec<_>, _>>()?;
        // Checking the latest request first fences the entire batch. The
        // earlier checks still collect individual errors before reuse.
        for request in requests.into_iter().rev() {
            request.check()?;
        }
        Ok(offset as u64 / 4)
    }

    fn prepare_upload(
        &mut self,
        renderer: &mut GlesRenderer,
        target: &GlesTarget<'_>,
        region: Region,
        canvas: Size<i32, Physical>,
        offset: usize,
    ) -> Result<(Upload, usize), Box<dyn Error>> {
        if region.intersection(Rectangle::from_size(canvas)) != Some(region) {
            return Err("SHM readback extends beyond the retained scene".into());
        }
        let upload = Upload {
            width: u16::try_from(region.size.w)?,
            height: u16::try_from(region.size.h)?,
            x: i16::try_from(region.loc.x)?,
            y: i16::try_from(region.loc.y)?,
            offset: u32::try_from(offset)?,
        };
        let row_bytes = usize::from(upload.width) * 4;
        let len = row_bytes * usize::from(upload.height);
        if len == 0 || len > BUFFER_BYTES - offset {
            return Err("invalid shared readback extent".into());
        }
        // ReadPixels starts at the bottom of the retained GLES target.
        let image = renderer.copy_framebuffer(
            target,
            Rectangle::new(
                (region.loc.x, canvas.h - region.loc.y - region.size.h).into(),
                (region.size.w, region.size.h).into(),
            ),
            Fourcc::Argb8888,
        )?;
        let pixels = renderer.map_texture(&image)?;
        if pixels.len() != len {
            return Err("invalid renderer buffer length".into());
        }
        // Requests are sent after all copies finish. The previous batch has
        // been consumed and the new regions use disjoint mapping ranges.
        let mapped =
            unsafe { std::slice::from_raw_parts_mut(self.mapping.0.as_ptr().add(offset), len) };
        for (out, row) in mapped
            .chunks_exact_mut(row_bytes)
            .zip(pixels.chunks_exact(row_bytes).rev())
        {
            out.copy_from_slice(row);
        }
        Ok((upload, len))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_gap_between_outputs_is_not_uploaded() {
        let size = (2400, 1000).into();
        let left = Rectangle::new((60, 70).into(), (160, 40).into());
        let right = Rectangle::new((2000, 80).into(), (240, 80).into());
        let damage = [left, right];
        assert_eq!(
            upload_regions(size, Some(1200), &damage, false),
            [Some(left), Some(right)]
        );
        assert_eq!(
            upload_regions(size, None, &damage, false),
            [Some(left.merge(right)), None]
        );
    }

    #[test]
    fn consecutive_pixels_and_forced_refreshes_use_one_request() {
        let size = (2400, 1000).into();
        let across = Rectangle::new((1150, 90).into(), (110, 80).into());
        assert_eq!(
            upload_regions(size, Some(1200), &[across], false),
            [Some(across), None]
        );
        assert_eq!(upload_regions(size, Some(1200), &[], false), [None, None]);
        assert_eq!(
            upload_regions(size, Some(1200), &[], true),
            [Some(Rectangle::from_size(size)), None]
        );
    }
}
