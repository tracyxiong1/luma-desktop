//! Shape window titles with a private font map and rasterize them in native RGB24.
use std::{
    cell::OnceCell,
    ffi::{c_char, c_int, c_void, CString},
    os::unix::ffi::OsStrExt,
    path::PathBuf,
    ptr::NonNull,
};

const CAIRO_FORMAT_RGB24: c_int = 1;
const CAIRO_FONT_TYPE_FT: c_int = 1;
const PANGO_SCALE: c_int = 1024;
const PANGO_ELLIPSIZE_END: c_int = 3;
const PROFILE_FONTS: &[&str] = &[
    "inter/InterVariable.ttf",
    "fonts-noto-cjk/NotoSansCJK-Regular.ttc",
    "fonts-dejavu-core/DejaVuSans.ttf",
    "emoji/NotoColorEmoji.ttf",
];

#[link(name = "libcairo.so.2", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn cairo_image_surface_create(format: c_int, width: c_int, height: c_int) -> *mut c_void;
    fn cairo_image_surface_get_stride(surface: *mut c_void) -> c_int;
    fn cairo_image_surface_get_data(surface: *mut c_void) -> *mut u8;
    fn cairo_surface_flush(surface: *mut c_void);
    fn cairo_surface_status(surface: *mut c_void) -> c_int;
    fn cairo_surface_destroy(surface: *mut c_void);
    fn cairo_create(surface: *mut c_void) -> *mut c_void;
    fn cairo_destroy(context: *mut c_void);
    fn cairo_status(context: *mut c_void) -> c_int;
    fn cairo_set_source_rgb(context: *mut c_void, red: f64, green: f64, blue: f64);
    fn cairo_paint(context: *mut c_void);
    fn cairo_move_to(context: *mut c_void, x: f64, y: f64);
}

#[link(
    name = "libpangocairo-1.0.so.0",
    kind = "dylib",
    modifiers = "+verbatim"
)]
unsafe extern "C" {
    fn pango_cairo_font_map_new_for_font_type(kind: c_int) -> *mut c_void;
    fn pango_cairo_show_layout(context: *mut c_void, layout: *mut c_void);
}

#[link(name = "libpango-1.0.so.0", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn pango_font_map_create_context(map: *mut c_void) -> *mut c_void;
    fn pango_layout_new(context: *mut c_void) -> *mut c_void;
    fn pango_font_description_from_string(description: *const c_char) -> *mut c_void;
    fn pango_font_description_set_absolute_size(description: *mut c_void, size: f64);
    fn pango_font_description_free(description: *mut c_void);
    fn pango_layout_set_font_description(layout: *mut c_void, description: *const c_void);
    fn pango_layout_set_width(layout: *mut c_void, width: c_int);
    fn pango_layout_set_single_paragraph_mode(layout: *mut c_void, setting: c_int);
    fn pango_layout_set_ellipsize(layout: *mut c_void, mode: c_int);
    fn pango_layout_set_text(layout: *mut c_void, text: *const c_char, length: c_int);
    fn pango_layout_get_pixel_size(layout: *mut c_void, width: *mut c_int, height: *mut c_int);
}

#[link(name = "libgobject-2.0.so.0", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn g_object_unref(object: *mut c_void);
}

#[link(name = "libfontconfig.so.1", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn FcConfigCreate() -> *mut c_void;
    fn FcConfigDestroy(config: *mut c_void);
    fn FcConfigParseAndLoad(config: *mut c_void, file: *const u8, complain: c_int) -> c_int;
    fn FcConfigAppFontAddFile(config: *mut c_void, file: *const u8) -> c_int;
}

#[link(name = "libpangoft2-1.0.so.0", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn pango_fc_font_map_set_config(map: *mut c_void, config: *mut c_void);
}

struct Owned {
    pointer: NonNull<c_void>,
    release: unsafe extern "C" fn(*mut c_void),
}

impl Owned {
    fn new(pointer: *mut c_void, release: unsafe extern "C" fn(*mut c_void)) -> Option<Self> {
        Some(Self {
            pointer: NonNull::new(pointer)?,
            release,
        })
    }

    fn as_ptr(&self) -> *mut c_void {
        self.pointer.as_ptr()
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        // Each constructor is paired with its matching release function.
        unsafe { (self.release)(self.as_ptr()) }
    }
}

fn font_map() -> Option<Owned> {
    // Explicit FT selection guarantees a PangoFc map. Config changes are
    // attached to this map alone, so they cannot change an application's fonts.
    unsafe {
        let map = Owned::new(
            pango_cairo_font_map_new_for_font_type(CAIRO_FONT_TYPE_FT),
            g_object_unref,
        )?;
        if let Some(profile) = std::env::var_os("LUMA_FONT_PROFILE").map(PathBuf::from) {
            let config = Owned::new(FcConfigCreate(), FcConfigDestroy)?;
            // In particular, use Fontconfig's bitmap scaling rules for color emoji.
            if FcConfigParseAndLoad(config.as_ptr(), std::ptr::null(), 1) == 0 {
                return None;
            }
            for relative in PROFILE_FONTS {
                let file = CString::new(profile.join(relative).as_os_str().as_bytes()).ok()?;
                if FcConfigAppFontAddFile(config.as_ptr(), file.as_ptr().cast()) == 0 {
                    tracing::warn!(font = %relative, "Cannot load caption font");
                    return None;
                }
            }
            pango_fc_font_map_set_config(map.as_ptr(), config.as_ptr());
        }
        Some(map)
    }
}

