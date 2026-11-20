//! One SDR encoding for the nested desktop and its Wayland surfaces.
use std::sync::Mutex;

use smithay::{
    output::{Output, WeakOutput},
    reexports::{
        wayland_protocols::wp::color_management::v1::server::{
            wp_color_management_output_v1::{self as output, WpColorManagementOutputV1},
            wp_color_management_surface_feedback_v1::{
                self as feedback, WpColorManagementSurfaceFeedbackV1,
            },
            wp_color_management_surface_v1::{self as surface, WpColorManagementSurfaceV1},
            wp_color_manager_v1::{self as manager, WpColorManagerV1},
            wp_image_description_creator_params_v1::{
                self as params, WpImageDescriptionCreatorParamsV1,
            },
            wp_image_description_info_v1::{self as info, WpImageDescriptionInfoV1},
            wp_image_description_v1::{self as image, WpImageDescriptionV1},
        },
        wayland_server::{
            backend::ClientId, protocol::wl_surface::WlSurface, Client, DataInit, Dispatch,
            DisplayHandle, GlobalDispatch, New, Resource, WEnum, Weak,
        },
    },
    wayland::compositor::{with_states, Cacheable},
};

use crate::Luma;

pub(crate) const ENCODING: &str = "srgb";
const SRGB_ID: u32 = 1;
const MIN_LUMINANCE: u32 = 2000;
const WHITE_LUMINANCE: u32 = 80;

#[derive(Clone, Copy, Default)]
struct SurfaceEncoding {
    explicit: bool,
}

impl Cacheable for SurfaceEncoding {
    fn commit(&mut self, _: &DisplayHandle) -> Self {
        *self
    }

    fn merge_into(self, into: &mut Self, _: &DisplayHandle) {
        *into = self;
    }
}

#[derive(Default)]
struct SurfaceObject(Mutex<Option<Weak<WpColorManagementSurfaceV1>>>);

pub(crate) struct ColorSurface(Weak<WlSurface>);

#[derive(Default)]
pub(crate) struct Parameters(Mutex<ParameterSet>);

#[derive(Default)]
struct ParameterSet {
    transfer: bool,
    primaries: bool,
    max_cll: Option<u32>,
    max_fall: Option<u32>,
}

pub(crate) enum ImageDescription {
    Ready { information: bool },
    Failed,
}

pub(crate) fn init(display: &DisplayHandle) {
    display.create_global::<Luma, WpColorManagerV1, _>(2, ());
}

pub(crate) fn explicit_srgb(surface: &WlSurface) -> bool {
    with_states(surface, |states| {
        states.cached_state.has::<SurfaceEncoding>()
            && states
                .cached_state
                .get::<SurfaceEncoding>()
                .current()
                .explicit
    })
}

fn set_encoding(surface: &WlSurface, explicit: bool) {
    with_states(surface, |states| {
        states
            .cached_state
            .get::<SurfaceEncoding>()
            .pending()
            .explicit = explicit
    });
}

fn transfer(version: u32) -> manager::TransferFunction {
    if version >= 2 {
        manager::TransferFunction::CompoundPower24
    } else {
        manager::TransferFunction::Srgb
    }
}

fn ready(data: &mut DataInit<'_, Luma>, id: New<WpImageDescriptionV1>, information: bool) {
    let image = data.init(id, ImageDescription::Ready { information });
    if image.version() >= 2 {
        image.ready2(0, SRGB_ID);
    } else {
        image.ready(SRGB_ID);
    }
}

fn failed(
    data: &mut DataInit<'_, Luma>,
    id: New<WpImageDescriptionV1>,
    cause: image::Cause,
    reason: &str,
) {
    data.init(id, ImageDescription::Failed)
        .failed(cause, reason.into());
}

impl GlobalDispatch<WpColorManagerV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        resource: New<WpColorManagerV1>,
        _: &(),
        data: &mut DataInit<'_, Self>,
    ) {
        let manager = data.init(resource, ());
        manager.supported_intent(manager::RenderIntent::Perceptual);
        manager.supported_feature(manager::Feature::Parametric);
        manager.supported_tf_named(transfer(manager.version()));
        manager.supported_primaries_named(manager::Primaries::Srgb);
        manager.done();
    }
}

