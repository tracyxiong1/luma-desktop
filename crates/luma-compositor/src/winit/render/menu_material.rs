use smithay::{
    backend::renderer::{
        gles::{
            element::TextureShaderElement, GlesRenderer, GlesTexProgram, Uniform, UniformName,
            UniformType,
        },
        Texture,
    },
    utils::Logical,
};

use super::*;
use crate::window_layout::MENU_BAR_HEIGHT;

const RADIUS: f64 = 12.0;

#[derive(Default)]
pub(super) struct MenuMaterial {
    program: Option<GlesTexProgram>,
    target: Option<OffscreenTarget>,
    unavailable: bool,
}

impl MenuMaterial {
    pub(super) fn clear(&mut self) {
        self.target = None;
    }

    pub(super) fn layer(
        &mut self,
        renderer: &mut GlesRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        region: Rectangle<i32, Physical>,
        scale: f64,
    ) -> Option<CropRenderElement<DesktopElement>> {
        if self.unavailable {
            return None;
        }
        let bar_height = (f64::from(MENU_BAR_HEIGHT) * scale).round() as i32;
        let radius = (RADIUS * scale).ceil() as i32;
        let strip_height = region.size.h.min(bar_height + radius);
        let size = (region.size.w, strip_height).into();
        let bar = Rectangle::new(
            region.loc,
            (region.size.w, bar_height.min(strip_height)).into(),
        );
        match self.compose(renderer, above, below, bar, size, radius) {
            Ok(layer) => CropRenderElement::from_element(DesktopElement::Material(layer), 1.0, bar),
            Err(error) => {
                self.unavailable = true;
                tracing::warn!(%error, "Menu bar backdrop unavailable, using translucency");
                None
            }
        }
    }

    fn compose(
        &mut self,
        renderer: &mut GlesRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        bar: Rectangle<i32, Physical>,
        size: Size<i32, Physical>,
        radius: i32,
    ) -> Result<TextureShaderElement, String> {
        if self.program.is_none() {
            self.program = Some(
                renderer
                    .compile_custom_texture_shader(
                        include_str!("menu_blur.frag"),
                        &[UniformName::new("sample_step", UniformType::_2f)],
                    )
                    .map_err(|error| error.to_string())?,
            );
        }
        if self
            .target
            .as_ref()
            .is_none_or(|target| target.size != size)
        {
            self.target = Some(OffscreenTarget {
                size,
                texture: renderer
                    .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
                    .map_err(|error| error.to_string())?,
                tracker: OutputDamageTracker::new(size, 1.0, Transform::Normal),
            });
        }
        let target = self.target.as_mut().unwrap();
        let origin: Point<i32, Physical> = (-bar.loc.x, -bar.loc.y).into();
        let strip = Rectangle::from_size(size);
        let adjacent = Rectangle::new((0, bar.size.h).into(), (size.w, size.h - bar.size.h).into());
        // In the bar itself, only sample layers behind it. In the adjacent
        // strip the panel has no coverage, so include all visible layers in
        // their scene order. A dragged window can be raised above the bar.
        let scene = above
            .iter()
            .map(|element| (element, adjacent))
            .chain(below.iter().map(|element| (element, strip)))
            .filter_map(|(element, clip)| {
                let relocated =
                    RelocateRenderElement::from_element(element, origin, Relocate::Relative);
                CropRenderElement::from_element(relocated, 1.0, clip)
            })
            .collect::<Vec<_>>();
        {
            let mut framebuffer = renderer
                .bind(&mut target.texture)
                .map_err(|error| error.to_string())?;
            target
                .tracker
                .render_output(renderer, &mut framebuffer, 1, &scene, CLEAR)
                .map_err(|error| error.to_string())?;
        }
        let texture = TextureBuffer::from_texture(
            renderer,
            target.texture.clone(),
            1,
            Transform::Normal,
            None,
        );
        let bar_size: Size<i32, Logical> = bar.size.to_logical(1);
        let sample_step = [
            radius as f32 / (2.0 * target.texture.width() as f32),
            radius as f32 / (2.0 * target.texture.height() as f32),
        ];
        Ok(TextureShaderElement::new(
            TextureRenderElement::from_texture_buffer(
                bar.loc.to_f64(),
                &texture,
                None,
                Some(Rectangle::from_size(bar_size.to_f64())),
                Some(bar_size),
                Kind::Unspecified,
            ),
            self.program.clone().unwrap(),
            vec![Uniform::new("sample_step", sample_step)],
        ))
    }
}
