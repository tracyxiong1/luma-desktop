//! Lifecycle state belongs to the Smithay Window, which survives native
//! unmap and XWayland surface replacement. The numeric ID remains a lookup
//! index for the control protocol. Only registration and destruction change it.
use crate::Luma;
use smithay::{
    desktop::Window,
    utils::{Logical, Point},
};
use std::{collections::HashMap, hash::Hash};

type Origin = Point<i32, Logical>;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Retained {
    // An xdg role outside Space, including before its first buffer.
    Unmapped,
    // A mapped X11 window awaiting a fresh buffer after unminimizing.
    Restoring,
}

struct Record {
    retained: Option<(Retained, Origin)>,
}

pub(crate) struct WindowStore<W = Window> {
    records: HashMap<W, Record>,
}

impl<W> Default for WindowStore<W> {
    fn default() -> Self {
        Self {
            records: HashMap::new(),
        }
    }
}

impl Luma {
    pub(crate) fn register_window(&mut self, window: &Window, unmapped: Option<Origin>) {
        debug_assert!(!self.window_ids.contains_key(window));
        self.window_ids.insert(window.clone(), self.next_window_id);
        self.next_window_id += 1;
        self.window_store.register(window.clone(), unmapped);
    }

    pub(crate) fn forget_window_identity(&mut self, window: &Window) -> Option<u64> {
        self.window_store.records.remove(window);
        self.window_ids.remove(window)
    }
}

impl<W: Eq + Hash> WindowStore<W> {
    fn register(&mut self, window: W, unmapped: Option<Origin>) {
        self.records.insert(
            window,
            Record {
                retained: unmapped.map(|p| (Retained::Unmapped, p)),
            },
        );
    }

    fn position(&self, window: &W, kind: Retained) -> Option<&Origin> {
        let (current, position) = self.records.get(window)?.retained.as_ref()?;
        (*current == kind).then_some(position)
    }

    fn position_mut(&mut self, window: &W, kind: Retained) -> Option<&mut Origin> {
        let (current, position) = self.records.get_mut(window)?.retained.as_mut()?;
        (*current == kind).then_some(position)
    }

    fn take(&mut self, window: &W, kind: Retained) -> Option<Origin> {
        let (_, position) = self
            .records
            .get_mut(window)?
            .retained
            .take_if(|(current, _)| *current == kind)?;
        Some(position)
    }

    pub(crate) fn unmap(&mut self, window: &W, origin: Origin) {
        if let Some(record) = self.records.get_mut(window) {
            record.retained = Some((Retained::Unmapped, origin));
        }
    }

    pub(crate) fn take_unmapped(&mut self, window: &W) -> Option<Origin> {
        self.take(window, Retained::Unmapped)
    }

    pub(crate) fn unmapped(&self, window: &W) -> Option<&Origin> {
        self.position(window, Retained::Unmapped)
    }

    pub(crate) fn unmapped_mut(&mut self, window: &W) -> Option<&mut Origin> {
        self.position_mut(window, Retained::Unmapped)
    }

    pub(crate) fn begin_restore(&mut self, window: &W, origin: Origin) {
        if let Some(record) = self.records.get_mut(window) {
            record.retained = Some((Retained::Restoring, origin));
        }
    }

    pub(crate) fn take_restoring(&mut self, window: &W) -> Option<Origin> {
        self.take(window, Retained::Restoring)
    }

    pub(crate) fn restoring(&self, window: &W) -> Option<&Origin> {
        self.position(window, Retained::Restoring)
    }

    pub(crate) fn restoring_mut(&mut self, window: &W) -> Option<&mut Origin> {
        self.position_mut(window, Retained::Restoring)
    }

    pub(crate) fn unmapped_windows(&self) -> impl Iterator<Item = &W> {
        self.records.iter().filter_map(|(window, record)| {
            matches!(record.retained, Some((Retained::Unmapped, _))).then_some(window)
        })
    }

    pub(crate) fn restoring_windows(&self) -> impl Iterator<Item = &W> {
        self.records.iter().filter_map(|(window, record)| {
            matches!(record.retained, Some((Retained::Restoring, _))).then_some(window)
        })
    }

    pub(crate) fn retained_positions(&self) -> impl Iterator<Item = (&W, &Origin)> {
        self.records
            .iter()
            .filter_map(|(window, r)| Some((window, &r.retained.as_ref()?.1)))
    }

    pub(crate) fn retained_positions_mut(&mut self) -> impl Iterator<Item = (&W, &mut Origin)> {
        self.records
            .iter_mut()
            .filter_map(|(window, r)| Some((window, &mut r.retained.as_mut()?.1)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_unmap_survives_restore_cancellation_until_the_next_buffer() {
        let mut store = WindowStore::default();
        let start = (80, 70).into();
        store.register(1, Some(start));
        assert_eq!(store.take_unmapped(&1), Some(start));
        let saved = (180, 120).into();
        store.unmap(&1, saved);
        // Withdrawal always cancels a possible X11 restore.
        assert_eq!(store.take_restoring(&1), None);
        assert_eq!(store.take_unmapped(&1), Some(saved));
        assert_eq!(store.take_unmapped(&1), None);
    }

    #[test]
    fn output_reflow_includes_both_retained_kinds_and_skips_destroyed_roles() {
        let mut store = WindowStore::default();
        store.register(1, Some((20, 30).into()));
        store.register(2, None);
        store.register(3, None);
        store.begin_restore(&2, (40, 50).into());
        store.begin_restore(&3, (100, 100).into());
        store.records.remove(&3);
        assert_eq!(store.take_restoring(&3), None);
        assert_eq!(store.unmapped_windows().collect::<Vec<_>>(), [&1]);
        assert_eq!(store.restoring_windows().collect::<Vec<_>>(), [&2]);
        for (_, position) in store.retained_positions_mut() {
            position.x += 20;
        }
        assert_eq!(store.take_unmapped(&2), None);
        assert_eq!(store.take_restoring(&2), Some((60, 50).into()));
        assert_eq!(store.take_unmapped(&1), Some((40, 30).into()));
        assert_eq!(store.retained_positions().count(), 0);
    }
}
