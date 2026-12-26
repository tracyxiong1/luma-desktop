use super::OutputBackend;
use crate::{
    render::{self, RetainedDockThumbnail},
    Luma,
};
use smithay::desktop::Window;
use std::{cell::RefCell, collections::VecDeque, rc::Rc};

const MAX_RETAINED_THUMBNAILS: usize = 32;
/// XWayland may destroy a window's wl_surface when the XWM iconifies it.
/// Copy the last available frame before that request can retire the buffer.
pub(crate) struct DockThumbnailCache {
    backend: Rc<RefCell<OutputBackend>>,
    images: VecDeque<(Window, RetainedDockThumbnail)>,
}

impl DockThumbnailCache {
    pub(super) fn new(backend: Rc<RefCell<OutputBackend>>) -> Self {
        Self {
            backend,
            images: VecDeque::new(),
        }
    }

    pub(crate) fn capture(&self, window: &Window) -> Option<RetainedDockThumbnail> {
        render::capture_thumbnail(self.backend.borrow_mut().renderer(), window)
    }

    pub(crate) fn remember(&mut self, window: &Window, image: RetainedDockThumbnail) {
        self.forget(window);
        if self.images.len() == MAX_RETAINED_THUMBNAILS {
            self.images.pop_front();
        }
        self.images.push_back((window.clone(), image));
    }

    pub(crate) fn forget(&mut self, window: &Window) {
        self.images.retain(|(owner, _)| owner != window);
    }

    fn get(&self, window: &Window) -> Option<&RetainedDockThumbnail> {
        self.images
            .iter()
            .find_map(|(owner, image)| (owner == window).then_some(image))
    }
}
impl Luma {
    pub(crate) fn retained_dock_thumbnail(
        &self,
        window: &Window,
    ) -> Option<&RetainedDockThumbnail> {
        if !self.minimized_windows.contains_key(window) {
            return None;
        }
        self.dock_thumbnail_cache.as_ref()?.get(window)
    }
}
