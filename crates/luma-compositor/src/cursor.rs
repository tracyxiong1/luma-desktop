use smithay::{
    input::pointer::{CursorIcon, CursorImageStatus},
    output::Output,
    reexports::wayland_server::{protocol::wl_surface::WlSurface, Resource},
};

use crate::Luma;

pub(crate) struct Cursor {
    pub image: CursorImageStatus,
    pub operation: Option<CursorIcon>,
    pub inside: bool,
}

impl Default for Cursor {
    fn default() -> Self {
        Self {
            image: CursorImageStatus::default_named(),
            operation: None,
            inside: false,
        }
    }
}

impl Cursor {
    pub fn host_icon(&self) -> Option<CursorIcon> {
        if let Some(icon) = self.operation {
            return Some(icon);
        }
        match &self.image {
            CursorImageStatus::Named(icon) => Some(*icon),
            CursorImageStatus::Hidden => None,
            CursorImageStatus::Surface(surface) if surface.is_alive() => None,
            CursorImageStatus::Surface(_) => Some(CursorIcon::Default),
        }
    }

    pub fn surface(&self) -> Option<&WlSurface> {
        if self.inside && self.operation.is_none() {
            if let CursorImageStatus::Surface(surface) = &self.image {
                return surface.is_alive().then_some(surface);
            }
        }
        None
    }
}

impl Luma {
    pub(crate) fn cursor_output(&self) -> Option<&Output> {
        let location = self.seat.get_pointer()?.current_location();
        self.host_output_regions().find_map(|(output, _)| {
            self.space
                .output_geometry(output)?
                .to_f64()
                .contains(location)
                .then_some(output)
        })
    }

    pub(crate) fn set_operation_cursor(&mut self, icon: Option<CursorIcon>) {
        self.cursor.operation = icon;
        self.needs_redraw = true;
    }
}
