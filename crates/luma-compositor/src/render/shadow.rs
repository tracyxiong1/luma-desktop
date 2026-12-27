//! A non-interactive, output-clipped shadow behind floating windows, Shell popups and the Dock.
use super::*;
use crate::dock_visibility::DockEdge;
use smithay::backend::renderer::gles::{
    element::PixelShaderElement, GlesPixelProgram, Uniform, UniformName, UniformType,
};
use smithay::{
    backend::renderer::{
        element::{Element, RenderElement},
        gles::GlesFrame,
        utils::{DamageSet, OpaqueRegions},
    },
    utils::{user_data::UserDataMap, Buffer, Scale},
};
use std::{borrow::Cow, cell::RefCell};

struct Program(Option<GlesPixelProgram>);
// A Dock menu and its parent can both cast a shadow in the same frame.
// Each needs a distinct element identity for damage tracking.
#[derive(Default)]
struct ShadowCache {
    normal: RefCell<Option<Shadow>>,
    dock: RefCell<Option<Shadow>>,
}

struct Shadow {
    element: PixelShaderElement,
    parameters: [f32; 4],
    profile: [f32; 4],
    contact: [f32; 3],
}

// One element per window. Clipping only draw damage leaves the original
// geometry, z-order, per-output crop and commit history with the tracker.
#[derive(Debug)]
pub(super) struct WindowShadow {
    element: PixelShaderElement,
    interior: Rectangle<i32, Physical>,
}

impl Element for WindowShadow {
    fn id(&self) -> &Id {
        self.element.id()
    }

    fn current_commit(&self) -> CommitCounter {
        self.element.current_commit()
    }

    fn src(&self) -> Rectangle<f64, Buffer> {
        self.element.src()
    }

    fn geometry(&self, scale: Scale<f64>) -> Rectangle<i32, Physical> {
        self.element.geometry(scale)
    }

    fn damage_since(
        &self,
        scale: Scale<f64>,
        commit: Option<CommitCounter>,
    ) -> DamageSet<i32, Physical> {
        self.element.damage_since(scale, commit)
    }

    fn opaque_regions(&self, scale: Scale<f64>) -> OpaqueRegions<i32, Physical> {
        self.element.opaque_regions(scale)
    }

    fn alpha(&self) -> f32 {
        self.element.alpha()
    }

    fn kind(&self) -> Kind {
        self.element.kind()
    }
}

fn window_damage(
    mut interior: Rectangle<i32, Physical>,
    src: Rectangle<f64, Buffer>,
    dst: Rectangle<i32, Physical>,
    damage: &[Rectangle<i32, Physical>],
) -> Cow<'_, [Rectangle<i32, Physical>]> {
    // The source is in full shader pixels, even under nested backdrop crops.
    // Damage starts at the clipped destination, before output transforms.
    if src.size.w != f64::from(dst.size.w)
        || src.size.h != f64::from(dst.size.h)
        || src.loc.x.fract() != 0.0
        || src.loc.y.fract() != 0.0
    {
        return Cow::Borrowed(damage);
    }
    interior.loc -= Point::from((src.loc.x as i32, src.loc.y as i32));
    if damage.iter().all(|r| interior.contains_rect(*r)) {
        return Cow::Borrowed(&[]);
    }
    // Bound rectangle expansion and avoid allocations on edge-only updates.
    const LIMIT: usize = 8;
    if damage.len() <= LIMIT && damage.iter().any(|r| interior.overlaps(*r)) {
        let remaining = Rectangle::subtract_rects_many(damage.iter().copied(), [interior]);
        if remaining.len() <= LIMIT {
            return Cow::Owned(remaining);
        }
    }
    Cow::Borrowed(damage)
}

impl RenderElement<SceneRenderer> for WindowShadow {
    fn draw(
        &self,
        frame: &mut GlesFrame<'_, '_>,
        src: Rectangle<f64, Buffer>,
        dst: Rectangle<i32, Physical>,
        damage: &[Rectangle<i32, Physical>],
        opaque_regions: &[Rectangle<i32, Physical>],
    ) -> Result<(), GlesError> {
        let damage = window_damage(self.interior, src, dst, damage);
        if damage.is_empty() {
            return Ok(());
        }
        RenderElement::<SceneRenderer>::draw(
            &self.element,
            frame,
            src,
            dst,
            &damage,
            opaque_regions,
        )
    }
}

