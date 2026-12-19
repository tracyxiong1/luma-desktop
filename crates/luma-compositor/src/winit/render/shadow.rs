//! A non-interactive, output-clipped shadow behind floating Wayland toplevels.
use super::*;
use smithay::backend::renderer::gles::{
    element::PixelShaderElement, GlesPixelProgram, Uniform, UniformName, UniformType,
};
use std::cell::RefCell;

struct Program(Option<GlesPixelProgram>);
struct Shadow {
    element: PixelShaderElement,
    parameters: [f32; 4],
}

pub(super) fn append(
    renderer: &mut GlesRenderer,
    window: &Window,
    bounds: Rectangle<i32, Physical>,
    clip: Rectangle<i32, Physical>,
    scale: f64,
    active: bool,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let padding = (scale * 36.0).ceil() as i32;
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
                &[UniformName::new("params", UniformType::_4f)],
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
    let parameters = [
        padding as f32,
        scale as f32,
        if active { 0.27 } else { 0.14 },
        if active { 9.0 } else { 4.0 },
    ];
    let uniforms = || vec![Uniform::new("params", parameters)];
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
            })
        })
        .borrow_mut();
    cached.element.resize(area, None);
    if cached.parameters != parameters {
        cached.parameters = parameters;
        cached.element.update_uniforms(uniforms());
    }
    elements.extend(CropRenderElement::from_element(
        DesktopElement::Shadow(cached.element.clone()),
        1.0,
        clip,
    ));
}
