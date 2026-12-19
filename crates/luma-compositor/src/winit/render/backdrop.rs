use smithay::{
    backend::renderer::{
        element::{Element, RenderElement},
        gles::{
            element::TextureShaderElement, GlesError, GlesTexProgram, Uniform, UniformName,
            UniformType,
        },
        Frame, Renderer,
    },
    utils::Logical,
};
use std::collections::HashMap;

use super::*;
use crate::frame_trace::BackdropFilters;

const BLUR_RADIUS: f64 = 12.0;
const MAX_APPLICATION_SAMPLE_PIXELS: i64 = 512 * 1024;

#[derive(Clone, Copy)]
pub(super) enum BackdropKind {
    MenuBar,
    Dock,
    Popup,
    Application(usize),
}

impl BackdropKind {
    const SHELL_SLOTS: usize = 3;
    pub(super) const COUNT: usize = Self::SHELL_SLOTS + 2;

    pub(super) fn index(self) -> usize {
        match self {
            Self::MenuBar => 0,
            Self::Dock => 1,
            Self::Popup => 2,
            Self::Application(slot) => slot + Self::SHELL_SLOTS,
        }
    }

    pub(super) fn next_application(used: &[bool; Self::COUNT]) -> Option<Self> {
        used[Self::SHELL_SLOTS..]
            .iter()
            .position(|used| !used)
            .map(Self::Application)
    }
}

pub(super) struct BackdropShape {
    pub(super) kind: BackdropKind,
    pub(super) bounds: Rectangle<i32, Physical>,
    pub(super) corner_radius: u32,
    pub(super) clips: Vec<Rectangle<i32, Physical>>,
}

#[derive(Clone, Copy, PartialEq)]
struct FilterShape {
    bounds: Rectangle<i32, Physical>,
    radius: f32,
    corner_radius: f32,
    menu_bar: bool,
}

struct FilteredBackdrop {
    texture: GlesTexture,
    ready: Option<TextureBuffer<GlesTexture>>,
}

struct BackdropTarget {
    source: OffscreenTarget,
    filtered: Option<FilteredBackdrop>,
    shape: Option<FilterShape>,
    used: bool,
}

#[derive(Default)]
pub(super) struct Backdrop {
    program: Option<GlesTexProgram>,
    targets: HashMap<(Output, usize), BackdropTarget>,
    passes: BackdropFilters,
    unavailable: bool,
}

impl Backdrop {
    pub(super) fn available(&self) -> bool {
        !self.unavailable
    }

    pub(super) fn finish_frame(&mut self) -> Option<BackdropFilters> {
        self.targets
            .retain(|_, target| std::mem::take(&mut target.used));
        let passes = std::mem::take(&mut self.passes);
        (passes.refreshed + passes.reused + passes.direct_layers > 0).then_some(passes)
    }

