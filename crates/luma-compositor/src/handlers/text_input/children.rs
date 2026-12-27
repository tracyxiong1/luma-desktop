//! Retire input-method-v2 popup and keyboard objects with their parent.
use super::{
    Client, ClientId, DataInit, Dispatch, DisplayHandle, InertChild, InputMethodKeyboardUserData,
    InputMethodManagerState, InputMethodPopupSurfaceUserData, InputMethodUserData, Luma, Resource,
    ZwpInputMethodKeyboardGrabV2, ZwpInputMethodV2, ZwpInputPopupSurfaceV2,
};
use smithay::reexports::wayland_server::backend::{protocol::same_interface, ObjectId};

// Server-side destruction queues the ordinary callback. Finish the
// seat cleanup before another method can acquire a grab in the same
// dispatch. Never repeat it against a replacement.
pub(super) struct MethodChild;

impl<I: Resource, U> Dispatch<I, U, Luma> for MethodChild
where
    InputMethodManagerState: Dispatch<I, U, Luma>,
{
    fn request(
        state: &mut Luma,
        client: &Client,
        child: &I,
        request: I::Request,
        data: &U,
        display: &DisplayHandle,
        init: &mut DataInit<'_, Luma>,
    ) {
        <InputMethodManagerState as Dispatch<I, U, Luma>>::request(
            state, client, child, request, data, display, init,
        );
    }

    fn destroyed(state: &mut Luma, client: ClientId, child: &I, data: &U) {
        if !state.ime_gate.retired_children.remove(&child.id()) {
            <InputMethodManagerState as Dispatch<I, U, Luma>>::destroyed(
                state, client, child, data,
            );
        }
    }
}

fn retire<I: Resource, U: 'static>(
    state: &mut Luma,
    client: &Client,
    method: &ZwpInputMethodV2,
    display: &DisplayHandle,
    id: ObjectId,
) -> bool
where
    InputMethodManagerState: Dispatch<I, U, Luma>,
{
    let Ok(child) = I::from_id(display, id.clone()) else {
        return false;
    };
    let backend = display.backend_handle();
    if let Some(InertChild(parent)) = child.data::<InertChild>() {
        if parent == &method.id() {
            let _ = backend.destroy_object::<Luma>(&id);
        }
        return false;
    }
    // Luma has one seat and at most one accepted method. Only that
    // method can create children with the active Smithay user data.
    if method.data::<InputMethodUserData<Luma>>().is_none() {
        return false;
    }
    let Some(data) = child.data::<U>() else {
        return false;
    };
    if backend.destroy_object::<Luma>(&id).is_err() {
        return false;
    }
    state.ime_gate.retired_children.insert(id);
    <InputMethodManagerState as Dispatch<I, U, Luma>>::destroyed(state, client.id(), &child, data);
    true
}

pub(super) fn retire_children(
    state: &mut Luma,
    client: &Client,
    method: &ZwpInputMethodV2,
    display: &DisplayHandle,
) {
    // The backend lock is held while visiting IDs. Resolve resources
    // only after the visit, and never touch the underlying wl_surface.
    let mut ids = Vec::new();
    let _ = display
        .backend_handle()
        .with_all_objects_for(client.id(), |id| {
            if same_interface(id.interface(), ZwpInputPopupSurfaceV2::interface())
                || same_interface(id.interface(), ZwpInputMethodKeyboardGrabV2::interface())
            {
                ids.push(id);
            }
        });
    let mut released = false;
    for id in ids {
        if same_interface(id.interface(), ZwpInputPopupSurfaceV2::interface()) {
            retire::<ZwpInputPopupSurfaceV2, InputMethodPopupSurfaceUserData>(
                state, client, method, display, id,
            );
        } else {
            released |= retire::<ZwpInputMethodKeyboardGrabV2, InputMethodKeyboardUserData<Luma>>(
                state, client, method, display, id,
            );
        }
    }
    if released {
        state.ime_keyboard_grab = None;
        state.refresh_keyboard_grab();
    }
}
