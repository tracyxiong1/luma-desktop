//! Report the complete logical desktop, including partially covered edge pixels.
//! Smithay still owns wl_output and sends the final done for each output update.
use crate::Luma;
use smithay::{
    output::{Mode, Output, Scale, WeakOutput},
    reexports::{
        wayland_protocols::xdg::xdg_output::zv1::server::{
            zxdg_output_manager_v1::{Request, ZxdgOutputManagerV1},
            zxdg_output_v1::{self, ZxdgOutputV1},
        },
        wayland_server::{
            backend::ClientId,
            delegate_global_dispatch,
            protocol::wl_output::{self, WlOutput},
            Client, DataInit, Dispatch, DisplayHandle, GlobalDispatch, New, Resource, Weak,
        },
    },
    utils::{Logical, Point, Size, Transform},
    wayland::output::{OutputManagerState, OutputUserData, WlOutputData},
};
use std::cell::RefCell;

struct Binding {
    listener: Weak<ZxdgOutputV1>,
    // Only v3 needs the exact wl_output binding to complete each batch.
    completion: Option<Weak<WlOutput>>,
    scale: f64,
}

#[derive(Default)]
struct Subscriptions {
    retired: bool,
    bindings: Vec<Binding>,
}

fn subscriptions(output: &Output) -> &RefCell<Subscriptions> {
    output.user_data().get_or_insert(RefCell::default)
}

pub(super) fn retire(output: &Output) {
    // A removed global can still be bound during the hotplug grace period.
    // Late binds receive its final snapshot, never updates from a replacement.
    let mut state = subscriptions(output).borrow_mut();
    state.retired = true;
    state.bindings.clear();
}

fn logical_size(mode: Mode, transform: Transform, scale: f64) -> Size<i32, Logical> {
    transform
        .transform_size(mode.size)
        .to_f64()
        .to_logical(scale)
        .to_i32_ceil()
}

fn client_units(value: i32, scale: f64) -> i32 {
    (f64::from(value) * scale).round() as i32
}

fn send_position(listener: &ZxdgOutputV1, pos: Point<i32, Logical>, scale: f64) {
    listener.logical_position(client_units(pos.x, scale), client_units(pos.y, scale));
}

fn send_size(listener: &ZxdgOutputV1, size: Size<i32, Logical>, scale: f64) {
    listener.logical_size(client_units(size.w, scale), client_units(size.h, scale));
}

/// Both the scale-only request and a full mode change publish a new scale.
pub(super) fn change(
    output: &Output,
    mode: Option<Mode>,
    transform: Option<Transform>,
    scale: f64,
    location: Option<Point<i32, Logical>>,
) {
    if let Some(state) = output.user_data().get::<RefCell<Subscriptions>>() {
        let size = mode.or_else(|| output.current_mode()).map(|mode| {
            logical_size(
                mode,
                transform.unwrap_or_else(|| output.current_transform()),
                scale,
            )
        });
        state.borrow_mut().bindings.retain_mut(|binding| {
            let Ok(listener) = binding.listener.upgrade() else {
                return false;
            };
            let Some(client) = listener.client() else {
                return false;
            };
            let factor = Luma::compositor_for_client(&client).client_scale();
            if let Some(size) = size {
                send_size(&listener, size, factor);
            }
            if location.is_some() || factor != binding.scale {
                send_position(
                    &listener,
                    location.unwrap_or_else(|| output.current_location()),
                    factor,
                );
            }
            binding.scale = factor;
            if binding.completion.is_none() {
                listener.done();
            }
            true
        });
    }
    output.change_current_state(mode, transform, Some(Scale::Fractional(scale)), location);
}

delegate_global_dispatch!(Luma: [WlOutput: WlOutputData] => OutputManagerState);

impl Dispatch<WlOutput, OutputUserData> for Luma {
    fn request(
        state: &mut Self,
        client: &Client,
        object: &WlOutput,
        request: wl_output::Request,
        data: &OutputUserData,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        <OutputManagerState as Dispatch<WlOutput, _, Self>>::request(
            state, client, object, request, data, display, init,
        );
    }

    fn destroyed(state: &mut Self, client: ClientId, object: &WlOutput, data: &OutputUserData) {
        if let Some(output) = Output::from_resource(object) {
            subscriptions(&output).borrow_mut().bindings.retain(|b| {
                b.completion
                    .as_ref()
                    .is_none_or(|wl| wl.id() != object.id())
            });
        }
        <OutputManagerState as Dispatch<WlOutput, _, Self>>::destroyed(state, client, object, data);
    }
}

impl GlobalDispatch<ZxdgOutputManagerV1, ()> for Luma {
    fn bind(
        _: &mut Self,
        _: &DisplayHandle,
        _: &Client,
        manager: New<ZxdgOutputManagerV1>,
        _: &(),
        init: &mut DataInit<'_, Self>,
    ) {
        init.init(manager, ());
    }
}

impl Dispatch<ZxdgOutputManagerV1, ()> for Luma {
    fn request(
        _: &mut Self,
        client: &Client,
        _: &ZxdgOutputManagerV1,
        request: Request,
        _: &(),
        _: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        let Request::GetXdgOutput { id, output: wl } = request else {
            return;
        };
        let output = Output::from_resource(&wl);
        let listener = init.init(id, output.as_ref().map(Output::downgrade));
        let Some(output) = output else { return };
        let scale = Self::compositor_for_client(client).client_scale();
        send_position(&listener, output.current_location(), scale);
        if let Some(mode) = output.current_mode() {
            let size = logical_size(
                mode,
                output.current_transform(),
                output.current_scale().fractional_scale(),
            );
            send_size(&listener, size, scale);
        }
        if listener.version() >= 2 {
            listener.name(output.name());
            listener.description(output.description());
        }
        // A v1 wl_output has no done event. Only this legacy pairing falls
        // back to xdg_output.done even for an xdg_output v3 listener.
        let completion = (listener.version() >= 3 && wl.version() >= 2).then(|| wl.downgrade());
        if completion.is_none() {
            listener.done();
        }
        if wl.version() >= 2 {
            wl.done();
        }
        let mut state = subscriptions(&output).borrow_mut();
        if !state.retired {
            state.bindings.push(Binding {
                listener: listener.downgrade(),
                completion,
                scale,
            });
        }
    }
}

impl Dispatch<ZxdgOutputV1, Option<WeakOutput>> for Luma {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &ZxdgOutputV1,
        _: zxdg_output_v1::Request,
        _: &Option<WeakOutput>,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
    }

    fn destroyed(_: &mut Self, _: ClientId, listener: &ZxdgOutputV1, owner: &Option<WeakOutput>) {
        if let Some(output) = owner.as_ref().and_then(WeakOutput::upgrade) {
            subscriptions(&output)
                .borrow_mut()
                .bindings
                .retain(|b| b.listener.id() != listener.id());
        }
    }
}
