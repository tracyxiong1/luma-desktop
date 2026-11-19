//! A compositor-owned scene. A slot keeps its geometry until overview closes,
//! so removing a window cannot move its neighbor underneath a held pointer.
use std::collections::HashSet;

use serde_json::{json, Value};
use smithay::{
    backend::{input::ButtonState, renderer::element::Id},
    desktop::Window,
    output::Output,
    utils::{Logical, Point, Rectangle},
};

use crate::Luma;

const PRIMARY_BUTTON: u32 = 0x110;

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
    Card(usize, Rectangle<i32, Logical>),
}

pub(crate) struct Scene {
    pub output: Output,
    pub background: Id,
    pub slots: Vec<Option<Card>>,
    pub selected: usize,
    scope: Scope,
    press: Option<PressTarget>,
}

impl Scene {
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
        let (columns, _) = self.dimensions(area);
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
        if roots.is_empty() {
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

    pub(crate) fn refresh_overview(&mut self) {
        let Some(mut scene) = self.overview.scene.take() else {
            return;
        };
        if self.space.output_geometry(&scene.output).is_none() {
            return;
        }
        for card in &mut scene.slots {
            if card
                .as_ref()
                .is_some_and(|card| !self.overview_window_available(&card.window))
            {
                *card = None;
            }
        }
        if scene.slots[scene.selected].is_none() {
            let Some(slot) = scene
                .slots
                .iter()
                .enumerate()
                .filter(|(_, card)| card.is_some())
                .min_by_key(|(slot, _)| slot.abs_diff(scene.selected))
                .map(|(slot, _)| slot)
            else {
                return;
            };
            scene.selected = slot;
        }
        self.overview.scene = Some(scene);
    }

    fn accept_overview(&mut self, slot: usize) {
        let window = self
            .overview
            .scene
            .as_ref()
            .and_then(|scene| scene.slots.get(slot))
            .and_then(Option::as_ref)
            .map(|card| card.window.clone());
        let Some(window) = window.filter(|window| self.overview_window_available(window)) else {
            return;
        };
        self.cancel_overview();
        if self.workspaces.set_desktop_shown(false) {
            self.activate(&window);
        }
    }

    pub(crate) fn overview_key(&mut self, code: u32, logo: bool, shift: bool) {
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        let selected = scene.selected;
        match code {
            9 => self.cancel_overview(),
            36 | 104 => self.accept_overview(selected),
            23 | 111 | 113 | 114 | 116 => {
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
        let hit = scene.slots.iter().enumerate().find_map(|(slot, card)| {
            let rect = scene.rect(slot, area);
            (card.is_some() && rect.to_f64().contains(position)).then_some((slot, rect))
        });
        if state == ButtonState::Pressed {
            scene.press = Some(hit.map_or(PressTarget::Background, |(slot, rect)| {
                PressTarget::Card(slot, rect)
            }));
        } else {
            match scene.press.take() {
                Some(PressTarget::Card(slot, rect)) if hit == Some((slot, rect)) => {
                    self.note_host_pointer_focus_choice();
                    self.accept_overview(slot);
                }
                Some(PressTarget::Background) if hit.is_none() => self.cancel_overview(),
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
        json!({"scope": if scene.scope == Scope::Workspace { "workspace" } else { "application" },
            "output": scene.output.name(), "selected_slot":scene.selected, "slots":slots})
    }
}
