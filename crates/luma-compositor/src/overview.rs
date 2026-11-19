//! A compositor-owned scene. A slot keeps its geometry until overview closes,
//! so removing a window cannot move its neighbor underneath a held pointer.
use std::collections::HashSet;

use serde_json::{json, Value};
use smithay::{
    backend::{input::ButtonState, renderer::element::Id},
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle, Transform},
};

use crate::Luma;

const PRIMARY_BUTTON: u32 = 0x110;
const DRAG_DISTANCE: f64 = 8.0;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Scope {
    Workspace,
    Application,
}

impl Scope {
    pub(crate) fn shortcut(code: u32) -> Option<Self> {
        match code {
            75 => Some(Self::Workspace),   // Super+F9
            76 => Some(Self::Application), // Super+F10
            _ => None,
        }
    }
}

pub(crate) struct Card {
    pub window: Window,
    pub(crate) border: Id,
    pub(crate) selected_border: Id,
    pub(crate) backdrop: Id,
}

#[derive(Clone, Copy)]
enum PressTarget {
    Background,
    Workspace(u64),
    Card(usize),
}

#[derive(Clone, Copy, PartialEq)]
struct Viewport {
    area: Rectangle<i32, Logical>,
    scale: f64,
    transform: Transform,
}

struct Press {
    target: PressTarget,
    viewport: Viewport,
    start: Point<f64, Logical>,
    moved: bool,
    hover: Option<Point<f64, Logical>>,
}

pub(crate) struct WorkspaceTarget {
    pub workspace: u64,
    pub border: Id,
    pub active: Id,
    pub highlighted: Id,
    pub backdrop: Id,
    pub label: Id,
    pub digits: Vec<usize>,
}

impl WorkspaceTarget {
    fn new(workspace: u64) -> Self {
        Self {
            workspace,
            border: Id::new(),
            active: Id::new(),
            highlighted: Id::new(),
            backdrop: Id::new(),
            label: Id::new(),
            digits: workspace
                .to_string()
                .bytes()
                .map(|digit| usize::from(digit - b'0'))
                .collect(),
        }
    }
}

pub(crate) struct Scene {
    pub output: Output,
    pub background: Id,
    pub slots: Vec<Option<Card>>,
    pub selected: usize,
    pub targets: Vec<WorkspaceTarget>,
    pub ghost_border: Id,
    pub ghost_backdrop: Id,
    scope: Scope,
    press: Option<Press>,
}

impl Scene {
    fn viewport(&self, area: Rectangle<i32, Logical>) -> Viewport {
        Viewport {
            area,
            scale: self.output.current_scale().fractional_scale(),
            transform: self.output.current_transform(),
        }
    }

    fn strip_height(&self, area: Rectangle<i32, Logical>) -> i32 {
        if self.targets.is_empty() {
            0
        } else {
            (area.size.h / 6).clamp(48, 76)
        }
    }

    fn grid_area(&self, mut area: Rectangle<i32, Logical>) -> Rectangle<i32, Logical> {
        let strip = self.strip_height(area);
        area.loc.y += strip;
        area.size.h -= strip;
        area
    }

    pub(crate) fn workspace_rect(
        &self,
        index: usize,
        area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let count = self.targets.len() as i32;
        let gap = if count > 8 { 5 } else { 10 };
        let width = ((area.size.w - 32 - gap * (count - 1)) / count).clamp(1, 120);
        let total = width * count + gap * (count - 1);
        let x = (area.size.w - total) / 2 + index as i32 * (width + gap);
        Rectangle::new(
            area.loc + Point::from((x, 12)),
            (width, self.strip_height(area) - 17).into(),
        )
    }

    fn workspace_at(
        &self,
        position: Point<f64, Logical>,
        area: Rectangle<i32, Logical>,
    ) -> Option<u64> {
        self.targets.iter().enumerate().find_map(|(index, target)| {
            self.workspace_rect(index, area)
                .to_f64()
                .contains(position)
                .then_some(target.workspace)
        })
    }

