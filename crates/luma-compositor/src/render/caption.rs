//! Render the system bar in the same output coordinates as the client.
//! Only the discs' small layer changes on hover. A window owns its title
//! texture and shader elements, so moving it does not re-shape the title.
use super::*;
use smithay::{
    backend::renderer::gles::{
        element::PixelShaderElement, GlesPixelProgram, Uniform, UniformName, UniformType,
    },
    wayland::shell::xdg::XdgToplevelSurfaceData,
};
use std::cell::RefCell;

struct Program(Option<GlesPixelProgram>);

struct Layer {
    metrics: [f32; 4],
    buttons: [f32; 4],
    element: PixelShaderElement,
}

struct Label {
    title: String,
    size: Size<i32, Physical>,
    scale: f64,
    active: bool,
    texture: Option<TextureBuffer<GlesTexture>>,
}

#[derive(Default)]
struct Cache {
    bar: Option<Layer>,
    controls: Option<Layer>,
    label: Option<Label>,
}

fn layer(
    slot: &mut Option<Layer>,
    program: &GlesPixelProgram,
    bounds: Rectangle<i32, Physical>,
    metrics: [f32; 4],
    buttons: [f32; 4],
) -> DesktopElement {
    let area = bounds.to_logical(1);
    let uniforms = || {
        vec![
            Uniform::new("metrics", metrics),
            Uniform::new("buttons", buttons),
        ]
    };
    let entry = slot.get_or_insert_with(|| Layer {
        metrics,
        buttons,
        element: PixelShaderElement::new(
            program.clone(),
            area,
            None,
            1.0,
            uniforms(),
            Kind::Unspecified,
        ),
    });
    entry.element.resize(area, None);
    if (entry.metrics, entry.buttons) != (metrics, buttons) {
        entry.element.update_uniforms(uniforms());
        entry.metrics = metrics;
        entry.buttons = buttons;
    }
    DesktopElement::Shadow(entry.element.clone())
}

fn label_size(width: i32, scale: f64) -> Option<Size<i32, Physical>> {
    // Size rejects negative dimensions. Do not allocate a texture for a
    // title that cannot fit between the controls and the opposite margin.
    let width = (width - 2 * (80.0 * scale).ceil() as i32).min(2048);
    let height = (28.0 * scale).round() as i32;
    (width >= 16 && (17..=120).contains(&height)).then(|| Size::from((width, height)))
}

#[test]
fn tiny_frames_skip_titles_before_constructing_size() {
    for width in [0, 1, 30, 100, 159, 160, 175] {
        assert!(label_size(width, 1.).is_none());
    }
    assert_eq!(label_size(176, 1.).unwrap().w, 16);
    assert!(label_size(200, 2.).is_none());
    assert_eq!(label_size(5000, 2.).unwrap().w, 2048);
}

fn label(
    slot: &mut Option<Label>,
    renderer: &mut SceneRenderer,
    window: &Window,
    bounds: Rectangle<i32, Physical>,
    active: bool,
    scale: f64,
) -> Option<DesktopElement> {
    let size = label_size(bounds.size.w, scale)?;
    if size.h > bounds.size.h {
        return None;
    }
    let changed = |title: &str| {
        !slot.as_ref().is_some_and(|old| {
            old.title == title && old.size == size && old.active == active && old.scale == scale
        })
    };
    let updated = if let Some(x11) = window.x11_surface() {
        let title = x11.title();
        changed(&title).then_some(title)
    } else {
        with_states(window.toplevel()?.wl_surface(), |states| {
            let attrs = states
                .data_map
                .get::<XdgToplevelSurfaceData>()?
                .lock()
                .unwrap();
            let title = attrs.title.as_deref().unwrap_or_default();
            changed(title).then(|| title.to_owned())
        })
    };
    if let Some(title) = updated {
        let foreground = if active { 0x1f2c42 } else { 0x506078 };
        let texture = crate::xwayland::caption_text::system_title(
            &title,
            size.w as u16,
            size.h as u16,
            foreground,
            scale,
        )
        .and_then(|pixels| {
            TextureBuffer::from_memory(
                &mut **renderer,
                &pixels,
                Fourcc::Xrgb8888,
                (size.w, size.h),
                false,
                1,
                Transform::Normal,
                None,
            )
            .ok()
        });
        *slot = Some(Label {
            title,
            size,
            active,
            scale,
            texture,
        });
    }
    let texture = slot.as_ref()?.texture.as_ref()?;
    let origin =
        bounds.loc + Point::from(((bounds.size.w - size.w) / 2, (bounds.size.h - size.h) / 2));
    Some(DesktopElement::Output(
        TextureRenderElement::from_texture_buffer(
            origin.to_f64(),
            texture,
            None,
            None,
            None,
            Kind::Unspecified,
        ),
    ))
}

pub(super) fn program(renderer: &mut SceneRenderer) -> Option<GlesPixelProgram> {
    if renderer
        .egl_context()
        .user_data()
        .get::<Program>()
        .is_none()
    {
        let program = renderer
            .compile_custom_pixel_shader(
                include_str!("caption.frag"),
                &[
                    UniformName::new("metrics", UniformType::_4f),
                    UniformName::new("buttons", UniformType::_4f),
                ],
            )
            .map_err(|e| {
                eprintln!(
                    "System title bar shader unavailable, keeping xdg-decoration disabled: {e}"
                )
            })
            .ok();
        renderer
            .egl_context()
            .user_data()
            .insert_if_missing(|| Program(program));
    }
    renderer
        .egl_context()
        .user_data()
        .get::<Program>()
        .and_then(|p| p.0.clone())
}

