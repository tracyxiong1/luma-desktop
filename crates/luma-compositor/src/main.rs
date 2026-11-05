// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
#![allow(irrefutable_let_patterns)]

mod control;
mod handlers;

mod grabs;
mod input;
mod state;
mod winit;

use smithay::reexports::{
    calloop::EventLoop,
    wayland_server::{Display, DisplayHandle},
};
pub use state::Luma;

pub struct CalloopData {
    state: Luma,
    display_handle: DisplayHandle,
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    if let Ok(env_filter) = tracing_subscriber::EnvFilter::try_from_default_env() {
        tracing_subscriber::fmt().with_env_filter(env_filter).init();
    } else {
        tracing_subscriber::fmt().init();
    }

    let mut event_loop: EventLoop<CalloopData> = EventLoop::try_new()?;

    let display: Display<Luma> = Display::new()?;
    let display_handle = display.handle();
    let state = Luma::new(&mut event_loop, display);

    let mut data = CalloopData {
        state,
        display_handle,
    };

    crate::winit::init_winit(&mut event_loop, &mut data)?;
    data.state.control = Some(control::Control::new()?);

    println!("LUMA_READY {}", data.state.socket_name.to_string_lossy());

    event_loop.run(None, &mut data, move |data| {
        // Protocol replies must flow even when there is no damaged frame.
        data.state.space.refresh();
        data.state.popups.cleanup();
        if let Some(mut control) = data.state.control.take() {
            control.pump(&mut data.state);
            data.state.control = Some(control);
        }
        if let Err(error) = data.display_handle.flush_clients() {
            tracing::warn!(%error, "Wayland client flush failed");
        }
    })?;

    Ok(())
}
