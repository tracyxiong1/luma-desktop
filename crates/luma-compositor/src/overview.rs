//! A compositor-owned scene. A slot keeps its geometry until overview closes,
//! so removing a window cannot move its neighbor underneath a held pointer.
use std::collections::HashSet;

use serde_json::{json, Value};
use smithay::{
    backend::{input::ButtonState, renderer::element::Id},
    desktop::Window,
    output::Output,
    utils::{Logical, Physical, Point, Rectangle, Size, Transform},
};

use crate::{
    ime_gate::KeyEvent,
    shell_actions::{ActionState, ActivationAuthority},
    Luma,
};

const PRIMARY_BUTTON: u32 = 0x110;
const DRAG_DISTANCE: f64 = 8.0;
const STATUS_HEIGHT: i32 = 62;
const COMPACT_STATUS_HEIGHT: i32 = 48;
const STATUS_CAPTION_ROW_EXTRA: i32 = 16;
const SHORT_OUTPUT_HEIGHT: i32 = 320;
const WORKSPACE_BUTTON_PITCH: i32 = 32;
const KEY_HOME: u32 = 110;
const KEY_PAGE_UP: u32 = 112;
const KEY_END: u32 = 115;
const KEY_PAGE_DOWN: u32 = 117;
const KEY_INSERT: u32 = 118;
const WORKSPACE_STRIP_TOP: i32 = 12;
const WORKSPACE_STRIP_BOTTOM: i32 = 5;
const WORKSPACE_TARGET_MIN_WIDTH: i32 = 28;
const WORKSPACE_TARGET_MIN_HEIGHT: i32 = 22;
const CREATE_WORKSPACE_GLYPH: usize = 10;

struct StatusLayout {
    size: Size<i32, Logical>,
    columns: i32,
    page_size: i32,
    caption_row: bool,
}

