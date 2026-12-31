// Adapted from Smithay Smallvil v0.7.0; see licenses/Smithay-MIT.txt.
use crate::{frame_trace::CommitSource, grabs::resize_grab, state::ClientState, Luma};
use smithay::{
    backend::renderer::utils::{on_commit_buffer_handler, with_renderer_surface_state},
    delegate_compositor, delegate_shm,
    reexports::wayland_server::{
        protocol::{wl_buffer, wl_surface::WlSurface},
        Client,
    },
    wayland::{
        buffer::BufferHandler,
        compositor::{
            get_parent, is_sync_subsurface, with_states, BufferAssignment, CompositorClientState,
            CompositorHandler, CompositorState, SurfaceAttributes,
        },
        seat::WaylandFocus,
        shm::{ShmHandler, ShmState},
    },
    xwayland::XWaylandClientData,
};

use super::xdg_shell;

mod shm_damage;

impl Luma {
    pub(crate) fn compositor_for_client(client: &Client) -> &CompositorClientState {
        if let Some(data) = client.get_data::<XWaylandClientData>() {
            &data.compositor_state
        } else {
            &client.get_data::<ClientState>().unwrap().compositor_state
        }
    }
}

impl CompositorHandler for Luma {
    fn compositor_state(&mut self) -> &mut CompositorState {
        &mut self.compositor_state
    }