pub(super) enum Style {
    Window(bool, f32),
    Popup(u32),
    HeaderHint(u32),
    Dock(u32, DockEdge),
}

pub(super) fn append(
    renderer: &mut SceneRenderer,
    window: &Window,
    bounds: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    scale: f64,
    style: Style,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    if let Some(shadow) = element(renderer, window.user_data(), bounds, scale, style) {
        elements.extend(CropRenderElement::from_element(shadow, 1.0, clip));
    }
}

fn element(
    renderer: &mut SceneRenderer,
    data: &UserDataMap,
    bounds: Rectangle<i32, Physical>,
    scale: f64,
    style: Style,
) -> Option<DesktopElement> {
    // Leave enough room for the diffuse lobe to fade below one alpha step.
    let extent = match style {
        Style::Window(..) => 48.0,
        Style::Popup(_) => 36.0,
        Style::HeaderHint(_) => 14.0,
        Style::Dock(..) => 18.0,
    };
    let padding = (scale * extent).ceil() as i32;
    let area = Rectangle::new(
        (bounds.loc - Point::from((padding, padding))).to_logical(1),
        (bounds.size.w + 2 * padding, bounds.size.h + 2 * padding).into(),
    );
    if renderer
        .egl_context()
        .user_data()
        .get::<Program>()
        .is_none()
    {
        let program = renderer
            .compile_custom_pixel_shader(
                include_str!("shadow.frag"),
                &[
                    UniformName::new("params", UniformType::_4f),
                    UniformName::new("profile", UniformType::_4f),
                    UniformName::new("contact_weights", UniformType::_3f),
                ],
            )
            .map_err(|error| eprintln!("Window shadows unavailable: {error}"))
            .ok();
        renderer
            .egl_context()
            .user_data()
            .insert_if_missing(|| Program(program));
    }
    let program = renderer
        .egl_context()
        .user_data()
        .get::<Program>()
        .and_then(|p| p.0.as_ref())?;
    let (profile, strength, offset) = match style {
        Style::Window(true, radius) => ([radius, 0.0028, 0.0, 0.0], 0.225, 10.0),
        Style::Window(false, radius) => ([radius, 0.0042, 0.0, 0.0], 0.115, 4.0),
        Style::HeaderHint(radius) => ([radius as f32, 0.052, 0.0, 0.0], 0.13, 2.0),
        Style::Popup(radius) => ([radius as f32, 0.006, 0.0, 0.0], 0.19, 5.0),
        // The bottom inset is only six logical pixels. Fade to the
        // wallpaper before the last scanline while keeping contact depth.
        Style::Dock(radius, DockEdge::Bottom) => ([radius as f32, 0.19, 0.0, 1.0], 0.18, 1.0),
        Style::Dock(radius, edge) => {
            let x = if edge == DockEdge::Left { -1.0 } else { 1.0 };
            ([radius as f32, 0.035, x, 0.0], 0.18, 3.0)
        }
    };
    // Split the near-edge shadow between a fine outline and a softer penumbra.
    // The diffuse shadow rounds off sooner than the contact outline.
    // Its extra radius (third component) leaves the straight edges unchanged.
    let contact = match style {
        Style::Window(true, _) => [0.085, 0.045, 12.0],
        Style::Window(false, _) => [0.07, 0.025, 8.0],
        Style::HeaderHint(_) => [0.07, 0.0, 0.0],
        Style::Popup(_) | Style::Dock(..) => [0.13, 0.0, 0.0],
    };
    let parameters = [padding as f32, scale as f32, strength, offset];
    let uniforms = || {
        vec![
            Uniform::new("params", parameters),
            Uniform::new("profile", profile),
            Uniform::new("contact_weights", contact),
        ]
    };
    // Keep the element identity stable for the damage tracker. The window
    // owns its cache, so destroyed surfaces do not leave renderer entries.
    let cache = data.get_or_insert(ShadowCache::default);
    let mut slot = match style {
        Style::Dock(..) => cache.dock.borrow_mut(),
        _ => cache.normal.borrow_mut(),
    };
    let cached = slot.get_or_insert_with(|| Shadow {
        element: PixelShaderElement::new(
            program.clone(),
            area,
            None,
            1.0,
            uniforms(),
            Kind::Unspecified,
        ),
        parameters,
        profile,
        contact,
    });
    cached.element.resize(area, None);
    if cached.parameters != parameters || cached.profile != profile || cached.contact != contact {
        cached.contact = contact;
        cached.profile = profile;
        cached.parameters = parameters;
        cached.element.update_uniforms(uniforms());
    }
    let element = cached.element.clone();
    let shadow = if let Style::Window(_, radius) = style {
        // shadow.frag multiplies every lobe by the unshifted edge coverage.
        // Keep the whole corner radius plus a physical pixel for the ramp.
        let margin = (f64::from(radius) * scale).ceil() as i32 + 1;
        if bounds.size.w > 2 * margin && bounds.size.h > 2 * margin {
            let inset = padding + margin;
            let interior = Rectangle::new(
                (inset, inset).into(),
                (bounds.size.w - 2 * margin, bounds.size.h - 2 * margin).into(),
            );
            DesktopElement::WindowShadow(WindowShadow { element, interior })
        } else {
            DesktopElement::Shadow(element)
        }
    } else {
        DesktopElement::Shadow(element)
    };
    Some(shadow)
}

