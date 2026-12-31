// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use std::{
    collections::{HashMap, HashSet},
    ffi::OsString,
    os::fd::AsFd,
    sync::Arc,
};

use crate::handlers::xdg_foreign::ForeignParents;
use indexmap::IndexMap;
use smithay::{
    desktop::{PopupManager, Space, Window, WindowSurfaceType},
    input::{Seat, SeatState},
    reexports::{
        calloop::{generic::Generic, EventLoop, Interest, LoopSignal, Mode, PostAction},
        wayland_server::{
            backend::{ClientData, ClientId, DisconnectReason},
            protocol::{wl_data_source::WlDataSource, wl_surface::WlSurface},
            Display, DisplayHandle, Weak,
        },
    },
    utils::{Logical, Point},
    wayland::{
        compositor::{CompositorClientState, CompositorState},
        fractional_scale::FractionalScaleManagerState,
        output::OutputManagerState,
        selection::{data_device::DataDeviceState, primary_selection::PrimarySelectionState},
        shell::xdg::XdgShellState,
        shm::ShmState,
        socket::ListeningSocketSource,
        viewporter::ViewporterState,
        xwayland_shell::XWaylandShellState,
    },
    xwayland::X11Wm,
};

pub(crate) struct PopupColumns {
    pub width: i32,
    pub left_height: i32,
    pub right_top: i32,
    pub right_height: i32,
}