impl Dispatch<WpColorManagerV1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        manager: &WpColorManagerV1,
        request: manager::Request,
        _: &(),
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        match request {
            manager::Request::GetOutput { id, output } => {
                data.init(
                    id,
                    Output::from_resource(&output).map(|output| output.downgrade()),
                );
            }
            manager::Request::GetSurface { id, surface } => with_states(&surface, |states| {
                states
                    .data_map
                    .insert_if_missing_threadsafe(SurfaceObject::default);
                let mut object = states
                    .data_map
                    .get::<SurfaceObject>()
                    .unwrap()
                    .0
                    .lock()
                    .unwrap();
                if object
                    .as_ref()
                    .is_some_and(|object| object.upgrade().is_ok())
                {
                    manager.post_error(
                        manager::Error::SurfaceExists,
                        "surface already has a color object",
                    );
                } else {
                    *object = Some(data.init(id, ColorSurface(surface.downgrade())).downgrade());
                }
            }),
            manager::Request::GetSurfaceFeedback { id, surface } => {
                data.init(id, ColorSurface(surface.downgrade()));
            }
            manager::Request::CreateParametricCreator { obj } => {
                data.init(obj, Parameters::default());
            }
            manager::Request::CreateIccCreator { .. }
            | manager::Request::CreateWindowsScrgb { .. }
            | manager::Request::CreateWindowsBt2100 { .. } => {
                manager.post_error(
                    manager::Error::UnsupportedFeature,
                    "only parametric SDR sRGB is available",
                );
            }
            // This backend advertises no protocol that can issue a reference.
            manager::Request::GetImageDescription {
                image_description, ..
            } => {
                failed(
                    data,
                    image_description,
                    image::Cause::Unsupported,
                    "no referenced image description",
                );
            }
            _ => {}
        }
    }
}

impl Dispatch<WpColorManagementOutputV1, Option<WeakOutput>> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        _: &WpColorManagementOutputV1,
        request: output::Request,
        output: &Option<WeakOutput>,
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        if let output::Request::GetImageDescription { image_description } = request {
            let active = output
                .as_ref()
                .and_then(WeakOutput::upgrade)
                .is_some_and(|output| state.space.outputs().any(|current| current == &output));
            if active {
                ready(data, image_description, true);
            } else {
                failed(
                    data,
                    image_description,
                    image::Cause::NoOutput,
                    "the output has been disconnected",
                );
            }
        }
    }
}

impl Dispatch<WpColorManagementSurfaceFeedbackV1, ColorSurface> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        feedback: &WpColorManagementSurfaceFeedbackV1,
        request: feedback::Request,
        surface: &ColorSurface,
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        if let feedback::Request::GetPreferred { image_description }
        | feedback::Request::GetPreferredParametric { image_description } = request
        {
            if surface.0.upgrade().is_ok() {
                ready(data, image_description, true);
            } else {
                feedback.post_error(feedback::Error::Inert, "surface has been destroyed");
            }
        }
    }
}

impl Dispatch<WpColorManagementSurfaceV1, ColorSurface> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        resource: &WpColorManagementSurfaceV1,
        request: surface::Request,
        bound: &ColorSurface,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        if matches!(request, surface::Request::Destroy) {
            return;
        }
        let Ok(surface) = bound.0.upgrade() else {
            resource.post_error(surface::Error::Inert, "surface has been destroyed");
            return;
        };
        match request {
            surface::Request::SetImageDescription {
                image_description,
                render_intent,
            } => {
                if !matches!(
                    image_description.data(),
                    Some(ImageDescription::Ready { .. })
                ) {
                    resource.post_error(
                        surface::Error::ImageDescription,
                        "image description is not ready",
                    );
                } else if render_intent != WEnum::Value(manager::RenderIntent::Perceptual) {
                    resource.post_error(
                        surface::Error::RenderIntent,
                        "only perceptual intent is supported",
                    );
                } else {
                    set_encoding(&surface, true);
                }
            }
            surface::Request::UnsetImageDescription => set_encoding(&surface, false),
            _ => {}
        }
    }

    fn destroyed(
        _: &mut Self,
        _: ClientId,
        resource: &WpColorManagementSurfaceV1,
        bound: &ColorSurface,
    ) {
        if let Ok(surface) = bound.0.upgrade() {
            with_states(&surface, |states| {
                let mut object = states
                    .data_map
                    .get::<SurfaceObject>()
                    .unwrap()
                    .0
                    .lock()
                    .unwrap();
                if object
                    .as_ref()
                    .is_some_and(|object| object.id() == resource.id())
                {
                    *object = None;
                    states
                        .cached_state
                        .get::<SurfaceEncoding>()
                        .pending()
                        .explicit = false;
                }
            });
        }
    }
}

