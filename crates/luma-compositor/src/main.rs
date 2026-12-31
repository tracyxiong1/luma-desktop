// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
#![allow(irrefutable_let_patterns)]

mod ssd_input;
mod xdg_decoration;

mod applications;
mod background_effect;
mod clipboard_copy;
mod clipboard_history;
mod clipboard_menu;
mod clipboard_reads;
mod clipboard_snapshot;
mod color_management;
mod control;
mod cursor;
mod dock_folder_drop;
mod dock_keyboard;
mod dock_thumbnail;
mod dock_visibility;
mod focus;
mod frame_trace;
mod grouped_work;
mod handlers;

mod backend;
mod content_input;
mod desktop_slide;
mod grabs;
mod gtk_shell;
mod hot_corners;
mod ime_gate;
mod input;
mod keyboard_layout;
mod launch_intents;
mod logind_lock;
mod menu_bar_visibility;
mod modal;
mod native_host_keys;
mod output;
mod overview;
mod placement_protocol;
mod pointer_focus;
mod pointer_gestures;
mod profile_storage;
mod protected_paste;
mod qt_appmenu;
mod remote_clipboard;
mod remote_clipboard_png;
mod remote_input;
mod remote_seat;
mod remote_seat_events;
mod remote_text_input;
mod remote_windows;
mod render;
mod screen_keyboard;
mod screencast;
mod screenshot;
mod scrolling;
mod session_lock;
mod session_watchdog;
mod shell_actions;
mod shell_gestures;
mod shell_identity;
mod shell_input;
mod shell_panel;
mod shell_tap;
mod shortcuts;
mod startup_fit;
mod state;
mod switcher;
mod switcher_input;
mod tiling;
mod touch;
mod touch_workspace;
mod wallpaper_click;
mod window_controls;
mod window_layout;
mod window_owners;
mod window_placement;
mod window_state;
mod workspace_storage;
mod workspaces;
mod x11_layout;
mod x11_startup_notifications;
mod xdg_activation;
mod xwayland;

use smithay::reexports::{
    calloop::{
        signals::{Signal, Signals},
        EventLoop,
    },
    wayland_server::Display,
};
pub use state::Luma;

// A child inherits even CLOEXEC pipes between fork and exec. Keep that
// interval out of tests that need immediate EOF after a local descriptor drop.
#[cfg(test)]
static TEST_PROCESS_SPAWN: std::sync::RwLock<()> = std::sync::RwLock::new(());

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let remote_input = remote_input::RemoteInput::from_env()?;
    if std::env::var("LUMA_REMOTE_LOCK_ON_LEAVE").as_deref() == Ok("1")
        && (!remote_input.enabled() || std::env::var_os("LUMA_SESSION_LOCKER").is_none())
    {
        return Err("remote lock on leave requires a remote session and a locker".into());
    }
    // Block handled signals before rendering libraries create worker threads.
    let signals = Signals::new(&[Signal::SIGTERM, Signal::SIGINT, Signal::SIGUSR1])?;
    if let Ok(env_filter) = tracing_subscriber::EnvFilter::try_from_default_env() {
        tracing_subscriber::fmt().with_env_filter(env_filter).init();
    } else {
        tracing_subscriber::fmt().init();
    }

    let mut event_loop: EventLoop<Luma> = EventLoop::try_new()?;
    let session_requests = session_watchdog::install(&event_loop.handle())?;
    logind_lock::install(&event_loop.handle())?;
    screenshot::install(&event_loop.handle())?;
    screencast::install(&event_loop.handle())?;
    #[cfg(feature = "gesture-test-host")]
    pointer_gestures::test_host::install(&event_loop.handle())?;

    let display: Display<Luma> = Display::new()?;
    let mut data = Luma::new(&mut event_loop, display, remote_input)?;
    data.session_requests = session_requests;
    data.remote_clipboard.bind_png()?;
    if let Some(path) = std::env::var_os("LUMA_SCROLL_PREFERENCE_PATH") {
        data.scrolling.restore(path.into());
    }
    if let Some(path) = std::env::var_os("LUMA_SHORTCUT_PREFERENCE_PATH") {
        data.shortcuts.restore(path.into());
    }
    if let Some(path) = std::env::var_os("LUMA_WORKSPACE_LAYOUT_PATH") {
        data.workspaces.restore(path.into());
    }
    // Live layout is available even when persistent slots are disabled.
    placement_protocol::init(&data.display_handle);
    if let Some(path) = std::env::var_os("LUMA_WINDOW_PLACEMENT_PATH") {
        data.window_placements.restore(path.into());
        if data.window_placements.enabled() {
            data.window_placements
                .reconcile_workspaces(&data.workspaces);
        }
    }

    let schedule_redraw = crate::backend::init_output(&mut event_loop, &mut data)?;
    let recovery_lock_ready = match std::env::var("LUMA_RECOVERY_START_LOCKED").as_deref() {
        Ok("1") => data.start_session_lock(),
        Ok("wait_for_logind") => data.wait_for_logind_in_recovery(),
        _ => true,
    };
    if !recovery_lock_ready {
        return Err("a session locker is required to start a protected recovery".into());
    }
    color_management::init(&data.display_handle);
    background_effect::init(&data.display_handle);
    data.control = Some(control::Control::new(
        data.remote_input
            .uses_control_events()
            .then_some(&data.loop_handle),
    )?);
    event_loop
        .handle()
        .insert_source(signals, |event, _, state| {
            if event.signal() == Signal::SIGUSR1 {
                state.retry_xwayland();
            } else {
                state.loop_signal.stop();
            }
        })?;
    if std::env::var_os("LUMA_XWAYLAND_AUTH").is_some() {
        data.start_xwayland()?;
    }

    println!("LUMA_READY {}", data.socket_name.to_string_lossy());

    let result = event_loop.run(None, &mut data, move |data| {
        // Protocol replies must flow even when there is no damaged frame.
        data.expire_ime_click();
        data.space.refresh();
        data.popups.cleanup();
        data.refresh_input_popups();
        data.cleanup_popup_grab();
        data.refresh_keyboard_grab();
        data.refresh_ime_gate();
        data.refresh_copy_switch();
        data.refresh_clipboard_history();
        data.refresh_clipboard_snapshot();
        data.refresh_protected_paste();
        data.refresh_clipboard_reads();
        data.remote_clipboard.refresh_read(&data.loop_handle);
        data.maintain_window_owner_tracking();
        data.refresh_deferred_x11_captions();
        data.apply_cached_x11_layouts();
        if let Some(mut control) = data.control.take() {
            control.pump(data);
            data.control = Some(control);
        }
        data.refresh_client_activation();
        data.refresh_x11_startups();
        data.refresh_external_startups();
        data.refresh_menu_decorations();
        data.flush_desktop_clients();
        schedule_redraw(data);
    });
    data.shutdown_xwayland();
    result?;

    Ok(())
}
