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

struct Mapping(NonNull<u8>);

impl Drop for Mapping {
    fn drop(&mut self) {
        // Created with this fixed extent and still owned by this Mapping.
        let _ = unsafe { munmap(self.0.as_ptr().cast(), BUFFER_BYTES) };
    }
}

pub(super) struct Presenter {
    connection: RustConnection,
    window: u32,
    gc: u32,
    segment: u32,
    mapping: Mapping,
}

impl Presenter {
    pub(super) fn new(window: &Window) -> Result<Self, Box<dyn Error>> {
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
        region: Rectangle<i32, Physical>,
        canvas: Size<i32, Physical>,
    ) -> Result<(), Box<dyn Error>> {
        if region.intersection(Rectangle::from_size(canvas)) != Some(region) {
            return Err("SHM readback extends beyond the retained scene".into());
        }
        let width = u16::try_from(region.size.w)?;
        let height = u16::try_from(region.size.h)?;
        let len = usize::from(width) * usize::from(height) * 4;
        if len == 0 || len > BUFFER_BYTES {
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
        // Only the compositor writes the mapping. The previous request was
        // consumed before this function returned.
        let mapped = unsafe { std::slice::from_raw_parts_mut(self.mapping.0.as_ptr(), len) };
        let row_bytes = usize::from(width) * 4;
        for (out, row) in mapped
            .chunks_exact_mut(row_bytes)
            .zip(pixels.chunks_exact(row_bytes).rev())
        {
            out.copy_from_slice(row);
        }
        self.connection
            .shm_put_image(
                self.window,
                self.gc,
                width,
                height,
                0,
                0,
                width,
                height,
                i16::try_from(region.loc.x)?,
                i16::try_from(region.loc.y)?,
                24,
                u8::from(ImageFormat::Z_PIXMAP),
                false,
                self.segment,
                0,
            )?
            .check()?;
        Ok(())
    }
}
