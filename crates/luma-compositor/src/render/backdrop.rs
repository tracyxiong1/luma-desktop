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
const BASE_APPLICATION_PIXELS: i64 = 512 * 1024;

fn application_budget(scale: f64, split: bool) -> i64 {
    // Allow for a second padded band on dense outputs. Keep single surfaces
    // at the original limit and cap the extra pair of RGBA textures at 2 MiB.
    let extra = if split {
        (scale - 1.5).clamp(0.0, 0.5)
    } else {
        0.0
    };
    BASE_APPLICATION_PIXELS + (extra * BASE_APPLICATION_PIXELS as f64) as i64
}

#[derive(Clone, Copy)]
pub(super) enum BackdropKind {
    MenuBar,
    Dock,
    Popup,
    Grid,
    Submenu,
    Application(usize),
}

impl BackdropKind {
    const SHELL_SLOTS: usize = 4;
    pub(super) const COUNT: usize = Self::SHELL_SLOTS + 2;

    pub(super) fn popup(grid: bool) -> Self {
        if grid {
            Self::Grid
        } else {
            Self::Popup
        }
    }

    pub(super) fn index(self) -> usize {
        match self {
            Self::MenuBar => 0,
            Self::Dock => 1,
            Self::Popup | Self::Grid => 2,
            Self::Submenu => 3,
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
    grid: bool,
    menu_bar: bool,
    application: bool,
    dock_scale: f32,
}

struct FilteredBackdrop {
    texture: GlesTexture,
    ready: Option<TextureRenderBuffer<GlesTexture>>,
}

type Pixels = Rectangle<i32, Physical>;

// backdrop_blur.frag integrates the preview grid vertically. Only the rounded
// mask depends on the destination row. Keep the two caps at native resolution
// and repeat one interior row without changing the 25 taps or their weights.
#[derive(Clone, Copy)]
struct GridBands {
    top: Pixels,
    middle: Pixels,
    bottom: Pixels,
}

impl GridBands {
    fn draws(self) -> [(Pixels, Pixels); 3] {
        let mut row = self.middle;
        row.size.h = 1;
        [
            (self.top, self.top),
            (row, self.middle),
            (self.bottom, self.bottom),
        ]
    }

    fn damage(self) -> [Pixels; 2] {
        let mut top = self.top;
        // Bilinear sampling of the stretched row reads both neighbours.
        top.size.h += 2;
        [top, self.bottom]
    }
}

// The output tracker only advances its commit history when it draws. A
// scrolling client can exhaust that history without touching this crop.
// Remember the last observed commits separately for each ordered strip.
struct StripElement {
    id: Id,
    src: Rectangle<f64, smithay::utils::Buffer>,
    geometry: Rectangle<i32, Physical>,
    transform: Transform,
    alpha: f32,
    commit: CommitCounter,
}

impl StripElement {
    fn observe(element: &impl Element) -> Self {
        Self {
            id: element.id().clone(),
            src: element.src(),
            geometry: element.geometry(1.0.into()),
            transform: element.transform(),
            alpha: element.alpha(),
            commit: element.current_commit(),
        }
    }

    fn unchanged(&self, element: &impl Element) -> bool {
        self.id == *element.id()
            && self.src == element.src()
            && self.geometry == element.geometry(1.0.into())
            && self.transform == element.transform()
            && self.alpha == element.alpha()
            && element
                .damage_since(1.0.into(), Some(self.commit))
                .is_empty()
    }
}

fn strip_unchanged(previous: &mut Vec<StripElement>, scene: &[impl Element]) -> bool {
    if !scene.is_empty()
        && previous.len() == scene.len()
        && previous
            .iter()
            .zip(scene)
            .all(|(old, element)| old.unchanged(element))
    {
        for (old, element) in previous.iter_mut().zip(scene) {
            old.commit = element.current_commit();
        }
        true
    } else {
        previous.clear();
        previous.extend(scene.iter().map(StripElement::observe));
        false
    }
}

struct BackdropTarget {
    observed: Vec<StripElement>,
    source: OffscreenTarget,
    filtered: Option<FilteredBackdrop>,
    shape: Option<FilterShape>,
    used: bool,
}

#[derive(Default)]
pub(super) struct Backdrop {
    program: Option<GlesTexProgram>,
    targets: HashMap<(Output, usize, usize), BackdropTarget>,
    passes: BackdropFilters,
    unavailable: bool,
}

fn sample_bounds(
    shape: &BackdropShape,
    region: Rectangle<i32, Physical>,
    radius: i32,
) -> Option<Rectangle<i32, Physical>> {
    let visible = shape.bounds.intersection(region)?;
    let margin = Point::from((radius, radius));
    Rectangle::new(visible.loc - margin, visible.size + margin.to_size() * 2).intersection(region)
}

// Shrink the filter and its texture padding together. Both bands must use the
// same kernel at the join, and neither may allocate before the pair fits.
fn fit_application_radius(
    shapes: &[BackdropShape],
    region: Rectangle<i32, Physical>,
    radius: i32,
    scale: f64,
) -> Option<i32> {
    let split = shapes.len() == 2;
    let budget = application_budget(scale, split);
    let fits = |r| {
        let mut remaining = budget;
        for part in shapes {
            let Some(sample) = sample_bounds(part, region, r) else {
                return false;
            };
            remaining -= i64::from(sample.size.w) * i64::from(sample.size.h);
            if remaining < 0 {
                return false;
            }
        }
        true
    };
    if fits(radius) {
        return Some(radius);
    }
    // Keep at least half the normal blur. Larger surfaces still fall back
    // to client translucency rather than revealing unfiltered fine detail.
    let mut low = (radius + 1) / 2;
    if !split || !fits(low) {
        return None;
    }
    let mut high = radius;
    while high - low > 1 {
        let mid = (low + high) / 2;
        if fits(mid) {
            low = mid;
        } else {
            high = mid;
        }
    }
    Some(low)
}

fn application_bands(shape: &BackdropShape, radius: i32) -> Option<Vec<BackdropShape>> {
    if !matches!(shape.kind, BackdropKind::Application(_)) || shape.clips.len() < 2 {
        return None;
    }
    let mut clips = shape.clips.clone();
    clips.sort_unstable_by_key(|r| r.loc.y);
    // A full-height sidebar touches the title bar. Splitting at their
    // shared edge avoids sampling the opaque document between the two.
    // Include the filter margins so a plain rectangle stays a single pass.
    let cost = |rect: Rectangle<i32, Physical>| {
        (i64::from(rect.size.w) + 2 * i64::from(radius))
            * (i64::from(rect.size.h) + 2 * i64::from(radius))
    };
    let mut suffix = clips.clone();
    for i in (0..clips.len() - 1).rev() {
        suffix[i] = clips[i].merge(suffix[i + 1]);
    }
    let mut best = cost(shape.bounds);
    let mut upper = clips[0];
    let mut split = 0;
    for i in 1..clips.len() {
        if upper.loc.y + upper.size.h <= clips[i].loc.y {
            let samples = cost(upper) + cost(suffix[i]);
            if samples < best {
                best = samples;
                split = i;
            }
        }
        upper = upper.merge(clips[i]);
    }
    if split == 0 {
        return None;
    }
    let lower = clips.split_off(split);
    let band = |clips: Vec<Rectangle<i32, Physical>>| BackdropShape {
        kind: shape.kind,
        bounds: clips.iter().copied().reduce(Rectangle::merge).unwrap(),
        clips,
        corner_radius: 0,
    };
    Some(vec![band(clips), band(lower)])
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
        renderer: &mut SceneRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        (output, region): (&Output, Rectangle<i32, Physical>),
        shape: &BackdropShape,
        scale: f64,
    ) -> Option<Vec<CropRenderElement<DesktopElement>>> {
        if self.unavailable {
            return None;
        }
        // A title bar and a sidebar can enclose a large opaque document.
        // Sample the two bands separately, sharing the original per-window
        // pixel budget and application slot, but never the same texture.
        let radius = (BLUR_RADIUS * scale).ceil() as i32;
        let bands = application_bands(shape, radius);
        let shapes = bands
            .as_deref()
            .unwrap_or_else(|| std::slice::from_ref(shape));
        let radius = if matches!(shape.kind, BackdropKind::Application(_)) {
            fit_application_radius(shapes, region, radius, scale)?
        } else {
            radius
        };
        let mut layers = Vec::new();
        for (band, shape) in shapes.iter().enumerate() {
            let sample = sample_bounds(shape, region, radius)?;
            match self.compose(
                renderer,
                above,
                below,
                (output, sample, band, radius),
                shape,
                scale,
            ) {
                Ok(part) => layers.extend(part),
                Err(error) => {
                    self.unavailable = true;
                    tracing::warn!(%error, "Backdrop sampling unavailable, using translucency");
                    return None;
                }
            }
        }
        Some(layers)
    }

    fn compose(
        &mut self,
        renderer: &mut SceneRenderer,
        above: &[CropRenderElement<DesktopElement>],
        below: &[CropRenderElement<DesktopElement>],
        (output, sample, band, radius): (&Output, Rectangle<i32, Physical>, usize, i32),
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
                            UniformName::new("application", UniformType::_1f),
                            UniformName::new("grid", UniformType::_1f),
                            UniformName::new("menu_bar", UniformType::_1f),
                            UniformName::new("dock_scale", UniformType::_1f),
                        ],
                    )
                    .map_err(|error| error.to_string())?,
            );
        }
        let size = sample.size;
        let key = (output.clone(), shape.kind.index(), band);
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
                    observed: Vec::new(),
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
        let bar = matches!(shape.kind, BackdropKind::Dock | BackdropKind::MenuBar);
        let damage = if bar && strip_unchanged(&mut target.observed, &scene) {
            None
        } else {
            let mut framebuffer = renderer
                .bind(&mut target.source.texture)
                .map_err(|error| error.to_string())?;
            target
                .source
                .tracker
                .render_output(renderer, &mut framebuffer, 1, &scene, CLEAR)
                .map_err(|error| error.to_string())?
                .damage
                .and_then(|rects| rects.iter().copied().reduce(|a, b| a.merge(b)))
        };
        let filter = FilterShape {
            bounds,
            radius: radius as f32,
            corner_radius: (shape.corner_radius as f64 * scale) as f32,
            application: matches!(shape.kind, BackdropKind::Application(_)),
            grid: matches!(shape.kind, BackdropKind::Grid),
            menu_bar: matches!(shape.kind, BackdropKind::MenuBar),
            dock_scale: if matches!(shape.kind, BackdropKind::Dock) {
                scale as f32
            } else {
                0.0
            },
        };
        let program = self.program.as_ref().unwrap();
        // Record geometry even when source damage already invalidated the cache.
        let shape_changed = target.shape.replace(filter) != Some(filter);
        // Keep the source texture and its tracker current, including padding
        // needed when a different material takes this slot.
        let damage = damage.filter(|rect| filter.samples_damage(*rect, strip));
        let changed = damage.is_some() || shape_changed;
        let grid = filter.grid_bands(strip);
        if let Some(cache) = target.filtered.as_mut() {
            // A short-lived change behind a stationary bar should invalidate
            // the output once. Switching to direct drawing and back assigns
            // two successive element IDs, damaging the whole bar twice.
            let refresh_bar = changed && !shape_changed && cache.ready.is_some() && bar;
            // A clock tick can touch just the padding above a glass title bar.
            // Keep the existing pixels beyond the kernel's reach.
            let patch = damage
                .filter(|_| filter.application && !shape_changed && cache.ready.is_some())
                .and_then(|rect| filter.patch(rect, strip));
            // Even a single frame benefits from filtering the grid only once
            // per column outside its corners.
            if changed && grid.is_none() && !refresh_bar && patch.is_none() {
                cache.ready = None;
            } else if changed || cache.ready.is_none() {
                match cache.refresh(renderer, &target.source, program, filter, patch, grid) {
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
            let normal = [(strip, strip)];
            let bands = grid.map(GridBands::draws);
            let draws = bands
                .as_ref()
                .map_or(normal.as_slice(), |parts| parts.as_slice());
            return Ok(draws
                .iter()
                .flat_map(|&(src, dst)| clips.iter().map(move |clip| (src, dst, clip)))
                .filter_map(|(src, dst, clip)| {
                    let location = sample.loc + dst.loc;
                    let clip = clip.intersection(Rectangle::new(location, dst.size))?;
                    let layer = TextureRenderElement::from_texture_render_buffer(
                        location.to_f64(),
                        texture,
                        None,
                        Some(src.to_logical(1).to_f64()),
                        Some(dst.size.to_logical(1)),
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
    fn grid_bands(self, strip: Pixels) -> Option<GridBands> {
        if !self.grid || self.bounds.intersection(strip) != Some(self.bounds) {
            return None;
        }
        // Keep the antialiased edge and the first flat row in each cap.
        let cap = self.corner_radius.ceil() as i32 + 2;
        let height = self.bounds.size.h;
        if height <= 2 * cap + 2 {
            return None;
        }
        let band = |offset, rows| {
            Rectangle::new(
                (self.bounds.loc.x, self.bounds.loc.y + offset).into(),
                (self.bounds.size.w, rows).into(),
            )
        };
        Some(GridBands {
            top: band(0, cap),
            middle: band(cap, height - 2 * cap),
            bottom: band(height - cap, cap),
        })
    }

    fn samples_damage(
        self,
        damage: Rectangle<i32, Physical>,
        strip: Rectangle<i32, Physical>,
    ) -> bool {
        if !self.grid {
            return true;
        }
        // backdrop_blur.frag projects grid taps vertically about the centre
        // at most 2 * 0.46 half-heights away. No tap reaches the vertical
        // padding. Leave one texel for bilinear filtering and use only the
        // smaller margin so clipping and either texture orientation are safe.
        // The horizontal blur still needs its entire padding.
        let top = self.bounds.loc.y - strip.loc.y;
        let bottom = strip.size.h - top - self.bounds.size.h;
        let margin = top.min(bottom) - 1;
        margin <= 0
            || (damage.loc.y < strip.loc.y + strip.size.h - margin
                && damage.loc.y + damage.size.h > strip.loc.y + margin)
    }

    fn patch(
        self,
        damage: Rectangle<i32, Physical>,
        strip: Rectangle<i32, Physical>,
    ) -> Option<Rectangle<i32, Physical>> {
        let visible = self.bounds.intersection(strip)?;
        // Include one extra pixel for bilinear texture sampling.
        let pad = self.radius.ceil() as i32 + 1;
        let margin = Point::from((pad, pad));
        let expanded = Rectangle::new(damage.loc - margin, damage.size + margin.to_size() * 2);
        expanded
            .intersection(visible)
            .filter(|area| *area != visible)
    }

    fn element(
        self,
        renderer: &SceneRenderer,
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
                Uniform::new("dock_scale", self.dock_scale),
                Uniform::new("shape", shape_uniform),
                Uniform::new("corner_radius", self.corner_radius),
                Uniform::new("application", if self.application { 1.0f32 } else { 0.0 }),
                Uniform::new("grid", if self.grid { 1.0f32 } else { 0.0 }),
                Uniform::new("menu_bar", if self.menu_bar { 1.0f32 } else { 0.0 }),
            ],
        )
    }
}

impl FilteredBackdrop {
    fn refresh(
        &mut self,
        renderer: &mut SceneRenderer,
        source: &OffscreenTarget,
        program: &GlesTexProgram,
        filter: FilterShape,
        patch: Option<Rectangle<i32, Physical>>,
        grid: Option<GridBands>,
    ) -> Result<(), GlesError> {
        let layer = filter.element(renderer, source, program, filter.bounds.loc);
        let mut target = renderer.bind(&mut self.texture)?;
        let mut frame = renderer.render(&mut target, source.size, Transform::Normal)?;
        let area = patch
            .or_else(|| Rectangle::from_size(source.size).intersection(filter.bounds))
            .expect("material has a visible intersection with the sample");
        let mut regions = grid.map(GridBands::damage);
        let mut single = [area];
        let damage = regions
            .as_mut()
            .map_or(single.as_mut_slice(), |parts| parts.as_mut_slice());
        frame.clear([0.0; 4].into(), damage)?;
        for region in damage.iter_mut() {
            region.loc -= filter.bounds.loc;
        }
        RenderElement::<SceneRenderer>::draw(
            &layer,
            &mut frame,
            layer.src(),
            filter.bounds,
            damage,
            &[],
        )?;
        let _ = frame.finish()?;
        drop(target);
        // The retained output can keep the rest of the glass when only
        // part of this texture changed. A grid row covers the full middle
        // band, so report the complete visible area for that refresh.
        let buffer = self.ready.get_or_insert_with(|| {
            TextureRenderBuffer::from_texture(
                renderer,
                self.texture.clone(),
                1,
                Transform::Normal,
                None,
            )
        });
        buffer.render().draw(|_| {
            Ok::<_, GlesError>(vec![Rectangle::new(
                (area.loc.x, area.loc.y).into(),
                (area.size.w, area.size.h).into(),
            )])
        })?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn preview_grid() -> FilterShape {
        FilterShape {
            bounds: Rectangle::new((24, 24).into(), (960, 968).into()),
            radius: 24.0,
            corner_radius: 48.0,
            grid: true,
            menu_bar: false,
            application: false,
            dock_scale: 0.0,
        }
    }

    #[test]
    fn grid_preserves_both_corners_and_fills_each_row_once() {
        let mut grid = preview_grid();
        let strip = Rectangle::from_size((1008, 1016).into());
        for (height, radius) in [(968, 48.0), (367, 35.5), (184, 24.0)] {
            grid.bounds.size.h = height;
            grid.corner_radius = radius;
            let bands = grid.grid_bands(strip).unwrap();
            let [(top, first), (row, middle), (bottom, last)] = bands.draws();
            assert_eq!(top, first);
            assert_eq!(bottom, last);
            assert!(top.size.h as f32 > radius && bottom.size.h as f32 > radius);
            assert_eq!(row.size.h, 1);
            assert_eq!(row.loc, middle.loc);
            let mut y = grid.bounds.loc.y;
            for part in [first, middle, last] {
                assert_eq!(part.loc, (grid.bounds.loc.x, y).into());
                assert_eq!(part.size.w, grid.bounds.size.w);
                y += part.size.h;
            }
            assert_eq!(y, grid.bounds.loc.y + height);
            let [upper, lower] = bands.damage();
            assert_eq!(lower, last);
            assert_eq!(upper.loc, first.loc);
            assert!(upper.size.h + lower.size.h < height);
            for offset in -1..=1 {
                let sample = Rectangle::new((row.loc.x, row.loc.y + offset).into(), row.size);
                assert_eq!(upper.intersection(sample), Some(sample));
            }
        }
    }

    #[test]
    fn grid_never_repeats_rows_of_other_materials_or_clipped_corners() {
        let grid = preview_grid();
        let strip = Rectangle::from_size((1008, 1016).into());
        let popup = FilterShape {
            grid: false,
            ..grid
        };
        assert!(popup.grid_bands(strip).is_none());
        assert!(grid
            .grid_bands(Rectangle::from_size((1008, 991).into()))
            .is_none());
        let mut small = grid;
        small.bounds.size.h = 102;
        assert!(small.grid_bands(strip).is_none());
    }

    #[test]
    fn grid_ignores_only_unsampled_vertical_padding() {
        let strip = Rectangle::from_size((400, 340).into());
        let mut grid = FilterShape {
            bounds: Rectangle::new((20, 20).into(), (360, 300).into()),
            radius: 20.0,
            corner_radius: 10.0,
            grid: true,
            menu_bar: false,
            application: false,
            dock_scale: 0.0,
        };
        let band = |y, h| Rectangle::new((0, y).into(), (400, h).into());
        assert!(!grid.samples_damage(band(0, 19), strip));
        assert!(!grid.samples_damage(band(321, 19), strip));
        assert!(grid.samples_damage(band(0, 20), strip));
        assert!(grid.samples_damage(band(320, 20), strip));
        assert!(grid.samples_damage(Rectangle::new((0, 100).into(), (1, 1).into()), strip));
        assert!(grid.samples_damage(strip, strip));

        grid.bounds.loc.y = -10;
        assert!(grid.samples_damage(band(321, 19), strip));
        grid.bounds.loc.y = 20;
        grid.grid = false;
        assert!(grid.samples_damage(band(321, 19), strip));
    }

    #[test]
    fn title_bar_patch_covers_filter_taps_and_clips_to_visible_glass() {
        let filter = FilterShape {
            bounds: Rectangle::new((-10, 12).into(), (710, 44).into()),
            radius: 12.0,
            corner_radius: 0.0,
            grid: false,
            menu_bar: false,
            application: true,
            dock_scale: 0.0,
        };
        let strip = Rectangle::from_size((700, 68).into());
        let clock = Rectangle::new((640, 0).into(), (60, 12).into());
        assert_eq!(
            filter.patch(clock, strip),
            Some(Rectangle::new((627, 12).into(), (73, 13).into()))
        );
        assert_eq!(filter.patch(strip, strip), None);
    }

    #[test]
    fn strip_follows_outside_commits_but_does_not_miss_visible_damage() {
        use smithay::backend::renderer::utils::{DamageBag, DamageSet};
        use smithay::utils::{Buffer, Scale};

        struct Page(Id, DamageBag<i32, Physical>);
        impl Element for Page {
            fn id(&self) -> &Id {
                &self.0
            }
            fn current_commit(&self) -> CommitCounter {
                self.1.current_commit()
            }
            fn src(&self) -> Rectangle<f64, Buffer> {
                Rectangle::from_size((640.0, 480.0).into())
            }
            fn geometry(&self, _: Scale<f64>) -> Rectangle<i32, Physical> {
                Rectangle::from_size((640, 480).into())
            }
            fn damage_since(
                &self,
                scale: Scale<f64>,
                commit: Option<CommitCounter>,
            ) -> DamageSet<i32, Physical> {
                self.1
                    .damage_since(commit)
                    .unwrap_or_else(|| DamageSet::from_slice(&[self.geometry(scale)]))
            }
        }
        let mut page = Page(Id::new(), DamageBag::new(4));
        let mut previous = Vec::new();
        let mut reuse = |page: &Page, y| {
            let clip = Rectangle::new((0, y).into(), (640, 48).into());
            let crop = CropRenderElement::from_element(page, 1.0, clip).unwrap();
            strip_unchanged(&mut previous, &[crop])
        };
        let outside = Rectangle::new((0, 100).into(), (640, 300).into());
        assert!(!reuse(&page, 0));
        for _ in 0..16 {
            page.1.add([outside]);
            assert!(reuse(&page, 0));
        }
        page.1.add([Rectangle::new((20, 47).into(), (1, 1).into())]);
        assert!(!reuse(&page, 0));
        assert!(reuse(&page, 0));
        assert!(!reuse(&page, 1));
        for _ in 0..8 {
            page.1.add([outside]);
        }
        assert!(!reuse(&page, 1));
    }

    #[test]
    fn enlarged_split_uses_largest_fitting_kernel() {
        let region = Rectangle::from_size((2880, 1920).into());
        let part = |bounds| BackdropShape {
            kind: BackdropKind::Application(0),
            bounds,
            clips: vec![bounds],
            corner_radius: 0,
        };
        let title = part(Rectangle::new((100, 100).into(), (2200, 104).into()));
        let side = part(Rectangle::new((100, 204).into(), (340, 1296).into()));
        let bands = [title, side];
        let r = fit_application_radius(&bands, region, 24, 2.0).unwrap();
        let cost = |pad| (2200 + 2 * pad) * (104 + 2 * pad) + (340 + 2 * pad) * (1296 + 2 * pad);
        assert!(r >= 12 && cost(r) <= 786432 && cost(r + 1) > 786432);
        assert_eq!(fit_application_radius(&bands, region, 24, 1.0), None);
    }

    #[test]
    fn dense_split_budget_is_bounded() {
        assert_eq!(application_budget(1.5, true), 524_288);
        assert_eq!(application_budget(2.0, false), 524_288);
        assert_eq!(application_budget(1.75, true), 655_360);
        assert_eq!(application_budget(2.0, true), 786_432);
        assert_eq!(application_budget(4.0, true), 786_432);
    }

    #[test]
    fn title_and_sidebar_share_one_slot_without_sampling_the_document() {
        let title = Rectangle::new((0, 0).into(), (940, 44).into());
        let side = Rectangle::new((0, 88).into(), (170, 532).into());
        let shape = BackdropShape {
            kind: BackdropKind::Application(1),
            bounds: title.merge(side),
            clips: vec![side, title],
            corner_radius: 0,
        };
        let bands = application_bands(&shape, 12).unwrap();
        assert_eq!(bands.len(), 2);
        assert_eq!(bands[0].bounds, title);
        assert_eq!(bands[1].bounds, side);
        assert!(bands.iter().all(|b| b.kind.index() == shape.kind.index()));
    }

    #[test]
    fn touching_sidebar_splits_only_when_it_reduces_sampling() {
        let title = Rectangle::new((0, 0).into(), (940, 44).into());
        for width in [170, 940] {
            let side = Rectangle::new((0, 44).into(), (width, 576).into());
            let shape = BackdropShape {
                kind: BackdropKind::Application(0),
                bounds: title.merge(side),
                clips: vec![side, title],
                corner_radius: 0,
            };
            let bands = application_bands(&shape, 12);
            if width == 940 {
                assert!(bands.is_none());
            } else {
                let bands = bands.unwrap();
                assert_eq!(bands[0].bounds, title);
                assert_eq!(bands[1].bounds, side);
            }
        }
    }

    #[test]
    fn overlapping_vertical_spans_do_not_split_a_single_region() {
        let body = Rectangle::new((0, 0).into(), (20, 100).into());
        let shape = BackdropShape {
            kind: BackdropKind::Application(0),
            bounds: Rectangle::new((0, 0).into(), (80, 100).into()),
            clips: vec![
                body,
                Rectangle::new((20, 0).into(), (60, 10).into()),
                Rectangle::new((20, 90).into(), (60, 10).into()),
            ],
            corner_radius: 0,
        };
        assert!(application_bands(&shape, 12).is_none());
    }
}