pub struct Luma {
    pub input_method_pid: Arc<std::sync::atomic::AtomicI32>,
    pub input_method_connected: bool,
    pub needs_redraw: bool,
    pub(crate) cursor: crate::cursor::Cursor,
    pub pending_output: Option<crate::output::OutputRequest>,
    pub output_request_serial: u64,
    pub output_applied_serial: u64,
    pub output_presented_serial: u64,
    pub output_max_size: (i32, i32),
    pub(crate) display_profile: crate::output::DisplayProfile,
    pub(crate) output_preview: Option<crate::output::OutputPreview>,
    pub(crate) output_control: crate::output::OutputControl,
    pub(crate) virtual_secondary: Option<crate::output::VirtualSecondary>,
    pub control: Option<crate::control::Control>,
    pub(crate) screenshot: crate::screenshot::Screenshot,
    pub(crate) screencast: crate::screencast::Screencast,
    pub window_ids: HashMap<Window, u64>,
    pub applications: crate::applications::Applications,
    pub launch_intents: crate::launch_intents::LaunchIntents,
    pub window_owners: crate::window_owners::WindowOwners,
    pub next_client_generation: u64,
    pub xwayland_generation: u64,
    pub switcher: crate::switcher::Switcher,
    pub(crate) overview: crate::overview::Overview,
    pub(crate) grouped_work: crate::grouped_work::GroupedWork,
    pub(crate) dock_thumbnail: Option<crate::dock_thumbnail::DockThumbnail>,
    pub(crate) minimized_dock_previews: Option<crate::dock_thumbnail::MinimizedDockPreviews>,
    pub(crate) dock_output_layout: Option<crate::dock_visibility::DockOutputLayout>,
    pub(crate) dock_auto_hide: bool,
    pub(crate) dock_size: crate::dock_visibility::DockSize,
    pub(crate) dock_items: u32,
    pub(crate) dock_edge: crate::dock_visibility::DockEdge,
    pub(crate) dock_pointer_revealed: bool,
    pub(crate) fullscreen_dock_reveal: Option<crate::dock_visibility::FullscreenDockReveal>,
    pub(crate) menu_bar_auto_hide: crate::menu_bar_visibility::MenuBarAutoHide,
    pub(crate) menu_bar_reveal: Option<crate::menu_bar_visibility::MenuBarScene>,
    pub(crate) hot_corners: crate::hot_corners::HotCorners,
    pub(crate) desktop_slide: crate::desktop_slide::DesktopSlide,
    pub(crate) wallpaper_click: crate::wallpaper_click::WallpaperClick,
    pub(crate) title_bar_double_click: crate::xwayland::TitleBarDoubleClick,
    pub(crate) file_drag_motion_timer: Option<smithay::reexports::calloop::RegistrationToken>,
    pub(crate) file_drop_flush: Option<(ClientId, std::time::Instant)>,
    pub(crate) file_drag_entered: Option<std::time::Instant>,
    pub(crate) file_drag_outcome: Option<(u64, bool, Option<u128>)>,
    pub(crate) file_drag_start: Option<crate::shell_input::InputOrigin>,
    pub(crate) dock_file_drag_source: Option<Weak<WlDataSource>>,
    pub(crate) dock_folder_drop: crate::dock_folder_drop::FolderDrop,
    pub(crate) dock_thumbnail_cache: Option<crate::backend::DockThumbnailCache>,
    pub(crate) host_pointer_gesture: Option<crate::pointer_gestures::ActiveHostGesture>,
    pub(crate) browser_pinch: Option<crate::pointer_gestures::BrowserPinch>,
    pub(crate) deferred_pinch_end: Option<crate::pointer_gestures::DeferredPinchEnd>,
    pub workspaces: crate::workspaces::Workspaces,
    pub(crate) window_placements: crate::window_placement::WindowPlacements,
    pub system_keys: crate::switcher_input::SystemKeys,
    pub(crate) session_requests: Option<std::os::unix::net::UnixDatagram>,
    pub(crate) keyboard_layout: crate::keyboard_layout::KeyboardLayout,
    pub(crate) pending_keyboard_layout: Option<crate::keyboard_layout::PendingKeyboardLayout>,
    pub(crate) scrolling: crate::scrolling::Scrolling,
    pub(crate) shortcuts: crate::shortcuts::Shortcuts,
    pub native_host_keys: crate::native_host_keys::NativeHostKeys<crate::shell_input::InputOrigin>,
    pub dock_keyboard: crate::dock_keyboard::DockKeyboard,
    pub(crate) remote_clipboard: crate::remote_clipboard::RemoteClipboard,
    pub(crate) remote_text_input: crate::remote_text_input::RemoteTextInput,
    pub remote_input: crate::remote_input::RemoteInput,
    pub(crate) last_user_activity: Option<std::time::Instant>,
    pub(crate) narrow_headless_input: bool,
    #[cfg(test)]
    pub(crate) damage_clock: Option<Box<dyn Fn() -> std::time::Instant + Send + Sync>>,
    pub(crate) remote_key_redraw: crate::backend::RemoteInputRedraw,
    pub(crate) remote_pointer_redraw: crate::backend::RemoteInputRedraw,
    pub remote_return_target: Option<Window>,
    pub mapped_windows: HashSet<Window>,
    pub(crate) system_caption_ready: bool,
    pub(crate) ssd_enabled: bool,
    pub(crate) ssd_windows: HashSet<Window>,
    pub(crate) ssd_input: crate::ssd_input::SsdInput,
    pub(crate) window_store: crate::window_state::WindowStore,
    pub(crate) startup_fits: HashMap<Window, crate::startup_fit::StartupFit>,
    pub window_layouts: HashMap<Window, crate::window_layout::WindowLayout>,
    pub tile_preview: Option<crate::tiling::TilePreview>,
    pub(crate) tile_margins: bool,
    pub(crate) tile_by_dragging: bool,
    pub(crate) fill_by_dragging: bool,
    pub(crate) tile_with_alt: bool,
    // Keep the order of minimization across Shell replacements and relayouts.
    pub minimized_windows: IndexMap<Window, Point<i32, Logical>>,
    pub pending_activation: Option<crate::shell_actions::PendingActivation>,
    pub pressed_pointer_buttons: HashSet<u32>,
    pub(crate) x11_caption_press: Option<crate::xwayland::CaptionPress>,
    pub(crate) x11_title_clicks: crate::xwayland::TitleClicks,
    pub(crate) deferred_x11_captions: HashSet<Window>,
    pub(crate) touch_sequence: crate::touch::TouchSequence,
    pub(crate) screen_keyboard: crate::screen_keyboard::ScreenKeyboard,
    pub(crate) x11_group_modal_returns: HashMap<Window, (Window, u32)>,
    pub active_window: Option<Window>,
    pub next_window_id: u64,
    pub shell_identity: crate::shell_identity::ShellIdentity,
    pub shell_input: crate::shell_input::ShellInput,
    pub shell_actions: crate::shell_actions::ShellActions,
    pub shell_input_delivery: Option<crate::shell_input::InputDelivery>,
    pub shell_pid: Option<i32>,
    pub(crate) menu_bar_material: bool,
    pub(crate) dock_material_radius: Option<u32>,
    pub(crate) popup_columns: Option<(WlSurface, PopupColumns)>,
    pub(crate) popup_grid: bool,
    pub(crate) popup_material_radius: Option<u32>,
    pub(crate) background_effects: crate::background_effect::BackgroundEffects,
    pub(crate) session_lock: crate::session_lock::SessionProtection,
    pub rendered_frames: u64,
    pub render_backend: serde_json::Value,
    pub frame_trace: crate::frame_trace::FrameTrace,
    pub clipboard_generation: u64,
    pub(crate) clipboard_copy: Option<crate::clipboard_copy::ClipboardCopy>,
    pub(crate) departed_copies: crate::clipboard_copy::DepartedCopies,
    pub(crate) clipboard_snapshot: Option<crate::clipboard_snapshot::ClipboardSnapshot>,
    pub(crate) clipboard_retired_generation: Option<u64>,
    pub(crate) deferred_x11_clipboard: Option<Vec<String>>,
    pub(crate) deferred_x11_primary: Option<Vec<String>>,
    pub(crate) clipboard_history: crate::clipboard_history::ClipboardHistory,
    pub(crate) clipboard_menu: crate::clipboard_menu::ClipboardMenu,
    pub(crate) clipboard_reads: crate::clipboard_reads::ClipboardReads,
    pub(crate) protected_paste: Option<crate::protected_paste::ProtectedPaste>,
    pub primary_generation: u64,
    pub presented_windows: Vec<u64>,
    pub start_time: std::time::Instant,
    pub socket_name: OsString,
    pub display_handle: DisplayHandle,
    display: Option<Display<Self>>,

