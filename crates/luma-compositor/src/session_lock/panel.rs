//! An output belongs to the lock role, even if its wl_output was rebound.
//! Only a live, attached target can be painted or receive input.
use crate::Luma;
use smithay::{
    backend::renderer::{buffer_dimensions, utils::with_renderer_surface_state},
    output::Output,
    reexports::{
        wayland_protocols::ext::session_lock::v1::server::{
            ext_session_lock_surface_v1::{
                Error as SurfaceError, ExtSessionLockSurfaceV1 as Role, Request,
            },
            ext_session_lock_v1::{Error, ExtSessionLockV1},
        },
        wayland_server::{
            protocol::{wl_output::WlOutput, wl_surface::WlSurface},
            Client, DataInit, Dispatch, DisplayHandle, New, Resource, Weak,
        },
    },
    utils::{Logical, Size, SERIAL_COUNTER},
    wayland::{
        compositor::{self, BufferAssignment, SurfaceAttributes},
        viewporter::ViewportCachedState,
    },
};
use std::sync::Mutex;

type Extent = Size<i32, Logical>;

#[derive(Default)]
struct Sizes {
    sent: Vec<(u32, Extent)>,
    accepted: Option<Extent>,
}

impl Sizes {
    fn offer(&mut self, size: Extent, serial: impl FnOnce() -> u32) -> Option<u32> {
        if self.sent.last().map(|pair| pair.1).or(self.accepted) == Some(size) {
            return None;
        }
        let serial = serial();
        self.sent.push((serial, size));
        Some(serial)
    }

    fn accept(&mut self, serial: u32) -> bool {
        // Consume in send order, including across a serial wrap.
        let Some(index) = self.sent.iter().position(|pair| pair.0 == serial) else {
            return false;
        };
        self.accepted = Some(self.sent[index].1);
        self.sent.drain(..=index);
        true
    }
}

// The wire role and its acks can outlive the lock, but cannot own the wl_surface.
struct RoleData {
    target: Weak<WlSurface>,
    sizes: Mutex<Sizes>,
}

fn sizes(role: &Role) -> &Mutex<Sizes> {
    &role.data::<RoleData>().expect("Luma lock role").sizes
}

pub(super) struct Panel {
    role: Role,
    target: Option<WlSurface>,
}

impl Panel {
    pub(super) fn reserved(&self) -> bool {
        self.role.is_alive()
    }

    pub(super) fn surface(&self) -> Option<&WlSurface> {
        self.target
            .as_ref()
            .filter(|s| self.reserved() && s.is_alive())
    }

    pub(super) fn refresh(&mut self, size: Option<Extent>) -> bool {
        let (Some(_), Some(size)) = (self.surface(), size) else {
            // Removing a target must blank the old content exactly once.
            return self.target.take().is_some();
        };
        let serial = sizes(&self.role)
            .lock()
            .unwrap()
            .offer(size, || SERIAL_COUNTER.next_serial().into());
        if let Some(serial) = serial {
            self.role.configure(serial, size.w as u32, size.h as u32);
        }
        false
    }
}

impl Luma {
    pub(super) fn create_lock_panel(
        &mut self,
        lock: &ExtSessionLockV1,
        id: New<Role>,
        surface: WlSurface,
        binding: WlOutput,
        init: &mut DataInit<'_, Self>,
    ) {
        // Initialize the wire object before responding on its parent lock.
        // Reserve an output and send configure only after admission.
        let role = init.init(
            id,
            RoleData {
                target: surface.downgrade(),
                sizes: Mutex::default(),
            },
        );
        if self.session_lock.owner.as_ref() != Some(lock) || !self.session_locked() {
            lock.post_error(
                Error::InvalidUnlock,
                "Only the active locker can create a surface",
            );
            return;
        }
        let Some(output) = Output::from_resource(&binding) else {
            lock.post_error(Error::DuplicateOutput, "Output no longer exists");
            return;
        };
        if self
            .session_lock
            .surfaces
            .iter()
            .any(|(o, p)| *o == output && p.reserved())
        {
            lock.post_error(Error::DuplicateOutput, "Output already has a lock role");
            return;
        }
        // give_role alone also accepts a second assignment of the same role.
        if compositor::get_role(&surface).is_some()
            || compositor::give_role(&surface, "ext_session_lock_surface_v1").is_err()
        {
            lock.post_error(Error::Role, "Lock panel requires a new surface");
            return;
        }
        let attached = compositor::with_states(&surface, |data| {
            let mut attrs = data.cached_state.get::<SurfaceAttributes>();
            matches!(attrs.pending().buffer, Some(BufferAssignment::NewBuffer(_)))
                || matches!(attrs.current().buffer, Some(BufferAssignment::NewBuffer(_)))
        });
        if attached || with_renderer_surface_state(&surface, |s| s.buffer().is_some()) == Some(true)
        {
            lock.post_error(Error::AlreadyConstructed, "Lock panel already has content");
            return;
        }
        let live = role.downgrade();
        compositor::add_pre_commit_hook::<Self, _>(&surface, move |_, _, target| {
            if let Ok(role) = live.upgrade() {
                let accepted = sizes(&role).lock().unwrap().accepted;
                if let Err(reason) = validate(target, accepted) {
                    role.post_error(reason, "Invalid lock panel commit");
                }
            }
        });
        let size = self.space.output_geometry(&output).map(|g| g.size);
        if size.is_some() {
            output.enter(&surface);
        }
        let mut panel = Panel {
            role,
            target: Some(surface),
        };
        panel.refresh(size);
        self.session_lock.surfaces.push((output, panel));
        self.needs_redraw = true;
    }
}

