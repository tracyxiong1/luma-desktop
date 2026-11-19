use smithay::{
    backend::{
        allocator::Fourcc,
        renderer::{
            damage::OutputDamageTracker,
            element::{
                render_elements,
                solid::SolidColorRenderElement,
                surface::{render_elements_from_surface_tree, WaylandSurfaceRenderElement},
                texture::{TextureBuffer, TextureRenderElement},
                utils::{CropRenderElement, Relocate, RelocateRenderElement, RescaleRenderElement},
                AsRenderElements, Id, Kind,
            },
            gles::{GlesRenderer, GlesTarget, GlesTexture},
            utils::CommitCounter,
            Bind, Offscreen,
        },
    },
    desktop::Window,
    output::Output,
    utils::{Logical, Physical, Point, Rectangle, Size, Transform},
    wayland::seat::WaylandFocus,
};

use crate::Luma;

use super::RetainedDockThumbnail;

type CanvasSurface =
    RelocateRenderElement<RescaleRenderElement<WaylandSurfaceRenderElement<GlesRenderer>>>;

render_elements! {
    DesktopElement<=GlesRenderer>;
    Surface=CanvasSurface,
    Tile=SolidColorRenderElement,
    Output=TextureRenderElement<GlesTexture>,
}

const CLEAR: [f32; 4] = [0.1, 0.1, 0.1, 1.0];

struct RotatedTarget {
    size: Size<i32, Physical>,
    texture: GlesTexture,
    tracker: OutputDamageTracker,
}

#[derive(Default)]
pub(super) struct Canvas {
    host: Option<(Size<i32, Physical>, OutputDamageTracker)>,
    rotated: Option<RotatedTarget>,
}

impl Canvas {
    pub(super) fn render(
        &mut self,
        state: &Luma,
        presented: &[Window],
        renderer: &mut GlesRenderer,
        framebuffer: &mut GlesTarget<'_>,
        size: Size<i32, Physical>,
    ) {
        let mut elements = Vec::new();
        let mut used_rotated_target = false;
        for (output, region) in state.host_output_regions() {
            let transform = output.current_transform();
            if transform == Transform::Normal {
                output_elements(state, output, region, presented, renderer, &mut elements);
                continue;
            }
            // Compose in logical orientation first so clients retain their own
            // buffer transforms. Rotate the completed texture into this host region.
            used_rotated_target = true;
            let extent = transform.transform_size(region.size);
            if self
                .rotated
                .as_ref()
                .is_none_or(|target| target.size != extent)
            {
                self.rotated = Some(RotatedTarget {
                    size: extent,
                    texture: renderer
                        .create_buffer(Fourcc::Abgr8888, (extent.w, extent.h).into())
                        .unwrap(),
                    tracker: OutputDamageTracker::new(extent, 1.0, Transform::Normal),
                });
            }
            let target = self.rotated.as_mut().unwrap();
            let offscreen = Rectangle::from_size(extent);
            let mut layer = Vec::new();
            output_elements(state, output, offscreen, presented, renderer, &mut layer);
            {
                let mut framebuffer = renderer.bind(&mut target.texture).unwrap();
                target
                    .tracker
                    .render_output(renderer, &mut framebuffer, 0, &layer, CLEAR)
                    .unwrap();
            }
            let texture = TextureBuffer::from_texture(
                renderer,
                target.texture.clone(),
                1,
                transform.invert(),
                None,
            );
            let rotated = TextureRenderElement::from_texture_buffer(
                region.loc.to_f64(),
                &texture,
                None,
                None,
                Some(region.size.to_logical(1)),
                Kind::Unspecified,
            );
            elements.extend(CropRenderElement::from_element(
                DesktopElement::Output(rotated),
                1.0,
                region,
            ));
        }
        if !used_rotated_target {
            self.rotated = None;
        }
        if self
            .host
            .as_ref()
            .is_none_or(|(current, _)| *current != size)
        {
            self.host = Some((
                size,
                OutputDamageTracker::new(size, 1.0, Transform::Flipped180),
            ));
        }
        self.host
            .as_mut()
            .unwrap()
            .1
            .render_output(renderer, framebuffer, 0, &elements, CLEAR)
            .unwrap();
    }
}

