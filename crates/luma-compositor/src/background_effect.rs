//! Region hints from ext-background-effect-v1. The renderer owns all pixels.
use std::sync::Mutex;

use smithay::{
    backend::renderer::utils::with_renderer_surface_state,
    reexports::{
        wayland_protocols::ext::background_effect::v1::server::{
            ext_background_effect_manager_v1::{self as manager, ExtBackgroundEffectManagerV1},
            ext_background_effect_surface_v1::{self as effect, ExtBackgroundEffectSurfaceV1},
        },
        wayland_server::{
            backend::ClientId, protocol::wl_surface::WlSurface, Client, DataInit, Dispatch,
            DisplayHandle, GlobalDispatch, New, Resource, Weak,
        },
    },
    utils::{Logical, Rectangle},
    wayland::compositor::{get_region_attributes, with_states, Cacheable, RectangleKind},
};

use crate::Luma;

const MAX_OPERATIONS: usize = 32;
const MAX_RECTANGLES: usize = 16;
const COORDINATE_LIMIT: i64 = 32768;

#[derive(Default)]
pub(crate) struct BackgroundEffects {
    requested: bool,
    renderer_failed: bool,
    managers: Vec<Weak<ExtBackgroundEffectManagerV1>>,
}

impl BackgroundEffects {
    pub(crate) fn enabled(&self) -> bool {
        self.requested && !self.renderer_failed
    }

    fn capabilities(&self) -> manager::Capability {
        if self.enabled() {
            manager::Capability::Blur
        } else {
            manager::Capability::empty()
        }
    }

    pub(crate) fn set_enabled(&mut self, enabled: bool) -> bool {
        let previous = self.enabled();
        self.requested = enabled;
        self.publish_if_changed(previous)
    }

    pub(crate) fn renderer_failed(&mut self) -> bool {
        let previous = self.enabled();
        self.renderer_failed = true;
        self.publish_if_changed(previous)
    }

    fn publish_if_changed(&mut self, previous: bool) -> bool {
        if previous == self.enabled() {
            return false;
        }
        let capabilities = self.capabilities();
        self.managers.retain(|manager| {
            if let Ok(manager) = manager.upgrade() {
                manager.capabilities(capabilities);
                true
            } else {
                false
            }
        });
        true
    }
}

#[derive(Clone, Default)]
struct BlurRegion(Vec<Rectangle<i32, Logical>>);

impl Cacheable for BlurRegion {
    fn commit(&mut self, _: &DisplayHandle) -> Self {
        self.clone()
    }

    fn merge_into(self, into: &mut Self, _: &DisplayHandle) {
        *into = self;
    }
}

#[derive(Default)]
struct SurfaceEffect(Mutex<Option<Weak<ExtBackgroundEffectSurfaceV1>>>);

pub(crate) struct EffectSurface(Weak<WlSurface>);

pub(crate) fn init(display: &DisplayHandle) {
    display.create_global::<Luma, ExtBackgroundEffectManagerV1, _>(1, ());
}

pub(crate) fn committed_region(surface: &WlSurface) -> Vec<Rectangle<i32, Logical>> {
    let region = with_states(surface, |states| {
        if !states.cached_state.has::<BlurRegion>() {
            return Vec::new();
        }
        states.cached_state.get::<BlurRegion>().current().0.clone()
    });
    if region.is_empty() {
        return region;
    }
    let Some(size) = with_renderer_surface_state(surface, |state| state.surface_size()).flatten()
    else {
        return Vec::new();
    };
    let bounds = Rectangle::from_size(size);
    region
        .into_iter()
        .filter_map(|rect| rect.intersection(bounds))
        .collect()
}

fn normalize(operations: &[(RectangleKind, Rectangle<i32, Logical>)]) -> BlurRegion {
    if operations.len() > MAX_OPERATIONS {
        return BlurRegion::default();
    }
    let clip = |value: i64| value.clamp(-COORDINATE_LIMIT, COORDINATE_LIMIT) as i32;
    let mut region = Vec::new();
    for (kind, rect) in operations {
        let x = clip(i64::from(rect.loc.x));
        let y = clip(i64::from(rect.loc.y));
        let right = clip(i64::from(rect.loc.x) + i64::from(rect.size.w));
        let bottom = clip(i64::from(rect.loc.y) + i64::from(rect.size.h));
        if right <= x || bottom <= y {
            continue;
        }
        let rect = Rectangle::new((x, y).into(), (right - x, bottom - y).into());
        match kind {
            RectangleKind::Add => {
                let added = rect.subtract_rects(region.iter().copied());
                region.extend(added);
            }
            RectangleKind::Subtract => {
                region = Rectangle::subtract_rects_many(region, [rect]);
            }
        }
        if region.len() > MAX_RECTANGLES {
            return BlurRegion::default();
        }
    }
    BlurRegion(region)
}

impl GlobalDispatch<ExtBackgroundEffectManagerV1, ()> for Luma {
    fn bind(
        state: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<ExtBackgroundEffectManagerV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        let resource = data.init(resource, ());
        resource.capabilities(state.background_effects.capabilities());
        state.background_effects.managers.push(resource.downgrade());
    }
}

impl Dispatch<ExtBackgroundEffectManagerV1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        manager: &ExtBackgroundEffectManagerV1,
        request: manager::Request,
        _: &(),
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        if let manager::Request::GetBackgroundEffect { id, surface } = request {
            with_states(&surface, |states| {
                states
                    .data_map
                    .insert_if_missing_threadsafe(SurfaceEffect::default);
                let mut effect = states
                    .data_map
                    .get::<SurfaceEffect>()
                    .unwrap()
                    .0
                    .lock()
                    .unwrap();
                if effect
                    .as_ref()
                    .is_some_and(|effect| effect.upgrade().is_ok())
                {
                    manager.post_error(
                        manager::Error::BackgroundEffectExists,
                        "surface already has a background effect",
                    );
                } else {
                    *effect = Some(
                        data.init(id, EffectSurface(surface.downgrade()))
                            .downgrade(),
                    );
                }
            });
        }
    }

    fn destroyed(state: &mut Self, _: ClientId, resource: &ExtBackgroundEffectManagerV1, _: &()) {
        state
            .background_effects
            .managers
            .retain(|manager| manager.id() != resource.id() && manager.upgrade().is_ok());
    }
}

impl Dispatch<ExtBackgroundEffectSurfaceV1, EffectSurface> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        effect: &ExtBackgroundEffectSurfaceV1,
        request: effect::Request,
        data: &EffectSurface,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        if let effect::Request::SetBlurRegion { region } = request {
            let Ok(surface) = data.0.upgrade() else {
                effect.post_error(
                    effect::Error::SurfaceDestroyed,
                    "surface has been destroyed",
                );
                return;
            };
            let region = region
                .map(|region| normalize(&get_region_attributes(&region).rects))
                .unwrap_or_default();
            with_states(&surface, |states| {
                *states.cached_state.get::<BlurRegion>().pending() = region
            });
        }
    }

    fn destroyed(
        _: &mut Self,
        _: ClientId,
        _: &ExtBackgroundEffectSurfaceV1,
        data: &EffectSurface,
    ) {
        if let Ok(surface) = data.0.upgrade() {
            with_states(&surface, |states| {
                *states
                    .data_map
                    .get::<SurfaceEffect>()
                    .unwrap()
                    .0
                    .lock()
                    .unwrap() = None;
                *states.cached_state.get::<BlurRegion>().pending() = BlurRegion::default();
            });
        }
    }
}