impl Dispatch<WpImageDescriptionCreatorParamsV1, Parameters> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        creator: &WpImageDescriptionCreatorParamsV1,
        request: params::Request,
        parameters: &Parameters,
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        let mut values = parameters.0.lock().unwrap();
        match request {
            params::Request::SetTfNamed { tf } => {
                if values.transfer {
                    creator.post_error(
                        params::Error::AlreadySet,
                        "transfer function was already set",
                    );
                } else if tf != WEnum::Value(transfer(creator.version())) {
                    creator.post_error(
                        params::Error::InvalidTf,
                        "transfer function was not advertised",
                    );
                } else {
                    values.transfer = true;
                }
            }
            params::Request::SetPrimariesNamed { primaries } => {
                if values.primaries {
                    creator.post_error(params::Error::AlreadySet, "primaries were already set");
                } else if primaries != WEnum::Value(manager::Primaries::Srgb) {
                    creator.post_error(
                        params::Error::InvalidPrimariesNamed,
                        "primaries were not advertised",
                    );
                } else {
                    values.primaries = true;
                }
            }
            params::Request::SetMaxCll { max_cll } => values.max_cll = Some(max_cll),
            params::Request::SetMaxFall { max_fall } => values.max_fall = Some(max_fall),
            params::Request::Create { image_description } => {
                if !values.transfer || !values.primaries {
                    creator.post_error(
                        params::Error::IncompleteSet,
                        "set a transfer function and primaries first",
                    );
                } else if values
                    .max_cll
                    .zip(values.max_fall)
                    .is_some_and(|(cll, fall)| fall > cll)
                    || (creator.version() == 1
                        && [values.max_cll, values.max_fall]
                            .into_iter()
                            .flatten()
                            .any(|value| value == 0 || value > WHITE_LUMINANCE))
                {
                    creator.post_error(
                        params::Error::InvalidLuminance,
                        "light levels are outside the allowed range",
                    );
                } else if values.max_cll.is_some() || values.max_fall.is_some() {
                    failed(
                        data,
                        image_description,
                        image::Cause::Unsupported,
                        "content light metadata is unsupported",
                    );
                } else {
                    ready(data, image_description, false);
                }
            }
            _ => creator.post_error(
                params::Error::UnsupportedFeature,
                "parameter was not advertised",
            ),
        }
    }
}

impl Dispatch<WpImageDescriptionV1, ImageDescription> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        resource: &WpImageDescriptionV1,
        request: image::Request,
        description: &ImageDescription,
        _: &DisplayHandle,
        data: &mut DataInit<'_, Self>,
    ) {
        if let image::Request::GetInformation { information } = request {
            match description {
                ImageDescription::Ready { information: true } => {
                    let info = data.init(information, ());
                    let tf = transfer(resource.version());
                    // "done" destroys this object on the wire. The Rust
                    // backend installs new object data after dispatch returns.
                    state.loop_handle.insert_idle(move |_| {
                        if !info.is_alive() {
                            return;
                        }
                        info.primaries(
                            640000, 330000, 300000, 600000, 150000, 60000, 312700, 329000,
                        );
                        info.primaries_named(manager::Primaries::Srgb);
                        info.tf_named(tf);
                        info.luminances(MIN_LUMINANCE, WHITE_LUMINANCE, WHITE_LUMINANCE);
                        info.target_primaries(
                            640000, 330000, 300000, 600000, 150000, 60000, 312700, 329000,
                        );
                        info.target_luminance(MIN_LUMINANCE, WHITE_LUMINANCE);
                        info.done();
                    });
                }
                ImageDescription::Ready { information: false } => {
                    resource.post_error(
                        image::Error::NoInformation,
                        "client-created image descriptions do not expose information",
                    );
                }
                ImageDescription::Failed => {
                    resource.post_error(image::Error::NotReady, "image description is not ready")
                }
            }
        }
    }
}

impl Dispatch<WpImageDescriptionInfoV1, ()> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &WpImageDescriptionInfoV1,
        _: info::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
    }
}