    pub(crate) fn drag_preview(
        &self,
        area: Rectangle<i32, Logical>,
        active_workspace: u64,
    ) -> Option<(usize, Rectangle<i32, Logical>, Option<u64>)> {
        let press = self.press.as_ref()?;
        let PressTarget::Card(slot) = press.target else {
            return None;
        };
        if self.targets.is_empty() || !press.moved || press.viewport != self.viewport(area) {
            return None;
        }
        let position = press.hover?;
        let card = self.rect(slot, area);
        let width = (card.size.w / 3).clamp(24, 168).min(area.size.w);
        let height = (card.size.h / 3).clamp(16, 105).min(area.size.h);
        // Offset the lifted card from the cursor and keep the drop strip readable.
        let top = area.loc.y + self.strip_height(area);
        let x =
            (position.x.round() as i32 + 14).clamp(area.loc.x, area.loc.x + area.size.w - width);
        let y = (position.y.round() as i32 + 16)
            .clamp(top, (area.loc.y + area.size.h - height).max(top));
        let target = self
            .workspace_at(position, area)
            .filter(|target| *target != active_workspace);
        Some((
            slot,
            Rectangle::new((x, y).into(), (width, height).into()),
            target,
        ))
    }

    fn dimensions(&self, area: Rectangle<i32, Logical>) -> (usize, usize) {
        let aspect = f64::from(area.size.w) / f64::from(area.size.h.max(1));
        let ideal = (self.slots.len() as f64 * aspect / (16.0 / 10.0)).sqrt();
        let columns = (ideal.ceil() as usize).clamp(1, self.slots.len());
        (columns, self.slots.len().div_ceil(columns))
    }

    pub(crate) fn rect(
        &self,
        slot: usize,
        area: Rectangle<i32, Logical>,
    ) -> Rectangle<i32, Logical> {
        let area = self.grid_area(area);
        let (columns, rows) = self.dimensions(area);
        let (column, row) = ((slot % columns) as i32, (slot / columns) as i32);
        let (columns, rows) = (columns as i32, rows as i32);
        let margin = 24.min((area.size.w.min(area.size.h) / 8).max(0));
        let (max_width, max_height) = (area.size.w - 2 * margin, area.size.h - 2 * margin);
        // Fit a centered grid of 16:10 cells. Every card keeps its slot even
        // when a different card is removed or its live content is resized.
        let width = max_width.min(max_height * columns * 16 / (rows * 10));
        let height = max_height.min(width * rows * 10 / (columns * 16));
        let (x, y) = (width * column / columns, height * row / rows);
        let w = width * (column + 1) / columns - x;
        let h = height * (row + 1) / rows - y;
        let inset = 7.min((w.min(h) / 4).max(0));
        Rectangle::new(
            area.loc
                + Point::from((
                    (area.size.w - width) / 2 + x + inset,
                    (area.size.h - height) / 2 + y + inset,
                )),
            (w - 2 * inset, h - 2 * inset).into(),
        )
    }

    fn step(&mut self, code: u32, backwards: bool, area: Rectangle<i32, Logical>) {
        let (columns, _) = self.dimensions(self.grid_area(area));
        let candidates = self
            .slots
            .iter()
            .enumerate()
            .filter(|(_, card)| card.is_some())
            .map(|(slot, _)| slot);
        let current = self.selected;
        let len = self.slots.len();
        let row = current / columns;
        let column = current % columns;
        // Choose the nearest occupied cell in the requested direction.
        let next = match code {
            111 | 116 => candidates
                .filter(|slot| {
                    if code == 111 {
                        slot / columns < row
                    } else {
                        slot / columns > row
                    }
                })
                .min_by_key(|slot| {
                    (slot / columns).abs_diff(row) * columns + (slot % columns).abs_diff(column)
                }),
            113 | 114 => candidates
                .filter(|slot| {
                    slot / columns == row
                        && if code == 113 {
                            *slot < current
                        } else {
                            *slot > current
                        }
                })
                .min_by_key(|slot| slot.abs_diff(current)),
            _ => candidates.min_by_key(|slot| {
                let distance = if backwards {
                    (current + len - slot) % len
                } else {
                    (slot + len - current) % len
                };
                if distance == 0 {
                    len
                } else {
                    distance
                }
            }),
        };
        if let Some(slot) = next {
            self.selected = slot;
        }
    }
}

