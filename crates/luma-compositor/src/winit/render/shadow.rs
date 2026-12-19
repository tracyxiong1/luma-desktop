//! A non-interactive, output-clipped shadow behind floating windows and Shell popups.
use super::*;
use smithay::backend::renderer::gles::{
    element::PixelShaderElement, GlesPixelProgram, Uniform, UniformName, UniformType,
};
use std::cell::RefCell;

struct Program(Option<GlesPixelProgram>);
struct Shadow {
    element: PixelShaderElement,
    parameters: [f32; 4],
    profile: [f32; 2],
}

pub(super) enum Style {
    Window(bool),
    Popup(u32),
}

pub(super) fn append(
    renderer: &mut GlesRenderer,
    window: &Window,
    bounds: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    scale: f64,
    style: Style,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    // Leave enough room for the diffuse lobe to fade below one alpha step.
    let extent = match style {
        Style::Window(_) => 48.0,
        Style::Popup(_) => 36.0,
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
                    UniformName::new("profile", UniformType::_2f),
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
        Style::Window(true) => ([14.0, 0.0028], 0.225, 10.0),
        Style::Window(false) => ([14.0, 0.0042], 0.115, 4.0),
        Style::Popup(radius) => ([radius as f32, 0.006], 0.19, 5.0),
    };
    let parameters = [padding as f32, scale as f32, strength, offset];
    let uniforms = || {
        vec![
            Uniform::new("params", parameters),
            Uniform::new("profile", profile),
        ]
    };
    // Keep the element identity stable for the damage tracker. The window
    // owns its cache, so destroyed surfaces do not leave renderer entries.
    let mut cached = window
        .user_data()
        .get_or_insert(|| {
            RefCell::new(Shadow {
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
            })
        })
        .borrow_mut();
    cached.element.resize(area, None);
    if cached.parameters != parameters || cached.profile != profile {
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
