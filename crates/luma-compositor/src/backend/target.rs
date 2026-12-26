//! Presentation targets for the shared Wayland scene and frame scheduler.
use smithay::{
    backend::{
        allocator::Fourcc,
        egl::{native::EGLSurfacelessDisplay, EGLContext, EGLDisplay},
        renderer::{
            gles::{GlesError, GlesRenderbuffer, GlesRenderer, GlesTarget},
            Bind, Offscreen,
        },
        winit::{self, WinitEvent, WinitEventLoop, WinitGraphicsBackend},
        SwapBuffersError,
    },
    reexports::{
        calloop::{
            ping::{make_ping, Ping, PingSource},
            EventLoop,
        },
        winit::{
            dpi::{LogicalSize, PhysicalSize},
            window::Window,
        },
    },
    utils::{Physical, Rectangle, Size},
};

use super::SceneRenderer;
use crate::output::MIN_DUAL_CANVAS_WIDTH;
use crate::Luma;

type Error = Box<dyn std::error::Error>;

pub(super) enum OutputBackend {
    Windowed(Box<WinitGraphicsBackend<SceneRenderer>>),
    Headless {
        renderer: Box<SceneRenderer>,
        target: GlesRenderbuffer,
        presented: bool,
        redraw: Ping,
    },
}

/// Properties of the selected presentation target. These do not change when
/// a viewer connects, when an input lease expires, or when an output is removed.
#[derive(serde::Serialize)]
pub(super) struct Capabilities {
    kind: &'static str,
    pub model: &'static str,
    host_window: bool,
    pub frame_export: bool,
    synchronous_resize: bool,
    pub damage_policy: DamagePolicy,
}

#[derive(PartialEq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum DamagePolicy {
    PersistentTarget,
    RetainedScene,
    FullRepaint,
}

pub(super) enum Events {
    Windowed(Box<WinitEventLoop>),
    Headless(PingSource),
}

impl Events {
    pub fn register(
        self,
        event_loop: &EventLoop<'static, Luma>,
        mut handle: impl FnMut(WinitEvent, &mut Luma) + 'static,
    ) -> Result<(), Error> {
        match self {
            Self::Windowed(events) => {
                event_loop
                    .handle()
                    .insert_source(*events, move |event, _, data| handle(event, data))?;
            }
            Self::Headless(events) => {
                event_loop
                    .handle()
                    .insert_source(events, move |_, _, data| handle(WinitEvent::Redraw, data))?;
            }
        }
        Ok(())
    }
}

impl OutputBackend {
    pub fn capabilities(&mut self) -> Capabilities {
        match self {
            Self::Windowed(host) => {
                let color = host.egl_surface().pixel_format();
                let retain_host = (color.color_bits, color.alpha_bits) == (24, 8)
                    && !host.renderer().egl_context().display().supports_damage()
                    && std::env::var_os("LIBGL_ALWAYS_SOFTWARE").as_deref()
                        == Some(std::ffi::OsStr::new("1"));
                Capabilities {
                    kind: "winit",
                    model: "Winit",
                    host_window: true,
                    frame_export: false,
                    synchronous_resize: false,
                    damage_policy: if retain_host {
                        DamagePolicy::RetainedScene
                    } else {
                        DamagePolicy::FullRepaint
                    },
                }
            }
            Self::Headless { .. } => Capabilities {
                kind: "headless",
                model: "Headless",
                host_window: false,
                frame_export: true,
                synchronous_resize: true,
                damage_policy: DamagePolicy::PersistentTarget,
            },
        }
    }

    pub fn report(&mut self, capabilities: &Capabilities) -> serde_json::Value {
        let egl = self.renderer().egl_context().display();
        let mut report = serde_json::json!(capabilities);
        report["egl_version"] = serde_json::json!(egl.get_egl_version());
        report["supports_damage"] = egl.supports_damage().into();
        report["damage_extensions"] = egl
            .extensions()
            .iter()
            .filter(|name| {
                matches!(
                    name.as_str(),
                    "EGL_EXT_buffer_age"
                        | "EGL_KHR_swap_buffers_with_damage"
                        | "EGL_EXT_swap_buffers_with_damage"
                )
            })
            .cloned()
            .map(serde_json::Value::String)
            .collect();
        report
    }