#[derive(Default)]
pub(crate) struct Overview {
    pub scene: Option<Scene>,
    // Complete the original button sequence even if an Escape, workspace
    // switch, or client exit has already dismissed the scene.
    buttons: HashSet<u32>,
}

impl Luma {
    fn overview_window_available(&self, window: &Window) -> bool {
        self.window_ids.contains_key(window)
            && self.mapped_windows.contains(window)
            && self.window_workspace_admitted(window)
            && self.on_current_workspace(window)
            && (self.window_has_buffer(window) || self.retained_dock_thumbnail(window).is_some())
    }

    pub(crate) fn start_overview(&mut self, scope: Scope) -> bool {
        if self.overview.scene.is_some()
            || self.switcher.active
            || self.dock_keyboard_active()
            || !self.switcher_pointer_ready()
            || self.capture_shell_input_origin().is_none()
        {
            return false;
        }
        self.control_model();
        let active_root = self
            .active_window
            .as_ref()
            .map(|window| self.window_group_root(window));
        let active_app = active_root
            .as_ref()
            .and_then(|window| self.window_ids.get(window))
            .and_then(|id| self.applications.application_for(*id));
        if scope == Scope::Application && active_app.is_none() {
            return false;
        }
        let Some(output) = active_root
            .as_ref()
            .and_then(|window| self.window_output(window))
            .or_else(|| self.space.outputs().next())
            .cloned()
        else {
            return false;
        };
        let recent = self.applications.recent_windows();
        let mut roots: Vec<_> = self
            .applications
            .model
            .iter()
            .filter(|app| scope == Scope::Workspace || Some(app.id) == active_app)
            .flat_map(|app| &app.root_window_ids)
            .filter_map(|id| {
                let (window, _) = self.window_ids.iter().find(|(_, current)| *current == id)?;
                self.overview_window_available(window)
                    .then_some((*id, window.clone()))
            })
            .collect();
        // MRU entries precede windows with no activation history.
        roots.sort_by_key(|(id, _)| {
            (
                recent
                    .iter()
                    .position(|entry| entry == id)
                    .unwrap_or(usize::MAX),
                *id,
            )
        });
        roots.dedup_by_key(|(id, _)| *id);
        let has_workspace_targets = scope == Scope::Workspace && self.workspaces.ids().len() > 1;
        if roots.is_empty() && !has_workspace_targets {
            return false;
        }
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
        }
        self.release_popup_grab();
        self.discard_pending_ime_keys();
        let selected = roots
            .iter()
            .position(|(_, window)| Some(window) == active_root.as_ref())
            .unwrap_or(0);
        let targets = if has_workspace_targets {
            self.workspaces
                .ids()
                .iter()
                .copied()
                .map(WorkspaceTarget::new)
                .collect()
        } else {
            Vec::new()
        };
        self.overview.scene = Some(Scene {
            output,
            background: Id::new(),
            slots: roots
                .into_iter()
                .map(|(_, window)| {
                    Some(Card {
                        window,
                        border: Id::new(),
                        selected_border: Id::new(),
                        backdrop: Id::new(),
                    })
                })
                .collect(),
            selected,
            targets,
            ghost_border: Id::new(),
            ghost_backdrop: Id::new(),
            scope,
            press: None,
        });
        self.refresh_modal_pointer();
        self.needs_redraw = true;
        true
    }

    pub(crate) fn cancel_overview(&mut self) {
        if self.overview.scene.take().is_some() {
            self.needs_redraw = true;
        }
    }

    pub(crate) fn reset_overview_input(&mut self) {
        self.cancel_overview();
        self.overview.buttons.clear();
    }

    pub(crate) fn overview_host_focus_lost(&mut self) {
        self.cancel_overview();
        for button in &self.overview.buttons {
            self.pressed_pointer_buttons.remove(button);
        }
        // The host may still deliver the original release after focus returns.
        // Keep its fence until release or an entirely new press of that button.
    }

    pub(crate) fn refresh_overview(&mut self) {
        let Some(mut scene) = self.overview.scene.take() else {
            return;
        };
        let Some(area) = self.space.output_geometry(&scene.output) else {
            return;
        };
        let viewport = scene.viewport(area);
        if scene
            .press
            .as_ref()
            .is_some_and(|press| press.viewport != viewport)
        {
            scene.press = None;
        }
        for card in &mut scene.slots {
            if card
                .as_ref()
                .is_some_and(|card| !self.overview_window_available(&card.window))
            {
                *card = None;
            }
        }
        if scene.press.as_ref().is_some_and(
            |press| matches!(press.target, PressTarget::Card(slot) if scene.slots[slot].is_none()),
        ) {
            scene.press = None;
        }
        if scene.slots.get(scene.selected).is_none_or(Option::is_none) {
            let slot = scene
                .slots
                .iter()
                .enumerate()
                .filter(|(_, card)| card.is_some())
                .min_by_key(|(slot, _)| slot.abs_diff(scene.selected))
                .map(|(slot, _)| slot);
            if let Some(slot) = slot {
                scene.selected = slot;
            } else if scene.targets.is_empty() {
                return;
            }
        }
        self.overview.scene = Some(scene);
    }

    fn overview_window(&self, slot: usize) -> Option<Window> {
        self.overview
            .scene
            .as_ref()
            .and_then(|scene| scene.slots.get(slot))
            .and_then(Option::as_ref)
            .filter(|card| self.overview_window_available(&card.window))
            .map(|card| card.window.clone())
    }

    fn accept_overview(&mut self, slot: usize) {
        let Some(window) = self.overview_window(slot) else {
            return;
        };
        self.cancel_overview();
        if self.workspaces.set_desktop_shown(false) {
            self.activate(&window);
        }
    }

    fn move_overview_window(&mut self, slot: usize, destination: u64) {
        let Some(window) = self
            .overview_window(slot)
            .filter(|window| self.window_group_root(window) == *window)
        else {
            return;
        };
        if destination != self.workspaces.active && self.relocate_window_group(&window, destination)
        {
            self.workspace_input_boundary();
            self.refresh_overview();
            self.restore_workspace_focus();
        }
    }

    pub(crate) fn overview_motion(&mut self, position: Option<Point<f64, Logical>>) {
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        let Some(press) = scene.press.as_mut() else {
            return;
        };
        // Crossing out of the host canvas cannot leave an earlier drop target armed.
        let Some(position) = position else {
            scene.press = None;
            return;
        };
        let delta = position - press.start;
        press.moved |= delta.x.hypot(delta.y) >= DRAG_DISTANCE;
        press.hover = position_in(press.viewport.area, position);
    }

    pub(crate) fn overview_key(&mut self, code: u32, logo: bool, shift: bool) {
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        if scene.press.is_some() && code != 9 {
            return;
        }
        let selected = scene.selected;
        match code {
            113 | 114 if logo && shift && !scene.targets.is_empty() => {
                self.move_overview_window(selected, self.workspaces.neighbor(code == 113));
            }
            9 => self.cancel_overview(),
            36 | 104 => self.accept_overview(selected),
            23 | 111 | 113 | 114 | 116 if !scene.slots.is_empty() => {
                if let Some(area) = self.space.output_geometry(&scene.output) {
                    scene.step(code, shift, area);
                }
            }
            _ if logo && Scope::shortcut(code).is_some() => self.cancel_overview(),
            _ => return,
        }
        self.needs_redraw = true;
    }

    pub(crate) fn overview_pointer(
        &mut self,
        button: u32,
        state: ButtonState,
        position: Point<f64, Logical>,
    ) -> bool {
        if state == ButtonState::Pressed {
            if self.overview.scene.is_none() {
                self.overview.buttons.remove(&button);
                return false;
            }
            self.overview.buttons.insert(button);
        } else if !self.overview.buttons.remove(&button) {
            return self.overview.scene.is_some();
        }
        if button != PRIMARY_BUTTON {
            return true;
        }
        self.refresh_overview();
        let Some(scene) = self.overview.scene.as_mut() else {
            return true;
        };
        let Some(area) = self.space.output_geometry(&scene.output) else {
            return true;
        };
        let target = scene.workspace_at(position, area);
        let hit = scene.slots.iter().enumerate().find_map(|(slot, card)| {
            let rect = scene.rect(slot, area);
            (card.is_some() && rect.to_f64().contains(position)).then_some(slot)
        });
        if state == ButtonState::Pressed {
            if scene.press.is_some() {
                return true;
            }
            scene.press = Some(Press {
                target: target
                    .map(PressTarget::Workspace)
                    .or(hit.map(PressTarget::Card))
                    .unwrap_or(PressTarget::Background),
                viewport: scene.viewport(area),
                start: position,
                hover: position_in(area, position),
                moved: false,
            });
        } else if let Some(press) = scene.press.take() {
            let delta = position - press.start;
            let moved = press.moved || delta.x.hypot(delta.y) >= DRAG_DISTANCE;
            match press.target {
                PressTarget::Card(slot) if moved => {
                    if let Some(workspace) = target.filter(|id| *id != self.workspaces.active) {
                        self.note_host_pointer_focus_choice();
                        self.move_overview_window(slot, workspace);
                    }
                }
                PressTarget::Card(slot) if hit == Some(slot) => {
                    self.note_host_pointer_focus_choice();
                    self.accept_overview(slot);
                }
                PressTarget::Workspace(workspace) if !moved && target == Some(workspace) => {
                    self.note_host_pointer_focus_choice();
                    self.cancel_overview();
                    self.select_workspace(workspace);
                }
                PressTarget::Background if !moved && hit.is_none() && target.is_none() => {
                    self.cancel_overview()
                }
                _ => {}
            }
        }
        true
    }

    pub(crate) fn overview_snapshot(&self) -> Value {
        let Some(scene) = self.overview.scene.as_ref() else {
            return Value::Null;
        };
        let Some(area) = self.space.output_geometry(&scene.output) else {
            return Value::Null;
        };
        let slots: Vec<_> = scene
            .slots
            .iter()
            .enumerate()
            .map(|(slot, card)| {
                let rect = scene.rect(slot, area);
                json!({"window":card.as_ref().and_then(|card| self.window_ids.get(&card.window)),
                "x":rect.loc.x, "y":rect.loc.y, "width":rect.size.w, "height":rect.size.h})
            })
            .collect();
        let targets: Vec<_> = scene.targets.iter().enumerate().map(|(index, target)| {
            let rect = scene.workspace_rect(index, area);
            json!({"workspace": target.workspace, "active": target.workspace == self.workspaces.active,
                "x":rect.loc.x, "y":rect.loc.y, "width":rect.size.w, "height":rect.size.h})
        }).collect();
        let drag = scene.drag_preview(area, self.workspaces.active).map(|(slot, rect, target)| {
            json!({"window":scene.slots[slot].as_ref().and_then(|card|self.window_ids.get(&card.window)),
                "target":target,"x":rect.loc.x,"y":rect.loc.y,"width":rect.size.w,"height":rect.size.h})
        });
        let selected = scene
            .slots
            .get(scene.selected)
            .is_some_and(Option::is_some)
            .then_some(scene.selected);
        json!({"scope": if scene.scope == Scope::Workspace { "workspace" } else { "application" },
            "output": scene.output.name(), "selected_slot":selected, "slots":slots,
            "workspace_targets":targets,"drag":drag})
    }
}

fn position_in(
    area: Rectangle<i32, Logical>,
    position: Point<f64, Logical>,
) -> Option<Point<f64, Logical>> {
    area.to_f64().contains(position).then_some(position)
}
