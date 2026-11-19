//! Standard Wayland delivery for foreground authority issued with a launch.
use smithay::{
    delegate_xdg_activation,
    reexports::wayland_server::protocol::wl_surface::WlSurface,
    wayland::xdg_activation::{
        XdgActivationHandler, XdgActivationState, XdgActivationToken, XdgActivationTokenData,
    },
};

use crate::Luma;

pub(crate) struct LaunchToken(pub u64);

impl XdgActivationHandler for Luma {
    fn activation_state(&mut self) -> &mut XdgActivationState {
        &mut self.xdg_activation_state
    }

    fn token_created(&mut self, _: XdgActivationToken, _: XdgActivationTokenData) -> bool {
        // A client-provided serial does not carry Luma's launch authority.
        false
    }

    fn request_activation(
        &mut self,
        token: XdgActivationToken,
        data: XdgActivationTokenData,
        surface: WlSurface,
    ) {
        if let Some(launch) = data.user_data.get::<LaunchToken>() {
            if self.request_launch_activation(launch.0, &surface) {
                self.xdg_activation_state.remove_token(&token);
            }
        }
    }
}

delegate_xdg_activation!(Luma);