thread_local! {
    static FONT_MAP: OnceCell<Option<Owned>> = const { OnceCell::new() };
}

pub(super) fn rasterize(
    title: &str,
    width: u16,
    height: u16,
    background: u32,
    foreground: u32,
) -> Option<Vec<u8>> {
    rasterize_inner(title, width, height, background, foreground, None)
}

/// Center a system title in physical pixels. Preserve X11's left-aligned
/// layout and its existing font size in the public callback above.
pub(crate) fn system_title(
    title: &str,
    width: u16,
    height: u16,
    foreground: u32,
    scale: f64,
) -> Option<Vec<u8>> {
    rasterize_inner(title, width, height, 0xfafafc, foreground, Some(scale))
}

fn rasterize_inner(
    title: &str,
    width: u16,
    height: u16,
    background: u32,
    foreground: u32,
    center_scale: Option<f64>,
) -> Option<Vec<u8>> {
    if width == 0 || !(17..=120).contains(&height) {
        return None;
    }
    let title: String = title
        .chars()
        .filter(|ch| !ch.is_control())
        .take(512)
        .collect();
    if title.is_empty() {
        return None;
    }
    let (width, height) = (i32::from(width), i32::from(height));
    FONT_MAP.with(|cached| {
        let map = cached.get_or_init(font_map).as_ref()?;
        // Pango copies the text/description. Cairo owns the image allocation
        // until it is copied out, and its layout/context are dropped first.
        unsafe {
            let surface = Owned::new(
                cairo_image_surface_create(CAIRO_FORMAT_RGB24, width, height),
                cairo_surface_destroy,
            )?;
            if cairo_surface_status(surface.as_ptr()) != 0 {
                return None;
            }
            let cairo = Owned::new(cairo_create(surface.as_ptr()), cairo_destroy)?;
            let context = Owned::new(pango_font_map_create_context(map.as_ptr()), g_object_unref)?;
            let layout = Owned::new(pango_layout_new(context.as_ptr()), g_object_unref)?;
            let font = Owned::new(
                pango_font_description_from_string(
                    if center_scale.is_some() {
                        c"Inter Variable,Noto Sans CJK SC,DejaVu Sans,Noto Color Emoji Semi-Bold 10"
                    } else {
                        c"Inter Variable,Noto Sans CJK SC,DejaVu Sans,Noto Color Emoji 10"
                    }
                    .as_ptr(),
                ),
                pango_font_description_free,
            )?;
            pango_font_description_set_absolute_size(
                font.as_ptr(),
                13.0 * center_scale.unwrap_or(1.0) * f64::from(PANGO_SCALE),
            );
            pango_layout_set_font_description(layout.as_ptr(), font.as_ptr());
            pango_layout_set_width(layout.as_ptr(), width * PANGO_SCALE);
            pango_layout_set_single_paragraph_mode(layout.as_ptr(), 1);
            pango_layout_set_ellipsize(layout.as_ptr(), PANGO_ELLIPSIZE_END);
            pango_layout_set_text(layout.as_ptr(), title.as_ptr().cast(), title.len() as c_int);

            let component = |color: u32, shift: u32| f64::from((color >> shift) & 255) / 255.0;
            cairo_set_source_rgb(
                cairo.as_ptr(),
                component(background, 16),
                component(background, 8),
                component(background, 0),
            );
            cairo_paint(cairo.as_ptr());
            cairo_set_source_rgb(
                cairo.as_ptr(),
                component(foreground, 16),
                component(foreground, 8),
                component(foreground, 0),
            );
            let (mut text_width, mut text_height) = (0, 0);
            pango_layout_get_pixel_size(layout.as_ptr(), &mut text_width, &mut text_height);
            cairo_move_to(
                cairo.as_ptr(),
                if center_scale.is_some() {
                    f64::from((width - text_width).max(0) / 2)
                } else {
                    0.0
                },
                f64::from((height - text_height).max(0)) / 2.0,
            );
            pango_cairo_show_layout(cairo.as_ptr(), layout.as_ptr());
            if cairo_status(cairo.as_ptr()) != 0
                || cairo_image_surface_get_stride(surface.as_ptr()) != width * 4
            {
                return None;
            }
            cairo_surface_flush(surface.as_ptr());
            let pixels = NonNull::new(cairo_image_surface_get_data(surface.as_ptr()))?;
            let len = (width as usize) * (height as usize) * 4;
            Some(std::slice::from_raw_parts(pixels.as_ptr(), len).to_vec())
        }
    })
}