#[cfg(test)]
mod pixels;

#[cfg(test)]
mod tests {
    use super::*;

    fn rect(x: i32, y: i32, w: i32, h: i32) -> Rectangle<i32, Physical> {
        Rectangle::new((x, y).into(), (w, h).into())
    }

    fn source(x: f64, y: f64, w: f64, h: f64) -> Rectangle<f64, Buffer> {
        Rectangle::new((x, y).into(), (w, h).into())
    }

    #[test]
    fn files_scroll_keeps_the_right_shadow_edge() {
        let interior = rect(137, 137, 1798, 1158);
        let src = source(0.0, 0.0, 2072.0, 1432.0);
        let dst = rect(175, 60, 2072, 1432);
        let list = [rect(436, 256, 1540, 976)];
        assert_eq!(
            window_damage(interior, src, dst, &list).as_ref(),
            &[rect(1935, 256, 41, 976)]
        );
        let inside = [rect(436, 256, 1460, 976)];
        assert!(window_damage(interior, src, dst, &inside).is_empty());
    }

    #[test]
    fn cropped_damage_uses_the_full_shader_origin() {
        let interior = rect(137, 137, 1798, 1158);
        let dst = rect(27, 35, 1052, 1432);
        let src = source(1020.0, 0.0, 1052.0, 1432.0);
        // Right window edge at x=1976 becomes x=956 after the output crop.
        let edge = [rect(956, 716, 1, 1)];
        assert_eq!(window_damage(interior, src, dst, &edge).as_ref(), &edge);
        let inside = [rect(10, 716, 1, 1)];
        assert!(window_damage(interior, src, dst, &inside).is_empty());
        for unsupported in [
            source(1020.5, 0.0, 1052.0, 1432.0),
            source(1020.0, 0.0, 1051.0, 1432.0),
        ] {
            assert_eq!(
                window_damage(interior, unsupported, dst, &inside).as_ref(),
                &inside
            );
        }
    }

    #[test]
    fn partition_is_disjoint_and_bounded() {
        let interior = rect(20, 20, 60, 60);
        let dst = rect(0, 0, 100, 100);
        let src = source(0.0, 0.0, 100.0, 100.0);
        let full = [dst];
        let pieces = window_damage(interior, src, dst, &full);
        let mut pixels = 0;
        for (i, r) in pieces.iter().enumerate() {
            assert!(dst.contains_rect(*r) && !interior.overlaps(*r));
            assert!(pieces[..i].iter().all(|other| !other.overlaps(*r)));
            pixels += r.size.w * r.size.h;
        }
        assert_eq!(pixels, 100 * 100 - 60 * 60);
        // Five horizontal strips would produce ten rectangles.
        let strips: Vec<_> = (0..9).map(|i| rect(0, 20 + i * 4, 100, 2)).collect();
        for batch in [&strips[..5], &strips[..]] {
            assert_eq!(window_damage(interior, src, dst, batch).as_ref(), batch);
        }
    }
}