    fn client_compositor_state<'a>(&self, client: &'a Client) -> &'a CompositorClientState {
        Self::compositor_for_client(client)
    }

    fn new_surface(&mut self, surface: &WlSurface) {
        self.send_scale(surface);
    }

    fn destroyed(&mut self, surface: &WlSurface) {
        use smithay::input::pointer::CursorImageStatus;
        self.retire_foreign_surface(surface);
        if matches!(&self.cursor.image, CursorImageStatus::Surface(current) if current == surface) {
            self.cursor.image = CursorImageStatus::default_named();
            self.needs_redraw = true;
        }
    }

    fn commit(&mut self, surface: &WlSurface) {
        let traced_at = self.frame_trace.commit_start();
        self.needs_redraw = true;
        let scan_deadline = self.input_damage_deadline(surface);
        let buffer_attached = with_states(surface, |states| {
            let mut cache = states.cached_state.get::<SurfaceAttributes>();
            let attrs = cache.current();
            if !matches!(attrs.buffer, Some(BufferAssignment::NewBuffer(_))) {
                return false;
            }
            if let Some(deadline) = scan_deadline {
                shm_damage::trim(states, attrs, || self.damage_now() < deadline);
            }
            true
        });
        let previous_view = if buffer_attached {
            None
        } else {
            with_renderer_surface_state(surface, |state| state.view()).flatten()
        };
        on_commit_buffer_handler::<Self>(surface);
        let mut root_contents_committed = false;
        let mut direct_toplevel = None;
        let synchronized = is_sync_subsurface(surface);
        if !synchronized || traced_at.is_some() {
            let mut root = surface.clone();
            while let Some(parent) = get_parent(&root) {
                root = parent;
            }
            let window = self
                .window_ids
                .keys()
                .find(|w| w.wl_surface().is_some_and(|s| *s == root))
                .cloned();
            if let Some(started) = traced_at {
                let source = match &window {
                    Some(window) if self.is_menu_bar(window) => CommitSource::MenuBar,
                    Some(window) if self.is_dock(window) => CommitSource::Dock,
                    Some(window) if self.is_shell(window) => CommitSource::OtherShell,
                    Some(_) => CommitSource::Application,
                    None => CommitSource::Unattributed,
                };
                self.frame_trace.commit(started, source);
            }
            // The launcher commits to an xdg_popup, outside the toplevel map.
            // Only its own new buffer can satisfy a pending scroll response.
            if window.is_none()
                && buffer_attached
                && *surface == root
                && self.remote_pointer_redraw.scrolling()
                && self
                    .active_shell_popup()
                    .is_some_and(|(_, popup)| popup == surface)
            {
                self.remote_pointer_redraw.committed(surface);
            }
            if let Some(window) = window.filter(|_| !synchronized) {
                let previous_extent = window.bbox().size;
                window.on_commit();
                // The same window can own a whole subsurface tree. Only its
                // own commit can configure the role or finish a resize.
                let direct = window.toplevel().filter(|top| top.wl_surface() == surface);
                let frame_changed = direct.is_some_and(|top| self.commit_decoration(&window, top));
                if let Some(top) = direct.filter(|top| !top.is_initial_configure_sent()) {
                    self.prepare_window_placement(&window);
                    self.update_window_scale(&window);
                    if !self.is_shell(&window) && !self.defer_files_startup_bounds(&window) {
                        let bounds = self
                            .window_layouts
                            .get(&window)
                            .and_then(|layout| self.layout_output(&window, layout))
                            .and_then(|output| self.output_work_area(&output))
                            .or_else(|| {
                                self.window_output(&window)
                                    .and_then(|o| self.output_work_area(o))
                            })
                            .map(|area| {
                                crate::xdg_decoration::client_area(
                                    area,
                                    crate::xdg_decoration::requested_height(self, &window),
                                )
                                .size
                            });
                        top.with_pending_state(|state| state.bounds = bounds);
                    }
                    self.configure_initial_window_layout(&window, top);
                }
                if window.toplevel().is_some()
                    && (self.mapped_windows.contains(&window)
                        || self.startup_fits.contains_key(&window))
                    && !self.window_has_buffer(&window)
                {
                    self.unmap_window(&window);
                    // Reinitialization starts on the client's next empty commit.
                    return;
                }
                if !self.defer_startup_fit(&window) {
                    self.handle_first_map(&window);
                    if frame_changed {
                        self.reflow_decoration(&window);
                    }
                    // A viewport change can prepare new contents using the
                    // same buffer. A commit on a child surface cannot do that
                    // for an acknowledged layout on the root.
                    root_contents_committed = *surface == root
                        && (buffer_attached
                            || with_renderer_surface_state(surface, |state| state.view())
                                .flatten()
                                != previous_view);
                    if root_contents_committed
                        && buffer_attached
                        && self.scrolling.profile.is_some()
                        && !self.is_shell(&window)
                    {
                        self.scrolling.note_buffer(&root);
                    }
                    let resized = root_contents_committed
                        && !previous_extent.is_empty()
                        && window.bbox().size != previous_extent;
                    self.apply_window_layout(
                        &window,
                        root_contents_committed,
                        resized.then_some(previous_extent),
                    );
                }
                if (self.remote_key_redraw.waiting() || self.remote_pointer_redraw.waiting())
                    && window.toplevel().is_some()
                {
                    let shell = self.is_shell(&window);
                    if !shell {
                        self.remote_key_redraw.committed(&root);
                    }
                    if root_contents_committed && (!shell || self.is_dock(&window)) {
                        self.remote_pointer_redraw.committed(&root);
                    }
                }
                if direct.is_some() {
                    direct_toplevel = Some(window);
                }
            }
        };

        xdg_shell::handle_commit(
            &mut self.popups,
            direct_toplevel.as_ref().and_then(|w| w.toplevel()),
            surface,
        );
        match self.popups.find_popup(surface) {
            Some(smithay::desktop::PopupKind::InputMethod(popup)) => {
                self.position_input_popup(&popup)
            }
            Some(smithay::desktop::PopupKind::Xdg(_)) => self.refresh_dock_hover(surface),
            None => {}
        }
        if let Some(window) = direct_toplevel {
            resize_grab::handle_commit(self, window, root_contents_committed);
        }
    }
}

impl BufferHandler for Luma {
    fn buffer_destroyed(&mut self, _buffer: &wl_buffer::WlBuffer) {}
}

impl ShmHandler for Luma {
    fn shm_state(&self) -> &ShmState {
        &self.shm_state
    }
}

delegate_compositor!(Luma);
delegate_shm!(Luma);