    pub fn init(
        saved_size: Option<Size<i32, Physical>>,
        dual_output: bool,
    ) -> Result<(Self, Events), Error> {
        if std::env::var_os("LUMA_HEADLESS").is_none() {
            let mut attributes = Window::default_attributes()
                .with_title("Luma Desktop")
                .with_inner_size(LogicalSize::new(1280.0, 800.0));
            if let Some(size) = saved_size {
                attributes =
                    attributes.with_inner_size(PhysicalSize::new(size.w as u32, size.h as u32));
            }
            if dual_output {
                attributes = attributes
                    .with_min_inner_size(PhysicalSize::new(MIN_DUAL_CANVAS_WIDTH as u32, 480));
            }
            let (backend, events) = winit::init_from_attributes(attributes)?;
            return Ok((
                Self::Windowed(Box::new(backend)),
                Events::Windowed(Box::new(events)),
            ));
        }

        // SAFETY: the surfaceless platform owns no borrowed window or native handles.
        let display = unsafe { EGLDisplay::new(EGLSurfacelessDisplay)? };
        let context = EGLContext::new(&display)?;
        // SAFETY: this fresh context is owned exclusively by the event-loop renderer.
        let mut renderer = Box::new(SceneRenderer::from(unsafe { GlesRenderer::new(context)? }));
        let target = Self::allocate(
            &mut renderer,
            saved_size.unwrap_or_else(|| (1280, 800).into()),
        )?;
        let (redraw, events) = make_ping()?;
        Ok((
            Self::Headless {
                renderer,
                target,
                presented: false,
                redraw,
            },
            Events::Headless(events),
        ))
    }

    fn allocate(
        renderer: &mut GlesRenderer,
        size: Size<i32, Physical>,
    ) -> Result<GlesRenderbuffer, GlesError> {
        let mut target = renderer.create_buffer(Fourcc::Abgr8888, (size.w, size.h).into())?;
        // Check framebuffer completeness before announcing the new output mode.
        renderer.bind(&mut target)?;
        Ok(target)
    }

    pub fn renderer(&mut self) -> &mut SceneRenderer {
        match self {
            Self::Windowed(backend) => backend.renderer(),
            Self::Headless { renderer, .. } => renderer,
        }
    }

    pub fn window(&self) -> Option<&Window> {
        match self {
            Self::Windowed(backend) => Some(backend.window()),
            Self::Headless { .. } => None,
        }
    }

    pub fn size(&self) -> Size<i32, Physical> {
        match self {
            Self::Windowed(backend) => backend.window_size(),
            Self::Headless { target, .. } => (target.size().w, target.size().h).into(),
        }
    }

    /// Headless resize is synchronous. Windowed modes wait for the host resize event.
    pub fn request_size(&mut self, size: Size<i32, Physical>) -> Result<bool, GlesError> {
        match self {
            Self::Windowed(backend) => {
                let _ = backend
                    .window()
                    .request_inner_size(PhysicalSize::new(size.w as u32, size.h as u32));
                Ok(false)
            }
            Self::Headless {
                renderer,
                target,
                presented,
                ..
            } => {
                if (target.size().w, target.size().h) != (size.w, size.h) {
                    *target = Self::allocate(renderer, size)?;
                    *presented = false;
                }
                Ok(true)
            }
        }
    }

    // A headless target has no swap chain. A resize can replace it even
    // when two size changes between frames restore the original dimensions.
    pub fn has_previous_frame(&self) -> bool {
        matches!(
            self,
            Self::Headless {
                presented: true,
                ..
            }
        )
    }

    pub fn request_redraw(&self) {
        match self {
            Self::Windowed(backend) => backend.window().request_redraw(),
            Self::Headless { redraw, .. } => redraw.ping(),
        }
    }

    pub fn bind(&mut self) -> Result<(&mut SceneRenderer, GlesTarget<'_>), SwapBuffersError> {
        match self {
            Self::Windowed(backend) => backend.bind(),
            Self::Headless {
                renderer, target, ..
            } => {
                let framebuffer = renderer.bind(target)?;
                Ok((renderer, framebuffer))
            }
        }
    }

    pub fn submit(&mut self, damage: &[Rectangle<i32, Physical>]) -> Result<(), SwapBuffersError> {
        // Offscreen rendering finishes in the scene pass. There is no surface to swap.
        match self {
            Self::Windowed(backend) => backend.submit(Some(damage))?,
            Self::Headless { presented, .. } => *presented = true,
        }
        Ok(())
    }
}
