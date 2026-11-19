use smithay::{
    backend::renderer::{
        gles::{element::TextureShaderElement, GlesTexProgram, Uniform, UniformName, UniformType},
        Texture,
    },
    utils::Logical,
};

use super::*;

const BLUR_RADIUS: f64 = 12.0;

#[derive(Clone, Copy)]
pub(super) enum BackdropKind {
    MenuBar,
    Dock,
    Popup,
}

impl BackdropKind {
    pub(super) const COUNT: usize = 3;
}

#[derive(Clone, Copy)]
pub(super) struct BackdropShape {
    pub(super) kind: BackdropKind,
    pub(super) bounds: Rectangle<i32, Physical>,
    pub(super) corner_radius: u32,
}

#[derive(Default)]
pub(super) struct Backdrop {
    program: Option<GlesTexProgram>,
    targets: [Option<OffscreenTarget>; BackdropKind::COUNT],
    unavailable: bool,
}

impl Backdrop {
    pub(super) fn retain(&mut self, used: [bool; BackdropKind::COUNT]) {
        for (target, used) in self.targets.iter_mut().zip(used) {
            if !used {
                *target = None;
            }
        }
    }

    pub(super) fn layer(
        &mut self,
        renderer: &mut GlesRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        output: Rectangle<i32, Physical>,
        shape: BackdropShape,
        scale: f64,
    ) -> Option<CropRenderElement<DesktopElement>> {
        if self.unavailable {
            return None;
        }
        let visible = shape.bounds.intersection(output)?;
        let radius = (BLUR_RADIUS * scale).ceil() as i32;
        let margin = Point::from((radius, radius));
        let expanded = Rectangle::new(visible.loc - margin, visible.size + margin.to_size() * 2);
        let sample = expanded.intersection(output)?;
        let layer = self.compose(renderer, above, below, sample, shape, scale);
        match layer {
            Ok(layer) => {
                CropRenderElement::from_element(DesktopElement::Material(layer), 1.0, visible)
            }
            Err(error) => {
                self.unavailable = true;
                tracing::warn!(%error, "Backdrop sampling unavailable, using translucency");
                None
            }
        }
    }

    fn compose(
        &mut self,
        renderer: &mut GlesRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        sample: Rectangle<i32, Physical>,
        shape: BackdropShape,
        scale: f64,
    ) -> Result<TextureShaderElement, String> {
        if self.program.is_none() {
            self.program = Some(
                renderer
                    .compile_custom_texture_shader(
                        include_str!("backdrop_blur.frag"),
                        &[
                            UniformName::new("sample_step", UniformType::_2f),
                            UniformName::new("texture_size", UniformType::_2f),
                            UniformName::new("shape", UniformType::_4f),
                            UniformName::new("corner_radius", UniformType::_1f),
                        ],
                    )
                    .map_err(|error| error.to_string())?,
            );
        }
        let slot = &mut self.targets[shape.kind as usize];
        let size = sample.size;
        if slot.as_ref().is_none_or(|target| target.size != size) {
            *slot = Some(OffscreenTarget {
                size,
                texture: renderer
                    .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
                    .map_err(|error| error.to_string())?,
                tracker: OutputDamageTracker::new(size, 1.0, Transform::Normal),
            });
        }
        let target = slot.as_mut().unwrap();
        let origin: Point<i32, Physical> = (-sample.loc.x, -sample.loc.y).into();
        let bounds = Rectangle::new(shape.bounds.loc + origin, shape.bounds.size);
        let strip = Rectangle::from_size(size);
        let adjacent = strip.subtract_rect(bounds);
        // Foreground windows contribute only outside the material's bounds,
        // where they are already visible beside it.
        let scene = above
            .iter()
            .flat_map(|element| adjacent.iter().map(move |clip| (element, *clip)))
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
        let tex_size = [
            target.texture.width() as f32,
            target.texture.height() as f32,
        ];
        let step = (BLUR_RADIUS * scale).ceil() as f32 / 2.0;
        let half = [bounds.size.w as f32 / 2.0, bounds.size.h as f32 / 2.0];
        let shape_uniform = [
            bounds.loc.x as f32 + half[0],
            bounds.loc.y as f32 + half[1],
            half[0],
            half[1],
        ];
        let surface_size: Size<i32, Logical> = bounds.size.to_logical(1);
        let src = Rectangle::new(bounds.loc.to_logical(1).to_f64(), surface_size.to_f64());
        Ok(TextureShaderElement::new(
            TextureRenderElement::from_texture_buffer(
                shape.bounds.loc.to_f64(),
                &texture,
                None,
                Some(src),
                Some(surface_size),
                Kind::Unspecified,
            ),
            self.program.clone().unwrap(),
            vec![
                Uniform::new("sample_step", [step / tex_size[0], step / tex_size[1]]),
                Uniform::new("texture_size", tex_size),
                Uniform::new("shape", shape_uniform),
                Uniform::new("corner_radius", (shape.corner_radius as f64 * scale) as f32),
            ],
        ))
    }
}