    pub space: Space<Window>,
    pub loop_signal: LoopSignal,
    pub loop_handle: smithay::reexports::calloop::LoopHandle<'static, Self>,

    // Smithay State
    pub compositor_state: CompositorState,
    pub fractional_scale_manager_state: FractionalScaleManagerState,
    pub viewporter_state: ViewporterState,
    pub xdg_shell_state: XdgShellState,
    pub(crate) foreign_parents: ForeignParents,
    pub xdg_activation_state: smithay::wayland::xdg_activation::XdgActivationState,
    pub(crate) client_activation: crate::xdg_activation::ClientActivation,
    pub _xdg_dialog_state: smithay::wayland::shell::xdg::dialog::XdgDialogState,
    pub shm_state: ShmState,
    pub output_manager_state: OutputManagerState,
    pub seat_state: SeatState<Luma>,
    pub data_device_state: DataDeviceState,
    pub primary_selection_state: PrimarySelectionState,
    pub popups: PopupManager,
    pub popup_grab: Option<smithay::desktop::PopupGrab<Self>>,
    pub(crate) menu_watches: Vec<crate::placement_protocol::MenuWatch>,
    pub shell_popup_focus: Option<crate::focus::ShellPopupFocus>,
    pub ime_keyboard_grab: Option<smithay::wayland::input_method::InputMethodKeyboardGrab>,
    pub ime_gate: crate::ime_gate::ImeGate,