fn status_layout(output: Size<i32, Logical>, workspaces: usize) -> StatusLayout {
    let width = (output.w - 32).clamp(1, 560);
    let columns = ((width - 32) / WORKSPACE_BUTTON_PITCH).max(1);
    let rows = workspaces.div_ceil(columns as usize) as i32;
    let paged = rows > 1 && columns > 2 && output.h < SHORT_OUTPUT_HEIGHT;
    let caption_row = width <= 300;
    let height = if paged {
        COMPACT_STATUS_HEIGHT + WORKSPACE_BUTTON_PITCH
    } else {
        STATUS_HEIGHT + rows * WORKSPACE_BUTTON_PITCH
    };
    StatusLayout {
        size: (
            width,
            height
                + if caption_row {
                    STATUS_CAPTION_ROW_EXTRA
                } else {
                    0
                },
        )
            .into(),
        columns,
        page_size: if paged { columns - 2 } else { 0 },
        caption_row,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Scope {
    Workspace,
    Application,
    DockApplication,
}

pub(crate) struct Card {
    pub window: Window,
    pub(crate) border: Id,
    pub(crate) selected_border: Id,
    pub(crate) backdrop: Id,
    pub(crate) workspace_badge: Id,
    pub(crate) workspace_label: Id,
}

impl Card {
    fn new(window: Window) -> Self {
        Self {
            window,
            border: Id::new(),
            selected_border: Id::new(),
            backdrop: Id::new(),
            workspace_badge: Id::new(),
            workspace_label: Id::new(),
        }
    }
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
    primary: bool,
    physical_size: Size<i32, Physical>,
    scale: f64,
    transform: Transform,
}

impl Viewport {
    fn new(output: &Output, area: Rectangle<i32, Logical>, primary: bool) -> Option<Self> {
        Some(Self {
            area,
            primary,
            physical_size: output.current_mode()?.size,
            scale: output.current_scale().fractional_scale(),
            transform: output.current_transform(),
        })
    }
}

struct Press {
    target: PressTarget,
    start: Point<f64, Logical>,
    moved: bool,
    hover: Option<Point<f64, Logical>>,
}

pub(crate) struct WorkspaceTarget {
    pub destination: WorkspaceDestination,
    pub border: Id,
    pub active: Id,
    pub highlighted: Id,
    pub backdrop: Id,
    pub label: Id,
    pub glyphs: Vec<usize>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum WorkspaceDestination {
    Existing(u64),
    Create,
}

impl WorkspaceTarget {
    fn new(destination: WorkspaceDestination) -> Self {
        Self {
            destination,
            border: Id::new(),
            active: Id::new(),
            highlighted: Id::new(),
            backdrop: Id::new(),
            label: Id::new(),
            glyphs: match destination {
                WorkspaceDestination::Existing(id) => workspace_digits(id),
                WorkspaceDestination::Create => vec![CREATE_WORKSPACE_GLYPH],
            },
        }
    }
}

pub(crate) fn workspace_digits(workspace: u64) -> Vec<usize> {
    workspace
        .to_string()
        .bytes()
        .map(|digit| usize::from(digit - b'0'))
        .collect()
}

pub(crate) struct Board {
    pub output: Output,
    viewport: Viewport,
    pub background: Id,
    pub slots: Vec<usize>,
    pub targets: Vec<WorkspaceTarget>,
    pub ghost_border: Id,
    pub ghost_backdrop: Id,
    pub drop_outline: [Id; 4],
}

pub(crate) struct DragPreview {
    pub slot: usize,
    pub rect: Rectangle<i32, Logical>,
    pub workspace: Option<WorkspaceDestination>,
    pub display: bool,
}

struct WorkspaceStrip {
    columns: i32,
    rows: i32,
    gap: i32,
    tile: Size<i32, Logical>,
}

impl WorkspaceStrip {
    fn height(&self) -> i32 {
        WORKSPACE_STRIP_TOP
            + self.rows * self.tile.h
            + (self.rows - 1) * self.gap
            + WORKSPACE_STRIP_BOTTOM
    }
}

impl Board {
    fn new(output: Output, viewport: Viewport, workspaces: &[u64], can_create: bool) -> Self {
        let mut board = Self {
            output,
            viewport,
            background: Id::new(),
            slots: Vec::new(),
            targets: Vec::new(),
            ghost_border: Id::new(),
            ghost_backdrop: Id::new(),
            drop_outline: std::array::from_fn(|_| Id::new()),
        };
        board.update_targets(workspaces, can_create);
        board
    }

    fn update_targets(&mut self, workspaces: &[u64], can_create: bool) {
        let create = self
            .targets
            .last()
            .is_some_and(|target| target.destination == WorkspaceDestination::Create);
        let previous_create = if create { self.targets.pop() } else { None };
        // Existing workspaces keep their order when removed. New IDs append.
        self.targets.retain(|target| {
            matches!(target.destination, WorkspaceDestination::Existing(id) if workspaces.contains(&id))
        });
        self.targets.extend(
            workspaces[self.targets.len()..]
                .iter()
                .copied()
                .map(WorkspaceDestination::Existing)
                .map(WorkspaceTarget::new),
        );
        if can_create {
            self.targets.push(
                previous_create
                    .unwrap_or_else(|| WorkspaceTarget::new(WorkspaceDestination::Create)),
            );
        }
    }

    pub(crate) fn area(&self) -> Rectangle<i32, Logical> {
        self.viewport.area
    }

    fn workspace_strip(&self) -> Option<WorkspaceStrip> {
        let count = self.targets.len() as i32;
        if count == 0 {
            return None;
        }
        let area = self.area();
        let gap = if count > 8 { 5 } else { 10 };
        let available = (area.size.w - 32).max(1);
        let columns = ((available + gap) / (WORKSPACE_TARGET_MIN_WIDTH + gap)).clamp(1, count);
        let rows = (count + columns - 1) / columns;
        let width = ((available - gap * (columns - 1)) / columns).min(120);
        let preferred = (area.size.h / 6).clamp(48, 76);
        let height =
            ((preferred - WORKSPACE_STRIP_TOP - WORKSPACE_STRIP_BOTTOM - gap * (rows - 1)) / rows)
                .max(WORKSPACE_TARGET_MIN_HEIGHT);
        Some(WorkspaceStrip {
            columns,
            rows,
            gap,
            tile: (width, height).into(),
        })
    }

    fn grid_area(&self) -> Rectangle<i32, Logical> {
        let mut area = self.area();
        let strip = self.workspace_strip().map_or(0, |strip| strip.height());
        let status = if self.viewport.primary {
            let workspace_count = self
                .targets
                .iter()
                .filter(|target| target.destination != WorkspaceDestination::Create)
                .count();
            status_layout(area.size, workspace_count).size.h + crate::window_layout::DOCK_MARGIN
        } else {
            0
        };
        area.loc.y += strip;
        area.size.h = (area.size.h - strip - status).max(1);
        area
    }

    pub(crate) fn workspace_rect(&self, index: usize) -> Rectangle<i32, Logical> {
        let area = self.area();
        let strip = self.workspace_strip().expect("workspace target exists");
        let count = self.targets.len() as i32;
        let row = index as i32 / strip.columns;
        let column = index as i32 % strip.columns;
        let in_row = (count - row * strip.columns).min(strip.columns);
        let total = strip.tile.w * in_row + strip.gap * (in_row - 1);
        let x = (area.size.w - total) / 2 + column * (strip.tile.w + strip.gap);
        let y = WORKSPACE_STRIP_TOP + row * (strip.tile.h + strip.gap);
        Rectangle::new(area.loc + Point::from((x, y)), strip.tile)
    }

    fn workspace_at(
        &self,
        position: Point<f64, Logical>,
        dragging: bool,
    ) -> Option<WorkspaceDestination> {
        self.targets
            .iter()
            .enumerate()
            .filter(|(_, target)| dragging || target.destination != WorkspaceDestination::Create)
            .find_map(|(index, target)| {
                self.workspace_rect(index)
                    .to_f64()
                    .contains(position)
                    .then_some(target.destination)
            })
    }

    fn dimensions(&self, area: Rectangle<i32, Logical>) -> (usize, usize) {
        let aspect = f64::from(area.size.w) / f64::from(area.size.h.max(1));
        let ideal = (self.slots.len() as f64 * aspect / (16.0 / 10.0)).sqrt();
        let columns = (ideal.ceil() as usize).clamp(1, self.slots.len());
        (columns, self.slots.len().div_ceil(columns))
    }

    pub(crate) fn rect(&self, slot: usize) -> Rectangle<i32, Logical> {
        let area = self.grid_area();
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
}

pub(crate) struct Scene {
    pub boards: Vec<Board>,
    pub slots: Vec<Option<Card>>,
    pub selected: usize,
    pub keyboard_workspace: Option<u64>,
    pub(super) shortcut_prefix: Option<KeyEvent>,
    workspace_ids: Vec<u64>,
    can_create_workspace: bool,
    scope: Scope,
    application: Option<u64>,
    press: Option<Press>,
}

impl Scene {
    pub(crate) fn is_application(&self) -> bool {
        self.scope != Scope::Workspace
    }

    fn board_at(&self, position: Point<f64, Logical>) -> Option<&Board> {
        self.boards
            .iter()
            .find(|board| board.area().to_f64().contains(position))
    }

    fn card_at(&self, board: &Board, position: Point<f64, Logical>) -> Option<usize> {
        board.slots.iter().enumerate().find_map(|(local, &slot)| {
            (self.slots[slot].is_some() && board.rect(local).to_f64().contains(position))
                .then_some(slot)
        })
    }

    fn card_rect(&self, slot: usize) -> Option<Rectangle<i32, Logical>> {
        self.boards.iter().find_map(|board| {
            board
                .slots
                .iter()
                .position(|index| *index == slot)
                .map(|local| board.rect(local))
        })
    }

    fn navigate_workspaces(&mut self, code: u32, active: u64) -> bool {
        let ids = &self.workspace_ids;
        let Some(current) = self
            .keyboard_workspace
            .and_then(|id| ids.iter().position(|entry| *entry == id))
            .or_else(|| ids.iter().position(|id| *id == active))
        else {
            return false;
        };
        let next = match code {
            KEY_HOME => 0,
            KEY_END => ids.len() - 1,
            KEY_PAGE_UP | 113 => current.saturating_sub(1),
            KEY_PAGE_DOWN | 114 => (current + 1).min(ids.len() - 1),
            _ => return false,
        };
        let changed = self.keyboard_workspace != Some(ids[next]);
        self.keyboard_workspace = Some(ids[next]);
        changed
    }

    pub(crate) fn dragged_slot(&self) -> Option<usize> {
        let press = self.press.as_ref()?;
        match press.target {
            PressTarget::Card(slot)
                if press.moved
                    && (self.boards.len() > 1
                        || !self.workspace_ids.is_empty()
                        || self.can_create_workspace) =>
            {
                Some(slot)
            }
            _ => None,
        }
    }

    fn drag_preview(
        &self,
        board: &Board,
    ) -> Option<(usize, Rectangle<i32, Logical>, Option<WorkspaceDestination>)> {
        let slot = self.dragged_slot()?;
        let position = self.press.as_ref()?.hover?;
        let area = board.area();
        if !area.to_f64().contains(position) {
            return None;
        }
        let card = self.card_rect(slot)?;
        let width = (card.size.w / 3).clamp(24, 168).min(area.size.w);
        let grid = board.grid_area();
        let height = (card.size.h / 3).clamp(16, 105).min(grid.size.h);
        // Offset the lifted card from the cursor and keep the drop strip readable.
        let x =
            (position.x.round() as i32 + 14).clamp(area.loc.x, area.loc.x + area.size.w - width);
        let y =
            (position.y.round() as i32 + 16).clamp(grid.loc.y, grid.loc.y + grid.size.h - height);
        Some((
            slot,
            Rectangle::new((x, y).into(), (width, height).into()),
            board.workspace_at(position, true),
        ))
    }

    fn step(&mut self, code: u32, backwards: bool) {
        let current = self.selected;
        let len = self.slots.len();
        let direction = match code {
            111 => Some((false, -1)),
            116 => Some((false, 1)),
            113 => Some((true, -1)),
            114 => Some((true, 1)),
            _ => None,
        };
        let next = if code == KEY_HOME {
            self.slots.iter().position(Option::is_some)
        } else if code == KEY_END {
            self.slots.iter().rposition(Option::is_some)
        } else if let Some((horizontal, sign)) = direction {
            let Some(origin) = self.card_rect(current) else {
                return;
            };
            // Search both outputs in logical scene space. Prefer cards that
            // overlap the origin on the perpendicular axis.
            self.boards
                .iter()
                .flat_map(|board| {
                    board
                        .slots
                        .iter()
                        .enumerate()
                        .map(move |(local, &slot)| (board, local, slot))
                })
                .filter_map(|(board, local, slot)| {
                    self.slots[slot].as_ref()?;
                    let rect = board.rect(local);
                    let dx = rect.loc.x + rect.size.w / 2 - (origin.loc.x + origin.size.w / 2);
                    let dy = rect.loc.y + rect.size.h / 2 - (origin.loc.y + origin.size.h / 2);
                    let (forward, sideways, overlap) = if horizontal {
                        (
                            dx * sign,
                            dy,
                            perpendicular_overlap(
                                origin.loc.y,
                                origin.size.h,
                                rect.loc.y,
                                rect.size.h,
                            ),
                        )
                    } else {
                        (
                            dy * sign,
                            dx,
                            perpendicular_overlap(
                                origin.loc.x,
                                origin.size.w,
                                rect.loc.x,
                                rect.size.w,
                            ),
                        )
                    };
                    (forward > 0).then_some((
                        !overlap,
                        i64::from(forward).pow(2) + i64::from(sideways).pow(2),
                        slot,
                    ))
                })
                .min()
                .map(|(_, _, slot)| slot)
        } else {
            self.slots
                .iter()
                .enumerate()
                .filter(|(_, card)| card.is_some())
                .map(|(slot, _)| slot)
                .min_by_key(|slot| {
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
                })
        };
        if let Some(slot) = next {
            self.selected = slot;
        }
    }
}

fn perpendicular_overlap(start: i32, extent: i32, other: i32, other_extent: i32) -> bool {
    start < other + other_extent && other < start + extent
}

#[derive(Default)]
pub(crate) struct Overview {
    pub scene: Option<Scene>,
    revision: u64,
    // Complete the original button sequence even if an Escape, workspace
    // switch, or client exit has already dismissed the scene.
    buttons: HashSet<u32>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum OverviewAction {
    Previous,
    Next,
    Activate,
    CloseWindow(u64),
    MoveToOtherDisplay(u64),
    Cancel,
    CreateWorkspace,
    SwitchWorkspace(u64),
    CloseWorkspace(u64),
}

impl Luma {
    pub(crate) fn overview_status_size(&self, output_size: Size<i32, Logical>) -> (i32, i32) {
        let count = self
            .overview
            .scene
            .as_ref()
            .map_or(0, |scene| scene.workspace_ids.len());
        status_layout(output_size, count).size.into()
    }

    fn overview_viewports(&self) -> impl Iterator<Item = (&Output, Viewport)> {
        self.space
            .outputs()
            .enumerate()
            .filter_map(|(index, output)| {
                Some((
                    output,
                    Viewport::new(output, self.space.output_geometry(output)?, index == 0)?,
                ))
            })
    }

    fn overview_output_index(&self, boards: &[Board], window: &Window) -> usize {
        self.window_output(window)
            .and_then(|output| boards.iter().position(|board| &board.output == output))
            .unwrap_or(0)
    }

    fn overview_window_available(&self, window: &Window, scope: Scope) -> bool {
        self.window_ids.contains_key(window)
            && self.mapped_windows.contains(window)
            && self.window_workspace_admitted(window)
            && (scope != Scope::Workspace || self.on_current_workspace(window))
            && (self.window_has_buffer(window) || self.retained_dock_thumbnail(window).is_some())
    }

    fn overview_root_ids(
        &self,
        scope: Scope,
        application: Option<u64>,
    ) -> impl Iterator<Item = &u64> {
        self.applications
            .model
            .iter()
            .filter(move |app| scope == Scope::Workspace || Some(app.id) == application)
            .flat_map(|app| &app.root_window_ids)
    }

    pub(crate) fn start_overview(&mut self, scope: Scope, time: u32) -> bool {
        if self.dock_keyboard_active() {
            let Some(target) = self.focused_dock_return() else {
                return false;
            };
            return self.open_overview(scope, target.clone(), Some((target, time)));
        }
        self.open_overview(scope, self.active_window.clone(), None)
    }

    pub(crate) fn overview_revision(&self) -> u64 {
        self.overview.revision
    }

    pub(crate) fn start_overview_from_corner(&mut self, scope: Scope) -> bool {
        let anchor = self.remote_focus_target();
        self.open_overview(
            scope,
            anchor.clone(),
            Some((anchor, self.start_time.elapsed().as_millis() as u32)),
        )
    }

    pub(crate) fn start_overview_from_menu(
        &mut self,
        scope: Scope,
        expected: Option<u64>,
        revision: u64,
    ) -> bool {
        let anchor = self.remote_focus_target();
        if revision != self.overview.revision
            || (scope == Scope::Application
                && anchor
                    .as_ref()
                    .and_then(|window| self.window_ids.get(window).copied())
                    != expected)
        {
            return false;
        }
        self.open_overview(
            scope,
            anchor.clone(),
            Some((anchor, self.start_time.elapsed().as_millis() as u32)),
        )
    }

    pub(crate) fn start_application_overview_from_dock(&mut self, window: &Window) -> bool {
        let return_window = self.remote_focus_target();
        self.open_overview(
            Scope::DockApplication,
            Some(window.clone()),
            Some((return_window, self.start_time.elapsed().as_millis() as u32)),
        )
    }

    fn open_overview(
        &mut self,
        scope: Scope,
        anchor: Option<Window>,
        shell_return: Option<(Option<Window>, u32)>,
    ) -> bool {
        if self.overview.scene.is_some()
            || self.overview.revision == u64::MAX
            || self.switcher.active
            || !self.switcher_pointer_ready()
            || self.capture_shell_input_origin().is_none()
        {
            return false;
        }
        self.control_model();
        let active_root = anchor.as_ref().map(|window| self.window_group_root(window));
        let active_app = active_root
            .as_ref()
            .and_then(|window| self.window_ids.get(window))
            .and_then(|id| self.applications.application_for(*id));
        if scope != Scope::Workspace && active_app.is_none() {
            return false;
        }
        let recent = self.applications.recent_windows();
        let mut roots: Vec<_> = self
            .overview_root_ids(scope, active_app)
            .filter_map(|id| {
                let (window, _) = self.window_ids.iter().find(|(_, current)| *current == id)?;
                self.overview_window_available(window, scope)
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
        if roots.is_empty() && scope != Scope::Workspace {
            return false;
        }
        let selected = roots
            .iter()
            .position(|(_, window)| Some(window) == active_root.as_ref())
            .unwrap_or(0);
        let workspace_ids = if has_workspace_targets {
            self.workspaces.ids().to_vec()
        } else {
            Vec::new()
        };
        let can_create_workspace = scope == Scope::Workspace && self.workspaces.can_create();
        let mut boards: Vec<_> = self
            .overview_viewports()
            .map(|(output, viewport)| {
                Board::new(
                    output.clone(),
                    viewport,
                    &workspace_ids,
                    can_create_workspace,
                )
            })
            .collect();
        if boards.is_empty() {
            return false;
        }
        for (slot, (_, window)) in roots.iter().enumerate() {
            let index = self.overview_output_index(&boards, window);
            boards[index].slots.push(slot);
        }
        if let Some(grab) = self.popup_grab.as_mut() {
            grab.ungrab(smithay::desktop::PopupUngrabStrategy::All);
        }
        self.release_popup_grab();
        if let Some((return_window, time)) = shell_return {
            self.cancel_dock_keyboard();
            self.system_keys.claim_workspace_boundary();
            self.restore_dock_keyboard_focus(return_window, time);
        }
        self.discard_pending_ime_keys();
        self.cancel_host_pointer_gesture();
        self.interrupt_finger_scroll();
        self.cancel_touch_sequence();
        self.overview.revision += 1;
        self.overview.scene = Some(Scene {
            boards,
            slots: roots
                .into_iter()
                .map(|(_, window)| Some(Card::new(window)))
                .collect(),
            selected,
            keyboard_workspace: None,
            shortcut_prefix: None,
            workspace_ids,
            can_create_workspace,
            scope,
            application: active_app,
            press: None,
        });
        self.layout_shell();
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
        self.refresh_overview_scene(false);
    }

    pub(crate) fn refresh_overview_after_applications(&mut self) {
        self.refresh_overview_scene(true);
    }

    fn refresh_overview_scene(&mut self, refresh_membership: bool) {
        let Some(mut scene) = self.overview.scene.take() else {
            return;
        };
        let Some(mut changed) = self.sync_overview_outputs(&mut scene) else {
            return;
        };
        for card in &mut scene.slots {
            if card
                .as_ref()
                .is_some_and(|card| !self.overview_window_available(&card.window, scene.scope))
            {
                *card = None;
                changed = true;
            }
        }
        if scene.press.as_ref().is_some_and(
            |press| matches!(press.target, PressTarget::Card(slot) if scene.slots[slot].is_none()),
        ) {
            scene.press = None;
        }
        // Reflow only between gestures. A release must hit the same layout
        // that received the press, even if a window maps or changes display.
        if refresh_membership && scene.press.is_none() && self.overview.buttons.is_empty() {
            changed |= self.sync_overview_card_outputs(&mut scene);
            changed |= self.add_overview_windows(&mut scene);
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
            } else if scene.scope != Scope::Workspace {
                return;
            }
        }
        self.overview.scene = Some(scene);
        if changed {
            self.overview_changed();
        }
    }

    fn sync_overview_card_outputs(&self, scene: &mut Scene) -> bool {
        if scene.boards.len() < 2 {
            return false;
        }
        let mut transfers = Vec::new();
        for (source, board) in scene.boards.iter().enumerate() {
            for (position, &slot) in board.slots.iter().enumerate() {
                let Some(card) = scene.slots[slot].as_ref() else {
                    continue;
                };
                let destination = self.overview_output_index(&scene.boards, &card.window);
                if destination != source {
                    transfers.push((source, position, slot, destination));
                }
            }
        }
        let changed = !transfers.is_empty();
        for (source, position, slot, destination) in transfers {
            let slots = &mut scene.boards[destination].slots;
            let vacancy =
                if let Some(empty) = slots.iter().position(|&slot| scene.slots[slot].is_none()) {
                    std::mem::replace(&mut slots[empty], slot)
                } else {
                    let vacancy = scene.slots.len();
                    slots.push(slot);
                    scene.slots.push(None);
                    vacancy
                };
            // Keep the source grid's shape and the transferred card's ID.
            scene.boards[source].slots[position] = vacancy;
        }
        changed
    }

    fn add_overview_windows(&self, scene: &mut Scene) -> bool {
        let shown: HashSet<_> = scene
            .slots
            .iter()
            .flatten()
            .filter_map(|card| self.window_ids.get(&card.window))
            .collect();
        let mut additions: Vec<_> = self
            .overview_root_ids(scene.scope, scene.application)
            .filter(|id| !shown.contains(id))
            .filter_map(|id| {
                let (window, _) = self.window_ids.iter().find(|(_, current)| *current == id)?;
                self.overview_window_available(window, scene.scope)
                    .then_some((*id, window.clone()))
            })
            .collect();
        additions.sort_unstable_by_key(|(id, _)| *id);
        let changed = !additions.is_empty();
        for (_, window) in additions {
            let output = self.overview_output_index(&scene.boards, &window);
            let board = &mut scene.boards[output];
            let card = Some(Card::new(window));
            if let Some(slot) = board
                .slots
                .iter()
                .find(|&&slot| scene.slots[slot].is_none())
            {
                scene.slots[*slot] = card;
            } else {
                board.slots.push(scene.slots.len());
                scene.slots.push(card);
            }
        }
        changed
    }

    fn overview_changed(&mut self) {
        if let Some(revision) = self.overview.revision.checked_add(1) {
            self.overview.revision = revision;
        } else {
            self.cancel_overview();
        }
        self.needs_redraw = true;
    }

    fn sync_overview_outputs(&self, scene: &mut Scene) -> Option<bool> {
        if self.overview_viewports().eq(scene
            .boards
            .iter()
            .map(|board| (&board.output, board.viewport)))
        {
            return (!scene.boards.is_empty()).then_some(false);
        }
        // Cancel both click and drag on any geometry change, including a
        // change to a different output than the one that received the press.
        scene.press = None;
        let mut retired = std::mem::take(&mut scene.boards);
        scene.boards = self
            .overview_viewports()
            .map(|(output, viewport)| {
                if let Some(index) = retired.iter().position(|board| &board.output == output) {
                    let mut board = retired.swap_remove(index);
                    board.viewport = viewport;
                    board
                } else {
                    Board::new(
                        output.clone(),
                        viewport,
                        &scene.workspace_ids,
                        scene.can_create_workspace,
                    )
                }
            })
            .collect();
        if scene.boards.is_empty() {
            return None;
        }
        for slot in retired.into_iter().flat_map(|board| board.slots) {
            if let Some(card) = scene.slots[slot].as_ref() {
                let board = self.overview_output_index(&scene.boards, &card.window);
                scene.boards[board].slots.push(slot);
            }
        }
        Some(true)
    }

    fn overview_window(&self, slot: usize) -> Option<Window> {
        let scene = self.overview.scene.as_ref()?;
        scene
            .slots
            .get(slot)
            .and_then(Option::as_ref)
            .filter(|card| self.overview_window_available(&card.window, scene.scope))
            .map(|card| card.window.clone())
    }

    pub(crate) fn overview_drag_preview(&self, board: &Board) -> Option<DragPreview> {
        let scene = self.overview.scene.as_ref()?;
        let (slot, rect, workspace) = scene.drag_preview(board)?;
        let card = scene.slots[slot].as_ref()?;
        let display =
            workspace.is_none() && self.can_move_window_to_display(&card.window, &board.output);
        Some(DragPreview {
            slot,
            rect,
            workspace: workspace
                .filter(|target| *target != WorkspaceDestination::Existing(self.workspaces.active)),
            display,
        })
    }

    pub(crate) fn overview_action_target(
        &self,
        revision: u64,
        operation: OverviewAction,
    ) -> Result<Option<Window>, &'static str> {
        let scene = self
            .overview
            .scene
            .as_ref()
            .filter(|_| self.overview.revision == revision)
            .ok_or("overview_changed")?;
        if operation != OverviewAction::Cancel && scene.press.is_some() {
            return Err("overview_pointer_busy");
        }
        let count = scene.slots.iter().flatten().count();
        match operation {
            OverviewAction::Activate => self
                .overview_window(scene.selected)
                .map(Some)
                .ok_or("target_unavailable"),
            OverviewAction::CloseWindow(id) => self
                .overview_window(scene.selected)
                .filter(|window| self.window_ids.get(window) == Some(&id))
                .ok_or("target_unavailable")
                .and_then(|window| {
                    self.can_request_window_close(&window)
                        .then_some(Some(window))
                        .ok_or("close_unavailable")
                }),
            OverviewAction::MoveToOtherDisplay(id) => self
                .overview_display_move_window()
                .filter(|window| self.window_ids.get(window) == Some(&id))
                .map(Some)
                .ok_or("display_move_unavailable"),
            OverviewAction::Previous | OverviewAction::Next if count < 2 => {
                Err("target_unavailable")
            }
            OverviewAction::CreateWorkspace if scene.scope != Scope::Workspace => {
                Err("workspace_unavailable")
            }
            OverviewAction::CreateWorkspace if !self.workspaces.can_create() => {
                Err("workspace_capacity")
            }
            OverviewAction::SwitchWorkspace(id)
                if id == self.workspaces.active
                    || !scene.workspace_ids.contains(&id)
                    || !self.workspaces.contains(id) =>
            {
                Err("workspace_unavailable")
            }
            OverviewAction::CloseWorkspace(id)
                if scene.scope != Scope::Workspace
                    || !scene.workspace_ids.contains(&id)
                    || !self.workspaces.contains(id) =>
            {
                Err("workspace_unavailable")
            }
            OverviewAction::CloseWorkspace(_) if !self.workspaces.can_close() => {
                Err("last_workspace")
            }
            _ => Ok(None),
        }
    }

    pub(crate) fn overview_panel_action(&mut self, operation: OverviewAction) -> bool {
        match operation {
            OverviewAction::Previous | OverviewAction::Next => {
                self.step_overview(23, operation == OverviewAction::Previous);
            }
            OverviewAction::Cancel => self.cancel_overview(),
            OverviewAction::CreateWorkspace => return self.create_overview_workspace().is_some(),
            OverviewAction::SwitchWorkspace(id) => return self.select_workspace(id),
            OverviewAction::CloseWorkspace(id) if id != self.workspaces.active => {
                if !self.retire_workspace(id) {
                    return false;
                }
                self.update_overview_workspace_targets();
                self.refresh_overview_after_applications();
                return true;
            }
            OverviewAction::CloseWorkspace(id) => return self.close_workspace(id),
            OverviewAction::MoveToOtherDisplay(id) => {
                let Some(window) = self
                    .overview_display_move_window()
                    .filter(|window| self.window_ids.get(window) == Some(&id))
                else {
                    return false;
                };
                return self.move_to_other_display(&window);
            }
            OverviewAction::Activate | OverviewAction::CloseWindow(_) => {
                unreachable!("activation uses the common focus authority path")
            }
        }
        self.refresh_modal_pointer();
        true
    }

    fn overview_display_move_window(&self) -> Option<Window> {
        let scene = self.overview.scene.as_ref()?;
        if scene.press.is_some() || scene.keyboard_workspace.is_some() {
            return None;
        }
        self.overview_window(scene.selected)
            .filter(|window| self.other_display(window).is_some())
    }

    pub(crate) fn move_overview_selection_to_other_display(&mut self, event: KeyEvent) {
        if let Some(window) = self.overview_display_move_window() {
            if self.move_to_other_display(&window) {
                self.note_input_focus_choice(event.gesture);
            }
        }
    }

    fn create_overview_workspace(&mut self) -> Option<u64> {
        self.overview
            .scene
            .as_ref()
            .filter(|scene| scene.scope == Scope::Workspace && scene.press.is_none())?;
        let id = self.workspaces.create_in_background()?;
        self.update_overview_workspace_targets();
        Some(id)
    }

    fn update_overview_workspace_targets(&mut self) {
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        scene.workspace_ids = self.workspaces.ids().to_vec();
        scene.can_create_workspace = self.workspaces.can_create();
        for board in &mut scene.boards {
            board.update_targets(&scene.workspace_ids, scene.can_create_workspace);
        }
        self.overview_changed();
        self.layout_shell();
        self.refresh_modal_pointer();
    }

    fn step_overview(&mut self, code: u32, backwards: bool) {
        if let Some(scene) = self
            .overview
            .scene
            .as_mut()
            .filter(|scene| !scene.slots.is_empty())
        {
            let left_workspace_selection = scene.keyboard_workspace.take().is_some();
            let previous = scene.selected;
            scene.step(code, backwards);
            if left_workspace_selection || scene.selected != previous {
                self.overview_changed();
            }
        }
    }

    fn accept_overview(&mut self, slot: usize) {
        let Some(window) = self.overview_window(slot) else {
            return;
        };
        self.cancel_overview();
        if self.enter_window_workspace(&window) && self.workspaces.set_desktop_shown(false) {
            self.activate(&window);
        }
    }

    fn move_overview_window(&mut self, slot: usize, destination: WorkspaceDestination) {
        let Some(window) = self.overview_window(slot).filter(|window| {
            self.window_group_root(window) == *window && self.can_relocate_window_group(window)
        }) else {
            return;
        };
        let destination = match destination {
            WorkspaceDestination::Existing(id) => id,
            WorkspaceDestination::Create => {
                let Some(id) = self.create_overview_workspace() else {
                    return;
                };
                id
            }
        };
        if destination != self.workspaces.active && self.relocate_window_group(&window, destination)
        {
            self.workspace_input_boundary();
            self.refresh_overview();
            self.restore_workspace_focus();
        }
    }

    pub(crate) fn select_overview_neighbor(&mut self, event: KeyEvent) {
        let destination = self.workspaces.neighbor(event.code.raw() == 113);
        if destination != self.workspaces.active
            && self
                .overview
                .scene
                .as_ref()
                .is_some_and(|scene| scene.press.is_none())
        {
            self.note_input_focus_choice(event.gesture);
            self.select_workspace(destination);
        }
    }

    pub(crate) fn close_overview_selection(&mut self, event: KeyEvent) {
        let Some(window) = self
            .overview
            .scene
            .as_ref()
            .filter(|scene| scene.press.is_none())
            .and_then(|scene| self.overview_window(scene.selected))
            .filter(|window| self.can_request_window_close(window))
        else {
            return;
        };
        self.note_input_focus_choice(event.gesture);
        self.close_window_from_overview(&window, None);
    }

    pub(crate) fn close_overview_workspace_selection(&mut self, event: KeyEvent) {
        let Some(scene) = self
            .overview
            .scene
            .as_mut()
            .filter(|scene| scene.scope == Scope::Workspace && scene.press.is_none())
        else {
            return;
        };
        let Some(workspace) = scene.keyboard_workspace else {
            return;
        };
        if !self.workspaces.contains(workspace) {
            scene.keyboard_workspace = None;
            self.overview_changed();
            return;
        }
        if !self.workspaces.can_close() {
            return;
        }
        scene.keyboard_workspace = None;
        if workspace == self.workspaces.active {
            self.note_input_focus_choice(event.gesture);
        }
        self.overview_panel_action(OverviewAction::CloseWorkspace(workspace));
    }

    pub(crate) fn close_window_from_overview(
        &mut self,
        window: &Window,
        authority: Option<ActivationAuthority>,
    ) -> ActionState {
        self.cancel_overview();
        self.discard_pending_ime_keys();
        self.refresh_modal_pointer();
        if self.enter_window_workspace(window) && self.workspaces.set_desktop_shown(false) {
            self.close_window_for_user(window, authority)
        } else {
            ActionState::Failed
        }
    }

    pub(crate) fn overview_motion(&mut self, position: Option<Point<f64, Logical>>) {
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        // Crossing out of the host canvas cannot leave an earlier drop target armed.
        let Some(position) = position else {
            scene.press = None;
            return;
        };
        if let Some(press) = scene.press.as_mut() {
            let delta = position - press.start;
            press.moved |= delta.x.hypot(delta.y) >= DRAG_DISTANCE;
            press.hover = Some(position);
            return;
        }
        if scene.scope != Scope::DockApplication
            || !self.pressed_pointer_buttons.is_empty()
            || self
                .seat
                .get_pointer()
                .is_some_and(|pointer| pointer.current_location() == position)
        {
            return;
        }
        if let Some(slot) = scene
            .board_at(position)
            .and_then(|board| scene.card_at(board, position))
            .filter(|slot| *slot != scene.selected)
        {
            scene.selected = slot;
            self.overview_changed();
        }
    }

    pub(crate) fn overview_key(
        &mut self,
        event: KeyEvent,
        logo: bool,
        shift: bool,
        overview_shortcut: bool,
    ) {
        let code = event.code.raw();
        let Some(scene) = self.overview.scene.as_mut() else {
            return;
        };
        if scene.press.is_some() && code != 9 {
            return;
        }
        if scene.scope == Scope::Workspace && !logo {
            if let Some(workspace) = scene.keyboard_workspace {
                match code {
                    9 | 23 if !shift => {
                        scene.keyboard_workspace = None;
                        self.overview_changed();
                        return;
                    }
                    36 | 104 if shift => {
                        let slot = scene.selected;
                        scene.keyboard_workspace = None;
                        self.overview_changed();
                        self.move_overview_window(slot, WorkspaceDestination::Existing(workspace));
                        return;
                    }
                    36 | 104 => {
                        if self.workspaces.contains(workspace) {
                            self.cancel_overview();
                            self.select_workspace(workspace);
                        } else {
                            scene.keyboard_workspace = None;
                            self.overview_changed();
                        }
                        return;
                    }
                    _ => {}
                }
            }
            let page = matches!(code, KEY_PAGE_UP | KEY_PAGE_DOWN);
            let workspace_navigation = scene.keyboard_workspace.is_some()
                && matches!(code, KEY_HOME | KEY_END | 113 | 114);
            if !shift && (page || workspace_navigation) {
                if scene.navigate_workspaces(code, self.workspaces.active) {
                    self.overview_changed();
                }
                return;
            }
        }
        let selected = scene.selected;
        match code {
            113 | 114 if logo && shift && !scene.workspace_ids.is_empty() => {
                self.move_overview_window(
                    selected,
                    WorkspaceDestination::Existing(self.workspaces.neighbor(code == 113)),
                );
            }
            9 => self.cancel_overview(),
            36 | 104 => self.accept_overview(selected),
            KEY_INSERT
                if !logo
                    && shift
                    && scene.can_create_workspace
                    && scene.slots.get(selected).is_some_and(Option::is_some) =>
            {
                self.note_input_focus_choice(event.gesture);
                self.move_overview_window(selected, WorkspaceDestination::Create);
            }
            KEY_INSERT if !logo && !shift => {
                self.create_overview_workspace();
            }
            KEY_HOME | KEY_END | 23 | 111 | 113 | 114 | 116 if !scene.slots.is_empty() => {
                self.step_overview(code, shift);
            }
            _ if overview_shortcut => self.cancel_overview(),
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
            if self.overview.buttons.is_empty()
                && self.seat.get_pointer().is_some_and(|pointer| {
                    !pointer.pressed_buttons().is_empty()
                        || self.window_under(position).is_some_and(|(window, _)| {
                            self.is_overview_status(window)
                                || self.is_notification(window)
                                || self.is_screencast_indicator(window)
                        })
                })
            {
                return false;
            }
            self.overview.buttons.insert(button);
        } else if !self.overview.buttons.remove(&button) {
            return self.overview.scene.is_some()
                && self
                    .seat
                    .get_pointer()
                    .is_none_or(|pointer| !pointer.pressed_buttons().contains(&button));
        }
        if button != PRIMARY_BUTTON {
            return true;
        }
        self.refresh_overview();
        let Some(scene) = self.overview.scene.as_mut() else {
            return true;
        };
        let board = scene.board_at(position);
        let dragging = state == ButtonState::Released && scene.dragged_slot().is_some();
        let target = board.and_then(|board| board.workspace_at(position, dragging));
        let output = board
            .filter(|_| dragging && target.is_none())
            .map(|board| board.output.clone());
        let hit = board.and_then(|board| scene.card_at(board, position));
        if state == ButtonState::Pressed {
            if scene.press.is_some() {
                return true;
            }
            let left_workspace_selection = scene.keyboard_workspace.take().is_some();
            scene.press = Some(Press {
                target: match target {
                    Some(WorkspaceDestination::Existing(id)) => PressTarget::Workspace(id),
                    _ => hit
                        .map(PressTarget::Card)
                        .unwrap_or(PressTarget::Background),
                },
                start: position,
                hover: Some(position),
                moved: false,
            });
            if left_workspace_selection {
                self.overview_changed();
            }
        } else if let Some(press) = scene.press.take() {
            let delta = position - press.start;
            let moved = press.moved || delta.x.hypot(delta.y) >= DRAG_DISTANCE;
            match press.target {
                PressTarget::Card(slot) if moved => {
                    if let Some(workspace) = target.filter(|target| {
                        *target != WorkspaceDestination::Existing(self.workspaces.active)
                    }) {
                        self.note_host_pointer_focus_choice();
                        self.move_overview_window(slot, workspace);
                    } else if let Some((window, output)) = self.overview_window(slot).zip(output) {
                        if self.move_window_to_display(&window, output) {
                            self.note_host_pointer_focus_choice();
                        }
                    }
                }
                PressTarget::Card(slot) if hit == Some(slot) => {
                    self.note_host_pointer_focus_choice();
                    self.accept_overview(slot);
                }
                PressTarget::Workspace(workspace)
                    if !moved && target == Some(WorkspaceDestination::Existing(workspace)) =>
                {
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
        let mut slots = vec![json!({"window": null, "output": null}); scene.slots.len()];
        let mut targets = Vec::new();
        let mut create_targets = Vec::new();
        let mut drag = None;
        let mut outputs = Vec::new();
        for board in &scene.boards {
            let output = board.output.name();
            outputs.push(output.clone());
            for (local, &slot) in board.slots.iter().enumerate() {
                let rect = board.rect(local);
                let card = scene.slots[slot].as_ref();
                slots[slot] = json!({"window": card.and_then(|card| self.window_ids.get(&card.window)),
                    "output": output, "x":rect.loc.x, "y":rect.loc.y, "width":rect.size.w, "height":rect.size.h});
                if scene.is_application() {
                    slots[slot]["workspace"] =
                        json!(card.and_then(|card| self.window_workspace(&card.window)));
                }
            }
            for (index, target) in board.targets.iter().enumerate() {
                let rect = board.workspace_rect(index);
                let mut geometry = json!({"output": output, "x":rect.loc.x, "y":rect.loc.y, "width":rect.size.w, "height":rect.size.h});
                match target.destination {
                    WorkspaceDestination::Existing(id) => {
                        geometry["workspace"] = json!(id);
                        geometry["active"] = json!(id == self.workspaces.active);
                        targets.push(geometry);
                    }
                    WorkspaceDestination::Create if scene.dragged_slot().is_some() => {
                        create_targets.push(geometry)
                    }
                    WorkspaceDestination::Create => {}
                }
            }
            if let Some(preview) = self.overview_drag_preview(board) {
                let rect = preview.rect;
                let workspace = match preview.workspace {
                    Some(WorkspaceDestination::Existing(id)) => Some(id),
                    _ => None,
                };
                drag = Some(
                    json!({"window":scene.slots[preview.slot].as_ref().and_then(|card|self.window_ids.get(&card.window)),
                    "target":workspace,"create_workspace":preview.workspace == Some(WorkspaceDestination::Create),
                    "display_target":preview.display,
                    "output":output,"x":rect.loc.x,"y":rect.loc.y,"width":rect.size.w,"height":rect.size.h}),
                );
            }
        }
        let selected = scene
            .slots
            .get(scene.selected)
            .is_some_and(Option::is_some)
            .then_some(scene.selected);
        json!({"scope": if scene.scope == Scope::Workspace { "workspace" } else { "application" },
            "outputs":outputs, "selected_slot":selected, "slots":slots,
            "workspace_targets":targets,"create_workspace_targets":create_targets,"drag":drag})
    }

    pub(crate) fn overview_summary(&self, windows: &[Value]) -> Option<Value> {
        let scene = self.overview.scene.as_ref()?;
        let layout = status_layout(scene.boards.first()?.area().size, scene.workspace_ids.len());
        let workspace_ids: Vec<_> = scene
            .workspace_ids
            .iter()
            .map(ToString::to_string)
            .collect();
        let live = scene.slots.iter().flatten();
        let count = live.clone().count();
        let selection = scene
            .slots
            .get(scene.selected)
            .and_then(Option::as_ref)
            .and_then(|card| {
                let identity = self.window_ids.get(&card.window)?;
                let window = windows
                    .iter()
                    .find(|row| row["id"] == *identity && row["mapped"] == true)?;
                let app_name = self
                    .applications
                    .application_for(*identity)
                    .and_then(|id| self.applications.model.iter().find(|app| app.id == id))
                    .map(|app| app.name.as_str());
                let name = window["title"]
                    .as_str()
                    .map(str::trim)
                    .filter(|title| !title.is_empty())
                    .or(app_name)
                    .unwrap_or_default();
                let position = live.clone().position(|item| item.window == card.window)? + 1;
                let display = scene
                    .boards
                    .iter()
                    .position(|board| board.slots.contains(&scene.selected))?
                    + 1;
                let mut summary = json!({"name": name.chars().take(160).collect::<String>(),
                "minimized":window["minimized"] == true, "position":position,"display":display,
                "window":identity.to_string(), "can_close":window["can_close"] == true,
                "can_move_to_other_display":window["can_move_to_other_display"] == true});
                if scene.is_application() && self.workspaces.ids().len() > 1 {
                    summary["workspace"] = window["workspace"].clone();
                }
                Some(summary)
            });
        Some(
            json!({"scope":if scene.scope == Scope::Workspace {"workspace"} else {"application"},
            "revision": self.overview.revision.to_string(),
            "workspaces":workspace_ids, "active_workspace":self.workspaces.active.to_string(),
            "can_create_workspace":scene.scope == Scope::Workspace && self.workspaces.can_create(),
            "can_close_workspace":scene.scope == Scope::Workspace && self.workspaces.can_close(),
            "workspace_columns":layout.columns, "workspace_page_size":layout.page_size,
            "caption_row":layout.caption_row,
            "keyboard_workspace":scene.keyboard_workspace.map(|id| id.to_string()),
            "windows":count, "displays":scene.boards.len(), "selection":selection}),
        )
    }
}
