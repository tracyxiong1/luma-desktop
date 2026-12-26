//! A non-interactive, output-clipped shadow behind floating windows, Shell popups and the Dock.
use super::*;
use crate::dock_visibility::DockEdge;
use smithay::backend::renderer::gles::{
    element::PixelShaderElement, GlesPixelProgram, Uniform, UniformName, UniformType,
};
use std::cell::RefCell;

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
    let Some(program) = renderer
        .egl_context()
        .user_data()
        .get::<Program>()
        .and_then(|p| p.0.as_ref())
    else {
        return;
    };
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
    let cache = window.user_data().get_or_insert(ShadowCache::default);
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
    elements.extend(CropRenderElement::from_element(
        DesktopElement::Shadow(cached.element.clone()),
        1.0,
        clip,
    ));
}
