//! Keep damage from earlier surface sizes out of a new shared-memory upload.
//!
//! A surface can commit A, B, then A again before the next paint. The
//! renderer can reuse its A texture while the damage history still contains
//! rectangles from B. Validate at import, where both the actual buffer and
//! the complete damage since the last upload are available.
use smithay::{
    backend::{
        allocator::format::FormatSet,
        renderer::{
            element::{RenderElement, UnderlyingStorage},
            gles::{
                element::{PixelShaderElement, TextureShaderElement},
                GlesError, GlesFrame, GlesRenderer, GlesTarget, GlesTexture,
            },
            sync::SyncPoint,
            Bind, ContextId, DebugFlags, ImportAll, ImportMemWl, Renderer, RendererSuper,
            TextureFilter,
        },
    },
    reexports::wayland_server::{
        protocol::{wl_buffer::WlBuffer, wl_shm::Format},
        Resource,
    },
    utils::{Buffer, Physical, Rectangle, Size, Transform},
    wayland::{compositor::SurfaceData, shm::with_buffer_contents},
};
use std::{
    collections::HashMap,
    ops::{Deref, DerefMut},
    sync::Mutex,
};

#[derive(Debug)]
pub(crate) struct SceneRenderer(GlesRenderer);

// The GLES SHM cache reuses a texture by context and size. A different
// format can require different storage or opacity even at the same size.
// Mirror only the metadata of that cache, never a client buffer or texture.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct CachedShm {
    size: Size<i32, Buffer>,
    format: Format,
    stale: bool,
}

#[derive(Default)]
struct SurfaceUploads(Mutex<HashMap<ContextId<GlesTexture>, CachedShm>>);

#[derive(Debug, Eq, PartialEq)]
enum Upload {
    Normal,
    Uncached,
    Refresh,
}

impl CachedShm {
    fn plan(&self, size: Size<i32, Buffer>, format: Format) -> Upload {
        if self.size != size {
            // A resize already replaces the cached texture on import.
            Upload::Normal
        } else if self.format != format {
            Upload::Uncached
        } else if self.stale {
            // Returning to the cached format after an uncached frame,
            // today's damage no longer describes everything it missed.
            Upload::Refresh
        } else {
            Upload::Normal
        }
    }
}

fn exceeds_buffer(bounds: Rectangle<i32, Buffer>, damage: &[Rectangle<i32, Buffer>]) -> bool {
    damage.iter().any(|area| !bounds.contains_rect(*area))
}

impl ImportAll for SceneRenderer {
    fn import_buffer(
        &mut self,
        buffer: &WlBuffer,
        surface: Option<&SurfaceData>,
        damage: &[Rectangle<i32, Buffer>],
    ) -> Option<Result<GlesTexture, GlesError>> {
        // Check the kind and size in one access. Drop the pool guard before
        // asking GLES to read the pixels, just as in the normal dispatch.
        let Ok((bounds, format)) = with_buffer_contents(buffer, |_, _, data| {
            (
                Rectangle::from_size((data.width, data.height).into()),
                data.format,
            )
        }) else {
            if let Some(uploads) = surface.and_then(|s| s.data_map.get::<SurfaceUploads>()) {
                if let Some(entry) = uploads.0.lock().unwrap().get_mut(&self.context_id()) {
                    entry.stale = true;
                }
            }
            return self.0.import_buffer(buffer, surface, damage);
        };
        let id = self.context_id();
        let mut cache = surface.map(|s| {
            s.data_map
                .get_or_insert_threadsafe(SurfaceUploads::default)
                .0
                .lock()
                .unwrap()
        });
        let plan = cache
            .as_mut()
            .and_then(|entries| entries.get_mut(&id))
            .map_or(Upload::Normal, |entry| {
                let plan = entry.plan(bounds.size, format);
                // A failed import also leaves the old texture behind.
                entry.stale = true;
                plan
            });
        let upload = if exceeds_buffer(bounds, damage) {
            // Cover all current pixels even if an older damage rectangle
            // lies entirely outside the buffer.
            tracing::debug!(
                width = bounds.size.w,
                height = bounds.size.h,
                regions = damage.len(),
                buffer_id = buffer.id().protocol_id(),
                "refreshing resized SHM texture"
            );
            std::slice::from_ref(&bounds)
        } else if plan == Upload::Refresh {
            std::slice::from_ref(&bounds)
        } else {
            damage
        };
        if plan == Upload::Uncached {
            tracing::debug!(
                ?format,
                width = bounds.size.w,
                height = bounds.size.h,
                "importing alternate SHM format"
            );
            return Some(self.0.import_shm_buffer(buffer, None, upload));
        }
        let texture = self.0.import_shm_buffer(buffer, surface, upload);
        if texture.is_ok() {
            if let Some(ref mut entries) = cache {
                entries.insert(
                    id,
                    CachedShm {
                        size: bounds.size,
                        format,
                        stale: false,
                    },
                );
            }
        }
        Some(texture)
    }
}

// Both output backends retain their original GLES context, frames and caches.
impl From<GlesRenderer> for SceneRenderer {
    fn from(inner: GlesRenderer) -> Self {
        Self(inner)
    }
}

impl Deref for SceneRenderer {
    type Target = GlesRenderer;

    fn deref(&self) -> &Self::Target {
        &self.0
    }
}

impl DerefMut for SceneRenderer {
    fn deref_mut(&mut self) -> &mut Self::Target {
        &mut self.0
    }
}