    pub seat: Seat<Self>,
    pub xwayland_shell_state: XWaylandShellState,
    pub xwm: Option<X11Wm>,
    pub(crate) last_xwm_fence: u64,
    pub(crate) outgoing: crate::xwayland::Outgoing,
    pub(crate) xwayland_drop_target: Option<crate::xwayland::DropSite>,
    pub(crate) external_startups: crate::x11_startup_notifications::ExternalStartups,
    pub(crate) xwayland_file_offer: Option<crate::xwayland::FileOffer>,
    pub xdisplay: Option<u32>,
    pub(crate) xwayland_runtime: Option<crate::xwayland::XwaylandRuntime>,
}

impl Luma {
    pub fn new(
        event_loop: &mut EventLoop<'static, Luma>,
        display: Display<Self>,
        remote_input: crate::remote_input::RemoteInput,
    ) -> Result<Self, smithay::input::keyboard::Error> {
        let start_time = std::time::Instant::now();

        let dh = display.handle();

        let compositor_state = CompositorState::new::<Self>(&dh);
        crate::gtk_shell::init(&dh);
        crate::qt_appmenu::init(&dh);
        crate::shell_input::init(&dh);
        crate::dock_folder_drop::init(&dh);
        let input_method_pid = Arc::new(std::sync::atomic::AtomicI32::new(0));
        crate::handlers::text_input::init(&dh, input_method_pid.clone());
        let fractional_scale_manager_state = FractionalScaleManagerState::new::<Self>(&dh);
        let viewporter_state = ViewporterState::new::<Self>(&dh);
        smithay::wayland::cursor_shape::CursorShapeManagerState::new::<Self>(&dh);
        smithay::wayland::pointer_gestures::PointerGesturesState::new::<Self>(&dh);
        let xdg_shell_state = XdgShellState::new::<Self>(&dh);
        // Registration itself affects clients. Only opt in on a new test session.
        let ssd_enabled = !cfg!(test)
            && std::env::var_os("LUMA_EXPERIMENTAL_WAYLAND_SSD").as_deref()
                == Some(std::ffi::OsStr::new("1"));
        let foreign_parents = ForeignParents::new(&dh);
        let xdg_activation_state =
            smithay::wayland::xdg_activation::XdgActivationState::new::<Self>(&dh);
        let xdg_dialog_state =
            smithay::wayland::shell::xdg::dialog::XdgDialogState::new::<Self>(&dh);
        let shm_state = ShmState::new::<Self>(&dh, vec![]);
        let output_manager_state = OutputManagerState::new_with_xdg_output::<Self>(&dh);
        let mut seat_state = SeatState::new();
        let data_device_state = DataDeviceState::new::<Self>(&dh);
        let primary_selection_state = PrimarySelectionState::new::<Self>(&dh);
        let popups = PopupManager::default();
        let xwayland_shell_state = XWaylandShellState::new::<Self>(&dh);

        // A seat is a group of keyboards, pointer and touch devices.
        // A seat typically has a pointer and maintains a keyboard focus and a pointer focus.
        let mut seat: Seat<Self> = seat_state.new_wl_seat(&dh, "winit");

        // Notify clients that we have a keyboard, for the sake of the example we assume that keyboard is always present.
        // You may want to track keyboard hot-plug in real compositor.
        // Allow a deliberate hold before repeat, including IME cold startup.
        let keyboard_layout = crate::keyboard_layout::KeyboardLayout::startup();
        seat.add_keyboard(keyboard_layout.config(), 500, 25)?;

        // Notify clients that we have a pointer (mouse)
        // Here we assume that there is always pointer plugged in
        seat.add_pointer();
        seat.add_touch();

        // A space represents a two-dimensional plane. Windows and Outputs can be mapped onto it.
        //
        // Windows get a position and stacking order through mapping.
        // Outputs become views of a part of the Space and can be rendered via Space::render_output.
        let space = Space::default();

        // Unit tests drive anonymous socket pairs only. Never advertise the
        // test display in the user's XDG_RUNTIME_DIR.
        let socket_name = if cfg!(test) {
            OsString::new()
        } else {
            Self::init_wayland_listener(&display, event_loop)
        };

        // Get the loop signal, used to stop the event loop
        let loop_signal = event_loop.get_signal();

        Ok(Self {
            input_method_pid,
            input_method_connected: false,
            needs_redraw: true,
            cursor: Default::default(),
            pending_output: None,
            output_request_serial: 0,
            output_applied_serial: 0,
            output_presented_serial: 0,
            display_profile: Default::default(),
            output_preview: None,
            output_max_size: (1280, 800),
            output_control: crate::output::OutputControl::Local,
            virtual_secondary: None,
            control: None,
            window_ids: HashMap::new(),
            applications: Default::default(),
            launch_intents: Default::default(),
            window_owners: Default::default(),
            next_client_generation: 1,
            xwayland_generation: 1,
            switcher: Default::default(),
            overview: Default::default(),
            grouped_work: Default::default(),
            dock_thumbnail: None,
            minimized_dock_previews: None,
            dock_output_layout: None,
            dock_auto_hide: false,
            dock_size: Default::default(),
            dock_items: 0,
            dock_edge: Default::default(),
            dock_pointer_revealed: false,
            fullscreen_dock_reveal: None,
            menu_bar_auto_hide: Default::default(),
            menu_bar_reveal: None,
            hot_corners: Default::default(),
            desktop_slide: Default::default(),
            wallpaper_click: Default::default(),
            title_bar_double_click: Default::default(),
            file_drag_motion_timer: None,
            file_drop_flush: None,
            file_drag_entered: None,
            file_drag_outcome: None,
            file_drag_start: None,
            dock_file_drag_source: None,
            dock_folder_drop: Default::default(),
            dock_thumbnail_cache: None,
            host_pointer_gesture: None,
            browser_pinch: None,
            deferred_pinch_end: None,
            workspaces: Default::default(),
            window_placements: Default::default(),
            system_keys: crate::switcher_input::SystemKeys::for_input(&remote_input),
            session_requests: None,
            scrolling: Default::default(),
            dock_keyboard: Default::default(),
            remote_input,
            last_user_activity: None,
            narrow_headless_input: false,
            #[cfg(test)]
            damage_clock: None,
            remote_key_redraw: Default::default(),
            remote_pointer_redraw: Default::default(),
            remote_return_target: None,
            mapped_windows: HashSet::new(),
            window_store: Default::default(),
            startup_fits: HashMap::new(),
            minimized_windows: IndexMap::new(),
            window_layouts: HashMap::new(),
            tile_preview: None,
            tile_margins: false,
            tile_by_dragging: true,
            fill_by_dragging: false,
            tile_with_alt: true,
            pending_activation: None,
            pressed_pointer_buttons: HashSet::new(),
            system_caption_ready: false,
            ssd_enabled,
            ssd_windows: HashSet::new(),
            ssd_input: Default::default(),
            x11_caption_press: None,
            x11_title_clicks: Default::default(),
            deferred_x11_captions: HashSet::new(),
            touch_sequence: Default::default(),
            screen_keyboard: crate::screen_keyboard::ScreenKeyboard::new(),
            x11_group_modal_returns: HashMap::new(),
            active_window: None,
            next_window_id: 1,
            shell_identity: Default::default(),
            shell_input: Default::default(),
            native_host_keys: Default::default(),
            shortcuts: Default::default(),
            keyboard_layout,
            pending_keyboard_layout: None,
            shell_actions: Default::default(),
            shell_input_delivery: None,
            shell_pid: None,
            menu_bar_material: false,
            dock_material_radius: None,
            popup_columns: None,
            popup_grid: false,
            popup_material_radius: None,
            background_effects: Default::default(),
            session_lock: crate::session_lock::SessionProtection::new(&dh),
            screenshot: Default::default(),
            screencast: crate::screencast::Screencast::for_session(),
            rendered_frames: 0,
            render_backend: serde_json::Value::Null,
            frame_trace: Default::default(),
            clipboard_generation: 0,
            clipboard_copy: None,
            departed_copies: Default::default(),
            clipboard_snapshot: None,
            clipboard_retired_generation: None,
            deferred_x11_clipboard: None,
            deferred_x11_primary: None,
            clipboard_history: Default::default(),
            clipboard_menu: Default::default(),
            clipboard_reads: Default::default(),
            protected_paste: None,
            remote_clipboard: crate::remote_clipboard::RemoteClipboard::new(),
            remote_text_input: Default::default(),
            primary_generation: 0,
            presented_windows: Vec::new(),
            start_time,
            display_handle: dh,
            display: Some(display),

            space,
            loop_signal,
            loop_handle: event_loop.handle(),
            socket_name,

            compositor_state,
            fractional_scale_manager_state,
            viewporter_state,
            xdg_shell_state,
            foreign_parents,
            xdg_activation_state,
            client_activation: Default::default(),
            _xdg_dialog_state: xdg_dialog_state,
            shm_state,
            output_manager_state,
            seat_state,
            data_device_state,
            primary_selection_state,
            popups,
            popup_grab: None,
            menu_watches: Vec::new(),
            shell_popup_focus: None,
            ime_keyboard_grab: None,
            ime_gate: Default::default(),
            seat,
            xwayland_shell_state,
            xwm: None,
            last_xwm_fence: 0,
            outgoing: Default::default(),
            xwayland_drop_target: None,
            external_startups: Default::default(),
            xwayland_file_offer: None,
            xdisplay: None,
            xwayland_runtime: None,
        })
    }

