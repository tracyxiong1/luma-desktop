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

struct Record<W> {
    parent: Option<W>,
    // Reverse index for output eligibility and withdrawal. Looking up the
    // children of each row in a snapshot must not rescan every window.
    children: Vec<W>,
    retained: Option<(Retained, Origin)>,
    // The requested work-area offset while output geometry clamps the window.
    // It survives minimization but belongs only to the current mapping.
    floating_offset: Option<Origin>,
}

pub(crate) struct WindowStore<W = Window> {
    records: HashMap<W, Record<W>>,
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
        self.window_store.remove(window);
        self.window_ids.remove(window)
    }
}

impl<W: Eq + Hash> WindowStore<W> {
    fn register(&mut self, window: W, unmapped: Option<Origin>) {
        self.records.insert(
            window,
            Record {
                parent: None,
                children: Vec::new(),
                floating_offset: None,
                retained: unmapped.map(|p| (Retained::Unmapped, p)),
            },
        );
    }

    fn remove(&mut self, window: &W) {
        // Withdrawal has already updated both the protocol attributes and the
        // stored relations before the identity can disappear.
        if let Some(record) = self.records.remove(window) {
            debug_assert!(record.parent.is_none() && record.children.is_empty());
        }
    }

    pub(crate) fn parent(&self, window: &W) -> Option<&W> {
        self.records.get(window)?.parent.as_ref()
    }

    pub(crate) fn take_parent(&mut self, window: &W) -> Option<W> {
        let parent = self.records.get_mut(window)?.parent.take()?;
        if let Some(record) = self.records.get_mut(&parent) {
            record.children.retain(|child| child != window);
        }
        Some(parent)
    }

    pub(crate) fn children(&self, parent: &W) -> impl Iterator<Item = &W> {
        self.records
            .get(parent)
            .into_iter()
            .flat_map(|r| &r.children)
    }

    fn can_attach(&self, child: &W, parent: &W) -> bool {
        let mut ancestor = parent;
        // No valid parent chain can be longer than the number of roles.
        for _ in 0..self.records.len() {
            if child == ancestor {
                return false;
            }
            let Some(record) = self.records.get(ancestor) else {
                return false;
            };
            match record.parent.as_ref() {
                Some(next) => ancestor = next,
                None => return true,
            }
        }
        false
    }

