//! An optional presentation filter over the ordinary workspace and window layouts.
use std::collections::HashSet;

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

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
enum Group {
    Application(u64),
    Root(u64),
}

#[derive(Clone, PartialEq)]
pub(crate) struct Card {
    pub(crate) window: Window,
    pub(crate) rect: Rectangle<i32, Logical>,
    group: Group,
}

struct Press {
    card: Card,
    workspace: u64,
    output_revision: u64,
    focus_epoch: u64,
}

#[derive(Default)]
pub(crate) struct GroupedWork {
    pub(crate) enabled: bool,
    pub(crate) anchor: Option<Window>,
    swallowed: HashSet<u32>,
    press: Option<Press>,
}

impl GroupedWork {
    pub(crate) fn cancel_press(&mut self) {
        self.press = None;
    }

    pub(crate) fn reset_press(&mut self) {
        self.press = None;
        self.swallowed.clear();
    }
}

impl Luma {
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

    fn work_group(&self, window: &Window) -> Option<Group> {
        let root = self.window_group_root(window);
        let id = *self.window_ids.get(&root)?;
        Some(match self.applications.application_for(id) {
            Some(application) => Group::Application(application),
            None => Group::Root(id),
        })
    }

    fn foreground_work_group(&self) -> Option<Group> {
        self.grouped_work
            .anchor
            .as_ref()
            .filter(|window| self.grouped_work_window(window))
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
        self.grouped_work.enabled = !self.grouped_work.enabled;
        self.grouped_work.anchor = if self.grouped_work.enabled {
            anchor
        } else {
            None
        };
        self.restore_workspace_focus();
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

    fn cards_in_rail(&self, area: Rectangle<i32, Logical>) -> Vec<Card> {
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
        let capacity = ((area.size.h + CARD_GAP) / (CARD_HEIGHT + CARD_GAP)) as usize;
        windows
            .into_iter()
            .take(capacity.min(MAX_CARDS))
            .enumerate()
            .map(|(index, (group, window))| Card {
                window: window.clone(),
                rect: Rectangle::new(
                    area.loc + Point::from((0, index as i32 * (CARD_HEIGHT + CARD_GAP))),
                    (CARD_WIDTH, CARD_HEIGHT).into(),
                ),
                group,
            })
            .collect()
    }

    pub(crate) fn grouped_work_cards(&self, output: &Output) -> Vec<Card> {
        self.work_rail_area(output)
            .map_or_else(Vec::new, |area| self.cards_in_rail(area))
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
        self.cards_in_rail(area)
            .into_iter()
            .find(|card| card.rect.to_f64().contains(point))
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
                        && self.grouped_work_card_at(point).as_ref() == Some(&press.card)
                }) {
                    self.note_host_pointer_focus_choice();
                    self.cancel_touch_sequence();
                    self.activate(&press.card.window);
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
            });
        }
        true
    }

    pub(crate) fn grouped_work_model(&self) -> Value {
        let cards = self
            .space
            .outputs()
            .next()
            .map_or_else(Vec::new, |output| self.grouped_work_cards(output));
        json!({
            "anchor": self.grouped_work.anchor.as_ref().and_then(|window| self.window_ids.get(window)),
            "cards": cards.into_iter().map(|card| json!({
                "window": self.window_ids.get(&card.window),
                "x": card.rect.loc.x, "y": card.rect.loc.y,
                "width": card.rect.size.w, "height": card.rect.size.h
            })).collect::<Vec<_>>()
        })
    }
}