    fn init_wayland_listener(
        display: &Display<Luma>,
        event_loop: &mut EventLoop<'static, Luma>,
    ) -> OsString {
        // Creates a new listening socket, automatically choosing the next available `wayland` socket name.
        let listening_socket = ListeningSocketSource::new_auto().unwrap();

        // Get the name of the listening socket.
        // Clients will connect to this socket.
        let socket_name = listening_socket.socket_name().to_os_string();

        let loop_handle = event_loop.handle();

        loop_handle
            .insert_source(listening_socket, move |client_stream, _, state| {
                let pid = rustix::net::sockopt::socket_peercred(&client_stream)
                    .ok()
                    .map(|credentials| credentials.pid.as_raw_nonzero().get());
                let Ok(connection) = client_stream.try_clone() else {
                    tracing::warn!("Cannot retain Wayland connection for revocation");
                    return;
                };
                let generation = state.next_client_generation;
                let Some(next) = generation.checked_add(1) else {
                    return;
                };
                state.next_client_generation = next;
                let instance = pid
                    .and_then(|p| state.launch_intents.instance_for_pid(p, generation))
                    .unwrap_or(0);
                // Inside the callback, you should insert the client into the display.
                //
                // You may also associate some data with the client when inserting the client.
                state
                    .display_handle
                    .insert_client(
                        client_stream,
                        Arc::new(ClientState {
                            generation,
                            launch_instance: std::sync::atomic::AtomicU64::new(instance),
                            placement_instance: std::sync::atomic::AtomicU64::new(instance),
                            was_shell: std::sync::atomic::AtomicBool::new(
                                pid.is_some() && pid == state.shell_pid,
                            ),
                            pid,
                            connection: Some(connection),
                            ..Default::default()
                        }),
                    )
                    .unwrap();
            })
            .expect("Failed to init the wayland event source.");

        // Keep the display available to input dispatch as well as calloop.
        let poll_fd = display.as_fd().try_clone_to_owned().unwrap();
        loop_handle
            .insert_source(
                Generic::new(poll_fd, Interest::READ, Mode::Level),
                |_, _, state| {
                    state.dispatch_wayland_requests();
                    Ok(PostAction::Continue)
                },
            )
            .unwrap();

        socket_name
    }