    pub(super) fn layer(
        &mut self,
        renderer: &mut GlesRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        (output, region): (&Output, Rectangle<i32, Physical>),
        shape: &BackdropShape,
        scale: f64,
    ) -> Option<Vec<CropRenderElement<DesktopElement>>> {
        if self.unavailable {
            return None;
        }
        let visible = shape.bounds.intersection(region)?;
        let radius = (BLUR_RADIUS * scale).ceil() as i32;
        let margin = Point::from((radius, radius));
        let expanded = Rectangle::new(visible.loc - margin, visible.size + margin.to_size() * 2);
        let sample = expanded.intersection(region)?;
        if matches!(shape.kind, BackdropKind::Application(_))
            && i64::from(sample.size.w) * i64::from(sample.size.h) > MAX_APPLICATION_SAMPLE_PIXELS
        {
            return None;
        }
        match self.compose(renderer, above, below, (output, sample), shape, scale) {
            Ok(layers) => Some(layers),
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
        (output, sample): (&Output, Rectangle<i32, Physical>),
        shape: &BackdropShape,
        scale: f64,
    ) -> Result<Vec<CropRenderElement<DesktopElement>>, String> {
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
                            UniformName::new("menu_bar", UniformType::_1f),
                        ],
                    )
                    .map_err(|error| error.to_string())?,
            );
        }
        let size = sample.size;
        let key = (output.clone(), shape.kind.index());
        if self.targets.get(&key).is_none_or(|target| {
            // Layers already built for this frame still reference the old texture.
            target.used || target.source.size != size
        }) {
            let dimensions = (size.w, size.h).into();
            let source = OffscreenTarget {
                size,
                texture: renderer
                    .create_buffer(Fourcc::Abgr8888, dimensions)
                    .map_err(|error| error.to_string())?,
                tracker: OutputDamageTracker::new(size, 1.0, Transform::Normal),
            };
            let filtered = match renderer.create_buffer(Fourcc::Abgr8888, dimensions) {
                Ok(texture) => Some(FilteredBackdrop {
                    texture,
                    ready: None,
                }),
                Err(error) => {
                    tracing::debug!(%error, "Backdrop cache allocation failed, drawing directly");
                    None
                }
            };
            self.targets.insert(
                key.clone(),
                BackdropTarget {
                    source,
                    filtered,
                    shape: None,
                    used: false,
                },
            );
        }
        let target = self.targets.get_mut(&key).unwrap();
        target.used = true;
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
        let changed = {
            let mut framebuffer = renderer
                .bind(&mut target.source.texture)
                .map_err(|error| error.to_string())?;
            target
                .source
                .tracker
                .render_output(renderer, &mut framebuffer, 1, &scene, CLEAR)
                .map_err(|error| error.to_string())?
                .damage
                .is_some()
        };
        let filter = FilterShape {
            bounds,
            radius: (BLUR_RADIUS * scale).ceil() as f32,
            corner_radius: (shape.corner_radius as f64 * scale) as f32,
            menu_bar: matches!(shape.kind, BackdropKind::MenuBar),
        };
        let program = self.program.as_ref().unwrap();
        let changed = changed || target.shape.replace(filter) != Some(filter);
        if let Some(cache) = target.filtered.as_mut() {
            if changed {
                // Changed scenes use the original direct draw. An animating
                // backdrop does not pay for writing and reading a cache.
                cache.ready = None;
            } else if cache.ready.is_none() {
                match cache.refresh(renderer, &target.source, program, filter) {
                    Ok(()) => self.passes.refreshed += 1,
                    Err(error) => {
                        tracing::debug!(%error, "Backdrop cache refresh failed, drawing directly");
                        target.filtered = None;
                    }
                }
            } else {
                self.passes.reused += 1;
            }
        }
        let clips = if shape.clips.is_empty() {
            std::slice::from_ref(&shape.bounds)
        } else {
            &shape.clips
        };
        if let Some(texture) = target
            .filtered
            .as_ref()
            .and_then(|cache| cache.ready.as_ref())
        {
            return Ok(clips
                .iter()
                .filter_map(|clip| {
                    let clip = clip.intersection(sample)?;
                    let layer = TextureRenderElement::from_texture_buffer(
                        sample.loc.to_f64(),
                        texture,
                        None,
                        None,
                        None,
                        Kind::Unspecified,
                    );
                    CropRenderElement::from_element(DesktopElement::Output(layer), 1.0, clip)
                })
                .collect());
        }
        self.passes.direct_layers += 1;
        Ok(clips
            .iter()
            .filter_map(|clip| {
                let clip = clip.intersection(sample)?;
                let layer = filter.element(renderer, &target.source, program, shape.bounds.loc);
                CropRenderElement::from_element(DesktopElement::Material(layer), 1.0, clip)
            })
            .collect())
    }
}

impl FilterShape {
    fn element(
        self,
        renderer: &GlesRenderer,
        source: &OffscreenTarget,
        program: &GlesTexProgram,
        location: Point<i32, Physical>,
    ) -> TextureShaderElement {
        let texture = TextureBuffer::from_texture(
            renderer,
            source.texture.clone(),
            1,
            Transform::Normal,
            None,
        );
        let tex_size = [source.size.w as f32, source.size.h as f32];
        let half = [
            self.bounds.size.w as f32 / 2.0,
            self.bounds.size.h as f32 / 2.0,
        ];
        let shape_uniform = [
            self.bounds.loc.x as f32 + half[0],
            self.bounds.loc.y as f32 + half[1],
            half[0],
            half[1],
        ];
        let size: Size<i32, Logical> = self.bounds.size.to_logical(1);
        let src = Rectangle::new(self.bounds.loc.to_logical(1).to_f64(), size.to_f64());
        let step = self.radius / 2.0;
        TextureShaderElement::new(
            TextureRenderElement::from_texture_buffer(
                location.to_f64(),
                &texture,
                None,
                Some(src),
                Some(size),
                Kind::Unspecified,
            ),
            program.clone(),
            vec![
                Uniform::new("sample_step", [step / tex_size[0], step / tex_size[1]]),
                Uniform::new("texture_size", tex_size),
                Uniform::new("shape", shape_uniform),
                Uniform::new("corner_radius", self.corner_radius),
                Uniform::new("menu_bar", if self.menu_bar { 1.0f32 } else { 0.0 }),
            ],
        )
    }
}

impl FilteredBackdrop {
    fn refresh(
        &mut self,
        renderer: &mut GlesRenderer,
        source: &OffscreenTarget,
        program: &GlesTexProgram,
        filter: FilterShape,
    ) -> Result<(), GlesError> {
        let layer = filter.element(renderer, source, program, filter.bounds.loc);
        let mut target = renderer.bind(&mut self.texture)?;
        let mut frame = renderer.render(&mut target, source.size, Transform::Normal)?;
        let area = Rectangle::from_size(source.size)
            .intersection(filter.bounds)
            .expect("material has a visible intersection with the sample");
        frame.clear([0.0; 4].into(), &[area])?;
        let damage = Rectangle::new(area.loc - filter.bounds.loc, area.size);
        layer.draw(&mut frame, layer.src(), filter.bounds, &[damage], &[])?;
        let _ = frame.finish()?;
        drop(target);
        // A new element ID invalidates downstream retained output pixels.
        self.ready = Some(TextureBuffer::from_texture(
            renderer,
            self.texture.clone(),
            1,
            Transform::Normal,
            None,
        ));
        Ok(())
    }
}