    /// Callers check protocol identity, ownership and mapping. Refuse stale
    /// or cyclic hints here, clearing the former link even on rejection.
    pub(crate) fn set_parent(&mut self, child: &W, parent: Option<W>) -> bool
    where
        W: Clone,
    {
        let Some(record) = self.records.get(child) else {
            return false;
        };
        if record.parent == parent {
            return true;
        }
        self.take_parent(child);
        let Some(parent) = parent else {
            return true;
        };
        if !self.can_attach(child, &parent) {
            return false;
        }
        self.records
            .get_mut(&parent)
            .unwrap()
            .children
            .push(child.clone());
        self.records.get_mut(child).unwrap().parent = Some(parent);
        true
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

    pub(crate) fn floating_offset(&self, window: &W) -> Option<Origin> {
        self.records.get(window)?.floating_offset
    }

    pub(crate) fn set_floating_offset(&mut self, window: &W, offset: Option<Origin>) {
        if let Some(record) = self.records.get_mut(window) {
            record.floating_offset = offset;
        }
    }

    pub(crate) fn take_floating_offset(&mut self, window: &W) -> Option<Origin> {
        self.records.get_mut(window)?.floating_offset.take()
    }

    pub(crate) fn withdraw_position(&mut self, window: &W, unmapped: Option<Origin>) {
        if let Some(record) = self.records.get_mut(window) {
            record.floating_offset = None;
            if let Some(origin) = unmapped {
                record.retained = Some((Retained::Unmapped, origin));
            }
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
        store.withdraw_position(&1, Some(saved));
        // Withdrawal always cancels a possible X11 restore.
        assert_eq!(store.take_restoring(&1), None);
        assert_eq!(store.take_unmapped(&1), Some(saved));
        assert_eq!(store.take_unmapped(&1), None);
    }

    #[test]
    fn withdrawal_keeps_only_the_native_origin_even_without_a_new_location() {
        let mut store = WindowStore::default();
        let start = (80, 70).into();
        let offset = Some((-80, 900).into());
        store.register(1, Some(start));
        store.set_floating_offset(&1, offset);
        store.withdraw_position(&1, None);
        assert_eq!(store.take_unmapped(&1), Some(start));
        assert_eq!(store.floating_offset(&1), None);
        store.set_floating_offset(&1, offset);
        let saved = (25, 40).into();
        store.withdraw_position(&1, Some(saved));
        assert_eq!(store.take_unmapped(&1), Some(saved));
        assert_eq!(store.floating_offset(&1), None);
    }

    #[test]
    fn resize_can_take_and_restore_an_offset_until_the_role_is_destroyed() {
        let mut store = WindowStore::default();
        store.register(1, None);
        let offset = Some((480, 200).into());
        store.set_floating_offset(&1, offset);
        store.begin_restore(&1, (200, 90).into());
        assert_eq!(store.take_restoring(&1), Some((200, 90).into()));
        let saved = store.take_floating_offset(&1);
        assert_eq!(saved, offset);
        assert_eq!(store.take_floating_offset(&1), None);
        store.set_floating_offset(&1, saved);
        assert_eq!(store.floating_offset(&1), offset);
        store.remove(&1);
        store.set_floating_offset(&1, offset);
        assert_eq!(store.floating_offset(&1), None);
        store.register(1, None);
        assert_eq!(store.floating_offset(&1), None);
    }

    #[test]
    fn output_reflow_includes_both_retained_kinds_and_skips_destroyed_roles() {
        let mut store = WindowStore::default();
        store.register(1, Some((20, 30).into()));
        store.register(2, None);
        store.register(3, None);
        store.begin_restore(&2, (40, 50).into());
        store.begin_restore(&3, (100, 100).into());
        store.remove(&3);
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

    #[test]
    fn stale_or_cyclic_parent_hints_clear_the_old_link() {
        let mut store = WindowStore::default();
        for window in 1..=4 {
            store.register(window, None);
        }
        assert!(store.set_parent(&2, Some(1)));
        assert!(store.set_parent(&3, Some(2)));
        assert!(store.set_parent(&4, Some(3)));
        assert!(store.set_parent(&4, Some(3)));
        assert_eq!(store.children(&3).count(), 1);
        assert!(!store.set_parent(&2, Some(4)));
        assert_eq!(store.parent(&2), None);
        assert_eq!(store.children(&1).count(), 0);
        assert_eq!(store.parent(&3), Some(&2));
        assert!(!store.set_parent(&4, Some(4)));
        assert_eq!(store.children(&3).count(), 0);
        assert_eq!(store.parent(&4), None);
        store.remove(&1);
        assert!(!store.set_parent(&3, Some(1)));
        assert!(!store.set_parent(&1, Some(3)));
        assert_eq!(store.parent(&3), None);
    }

    #[test]
    fn parent_transfer_is_independent_of_mapping_and_restore_state() {
        let mut store = WindowStore::default();
        for window in 1..=4 {
            store.register(window, None);
        }
        assert!(store.set_parent(&2, Some(1)));
        assert!(store.set_parent(&3, Some(2)));
        assert!(store.set_parent(&4, Some(2)));
        store.begin_restore(&3, (12, 34).into());
        store.withdraw_position(&2, Some((56, 78).into()));
        let ancestor = store.take_parent(&2);
        let mut children = store.children(&2).copied().collect::<Vec<_>>();
        children.sort_unstable();
        assert_eq!(children, [3, 4]);
        assert!(store.set_parent(&3, ancestor));
        assert!(store.set_parent(&4, None));
        assert_eq!(store.children(&2).count(), 0);
        assert_eq!(store.children(&1).collect::<Vec<_>>(), [&3]);
        assert_eq!(store.take_unmapped(&2), Some((56, 78).into()));
        store.remove(&2);
        assert_eq!(store.parent(&3), Some(&1));
        assert_eq!(store.parent(&4), None);
        assert_eq!(store.take_restoring(&3), Some((12, 34).into()));
    }
}