impl RendererSuper for SceneRenderer {
    type Error = GlesError;
    type TextureId = GlesTexture;
    type Framebuffer<'a> = GlesTarget<'a>;
    type Frame<'a, 'b>
        = GlesFrame<'a, 'b>
    where
        'b: 'a;
}

impl Renderer for SceneRenderer {
    fn context_id(&self) -> ContextId<GlesTexture> {
        self.0.context_id()
    }

    fn downscale_filter(&mut self, filter: TextureFilter) -> Result<(), GlesError> {
        self.0.downscale_filter(filter)
    }

    fn upscale_filter(&mut self, filter: TextureFilter) -> Result<(), GlesError> {
        self.0.upscale_filter(filter)
    }

    fn set_debug_flags(&mut self, flags: DebugFlags) {
        self.0.set_debug_flags(flags);
    }

    fn debug_flags(&self) -> DebugFlags {
        self.0.debug_flags()
    }

    fn render<'a, 'b: 'a>(
        &'a mut self,
        framebuffer: &'a mut GlesTarget<'b>,
        size: Size<i32, Physical>,
        transform: Transform,
    ) -> Result<GlesFrame<'a, 'b>, GlesError> {
        self.0.render(framebuffer, size, transform)
    }

    fn wait(&mut self, sync: &SyncPoint) -> Result<(), GlesError> {
        self.0.wait(sync)
    }

    fn cleanup_texture_cache(&mut self) -> Result<(), GlesError> {
        self.0.cleanup_texture_cache()
    }
}

impl<T> Bind<T> for SceneRenderer
where
    GlesRenderer: Bind<T>,
{
    fn bind<'a>(&mut self, target: &'a mut T) -> Result<GlesTarget<'a>, GlesError> {
        self.0.bind(target)
    }

    fn supported_formats(&self) -> Option<FormatSet> {
        <GlesRenderer as Bind<T>>::supported_formats(&self.0)
    }
}

// Smithay implements these two shader elements for GlesRenderer specifically.
macro_rules! forward_shader {
    ($element:ty) => {
        impl RenderElement<SceneRenderer> for $element {
            fn draw(
                &self,
                frame: &mut GlesFrame<'_, '_>,
                src: Rectangle<f64, Buffer>,
                dst: Rectangle<i32, Physical>,
                damage: &[Rectangle<i32, Physical>],
                opaque_regions: &[Rectangle<i32, Physical>],
            ) -> Result<(), GlesError> {
                RenderElement::<GlesRenderer>::draw(self, frame, src, dst, damage, opaque_regions)
            }

            fn underlying_storage(
                &self,
                renderer: &mut SceneRenderer,
            ) -> Option<UnderlyingStorage<'_>> {
                RenderElement::<GlesRenderer>::underlying_storage(self, &mut renderer.0)
            }
        }
    };
}
forward_shader!(PixelShaderElement);
forward_shader!(TextureShaderElement);

#[cfg(test)]
mod tests {
    use super::*;
    use smithay::backend::renderer::utils::DamageBag;

    fn area(x: i32, y: i32, width: i32, height: i32) -> Rectangle<i32, Buffer> {
        Rectangle::new((x, y).into(), (width, height).into())
    }

    #[test]
    fn a_skipped_intermediate_size_can_exceed_the_current_texture() {
        let original = area(0, 0, 10, 10);
        let mut changes = DamageBag::new(4);
        changes.add([original]);
        let last_upload = changes.current_commit();
        changes.add([area(0, 0, 24, 24)]);
        changes.add([area(2, 2, 4, 4)]);
        let pending = changes.damage_since(Some(last_upload)).unwrap();
        assert!(exceeds_buffer(original, &pending));
        assert!(!exceeds_buffer(area(0, 0, 24, 24), &pending));

        let refreshed = changes.current_commit();
        changes.add([area(9, 9, 1, 1)]);
        assert!(!exceeds_buffer(
            original,
            &changes.damage_since(Some(refreshed)).unwrap()
        ));
    }

    #[test]
    fn same_size_format_changes_never_reuse_stale_pixels() {
        let size = (160, 48).into();
        for (first, second) in [
            (Format::Argb8888, Format::Xrgb8888),
            (Format::Xrgb8888, Format::Argb8888),
            (Format::Abgr8888, Format::Argb8888),
        ] {
            let mut cached = CachedShm {
                size,
                format: first,
                stale: false,
            };
            assert_eq!(cached.plan(size, first), Upload::Normal);
            assert_eq!(cached.plan(size, second), Upload::Uncached);
            cached.stale = true;
            assert_eq!(cached.plan(size, second), Upload::Uncached);
            assert_eq!(cached.plan(size, first), Upload::Refresh);
            assert_eq!(cached.plan((161, 48).into(), second), Upload::Normal);
        }
    }

    #[test]
    fn ordinary_damage_keeps_the_partial_upload_path() {
        let bounds = area(0, 0, 704, 480);
        assert!(!exceeds_buffer(bounds, &[]));
        assert!(!exceeds_buffer(bounds, &[bounds]));
        assert!(!exceeds_buffer(
            bounds,
            &[area(0, 0, 1, 1), area(700, 412, 4, 68)]
        ));
        for stale in [
            area(0, 0, 766, 128),
            area(0, 470, 15, 11),
            area(-1, 2, 2, 2),
            area(1, -2, 1, 1),
            area(800, 12, 16, 16),
            area(i32::MAX - 1, 4, 8, 8),
        ] {
            assert!(exceeds_buffer(bounds, &[area(1, 1, 1, 1), stale]));
        }
    }
}
