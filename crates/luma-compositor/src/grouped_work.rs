//! An optional presentation filter over the ordinary workspace and window layouts.
use std::collections::{BTreeMap, HashMap, HashSet};

use serde_json::{json, Value};
use smithay::{
    backend::input::ButtonState,
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle},
};

use crate::Luma;

pub(crate) const MAX_CARDS: usize = 8;
const CARD_WIDTH: i32 = 132;
const CARD_HEIGHT: i32 = 76;
const CARD_GAP: i32 = 10;
const RAIL_MARGIN: i32 = 16;
const PRIMARY_BUTTON: u32 = 0x110;
const SCROLL_TRACK_WIDTH: i32 = 3;
const SCROLL_TRACK_GAP: i32 = 5;

pub(crate) const WORK_RAIL_SHORTCUT: u32 = 74; // F8

#[derive(Clone, Copy)]
pub(crate) enum RailKey {
    Previous,
    Next,
    First,
    Last,
    Activate,
    Combine,
    Cancel,
}

impl RailKey {
    pub(crate) fn from_code(code: u32) -> Option<Self> {
        match code {
            111 => Some(Self::Previous),      // Up
            116 => Some(Self::Next),          // Down
            110 => Some(Self::First),         // Home
            115 => Some(Self::Last),          // End
            36 | 104 => Some(Self::Activate), // Return / keypad Enter
            65 => Some(Self::Combine),        // Space
            9 => Some(Self::Cancel),          // Escape
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
enum Group {
    Application(u64),
    Root(u64),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
enum WorkGroup {
    Automatic(Group),
    Manual(u64),
}

#[derive(Default)]
struct Membership {
    desktops: HashMap<u64, HashMap<Group, u64>>,
    next_group: u64,
}

impl Membership {
    fn group(&self, workspace: u64, member: Group) -> WorkGroup {
        self.desktops
            .get(&workspace)
            .and_then(|groups| groups.get(&member))
            .map_or(WorkGroup::Automatic(member), |&id| WorkGroup::Manual(id))
    }

    fn combine(&mut self, workspace: u64, foreground: Group, background: Group) {
        let groups = self.desktops.entry(workspace).or_default();
        let target = groups.get(&foreground).copied();
        let source = groups.get(&background).copied();
        let id = match (target, source) {
            (Some(target), Some(source)) if target != source => {
                for id in groups.values_mut().filter(|id| **id == source) {
                    *id = target;
                }
                target
            }
            (Some(id), _) | (_, Some(id)) => id,
            (None, None) => {
                let Some(id) = self.next_group.checked_add(1) else {
                    return;
                };
                self.next_group = id;
                id
            }
        };
        groups.insert(foreground, id);
        groups.insert(background, id);
    }

    fn separate(&mut self, workspace: u64, member: Group) -> bool {
        let Some(groups) = self.desktops.get_mut(&workspace) else {
            return false;
        };
        if groups.remove(&member).is_none() {
            return false;
        }
        Self::prune_singletons(groups);
        if groups.is_empty() {
            self.desktops.remove(&workspace);
        }
        true
    }

    fn prune_singletons(groups: &mut HashMap<Group, u64>) {
        let mut counts = HashMap::new();
        for &id in groups.values() {
            *counts.entry(id).or_insert(0) += 1;
        }
        groups.retain(|_, id| counts[id] >= 2);
    }
}

#[derive(Clone, PartialEq)]
pub(crate) struct Card {
    pub(crate) window: Window,
    pub(crate) rect: Rectangle<i32, Logical>,
    group: WorkGroup,
}

pub(crate) struct WorkRail {
    area: Rectangle<i32, Logical>,
    pub(crate) cards: Vec<Card>,
    offset: usize,
    total: usize,
    selected: Option<WorkGroup>,
}

impl WorkRail {
    pub(crate) fn card_selected(&self, card: &Card) -> bool {
        self.selected == Some(card.group)
    }

    fn max_offset(&self) -> usize {
        self.total.saturating_sub(self.cards.len())
    }

    fn scroll_region(&self) -> Rectangle<i32, Logical> {
        let extra = SCROLL_TRACK_WIDTH + SCROLL_TRACK_GAP;
        let height = self.cards.last().map_or(0, |card| {
            card.rect.loc.y + card.rect.size.h - self.area.loc.y
        });
        Rectangle::new(
            self.area.loc - Point::from((extra, 0)),
            (self.area.size.w + extra, height).into(),
        )
    }

    pub(crate) fn scrollbar(&self) -> Option<(Rectangle<i32, Logical>, Rectangle<i32, Logical>)> {
        let max_offset = self.max_offset();
        if max_offset == 0 {
            return None;
        }
        let mut track = self.scroll_region();
        track.size.w = SCROLL_TRACK_WIDTH;
        let height = track.size.h;
        let thumb_height = (height as usize * self.cards.len() / self.total).max(12) as i32;
        let displacement = ((height - thumb_height) as usize * self.offset / max_offset) as i32;
        let thumb = Rectangle::new(
            track.loc + Point::from((0, displacement)),
            (track.size.w, thumb_height).into(),
        );
        Some((track, thumb))
    }
}

#[derive(Default)]
struct RailScroll {
    offset: usize,
    remainder: f64,
    finger_active: bool,
}

impl RailScroll {
    fn advance(&mut self, current: usize, limit: usize, delta: f64) -> bool {
        if !delta.is_finite() {
            return false;
        }
        let steps = self.remainder + delta;
        self.offset = current
            .saturating_add_signed(steps.trunc() as isize)
            .min(limit);
        self.remainder =
            if (self.offset == 0 && steps < 0.0) || (self.offset == limit && steps > 0.0) {
                0.0
            } else {
                steps.fract()
            };
        self.offset != current
    }
}

struct Press {
    card: Card,
    workspace: u64,
    output_revision: u64,
    focus_epoch: u64,
    combine: bool,
}

#[derive(Default)]
pub(crate) struct GroupedWork {
    pub(crate) enabled: bool,
    pub(crate) anchor: Option<Window>,
    swallowed: HashSet<u32>,
    press: Option<Press>,
    membership: Membership,
    scroll: RailScroll,
    keyboard: Option<WorkGroup>,
}

impl GroupedWork {
    pub(crate) fn cancel_press(&mut self) {
        self.press = None;
    }

    pub(crate) fn cancel_rail_input(&mut self) {
        self.cancel_press();
        self.scroll.remainder = 0.0;
    }

    pub(crate) fn reset_press(&mut self) {
        self.cancel_rail_input();
        self.swallowed.clear();
    }

    pub(crate) fn reset_rail_scroll(&mut self) {
        self.scroll = RailScroll::default();
    }

    pub(crate) fn end_finger_scroll(&mut self) {
        if std::mem::take(&mut self.scroll.finger_active) {
            self.scroll.remainder = 0.0;
        }
    }

    pub(crate) fn keyboard_active(&self) -> bool {
        self.keyboard.is_some()
    }
}

impl Luma {
    pub(crate) fn work_rail_status_rect(
        geometry: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let available = geometry.size.w - CARD_WIDTH - 2 * RAIL_MARGIN;
        let width = (available - RAIL_MARGIN).clamp(1, 360);
        Rectangle::new(
            geometry.loc
                + Point::from((
                    (available - width) / 2,
                    crate::window_layout::MENU_BAR_HEIGHT + 12,
                )),
            (width, 54).into(),
        )
    }

    pub(crate) fn work_rail_status_visible_on(&self, output: &Output) -> bool {
        self.grouped_work.keyboard_active() && self.work_rail_area(output).is_some()
    }

    pub(crate) fn grouped_work_window(&self, window: &Window) -> bool {
        !self.is_shell(window)
            && !self.is_trusted_portal_window(window)
            && !window
                .x11_surface()
                .is_some_and(|x| x.is_override_redirect())
            && self.on_current_workspace(window)
            && self.window_workspace_admitted(window)
            && self.mapped_windows.contains(window)
            && self.space.element_location(window).is_some()
            && self.window_has_buffer(window)
    }

    fn automatic_work_group(&self, window: &Window) -> Option<Group> {
        let root = self.window_group_root(window);
        let id = *self.window_ids.get(&root)?;
        Some(match self.applications.application_for(id) {
            Some(application) => Group::Application(application),
            None => Group::Root(id),
        })
    }

    fn work_group(&self, window: &Window) -> Option<WorkGroup> {
        self.automatic_work_group(window).map(|member| {
            self.grouped_work
                .membership
                .group(self.workspaces.active, member)
        })
    }

    fn foreground_work_window(&self) -> Option<&Window> {
        self.grouped_work
            .anchor
            .as_ref()
            .filter(|window| self.grouped_work_window(window))
    }

    fn foreground_work_group(&self) -> Option<WorkGroup> {
        self.foreground_work_window()
            .and_then(|window| self.work_group(window))
    }

    pub(crate) fn grouped_work_contains(&self, window: &Window) -> bool {
        !self.grouped_work.enabled
            || self.is_shell(window)
            || self.is_trusted_portal_window(window)
            || self
                .foreground_work_group()
                .is_none_or(|group| self.work_group(window) == Some(group))
    }

    pub(crate) fn toggle_grouped_work(&mut self) {
        let anchor = self
            .active_window
            .as_ref()
            .filter(|window| self.grouped_work_window(window))
            .or_else(|| {
                self.space
                    .elements()
                    .rfind(|window| self.grouped_work_window(window))
            })
            .cloned();
        self.workspace_input_boundary();
        self.grouped_work.reset_rail_scroll();
        self.grouped_work.enabled = !self.grouped_work.enabled;
        self.grouped_work.anchor = if self.grouped_work.enabled {
            anchor
        } else {
            None
        };
        self.restore_workspace_focus();
    }

    fn combine_work_groups(&mut self, window: &Window) {
        let Some(foreground) = self
            .foreground_work_window()
            .and_then(|window| self.automatic_work_group(window))
        else {
            return;
        };
        let Some(background) = self.automatic_work_group(window) else {
            return;
        };
        self.grouped_work
            .membership
            .combine(self.workspaces.active, foreground, background);
        self.needs_redraw = true;
    }

    pub(crate) fn separate_focused_work_group(&mut self) {
        let Some(member) = self
            .active_window
            .as_ref()
            .filter(|window| self.grouped_work_window(window))
            .and_then(|window| self.automatic_work_group(window))
        else {
            return;
        };
        if self
            .grouped_work
            .membership
            .separate(self.workspaces.active, member)
        {
            self.workspace_input_boundary();
            self.restore_workspace_focus();
        }
    }

    pub(crate) fn prune_grouped_work(&mut self) {
        if self.grouped_work.membership.desktops.is_empty() {
            return;
        }
        let live: HashSet<_> = self
            .window_ids
            .keys()
            .filter_map(|window| {
                let workspace = self.window_workspace(window)?;
                Some((workspace, self.automatic_work_group(window)?))
            })
            .collect();
        self.grouped_work
            .membership
            .desktops
            .retain(|workspace, groups| {
                let count = groups.len();
                groups.retain(|member, _| live.contains(&(*workspace, *member)));
                if groups.len() != count {
                    Membership::prune_singletons(groups);
                }
                !groups.is_empty()
            });
    }

    fn work_rail_area(&self, output: &Output) -> Option<Rectangle<i32, Logical>> {
        if !self.grouped_work.enabled
            || self.space.outputs().next() != Some(output)
            || self.session_locked()
            || self.workspaces.desktop_shown
            || self.overview.scene.is_some()
            || self.switcher.active
            || self.dock_keyboard_active()
            || self.desktop_items_keyboard_active()
            || self.popup_grab.is_some()
            || self.tile_preview.is_some()
            || self
                .active_window
                .as_ref()
                .is_some_and(|window| self.is_trusted_portal_window(window))
            || self.foreground_fullscreen_on(output).is_some()
        {
            return None;
        }
        let area = self.output_work_area(output)?;
        (area.size.w >= 3 * CARD_WIDTH && area.size.h >= CARD_HEIGHT + 2 * RAIL_MARGIN).then(|| {
            Rectangle::new(
                area.loc + Point::from((area.size.w - CARD_WIDTH - RAIL_MARGIN, RAIL_MARGIN)),
                (CARD_WIDTH, area.size.h - 2 * RAIL_MARGIN).into(),
            )
        })
    }

    fn background_work_groups(&self) -> Vec<(WorkGroup, &Window)> {
        let foreground = self.foreground_work_group();
        let mut groups = HashSet::new();
        let mut windows: Vec<_> = self
            .space
            .elements()
            .rev()
            .filter_map(|window| {
                if !self.grouped_work_window(window) {
                    return None;
                }
                let group = self.work_group(window)?;
                (Some(group) != foreground && groups.insert(group)).then_some((group, window))
            })
            .collect();
        // Raising a window within a group changes the preview without moving
        // other groups' cards.
        windows.sort_unstable_by_key(|(group, _)| *group);
        windows
    }

    fn rail_capacity(area: Rectangle<i32, Logical>) -> usize {
        (((area.size.h + CARD_GAP) / (CARD_HEIGHT + CARD_GAP)) as usize).min(MAX_CARDS)
    }

    fn build_work_rail(&self, area: Rectangle<i32, Logical>) -> WorkRail {
        let windows = self.background_work_groups();
        let capacity = Self::rail_capacity(area);
        let total = windows.len();
        let mut offset = self
            .grouped_work
            .scroll
            .offset
            .min(total.saturating_sub(capacity));
        if let Some(index) = windows
            .iter()
            .position(|(group, _)| self.grouped_work.keyboard == Some(*group))
        {
            offset = offset.clamp(index.saturating_sub(capacity - 1), index);
        }
        let cards = windows
            .into_iter()
            .skip(offset)
            .take(capacity)
            .enumerate()
            .map(|(index, (group, window))| Card {
                window: window.clone(),
                rect: Rectangle::new(
                    area.loc + Point::from((0, index as i32 * (CARD_HEIGHT + CARD_GAP))),
                    (CARD_WIDTH, CARD_HEIGHT).into(),
                ),
                group,
            })
            .collect();
        WorkRail {
            area,
            cards,
            offset,
            total,
            selected: self.grouped_work.keyboard,
        }
    }

    pub(crate) fn start_work_rail_keyboard(&mut self) -> bool {
        let first = self
            .space
            .outputs()
            .next()
            .and_then(|output| self.grouped_work_rail(output))
            .and_then(|rail| rail.cards.first().map(|card| card.group));
        let Some(first) = first else {
            return false;
        };
        self.cancel_touch_sequence();
        self.discard_pending_ime_keys();
        self.grouped_work.cancel_rail_input();
        self.grouped_work.keyboard = Some(first);
        self.needs_redraw = true;
        true
    }

    pub(crate) fn cancel_work_rail_keyboard(&mut self) {
        self.needs_redraw |= self.grouped_work.keyboard.take().is_some();
    }

    pub(crate) fn work_rail_key(&mut self, key: RailKey) {
        let Some(selected) = self.grouped_work.keyboard else {
            return;
        };
        if matches!(key, RailKey::Cancel) {
            self.cancel_work_rail_keyboard();
            return;
        }
        let Some(area) = self
            .space
            .outputs()
            .next()
            .and_then(|output| self.work_rail_area(output))
        else {
            self.cancel_work_rail_keyboard();
            return;
        };
        let groups = self.background_work_groups();
        let current = groups.iter().position(|(group, _)| *group == selected);
        match key {
            RailKey::Activate | RailKey::Combine => {
                let target = current.map(|index| groups[index].1.clone());
                self.cancel_work_rail_keyboard();
                if let Some(window) = target {
                    if matches!(key, RailKey::Combine) {
                        self.combine_work_groups(&window);
                    } else {
                        self.activate(&window);
                    }
                }
            }
            _ => {
                let Some(last) = groups.len().checked_sub(1) else {
                    self.cancel_work_rail_keyboard();
                    return;
                };
                let index = match (key, current) {
                    (RailKey::Previous, Some(index)) => index.saturating_sub(1),
                    (RailKey::Next, Some(index)) => (index + 1).min(last),
                    (RailKey::Last, _) => last,
                    _ => 0,
                };
                let capacity = Self::rail_capacity(area);
                self.grouped_work.keyboard = Some(groups[index].0);
                self.grouped_work.scroll.offset = self
                    .grouped_work
                    .scroll
                    .offset
                    .clamp(index.saturating_sub(capacity - 1), index);
                self.needs_redraw = true;
            }
        }
    }

    pub(crate) fn grouped_work_rail(&self, output: &Output) -> Option<WorkRail> {
        self.work_rail_area(output)
            .map(|area| self.build_work_rail(area))
    }

    pub(crate) fn grouped_work_card_at(&self, point: Point<f64, Logical>) -> Option<Card> {
        if !self.grouped_work.enabled {
            return None;
        }
        let output = self.output_at(point)?;
        let area = self.work_rail_area(output)?;
        if !area.to_f64().contains(point) {
            return None;
        }
        self.build_work_rail(area)
            .cards
            .into_iter()
            .find(|card| card.rect.to_f64().contains(point))
    }

    fn scrollable_work_rail_at(&self, point: Point<f64, Logical>) -> Option<WorkRail> {
        self.output_at(point)
            .and_then(|output| self.work_rail_area(output))
            .filter(|&area| {
                let mut bounds = area;
                let extra = SCROLL_TRACK_WIDTH + SCROLL_TRACK_GAP;
                bounds.loc.x -= extra;
                bounds.size.w += extra;
                bounds.to_f64().contains(point)
            })
            .map(|area| self.build_work_rail(area))
            .filter(|rail| rail.max_offset() != 0 && rail.scroll_region().to_f64().contains(point))
    }

    pub(crate) fn cancel_work_rail_scroll_on_motion(&mut self, point: Option<Point<f64, Logical>>) {
        if self.grouped_work.scroll.finger_active
            && point
                .and_then(|point| self.scrollable_work_rail_at(point))
                .is_none()
        {
            self.interrupt_finger_scroll();
        }
    }

    pub(crate) fn cancel_work_rail_finger_scroll(&mut self) -> bool {
        if !self.grouped_work.scroll.finger_active {
            return false;
        }
        self.interrupt_finger_scroll();
        true
    }

    pub(crate) fn scroll_grouped_work(
        &mut self,
        point: Point<f64, Logical>,
        delta: f64,
        stopped: bool,
        finger: bool,
    ) -> bool {
        if !self.grouped_work.enabled {
            return false;
        }
        let Some(rail) = self.scrollable_work_rail_at(point) else {
            self.grouped_work.scroll.remainder = 0.0;
            return false;
        };
        if finger {
            // The scroll track and card gaps can still lie over a focused app.
            // End that delivery before the same gesture can scroll any cards.
            if self.scrolling.has_finger_delivery() {
                self.interrupt_finger_scroll();
                return true;
            }
            self.grouped_work.scroll.finger_active = self.scrolling.has_active_finger_axis();
        }
        if stopped {
            self.grouped_work.scroll.remainder = 0.0;
        } else if self
            .grouped_work
            .scroll
            .advance(rail.offset, rail.max_offset(), delta)
        {
            // Leave the button fence in place so the old release cannot reach
            // either the new card or the application behind the rail.
            self.grouped_work.cancel_press();
            self.cancel_work_rail_keyboard();
            self.needs_redraw = true;
        }
        true
    }

    pub(crate) fn grouped_work_pointer(
        &mut self,
        button: u32,
        state: ButtonState,
        point: Point<f64, Logical>,
    ) -> bool {
        if state == ButtonState::Released {
            if !self.grouped_work.swallowed.remove(&button) {
                return false;
            }
            if button == PRIMARY_BUTTON {
                if let Some(press) = self.grouped_work.press.take().filter(|press| {
                    press.workspace == self.workspaces.active
                        && press.output_revision == self.output_applied_serial
                        && press.focus_epoch == self.ime_gate.focus_epoch()
                        && press.combine == self.system_keys.shift_held()
                        && self.grouped_work_card_at(point).as_ref() == Some(&press.card)
                }) {
                    self.note_host_pointer_focus_choice();
                    self.cancel_touch_sequence();
                    if press.combine {
                        self.combine_work_groups(&press.card.window);
                    } else {
                        self.activate(&press.card.window);
                    }
                }
            }
            return true;
        }
        if self
            .seat
            .get_pointer()
            .is_some_and(|pointer| pointer.is_grabbed())
        {
            return false;
        }
        let Some(card) = self.grouped_work_card_at(point) else {
            return false;
        };
        self.grouped_work.swallowed.insert(button);
        if button == PRIMARY_BUTTON {
            self.grouped_work.press = Some(Press {
                card,
                workspace: self.workspaces.active,
                output_revision: self.output_applied_serial,
                focus_epoch: self.ime_gate.focus_epoch(),
                combine: self.system_keys.shift_held(),
            });
        }
        true
    }

    fn work_rail_status(&self, windows: &[Value]) -> Value {
        let Some(selected) = self.grouped_work.keyboard else {
            return Value::Null;
        };
        let groups = self.background_work_groups();
        let Some(position) = groups.iter().position(|(group, _)| *group == selected) else {
            return json!({"active": true, "selection": null});
        };
        let mut names = BTreeMap::new();
        // Prefer the newest visible window of each member when the application
        // worker has no trusted display name for it.
        for window in self.space.elements().rev().filter(|window| {
            self.grouped_work_window(window) && self.work_group(window) == Some(selected)
        }) {
            let Some(member) = self.automatic_work_group(window) else {
                continue;
            };
            names.entry(member).or_insert_with(|| {
                let application = match member {
                    Group::Application(id) => self
                        .applications
                        .model
                        .iter()
                        .find(|app| app.id == id && app.desktop_id.is_some()),
                    Group::Root(_) => None,
                };
                let name = application
                    .map(|app| app.name.as_str())
                    .or_else(|| {
                        let id = self.window_ids.get(window)?;
                        windows.iter().find(|row| row["id"].as_u64() == Some(*id))?["title"]
                            .as_str()
                    })
                    .unwrap_or_default();
                name.trim()
                    .chars()
                    .filter(|ch| !ch.is_control())
                    .take(80)
                    .collect::<String>()
            });
        }
        let more = names.len().saturating_sub(3);
        json!({"active": true, "selection": {"names": names.into_values().take(3).collect::<Vec<_>>(),
            "more": more, "position": position+1, "total": groups.len()}})
    }

    pub(crate) fn grouped_work_model(&mut self, windows: &[Value]) -> Value {
        let rail = self
            .space
            .outputs()
            .next()
            .and_then(|output| self.grouped_work_rail(output));
        let status = if rail.is_some() {
            self.work_rail_status(windows)
        } else {
            Value::Null
        };
        let (cards, scroll) = rail.map_or_else(
            || (Vec::new(), Value::Null),
            |rail| {
                if self.grouped_work.scroll.offset != rail.offset {
                    self.grouped_work.scroll.offset = rail.offset;
                    self.grouped_work.cancel_rail_input();
                }
                let scroll = json!({"offset": rail.offset, "total": rail.total, "visible": rail.cards.len()});
                (rail.cards, scroll)
            },
        );
        json!({
            "anchor": self.grouped_work.anchor.as_ref().and_then(|window| self.window_ids.get(window)),
            "keyboard_active": self.grouped_work.keyboard_active(),
            "keyboard_status": status,
            "keyboard_selected": cards.iter().find(|card| self.grouped_work.keyboard == Some(card.group))
                .and_then(|card| self.window_ids.get(&card.window)),
            "scroll": scroll,
            "cards": cards.into_iter().map(|card| json!({
                "window": self.window_ids.get(&card.window),
                "x": card.rect.loc.x, "y": card.rect.loc.y,
                "width": card.rect.size.w, "height": card.rect.size.h
            })).collect::<Vec<_>>()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scroll_accumulates_partial_rows_and_discards_pressure_at_the_ends() {
        let mut scroll = RailScroll::default();
        for _ in 0..3 {
            assert!(!scroll.advance(0, 3, 0.25));
        }
        assert!(scroll.advance(0, 3, 0.25));
        assert_eq!(scroll.offset, 1);
        assert!(scroll.advance(1, 3, 4.5));
        assert_eq!(scroll.offset, 3);
        assert!(scroll.advance(3, 3, -1.0));
        assert_eq!(scroll.offset, 2);
        assert!(scroll.advance(2, 3, -3.5));
        assert!(scroll.advance(0, 3, 1.0));
        assert_eq!(scroll.offset, 1);
    }

    #[test]
    fn combining_compound_groups_and_splitting_members_stays_on_one_workspace() {
        let mut membership = Membership::default();
        let [a, b, c, d] = [1, 2, 3, 4].map(Group::Application);
        membership.combine(1, a, b);
        membership.combine(1, c, d);
        assert_ne!(membership.group(1, a), membership.group(1, c));
        membership.combine(1, a, c);
        for member in [b, c, d] {
            assert_eq!(membership.group(1, a), membership.group(1, member));
            assert_eq!(membership.group(2, member), WorkGroup::Automatic(member));
        }
        assert!(membership.separate(1, a));
        assert_eq!(membership.group(1, a), WorkGroup::Automatic(a));
        assert_eq!(membership.group(1, b), membership.group(1, d));
        assert!(!membership.separate(1, a));
        assert!(membership.separate(1, c));
        assert!(membership.separate(1, d));
        assert_eq!(membership.group(1, b), WorkGroup::Automatic(b));
        assert!(membership.desktops.is_empty());
    }
}