    pub(crate) fn dispatch_wayland_requests(&mut self) {
        // A Wayland callback may itself cause input cleanup. Never re-enter it.
        if let Some(mut display) = self.display.take() {
            let dispatched = display.dispatch_clients(self).unwrap();
            self.display = Some(display);
            // Smithay installs its grab after returning from started().
            if let Some(origin) = self.file_drag_start.take() {
                self.enter_stationary_file_target(origin);
            }
            // A receiver can request the URI list in a normal Wayland
            // dispatch well before release. Forward its pipe to the source
            // before other event sources or frame work delay that request.
            if dispatched != 0 {
                self.flush_file_drag();
            }
        }
    }

    pub fn surface_under(
        &self,
        pos: Point<f64, Logical>,
    ) -> Option<(crate::pointer_focus::PointerFocus, Point<f64, Logical>)> {
        if self.grouped_work_card_at(pos).is_some() {
            return None;
        }
        self.window_under(pos)
            .filter(|(window, _)| self.modal_target(window) == **window)
            .and_then(|(window, location)| {
                if window.x11_surface().is_some()
                    && self
                        .system_caption_rect(window)
                        .is_some_and(|bar| bar.to_f64().contains(pos))
                {
                    // The reserved XWM strip is not part of the X11 client.
                    return None;
                }
                let fit = self.presentation_fit(window);
                let client_point = fit.map_or(pos, |fit| fit.unproject(pos));
                let types = if crate::xdg_decoration::frame_rect(self, window)
                    .is_some_and(|rect| rect.to_f64().contains(pos))
                {
                    // A real popup can overlap the frame. Never route through
                    // a client's invisible resize margin to the root surface.
                    WindowSurfaceType::POPUP | WindowSurfaceType::SUBSURFACE
                } else {
                    WindowSurfaceType::ALL
                };
                let (surface, relative) =
                    window.surface_under(client_point - location.to_f64(), types)?;
                let origin = (relative + location).to_f64();
                Some(if let Some(fit) = fit {
                    crate::pointer_focus::PointerFocus::fitted(
                        surface,
                        pos,
                        fit.project(origin),
                        fit.scale,
                    )
                } else {
                    (surface.into(), origin)
                })
            })
    }
}