fn output_elements(
    state: &Luma,
    output: &Output,
    clip: Rectangle<i32, Physical>,
    presented: &[Window],
    renderer: &mut GlesRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let logical = state.space.output_geometry(output).unwrap();
    let scale = output.current_scale().fractional_scale();
    if let Some(scene) = state.overview.scene.as_ref() {
        if &scene.output == output {
            overview_elements(state, scene, logical, scale, clip, renderer, elements);
        }
        return;
    }
    let fullscreen = state.foreground_fullscreen_on(output);
    let thumbnail = state.dock_thumbnail_region();
    if let Some(preview) = state.tile_preview.as_ref().filter(|p| &p.output == output) {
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
    for window in presented
        .iter()
        .rev()
        .filter(|w| state.window_is_presented_on(w, output, fullscreen.as_ref()))
    {
        if let Some((_, target, mut viewport)) = thumbnail.filter(|(dock, _, _)| *dock == window) {
            viewport.loc -= logical.loc;
            let mut pixels = viewport.to_physical_precise_round(scale);
            pixels.loc += clip.loc;
            append_thumbnail(state, renderer, target, pixels, clip, elements);
        }
        let location =
            state.space.element_location(window).unwrap() - window.geometry().loc - logical.loc;
        elements.extend(
            window
                .render_elements::<WaylandSurfaceRenderElement<GlesRenderer>>(
                    renderer,
                    location.to_physical(1),
                    1.0.into(),
                    1.0,
                )
                .into_iter()
                .filter_map(|surface| {
                    let scaled = RescaleRenderElement::from_element(surface, (0, 0).into(), scale);
                    let translated =
                        RelocateRenderElement::from_element(scaled, clip.loc, Relocate::Relative);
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

fn overview_elements(
    state: &Luma,
    scene: &crate::overview::Scene,
    logical: Rectangle<i32, Logical>,
    scale: f64,
    clip: Rectangle<i32, Physical>,
    renderer: &mut GlesRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let fill = |elements: &mut Vec<_>, id: &Id, rect, color| {
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Tile(SolidColorRenderElement::new(
                id.clone(),
                rect,
                CommitCounter::default(),
                color,
                Kind::Unspecified,
            )),
            1.0,
            clip,
        ));
    };
    for (slot, card) in scene.slots.iter().enumerate() {
        let Some(card) = card else {
            continue;
        };
        let mut rect = scene.rect(slot, logical);
        if rect.size.w < 8 || rect.size.h < 8 {
            continue;
        }
        rect.loc -= logical.loc;
        let mut pixels = rect.to_physical_precise_round(scale);
        pixels.loc += clip.loc;
        let inset = (3.0 * scale).round() as i32;
        let inner = Rectangle::new(
            pixels.loc + Point::from((inset, inset)),
            (pixels.size.w - 2 * inset, pixels.size.h - 2 * inset).into(),
        );
        append_thumbnail(state, renderer, &card.window, inner, clip, elements);
        fill(elements, &card.backdrop, inner, [0.10, 0.12, 0.16, 1.0]);
        let (id, border) = if slot == scene.selected {
            (&card.selected_border, [0.45, 0.73, 1.0, 1.0])
        } else {
            (&card.border, [0.22, 0.26, 0.34, 1.0])
        };
        fill(elements, id, pixels, border);
    }
    fill(
        elements,
        &scene.background,
        clip,
        [0.035, 0.044, 0.066, 1.0],
    );
}

fn append_thumbnail(
    state: &Luma,
    renderer: &mut GlesRenderer,
    target: &Window,
    viewport: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let Some(destination) = viewport.intersection(clip) else {
        return;
    };
    if let Some(snapshot) = state.retained_dock_thumbnail(target) {
        let source = snapshot.size.to_logical(1);
        let (fitted, _) = thumbnail_fit(source, viewport);
        let image = TextureRenderElement::from_texture_buffer(
            fitted.loc.to_f64(),
            &snapshot.texture,
            None,
            Some(Rectangle::from_size(source.to_f64())),
            Some(fitted.size.to_logical(1)),
            Kind::Unspecified,
        );
        elements.extend(CropRenderElement::from_element(
            DesktopElement::Output(image),
            1.0,
            destination,
        ));
    } else {
        render_thumbnail(renderer, target, viewport, destination, elements);
    }
}

fn render_thumbnail(
    renderer: &mut GlesRenderer,
    window: &Window,
    viewport: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let Some(surface) = window.wl_surface() else {
        return;
    };
    let geometry = window.geometry();
    if geometry.size.w <= 0 || geometry.size.h <= 0 {
        return;
    }
    let (fitted, ratio) = thumbnail_fit(geometry.size, viewport);
    let Some(clip) = clip.intersection(fitted) else {
        return;
    };
    let offset = fitted.loc - geometry.loc.to_physical_precise_round(ratio);
    let surfaces: Vec<WaylandSurfaceRenderElement<GlesRenderer>> =
        render_elements_from_surface_tree(renderer, &surface, (0, 0), 1.0, 1.0, Kind::Unspecified);
    elements.extend(surfaces.into_iter().filter_map(|element| {
        let scaled = RescaleRenderElement::from_element(element, (0, 0).into(), ratio);
        let placed = RelocateRenderElement::from_element(scaled, offset, Relocate::Relative);
        CropRenderElement::from_element(DesktopElement::Surface(placed), 1.0, clip)
    }));
}

fn thumbnail_fit(
    size: Size<i32, Logical>,
    viewport: Rectangle<i32, Physical>,
) -> (Rectangle<i32, Physical>, f64) {
    let ratio = (f64::from(viewport.size.w) / f64::from(size.w))
        .min(f64::from(viewport.size.h) / f64::from(size.h));
    let fit = size.to_physical_precise_round(ratio);
    let margin = Point::from(((viewport.size.w - fit.w) / 2, (viewport.size.h - fit.h) / 2));
    (Rectangle::new(viewport.loc + margin, fit), ratio)
}

pub(super) fn capture_thumbnail(
    renderer: &mut GlesRenderer,
    window: &Window,
) -> Option<RetainedDockThumbnail> {
    let size = window.geometry().size;
    if size.is_empty() {
        return None;
    }
    let limit = Rectangle::from_size((640, 320).into());
    let (fitted, ratio) = thumbnail_fit(size, limit);
    let size = if ratio < 1.0 {
        fitted.size
    } else {
        size.to_physical(1)
    };
    let extent = Rectangle::from_size(size);
    let mut elements = Vec::new();
    render_thumbnail(renderer, window, extent, extent, &mut elements);
    if elements.is_empty() {
        return None;
    }
    let mut texture = renderer
        .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
        .ok()?;
    {
        let mut framebuffer = renderer.bind(&mut texture).ok()?;
        OutputDamageTracker::new(size, 1.0, Transform::Normal)
            .render_output(renderer, &mut framebuffer, 0, &elements, [0.0; 4])
            .ok()?;
    }
    Some(RetainedDockThumbnail {
        size,
        texture: TextureBuffer::from_texture(renderer, texture, 1, Transform::Normal, None),
    })
}
