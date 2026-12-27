//! Lifecycle state belongs to the Smithay Window, which survives native
//! unmap and XWayland surface replacement. The numeric ID remains a lookup
//! index for the control protocol. Only registration and destruction change it.
use crate::Luma;
use smithay::{
    desktop::Window,
    output::Output,
    reexports::calloop::Idle,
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
    // Once a window has completed external launch feedback, it cannot
    // match another sequence by WM_CLASS. An explicit startup ID still can.
    x11_startup_matched: bool,
    // The placement instance survives withdrawal and ledger retirement.
    // It identifies which launch must still pass the live admission checks.
    workspace_owner: Option<u64>,
    // The requested work-area offset while output geometry clamps the window.
    // It survives minimization but belongs only to the current mapping.
    floating_offset: Option<Origin>,
    // A post-grab fit belongs to the mapping that ended the drag, even
    // when the next mapping reuses both the Window and its public ID.
    move_fit: Option<Idle<'static>>,
    // Anchor for the grab and the final Wayland commit. Space still
    // decides whether the output is mapped and what geometry it has.
    resize_output: Option<Output>,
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
                x11_startup_matched: false,
                workspace_owner: None,
                floating_offset: None,
                move_fit: None,
                resize_output: None,
                retained: unmapped.map(|p| (Retained::Unmapped, p)),
            },
        );
    }

    fn remove(&mut self, window: &W) {
        // Withdrawal has already updated both the protocol attributes and the
        // stored relations before the identity can disappear.
        if let Some(record) = self.records.remove(window) {
            debug_assert!(record.parent.is_none() && record.children.is_empty());
            if let Some(fit) = record.move_fit {
                fit.cancel();
            }
        }
    }

    pub(crate) fn can_match_x11_startup_class(&self, window: &W) -> bool {
        self.records
            .get(window)
            .is_some_and(|record| !record.x11_startup_matched)
    }

    pub(crate) fn mark_x11_startup_matched(&mut self, window: &W) {
        if let Some(record) = self.records.get_mut(window) {
            record.x11_startup_matched = true;
        }
    }

    pub(crate) fn workspace_owner(&self, window: &W) -> Option<u64> {
        self.records.get(window)?.workspace_owner
    }

    // Only a conflict rejects the observation. Before registration the
    // caller can still record placement on the connection, never on a new row.
    pub(crate) fn remember_workspace_owner(&mut self, window: &W, instance: u64) -> bool {
        self.records
            .get_mut(window)
            .is_none_or(|record| *record.workspace_owner.get_or_insert(instance) == instance)
    }

    pub(crate) fn parent(&self, window: &W) -> Option<&W> {
        self.records.get(window)?.parent.as_ref()
    }

    // set_parent admits only acyclic links between registered roles. Include
    // the starting window even before registration, then follow at most N-1
    // links. A match on the current window needs no parent lookup.
    pub(crate) fn ancestors_inclusive<'a>(
        &'a self,
        mut window: &'a W,
    ) -> impl Iterator<Item = &'a W> + 'a {
        std::iter::once(window).chain((1..self.records.len()).map_while(move |_| {
            window = self.parent(window)?;
            Some(window)
        }))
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

    // set_parent maintains an acyclic forest with one incoming link per
    // child. Use the result as the queue, even for deeply nested dialogs.
    pub(super) fn subtree(&self, root: W) -> Vec<W>
    where
        W: Clone,
    {
        let mut members = vec![root];
        let mut next = 0;
        while next < members.len() {
            if let Some(record) = self.records.get(&members[next]) {
                members.extend_from_slice(&record.children);
            }
            next += 1;
        }
        members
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

    pub(crate) fn resize_output(&self, window: &W) -> Option<&Output> {
        self.records.get(window)?.resize_output.as_ref()
    }

    pub(crate) fn pin_resize_output(&mut self, window: &W, output: Output) {
        if let Some(record) = self.records.get_mut(window) {
            record.resize_output = Some(output);
        }
    }

    pub(crate) fn take_resize_output(&mut self, window: &W) -> Option<Output> {
        self.records.get_mut(window)?.resize_output.take()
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

    pub(crate) fn defer_move_fit(&mut self, window: &W, fit: Idle<'static>) {
        let Some(record) = self.records.get_mut(window) else {
            fit.cancel();
            return;
        };
        if let Some(previous) = record.move_fit.replace(fit) {
            previous.cancel();
        }
    }

    pub(crate) fn begin_move_fit(&mut self, window: &W) {
        // A running idle must not try to cancel itself during reflow.
        if let Some(record) = self.records.get_mut(window) {
            record.move_fit = None;
        }
    }

    pub(crate) fn withdraw_position(&mut self, window: &W, unmapped: Option<Origin>) {
        if let Some(record) = self.records.get_mut(window) {
            if let Some(fit) = record.move_fit.take() {
                fit.cancel();
            }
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

    fn output(name: &str) -> Output {
        use smithay::output::{PhysicalProperties, Subpixel};
        Output::new(
            name.into(),
            PhysicalProperties {
                size: (0, 0).into(),
                subpixel: Subpixel::Unknown,
                make: "Test".into(),
                model: name.into(),
            },
        )
    }

    #[test]
    fn x11_startup_class_matches_once_per_window_identity() {
        let mut store = WindowStore::default();
        store.register(1, None);
        store.register(2, None);
        assert!(store.can_match_x11_startup_class(&1));
        store.mark_x11_startup_matched(&1);
        store.begin_restore(&1, (30, 40).into());
        assert_eq!(store.take_restoring(&1), Some((30, 40).into()));
        assert!(!store.can_match_x11_startup_class(&1));
        assert!(store.can_match_x11_startup_class(&2));

        store.remove(&1);
        store.mark_x11_startup_matched(&1);
        assert!(!store.can_match_x11_startup_class(&1));
        store.register(1, None);
        assert!(store.can_match_x11_startup_class(&1));
    }

    #[test]
    fn workspace_owner_survives_withdrawal_until_identity_removal() {
        let mut store = WindowStore::default();
        assert!(store.remember_workspace_owner(&1, 40));
        assert_eq!(store.workspace_owner(&1), None);

        store.register(1, Some((10, 20).into()));
        assert_eq!(store.workspace_owner(&1), None);
        assert!(store.remember_workspace_owner(&1, 41));
        assert_eq!(store.take_unmapped(&1), Some((10, 20).into()));
        store.withdraw_position(&1, Some((30, 40).into()));
        assert_eq!(store.workspace_owner(&1), Some(41));
        assert_eq!(store.take_unmapped(&1), Some((30, 40).into()));
        assert!(store.remember_workspace_owner(&1, 41));
        assert!(!store.remember_workspace_owner(&1, 42));
        assert_eq!(store.workspace_owner(&1), Some(41));

        store.remove(&1);
        assert!(store.remember_workspace_owner(&1, 41));
        assert_eq!(store.workspace_owner(&1), None);
        store.register(1, None);
        assert_eq!(store.workspace_owner(&1), None);
        assert!(store.remember_workspace_owner(&1, 42));
        assert_eq!(store.workspace_owner(&1), Some(42));
    }

    #[test]
    fn workspace_owner_is_per_window_during_x11_restore() {
        let mut store = WindowStore::default();
        store.register(1, None);
        store.register(2, None);
        assert!(store.remember_workspace_owner(&1, 41));
        assert!(store.remember_workspace_owner(&2, 42));
        store.begin_restore(&1, (30, 40).into());
        assert_eq!(store.workspace_owner(&1), Some(41));
        store.remove(&2);
        assert_eq!(store.workspace_owner(&2), None);
        assert_eq!(store.take_restoring(&1), Some((30, 40).into()));
        assert_eq!(store.workspace_owner(&1), Some(41));
    }

    #[test]
    fn deferred_move_fit_cannot_follow_a_remapped_or_removed_role() {
        use smithay::reexports::calloop::EventLoop;
        use std::time::Duration;

        let mut event_loop = EventLoop::<Vec<u32>>::try_new().unwrap();
        let handle = event_loop.handle();
        let fit = |value| handle.insert_idle(move |seen| seen.push(value));
        let mut store = WindowStore::default();
        store.register(1, None);
        store.register(2, None);
        store.register(3, None);
        store.defer_move_fit(&1, fit(1));
        store.defer_move_fit(&2, fit(2));
        store.defer_move_fit(&3, fit(3));
        store.withdraw_position(&1, Some((10, 20).into()));
        assert_eq!(store.take_unmapped(&1), Some((10, 20).into()));
        store.remove(&2);
        store.defer_move_fit(&2, fit(4));
        store.defer_move_fit(&1, fit(5));
        store.defer_move_fit(&1, fit(6));

        let mut seen = Vec::new();
        event_loop.dispatch(Duration::ZERO, &mut seen).unwrap();
        assert_eq!(seen, [3, 6]);
    }

    #[test]
    fn running_move_fit_can_withdraw_the_mapping_during_reflow() {
        use smithay::reexports::calloop::EventLoop;
        use std::time::Duration;

        let mut event_loop = EventLoop::<WindowStore<u32>>::try_new().unwrap();
        let mut store = WindowStore::default();
        store.register(1, None);
        let idle = event_loop.handle().insert_idle(|state| {
            state.begin_move_fit(&1);
            state.withdraw_position(&1, Some((12, 34).into()));
        });
        store.defer_move_fit(&1, idle);
        event_loop.dispatch(Duration::ZERO, &mut store).unwrap();
        assert_eq!(store.take_unmapped(&1), Some((12, 34).into()));
    }

    #[test]
    fn a_pending_resize_can_move_to_the_surviving_output_until_the_final_commit() {
        let mut store = WindowStore::default();
        store.register(1, None);
        let primary = output("primary");
        let secondary = output("secondary");
        let unplugged = secondary.downgrade();
        store.pin_resize_output(&1, secondary);
        assert_eq!(store.resize_output(&1).unwrap().name(), "secondary");
        store.pin_resize_output(&1, primary.clone());
        assert!(unplugged.upgrade().is_none());
        assert_eq!(store.take_resize_output(&1), Some(primary));
        assert!(store.take_resize_output(&1).is_none());
    }

    #[test]
    fn removing_a_role_releases_its_resize_anchor_even_without_a_grab_callback() {
        let mut store = WindowStore::default();
        store.register(1, None);
        let anchor = output("primary");
        let released = anchor.downgrade();
        store.pin_resize_output(&1, anchor);
        store.remove(&1);
        assert!(released.upgrade().is_none());
        store.pin_resize_output(&1, output("late"));
        assert!(store.resize_output(&1).is_none());
    }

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
    fn dialog_remap_does_not_consume_the_root_restore() {
        let mut store = WindowStore::default();
        store.register(1, None);
        store.register(2, None);
        assert!(store.set_parent(&2, Some(1)));
        let root = (200, 170).into();
        let dialog = (260, 200).into();
        store.begin_restore(&1, root);
        store.begin_restore(&2, dialog);

        assert_eq!(store.take_restoring(&2), Some(dialog));
        assert_eq!(store.restoring(&1), Some(&root));
        assert_eq!(store.take_restoring(&1), Some(root));
        assert_eq!(store.take_restoring(&1), None);

        // The root is destroyed before its next buffer. A late dialog
        // commit cannot finish the old restore against a reused key.
        store.begin_restore(&1, root);
        store.begin_restore(&2, dialog);
        assert_eq!(store.take_parent(&2), Some(1));
        store.remove(&1);
        store.register(1, None);
        assert_eq!(store.take_restoring(&2), Some(dialog));
        assert_eq!(store.take_restoring(&1), None);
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
    fn ancestor_walk_includes_unregistered_keys_and_the_entire_chain() {
        let mut store = WindowStore::<u32>::default();
        assert!(store.ancestors_inclusive(&99).copied().eq([99]));
        for id in 0..26 {
            store.register(id, None);
            if id > 0 {
                assert!(store.set_parent(&id, Some(id - 1)));
            }
        }
        assert!(store.ancestors_inclusive(&99).copied().eq([99]));
        assert!(store.ancestors_inclusive(&25).copied().eq((0..26).rev()));
        let mut seen = Vec::new();
        let found = store.ancestors_inclusive(&25).find(|&&id| {
            seen.push(id);
            id == 23 || id == 12
        });
        assert_eq!(found, Some(&23));
        assert_eq!(seen, [25, 24, 23]);
        assert!(!store.set_parent(&23, Some(25)));
        assert!(store.ancestors_inclusive(&25).copied().eq([25, 24, 23]));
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