#[derive(Default)]
pub struct ClientState {
    pub(crate) locker: bool,
    pub generation: u64,
    pub launch_instance: std::sync::atomic::AtomicU64,
    pub placement_instance: std::sync::atomic::AtomicU64,
    pub was_shell: std::sync::atomic::AtomicBool,
    pub popup_fenced: std::sync::atomic::AtomicBool,
    pub pid: Option<i32>,
    // Retain a handle for immediate shutdown when a privileged grant is revoked.
    pub connection: Option<std::os::unix::net::UnixStream>,
    pub compositor_state: CompositorClientState,
}

impl ClientState {
    pub(crate) fn remember_placement(&self, instance: u64) -> bool {
        if instance == 0 {
            return false;
        }
        match self.placement_instance.compare_exchange(
            0,
            instance,
            std::sync::atomic::Ordering::Relaxed,
            std::sync::atomic::Ordering::Relaxed,
        ) {
            Ok(_) => true,
            Err(old) => old == instance,
        }
    }
}

impl ClientData for ClientState {
    fn initialized(&self, _client_id: ClientId) {}
    fn disconnected(&self, _client_id: ClientId, _reason: DisconnectReason) {}
}

#[cfg(test)]
mod decoration_wire;

#[cfg(test)]
mod foreign_wire;

#[cfg(test)]
mod input_popup_wire;

#[cfg(test)]
mod placement_tests {
    use super::ClientState;
    use std::sync::atomic::Ordering;
    #[test]
    fn placement_namespace_cannot_be_replaced_or_bind_metadata() {
        let client = ClientState::default();
        assert!(!client.remember_placement(0));
        assert!(client.remember_placement(2));
        assert!(client.remember_placement(2));
        assert!(!client.remember_placement(3));
        assert_eq!(client.placement_instance.load(Ordering::Relaxed), 2);
        assert_eq!(client.launch_instance.load(Ordering::Relaxed), 0);
    }
}
