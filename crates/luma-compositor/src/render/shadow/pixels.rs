//! Compare the same shader and uniforms on a white target with and without
//! clipping. This avoids animations and input timing in desktop screenshots.
use super::*;
use smithay::backend::{
    egl::{native::EGLSurfacelessDisplay, EGLContext, EGLDisplay},
    renderer::{
        gles::{GlesRenderbuffer, GlesRenderer},
        ExportMem,
    },
};

type Rect = Rectangle<i32, Physical>;

struct Scene<'a> {
    output: Rect,
    transform: Transform,
    clip: Rect,
    second_clip: Rect,
    damage: &'a [Rect],
}

impl Scene<'_> {
    fn paint(&self, renderer: &mut SceneRenderer, layer: DesktopElement) -> Vec<u8> {
        let first = CropRenderElement::from_element(layer, 1.0, self.clip).unwrap();
        let cropped = CropRenderElement::from_element(first, 1.0, self.second_clip).unwrap();
        let dst = cropped.geometry(1.0.into());
        let damage: Vec<_> = self
            .damage
            .iter()
            .filter_map(|d| {
                let region = dst.intersection(*d)?;
                Some(Rectangle::new(region.loc - dst.loc, region.size))
            })
            .collect();
        assert!(!damage.is_empty());
        let size = self.output.size;
        let mut buffer: GlesRenderbuffer = renderer
            .create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())
            .unwrap();
        let mut target = renderer.bind(&mut buffer).unwrap();
        let mut frame = renderer.render(&mut target, size, self.transform).unwrap();
        frame.clear([1.0; 4].into(), &[self.output]).unwrap();
        RenderElement::<SceneRenderer>::draw(
            &cropped,
            &mut frame,
            cropped.src(),
            dst,
            &damage,
            &[],
        )
        .unwrap();
        let _ = frame.finish().unwrap();
        let image = renderer
            .copy_framebuffer(
                &target,
                Rectangle::from_size((size.w, size.h).into()),
                Fourcc::Argb8888,
            )
            .unwrap();
        let bytes = renderer.map_texture(&image).unwrap();
        assert_eq!(bytes.len(), (size.w * size.h * 4) as usize);
        bytes.to_vec()
    }
}

#[test]
#[ignore = "requires surfaceless EGL, run by check-ci.sh --devbox"]
fn compare_window_shadows() {
    // SAFETY: the surfaceless platform borrows no window handles, and this
    // test is the sole owner of the new context.
    let display = unsafe { EGLDisplay::new(EGLSurfacelessDisplay).unwrap() };
    let context = EGLContext::new(&display).unwrap();
    let mut renderer = SceneRenderer::from(unsafe { GlesRenderer::new(context).unwrap() });
    let data = UserDataMap::new();
    let mut cases = 0;
    let mut different = 0;
    let mut changed = 0;
    let mut peak = 0;
    for scale in [1., 1.25, 1.5, 2.] {
        let px = |n: i32| (f64::from(n) * scale).round() as i32;
        let n = px(383);
        let rect = |x, y, w, h| Rect::new((x, y).into(), (w, h).into());
        let output = rect(0, 0, n, n);
        let bounds = rect(px(56), px(74), px(271), px(193));
        let right = rect(n / 2, 0, n - n / 2, n);
        let left = rect(0, 0, n / 2, n);
        let corner = rect(n / 5, n / 3, n * 4 / 5, n * 2 / 3);
        let nested = rect(n / 3, n / 2, n * 2 / 3 - 7, n / 2 - 9);
        let list = rect(px(124), px(122), px(209), px(96));
        let interior = rect(px(146), px(138), px(90), px(64));
        let strips = (0..4)
            .map(|i| rect(0, n / 4 + i * (n / 8), n, 11))
            .collect();
        for (label, clip, second_clip, damage) in [
            ("whole", output, output, vec![output]),
            ("right", right, output, vec![output]),
            ("left", left, output, vec![output]),
            ("nested", corner, nested, vec![output]),
            ("list", output, output, vec![list]),
            ("interior", output, output, vec![interior]),
            ("strips", output, output, strips),
        ] {
            for (active, radius) in [(true, 20.), (false, 14.)] {
                let Some(DesktopElement::WindowShadow(shadow)) = element(
                    &mut renderer,
                    &data,
                    bounds,
                    scale,
                    Style::Window(active, radius),
                ) else {
                    panic!("window shadow unavailable")
                };
                for transform in [
                    Transform::Normal,
                    Transform::Flipped180,
                    Transform::_90,
                    Transform::_270,
                ] {
                    let scene = Scene {
                        output,
                        transform,
                        clip,
                        second_clip,
                        damage: &damage,
                    };
                    let full = scene.paint(
                        &mut renderer,
                        DesktopElement::Shadow(shadow.element.clone()),
                    );
                    let clipped = scene.paint(
                        &mut renderer,
                        DesktopElement::WindowShadow(WindowShadow {
                            element: shadow.element.clone(),
                            interior: shadow.interior,
                        }),
                    );
                    for image in [&full, &clipped] {
                        assert_eq!(image.iter().all(|v| *v == 255), label == "interior");
                    }
                    // Splitting triangles can change interpolation by one
                    // quantization level at the antialiased edge.
                    different += usize::from(full != clipped);
                    let before = full.as_chunks::<4>().0;
                    let after = clipped.as_chunks::<4>().0;
                    for (a, b) in before.iter().zip(after) {
                        if a != b {
                            changed += 1;
                            for (&before, &after) in a.iter().zip(b) {
                                peak = peak.max(before.abs_diff(after));
                            }
                        }
                    }
                    assert!(
                        peak <= 1,
                        "{label} {scale} {radius} {transform:?} max delta {peak}"
                    );
                    cases += 1;
                }
            }
        }
    }
    assert_eq!(cases, 224);
    println!("{cases} scenes, {different} with changes, {changed} differing pixels, max channel delta {peak}");
}
