//! Lifecycle state belongs to the Smithay Window, which survives native
//! unmap and XWayland surface replacement. The numeric ID remains a lookup
//! index for the control protocol. Only registration and destruction change it.
use crate::Luma;
use smithay::{
    desktop::Window,
    utils::{Logical, Point},
};
use std::collections::HashMap;

type Origin = Point<i32, Logical>;

struct Record {
    // A role without a buffer is outside Space, including before its first map.
    unmapped: Option<Origin>,
}

#[derive(Default)]
pub(crate) struct WindowStore {
    records: HashMap<Window, Record>,
}

impl Luma {
    pub(crate) fn register_window(&mut self, window: &Window, unmapped: Option<Origin>) {
        debug_assert!(!self.window_ids.contains_key(window));
        self.window_ids.insert(window.clone(), self.next_window_id);
        self.next_window_id += 1;
        self.window_store
            .records
            .insert(window.clone(), Record { unmapped });
    }

    pub(crate) fn forget_window_identity(&mut self, window: &Window) -> Option<u64> {
        self.window_store.records.remove(window);
        self.window_ids.remove(window)
    }
}

impl WindowStore {
    pub(crate) fn unmap(&mut self, window: &Window, origin: Origin) {
        if let Some(record) = self.records.get_mut(window) {
            record.unmapped = Some(origin);
        }
    }

    pub(crate) fn take_unmapped(&mut self, window: &Window) -> Option<Origin> {
        self.records.get_mut(window)?.unmapped.take()
    }

    pub(crate) fn unmapped(&self, window: &Window) -> Option<&Origin> {
        self.records.get(window)?.unmapped.as_ref()
    }

    pub(crate) fn unmapped_mut(&mut self, window: &Window) -> Option<&mut Origin> {
        self.records.get_mut(window)?.unmapped.as_mut()
    }

    pub(crate) fn unmapped_positions(&self) -> impl Iterator<Item = (&Window, &Origin)> {
        self.records
            .iter()
            .filter_map(|(window, r)| Some((window, r.unmapped.as_ref()?)))
    }

    pub(crate) fn unmapped_positions_mut(
        &mut self,
    ) -> impl Iterator<Item = (&Window, &mut Origin)> {
        self.records
            .iter_mut()
            .filter_map(|(window, r)| Some((window, r.unmapped.as_mut()?)))
    }
}