fn validate(target: &WlSurface, accepted: Option<Extent>) -> Result<(), SurfaceError> {
    let expected = accepted.ok_or(SurfaceError::CommitBeforeFirstAck)?;
    // A commit need not attach a new buffer. Apply the pending transform,
    // scale and viewport to whichever buffer this commit will display.
    let retained = with_renderer_surface_state(target, |state| {
        state
            .buffer_size()
            .map(|s| s.to_buffer(state.buffer_scale(), state.buffer_transform()))
    })
    .flatten();
    compositor::with_states(target, |data| {
        let mut attrs = data.cached_state.get::<SurfaceAttributes>();
        let pending = attrs.pending();
        let pixels = match &pending.buffer {
            None => retained.ok_or(SurfaceError::NullBuffer)?,
            Some(BufferAssignment::Removed) => return Err(SurfaceError::NullBuffer),
            Some(BufferAssignment::NewBuffer(buffer)) => {
                buffer_dimensions(buffer).ok_or(SurfaceError::DimensionsMismatch)?
            }
        };
        let mut viewport = data.cached_state.get::<ViewportCachedState>();
        let view = viewport.pending();
        let actual = if let Some(size) = view.dst {
            size.to_f64()
        } else if let Some(src) = view.src {
            src.size
        } else {
            pixels
                .to_logical(pending.buffer_scale, pending.buffer_transform.into())
                .to_f64()
        };
        if actual != expected.to_f64() {
            return Err(SurfaceError::DimensionsMismatch);
        }
        Ok(())
    })
}

impl Dispatch<Role, RoleData> for Luma {
    fn request(
        state: &mut Self,
        _: &Client,
        role: &Role,
        request: Request,
        data: &RoleData,
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        match request {
            Request::Destroy => {
                state.session_lock.surfaces.retain(|(_, p)| p.role != *role);
                state.needs_redraw = true;
            }
            Request::AckConfigure { serial } => {
                let recognized = data.sizes.lock().unwrap().accept(serial);
                if data.target.is_alive() && !recognized {
                    role.post_error(SurfaceError::InvalidSerial, "Unrecognized lock configure");
                }
            }
            _ => {}
        }
    }
}

#[test]
fn lock_offers_use_role_local_send_order() {
    let mut a = Sizes::default();
    let mut b = Sizes::default();
    let full = (960, 592).into();
    let small = (800, 480).into();
    assert_eq!(a.offer(full, || u32::MAX), Some(u32::MAX));
    assert_eq!(a.offer(full, || unreachable!()), None);
    assert_eq!(a.offer(small, || 1), Some(1));
    assert_eq!(a.offer(full, || 2), Some(2));
    assert!(!b.accept(1));
    assert_eq!(a.accepted, None);
    assert!(a.accept(1));
    assert!(!a.accept(u32::MAX) && !a.accept(1));
    assert_eq!(a.accepted, Some(small));
    assert!(a.accept(2));
    assert_eq!(a.accepted, Some(full));
    assert_eq!(a.offer(full, || unreachable!()), None);

    // A replacement at the same output size still needs its own first configure.
    assert_eq!(b.accepted, None);
    assert_eq!(b.offer(full, || 3), Some(3));
    assert!(b.accept(3));
    assert_eq!(b.accepted, Some(full));
}