pub(super) fn append(
    state: &Luma,
    window: &Window,
    bounds: Rectangle<i32, Physical>,
    (clip, scale): (Rectangle<i32, Physical>, f64),
    active: bool,
    renderer: &mut SceneRenderer,
    elements: &mut Vec<CropRenderElement<DesktopElement>>,
) {
    let Some(clip) = bounds.intersection(clip) else {
        return;
    };
    let Some(program) = program(renderer) else {
        return;
    };
    let mut cache = window
        .user_data()
        .get_or_insert(RefCell::<Cache>::default)
        .borrow_mut();
    let mut push = |element| elements.extend(CropRenderElement::from_element(element, 1.0, clip));
    if let Some(title) = label(&mut cache.label, renderer, window, bounds, active, scale) {
        push(title);
    }
    let (hovered, pressed) = state.ssd_feedback(window);
    let enabled = state.ssd_buttons(window);
    let alt = hovered
        && state
            .seat
            .get_keyboard()
            .is_some_and(|k| k.modifier_state().alt);
    let [r, y, g] = enabled.map(|on| {
        if !on {
            -1.0
        } else if active || hovered {
            1.0
        } else {
            0.0
        }
    });
    let width = crate::ssd_input::control_width((f64::from(bounds.size.w) / scale).round() as i32);
    let controls = Rectangle::new(
        bounds.loc,
        (
            ((f64::from(width) * scale).round() as i32).max(1),
            bounds.size.h,
        )
            .into(),
    );
    push(layer(
        &mut cache.controls,
        &program,
        controls,
        [
            scale as f32,
            1.,
            f32::from(hovered),
            pressed.map_or(-1., |i| i as f32),
        ],
        [r, y, g, f32::from(alt)],
    ));
    push(layer(
        &mut cache.bar,
        &program,
        bounds,
        [scale as f32, 0., 0., 0.],
        [0.; 4],
    ));
}

#[test]
#[ignore = "requires surfaceless EGL"]
fn system_buttons_match_the_desktop_palette_and_damage() {
    use smithay::backend::{
        egl::{native::EGLSurfacelessDisplay, EGLContext, EGLDisplay},
        renderer::{
            element::{Element, RenderElement},
            gles::{GlesRenderbuffer, GlesRenderer},
            ExportMem,
        },
    };
    // SAFETY: no host window is borrowed and this test exclusively owns the context.
    let display = unsafe { EGLDisplay::new(EGLSurfacelessDisplay).unwrap() };
    let context = EGLContext::new(&display).unwrap();
    let mut renderer = SceneRenderer::from(unsafe { GlesRenderer::new(context).unwrap() });
    let program = program(&mut renderer).unwrap();
    let palette: serde_json::Value =
        serde_json::from_str(include_str!("../../../../ui/tokens.json")).unwrap();
    let mut slot = None;
    for scale in [1.0_f32, 1.25, 1.5, 2.0] {
        let px = |n: f32| (scale * n).round() as i32;
        let area = Rectangle::from_size((px(74.), px(38.)).into());
        let mut draw = |buttons, hover, press| {
            let metrics = [scale, 1., hover, press];
            let element = layer(&mut slot, &program, area, metrics, buttons);
            let steady = layer(&mut slot, &program, area, metrics, buttons);
            assert_eq!(element.id(), steady.id());
            assert_eq!(element.current_commit(), steady.current_commit());
            let mut buffer: GlesRenderbuffer = renderer
                .create_buffer(Fourcc::Abgr8888, (area.size.w, area.size.h).into())
                .unwrap();
            let mut target = renderer.bind(&mut buffer).unwrap();
            let mut frame = renderer
                .render(&mut target, area.size, Transform::Normal)
                .unwrap();
            frame.clear([1.; 4].into(), &[area]).unwrap();
            RenderElement::<SceneRenderer>::draw(
                &element,
                &mut frame,
                element.src(),
                area,
                &[area],
                &[],
            )
            .unwrap();
            let _ = frame.finish().unwrap();
            let image = renderer
                .copy_framebuffer(
                    &target,
                    Rectangle::from_size((area.size.w, area.size.h).into()),
                    Fourcc::Argb8888,
                )
                .unwrap();
            renderer.map_texture(&image).unwrap().to_vec()
        };
        let resting = draw([1., 1., 1., 0.], 0., -1.);
        let hover = draw([1., 1., 1., 0.], 1., -1.);
        let down = draw([1., 1., 1., 0.], 1., 0.);
        let inactive = draw([0.; 4], 0., -1.);
        let center = |x: f32| ((area.size.h / 2 * area.size.w + px(x)) * 4) as usize;
        for (x, token) in [
            (22., "chromeClose"),
            (42., "chromeMinimize"),
            (62., "chromeFullscreen"),
        ] {
            let color = |image: &[u8]| {
                let offset = center(x);
                format!(
                    "#{:02x}{:02x}{:02x}",
                    image[offset + 2],
                    image[offset + 1],
                    image[offset]
                )
            };
            assert_eq!(color(&resting), palette["colors"]["light"][token]);
            assert_eq!(
                color(&inactive),
                palette["colors"]["light"]["chromeInactive"]
            );
            let sample = center(x - 5.)..center(x + 5.);
            assert_ne!(resting[sample.clone()], hover[sample.clone()]);
            assert_eq!(x == 22., hover[sample.clone()] != down[sample]);
        }
    }
}
