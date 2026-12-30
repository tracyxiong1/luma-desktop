//! Acceptance of immutable Shell intentions on the unique registered peer.
//! Mutation RPCs without original authority are retired. This API consumes
//! original gestures; its cache never supplies authority to a new peer.
use std::{collections::VecDeque, time::Instant};

use serde_json::{json, Value};
use smithay::desktop::Window;
use smithay::reexports::wayland_server::Resource;

use crate::{
    dock_folder_drop::FilesWindowView,
    overview::OverviewAction,
    remote_input::InputSource,
    shell_gestures::{GestureEdge, HOST_TTL},
    shell_input::InputOrigin,
    tiling::Tile,
    Luma,
};

const MAX_RESULTS: usize = 256;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ActionState {
    Applied,
    Submitted,
    Deferred,
    Failed,
    Cancelled,
}
impl ActionState {
    fn name(self) -> &'static str {
        match self {
            Self::Applied => "applied",
            Self::Submitted => "submitted",
            Self::Deferred => "deferred",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Actor {
    PointerMenuPress {
        popup_context: u64,
        press: u64,
    },
    PointerMenuRelease {
        popup_context: u64,
        release: u64,
    },
    Input {
        press: u64,
        release: u64,
        popup_context: Option<u64>,
    },
    NativeAccessibility {
        invocation: u64,
        popup_context: Option<u64>,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum LockEntry {
    MenuBar,
    Launcher,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Action {
    ArmPointerMenu,
    LockSession(LockEntry),
    NotificationQuiet(bool),
    DesktopOrder(&'static str),
    DesktopVisibility {
        calendar: bool,
        enabled: bool,
    },
    ActivateApplication(u64),
    RestoreMinimizedWindow(u64),
    OpenDockTrash(u64),
    ActivateWindow(u64),
    SetWindowState {
        window: u64,
        operation: WindowOperation,
    },
    ConfirmSwitcher {
        generation: u64,
        selection_revision: u64,
        entry: u64,
        window: u64,
    },
    OpenApplication(crate::launch_intents::LaunchTarget),
    Preview(Preview),
    Overview {
        revision: u64,
        operation: OverviewAction,
    },
    Workspace {
        revision: u64,
        operation: crate::workspaces::WorkspaceOperation,
    },
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum WindowOperation {
    Close,
    ApplicationOverview,
    OpenFiles(FilesWindowView),
    Minimize,
    MinimizeApplication(u64),
    RestoreApplication(u64),
    MoveWindowHere(u64),
    MoveWindowToWorkspace(u64),
    MoveApplicationHere {
        application: u64,
        workspace: u64,
    },
    Maximize,
    Unmaximize,
    Fullscreen,
    Unfullscreen,
    Center,
    MoveToOtherDisplay,
    Tile(Tile),
    Untile,
    ArrangePair {
        first: Tile,
        second: Tile,
        companion: u64,
    },
}
impl WindowOperation {
    fn parse(
        value: &Value,
        companion: Option<&Value>,
        application: Option<&Value>,
        workspace: Option<&Value>,
    ) -> Result<Self, &'static str> {
        let name = value.as_str();
        match (name, application, companion, workspace) {
            (Some("minimize_application"), Some(app), None, None) => {
                return Ok(Self::MinimizeApplication(decimal(app)?));
            }
            (Some("restore_application"), Some(app), None, None) => {
                return Ok(Self::RestoreApplication(decimal(app)?));
            }
            (Some("move_window_here"), None, None, Some(workspace)) => {
                return Ok(Self::MoveWindowHere(decimal(workspace)?));
            }
            (Some("move_window_to_workspace"), None, None, Some(workspace)) => {
                return Ok(Self::MoveWindowToWorkspace(decimal(workspace)?));
            }
            (Some("move_application_here"), Some(app), None, Some(workspace)) => {
                return Ok(Self::MoveApplicationHere {
                    application: decimal(app)?,
                    workspace: decimal(workspace)?,
                });
            }
            (_, Some(_), _, _) | (_, _, _, Some(_)) => return Err("invalid_action_request"),
            _ => {}
        }
        let pair = match name {
            Some("arrange_left_right") => Some((Tile::Left, Tile::Right)),
            Some("arrange_right_left") => Some((Tile::Right, Tile::Left)),
            Some("arrange_top_bottom") => Some((Tile::Top, Tile::Bottom)),
            Some("arrange_bottom_top") => Some((Tile::Bottom, Tile::Top)),
            _ => None,
        };
        if let Some((first, second)) = pair {
            return Ok(Self::ArrangePair {
                first,
                second,
                companion: decimal(companion.ok_or("invalid_action_request")?)?,
            });
        }
        if companion.is_some() {
            return Err("invalid_action_request");
        }
        match name {
            Some("close") => Ok(Self::Close),
            Some("application_overview") => Ok(Self::ApplicationOverview),
            Some("new_files_window") => Ok(Self::OpenFiles(FilesWindowView::Home)),
            Some("open_files_trash") => Ok(Self::OpenFiles(FilesWindowView::Trash)),
            Some("minimize") => Ok(Self::Minimize),
            Some("maximize") => Ok(Self::Maximize),
            Some("unmaximize") => Ok(Self::Unmaximize),
            Some("fullscreen") => Ok(Self::Fullscreen),
            Some("unfullscreen") => Ok(Self::Unfullscreen),
            Some("center") => Ok(Self::Center),
            Some("move_to_other_display") => Ok(Self::MoveToOtherDisplay),
            Some("untile") => Ok(Self::Untile),
            _ => value
                .as_str()
                .and_then(Tile::from_command)
                .map(Self::Tile)
                .ok_or("unsupported_window_operation"),
        }
    }
    fn command(self) -> &'static str {
        match self {
            Self::Close => "close",
            Self::ApplicationOverview => "application_overview",
            Self::OpenFiles(FilesWindowView::Home) => "new_files_window",
            Self::OpenFiles(FilesWindowView::Trash) => "open_files_trash",
            Self::Minimize => "minimize",
            Self::Maximize => "maximize",
            Self::Unmaximize => "unmaximize",
            Self::Fullscreen => "fullscreen",
            Self::Unfullscreen => "unfullscreen",
            Self::Center => "center",
            Self::MoveToOtherDisplay => "move_to_other_display",
            Self::Tile(tile) => tile.command(),
            Self::Untile => "untile",
            Self::ArrangePair { .. }
            | Self::MinimizeApplication(_)
            | Self::RestoreApplication(_)
            | Self::MoveWindowHere(_)
            | Self::MoveWindowToWorkspace(_)
            | Self::MoveApplicationHere { .. } => {
                unreachable!("window group and workspace operations have their own handlers")
            }
        }
    }
}
#[derive(Clone, Debug, PartialEq, Eq)]
enum Preview {
    Start {
        previous_generation: u64,
        mode: String,
    },
    Cycle {
        generation: u64,
        entry: u64,
        reverse: bool,
    },
    Cancel {
        generation: u64,
    },
}
#[derive(Clone, Debug, PartialEq, Eq)]
struct Request {
    id: String,
    generation: u64,
    actor: Actor,
    action: Action,
    content_source: Option<crate::content_input::ContentInput>,
}

fn decimal(value: &Value) -> Result<u64, &'static str> {
    let value = value.as_str().ok_or("invalid_action_request")?;
    if value.is_empty()
        || value.len() > 20
        || value.starts_with('0')
        || !value.bytes().all(|b| b.is_ascii_digit())
    {
        return Err("invalid_action_request");
    }
    value.parse().map_err(|_| "invalid_action_request")
}
fn fields(value: &Value, allowed: &[&str]) -> Result<(), &'static str> {
    let object = value.as_object().ok_or("invalid_action_request")?;
    if object.keys().any(|key| !allowed.contains(&key.as_str())) {
        return Err("invalid_action_request");
    }
    Ok(())
}
impl Request {
    fn parse(value: &Value) -> Result<Self, &'static str> {
        fields(
            value,
            &[
                "command",
                "id",
                "epoch",
                "action_id",
                "shell_generation",
                "actor",
                "trigger",
                "invocation",
                "popup_context",
                "action",
                "content_source",
            ],
        )?;
        let id = value["action_id"]
            .as_str()
            .filter(|s| {
                s.len() == 32
                    && s.bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            })
            .ok_or("invalid_action_request")?
            .to_owned();
        let generation = decimal(&value["shell_generation"])?;
        let actor = match value["actor"].as_str() {
            Some("input") if value.get("invocation").is_none() => {
                fields(&value["trigger"], &["press", "release"])?;
                Actor::Input {
                    press: decimal(&value["trigger"]["press"])?,
                    release: decimal(&value["trigger"]["release"])?,
                    popup_context: value.get("popup_context").map(decimal).transpose()?,
                }
            }
            Some("pointer_menu_press") if value.get("invocation").is_none() => {
                fields(&value["trigger"], &["press"])?;
                Actor::PointerMenuPress {
                    popup_context: decimal(&value["popup_context"])?,
                    press: decimal(&value["trigger"]["press"])?,
                }
            }
            Some("pointer_menu_release") if value.get("invocation").is_none() => {
                fields(&value["trigger"], &["release"])?;
                Actor::PointerMenuRelease {
                    popup_context: decimal(&value["popup_context"])?,
                    release: decimal(&value["trigger"]["release"])?,
                }
            }
            Some("native_accessibility") if value.get("trigger").is_none() => {
                Actor::NativeAccessibility {
                    invocation: decimal(&value["invocation"])?,
                    popup_context: value.get("popup_context").map(decimal).transpose()?,
                }
            }
            _ => return Err("unsupported_actor"),
        };
        let action = match value["action"]["type"].as_str() {
            Some("arm_pointer_menu") => {
                fields(&value["action"], &["type"])?;
                Action::ArmPointerMenu
            }
            Some("lock_session") => {
                fields(&value["action"], &["type", "source"])?;
                let entry = match value["action"].get("source") {
                    None => LockEntry::MenuBar,
                    Some(source) if source.as_str() == Some("launcher") => LockEntry::Launcher,
                    Some(_) => return Err("unsupported_lock_source"),
                };
                Action::LockSession(entry)
            }
            Some("desktop_order") => {
                fields(&value["action"], &["type", "order"])?;
                let order = match value["action"]["order"].as_str() {
                    Some("name") => "name",
                    Some("modified") => "modified",
                    Some("size") => "size",
                    Some("extension") => "extension",
                    _ => return Err("invalid_desktop_order"),
                };
                Action::DesktopOrder(order)
            }
            Some(kind @ ("desktop_items" | "desktop_calendar")) => {
                fields(&value["action"], &["type", "enabled"])?;
                Action::DesktopVisibility {
                    calendar: kind == "desktop_calendar",
                    enabled: value["action"]["enabled"]
                        .as_bool()
                        .ok_or("invalid_desktop_visibility")?,
                }
            }
            Some("notification_quiet") => {
                fields(&value["action"], &["type", "enabled"])?;
                Action::NotificationQuiet(
                    value["action"]["enabled"]
                        .as_bool()
                        .ok_or("invalid_notification_preference")?,
                )
            }
            Some("workspace") => {
                use crate::workspaces::WorkspaceOperation;
                let action = &value["action"];
                let operation = match action["operation"].as_str() {
                    Some("create") => {
                        fields(action, &["type", "revision", "operation"])?;
                        WorkspaceOperation::Create
                    }
                    Some("show_desktop") | Some("hide_desktop") => {
                        fields(action, &["type", "revision", "operation"])?;
                        WorkspaceOperation::ShowDesktop(action["operation"] == "show_desktop")
                    }
                    Some("show_window_overview") | Some("show_application_overview") => {
                        use crate::overview::Scope;
                        let application = action["operation"] == "show_application_overview";
                        fields(
                            action,
                            if application {
                                &[
                                    "type",
                                    "revision",
                                    "operation",
                                    "overview_revision",
                                    "window",
                                ]
                            } else {
                                &["type", "revision", "operation", "overview_revision"]
                            },
                        )?;
                        let overview_revision = if action["overview_revision"].as_str() == Some("0")
                        {
                            0
                        } else {
                            decimal(&action["overview_revision"])?
                        };
                        WorkspaceOperation::ShowOverview {
                            scope: if application {
                                Scope::Application
                            } else {
                                Scope::Workspace
                            },
                            window: application
                                .then(|| decimal(&action["window"]))
                                .transpose()?,
                            overview_revision,
                        }
                    }
                    Some("switch") | Some("close") => {
                        fields(action, &["type", "revision", "operation", "workspace"])?;
                        let id = decimal(&action["workspace"])?;
                        if action["operation"] == "switch" {
                            WorkspaceOperation::Switch(id)
                        } else {
                            WorkspaceOperation::Close(id)
                        }
                    }
                    Some("rename") => {
                        fields(
                            action,
                            &["type", "revision", "operation", "workspace", "name"],
                        )?;
                        let name = action["name"]
                            .as_str()
                            .filter(|name| crate::workspace_storage::valid_name(name))
                            .ok_or("invalid_workspace_name")?;
                        WorkspaceOperation::Rename {
                            workspace: decimal(&action["workspace"])?,
                            name: name.to_owned(),
                        }
                    }
                    Some("move") => {
                        fields(
                            action,
                            &["type", "revision", "operation", "workspace", "window"],
                        )?;
                        WorkspaceOperation::Move {
                            window: decimal(&action["window"])?,
                            workspace: decimal(&action["workspace"])?,
                        }
                    }
                    _ => return Err("unsupported_workspace_operation"),
                };
                Action::Workspace {
                    revision: decimal(&action["revision"])?,
                    operation,
                }
            }
            Some("activate_application") => {
                fields(&value["action"], &["type", "application"])?;
                Action::ActivateApplication(decimal(&value["action"]["application"])?)
            }
            Some("restore_minimized_window") => {
                fields(&value["action"], &["type", "window"])?;
                Action::RestoreMinimizedWindow(decimal(&value["action"]["window"])?)
            }
            Some("open_dock_trash") => {
                fields(&value["action"], &["type", "window"])?;
                Action::OpenDockTrash(decimal(&value["action"]["window"])?)
            }
            Some("activate_window") => {
                fields(&value["action"], &["type", "window"])?;
                Action::ActivateWindow(decimal(&value["action"]["window"])?)
            }
            Some("set_window_state") => {
                fields(
                    &value["action"],
                    &[
                        "type",
                        "window",
                        "operation",
                        "companion",
                        "application",
                        "workspace",
                    ],
                )?;
                Action::SetWindowState {
                    window: decimal(&value["action"]["window"])?,
                    operation: WindowOperation::parse(
                        &value["action"]["operation"],
                        value["action"].get("companion"),
                        value["action"].get("application"),
                        value["action"].get("workspace"),
                    )?,
                }
            }
            Some("start_switcher") => {
                fields(&value["action"], &["type", "previous_generation", "mode"])?;
                let previous = &value["action"]["previous_generation"];
                let previous_generation = if previous.as_str() == Some("0") {
                    0
                } else {
                    decimal(previous)?
                };
                let mode = value["action"]["mode"]
                    .as_str()
                    .filter(|m| matches!(*m, "applications" | "windows"))
                    .ok_or("invalid_action_request")?
                    .to_owned();
                Action::Preview(Preview::Start {
                    previous_generation,
                    mode,
                })
            }
            Some("overview") => {
                let action = &value["action"];
                let operation = match action["operation"].as_str() {
                    Some("previous") => OverviewAction::Previous,
                    Some("next") => OverviewAction::Next,
                    Some("activate") => OverviewAction::Activate,
                    Some("close_window") => {
                        OverviewAction::CloseWindow(decimal(&action["window"])?)
                    }
                    Some("move_to_other_display") => {
                        OverviewAction::MoveToOtherDisplay(decimal(&action["window"])?)
                    }
                    Some("cancel") => OverviewAction::Cancel,
                    Some("create_workspace") => OverviewAction::CreateWorkspace,
                    Some("switch_workspace") => {
                        OverviewAction::SwitchWorkspace(decimal(&action["workspace"])?)
                    }
                    Some("close_workspace") => {
                        OverviewAction::CloseWorkspace(decimal(&action["workspace"])?)
                    }
                    _ => return Err("unsupported_overview_operation"),
                };
                match operation {
                    OverviewAction::SwitchWorkspace(_) | OverviewAction::CloseWorkspace(_) => {
                        fields(action, &["type", "revision", "operation", "workspace"])?;
                    }
                    OverviewAction::CloseWindow(_) | OverviewAction::MoveToOtherDisplay(_) => {
                        fields(action, &["type", "revision", "operation", "window"])?;
                    }
                    _ => fields(action, &["type", "revision", "operation"])?,
                }
                Action::Overview {
                    revision: decimal(&action["revision"])?,
                    operation,
                }
            }
            Some("cycle_switcher") => {
                fields(
                    &value["action"],
                    &["type", "generation", "entry", "reverse"],
                )?;
                Action::Preview(Preview::Cycle {
                    generation: decimal(&value["action"]["generation"])?,
                    entry: decimal(&value["action"]["entry"])?,
                    reverse: value["action"]["reverse"]
                        .as_bool()
                        .ok_or("invalid_action_request")?,
                })
            }
            Some("cancel_switcher") => {
                fields(&value["action"], &["type", "generation"])?;
                Action::Preview(Preview::Cancel {
                    generation: decimal(&value["action"]["generation"])?,
                })
            }
            Some("confirm_switcher") => {
                fields(
                    &value["action"],
                    &[
                        "type",
                        "generation",
                        "selection_revision",
                        "entry",
                        "window",
                    ],
                )?;
                Action::ConfirmSwitcher {
                    generation: decimal(&value["action"]["generation"])?,
                    selection_revision: decimal(&value["action"]["selection_revision"])?,
                    entry: decimal(&value["action"]["entry"])?,
                    window: decimal(&value["action"]["window"])?,
                }
            }
            Some("open_application") => Action::OpenApplication(
                crate::launch_intents::LaunchTarget::parse(&value["action"])?,
            ),
            _ => return Err("unsupported_action"),
        };
        if matches!(actor, Actor::PointerMenuPress { .. })
            != matches!(action, Action::ArmPointerMenu)
        {
            return Err("unsupported_action");
        }
        if matches!(actor, Actor::PointerMenuRelease { .. })
            && !matches!(
                action,
                Action::ActivateWindow(_)
                    | Action::SetWindowState { .. }
                    | Action::Workspace { .. }
            )
        {
            return Err("unsupported_action");
        }
        if matches!(
            action,
            Action::LockSession(_)
                | Action::NotificationQuiet(_)
                | Action::DesktopVisibility { .. }
                | Action::DesktopOrder(_)
        ) && !matches!(
            actor,
            Actor::Input {
                popup_context: Some(_),
                ..
            } | Actor::NativeAccessibility {
                popup_context: Some(_),
                ..
            }
        ) {
            return Err("popup_context_required");
        }
        let allows_popup_context = matches!(
            action,
            Action::LockSession(_)
                | Action::NotificationQuiet(_)
                | Action::DesktopVisibility { .. }
                | Action::DesktopOrder(_)
                | Action::OpenApplication(_)
                | Action::Workspace {
                    operation: crate::workspaces::WorkspaceOperation::Create
                        | crate::workspaces::WorkspaceOperation::ShowDesktop(_)
                        | crate::workspaces::WorkspaceOperation::Switch(_),
                    ..
                }
        );
        if let Actor::NativeAccessibility { popup_context, .. } = actor {
            if !allows_popup_context
                && matches!(
                    action,
                    Action::ActivateWindow(_) | Action::SetWindowState { .. }
                ) != popup_context.is_some()
            {
                return Err("popup_context_required");
            }
        }
        if matches!(
            actor,
            Actor::Input {
                popup_context: Some(_),
                ..
            }
        ) && !allows_popup_context
        {
            return Err("invalid_action_request");
        }
        let content_source = value
            .get("content_source")
            .map(crate::content_input::ContentInput::parse)
            .transpose()?;
        if let Some(source) = &content_source {
            if !matches!(action, Action::OpenApplication(_))
                || !matches!(actor,Actor::Input{press,release,popup_context:None} if press==source.press && release==source.release)
            {
                return Err("invalid_content_source");
            }
        }
        Ok(Self {
            id,
            generation,
            actor,
            action,
            content_source,
        })
    }
}

struct ResultEntry {
    request: Request,
    origin: InputOrigin,
    accepted: Instant,
    state: ActionState,
}
#[derive(Default)]
pub struct ShellActions {
    results: VecDeque<ResultEntry>,
    native_high_water: Option<(InputOrigin, u64)>,
    focus_order: u64,
    window_cancel_order: u64,
    host_pointer_choice: Option<(u64, u64)>,
}
impl ShellActions {
    fn note_window_cancel(&mut self, order: u64) {
        self.window_cancel_order = self.window_cancel_order.max(order);
    }
    fn window_input_follows(&self, press_order: u64) -> bool {
        press_order > self.focus_order && press_order > self.window_cancel_order
    }
    fn content_input_follows(&self, press_order: u64, choice: u64) -> bool {
        press_order > self.window_cancel_order
            && (press_order > self.focus_order
                || press_order == self.focus_order
                    && self.host_pointer_choice == Some((press_order, choice)))
    }
    fn note_focus_choice(&mut self, order: u64) {
        self.focus_order = self.focus_order.max(order);
    }
    fn replay(
        &self,
        request: &Request,
        origin: InputOrigin,
    ) -> Result<Option<ActionState>, &'static str> {
        let Some(old) = self
            .results
            .iter()
            .find(|e| e.origin.shell == origin.shell && e.request.id == request.id)
        else {
            return Ok(None);
        };
        if old.origin != origin {
            return Err("stale_input_origin");
        }
        if old.request != *request {
            return Err("action_id_conflict");
        }
        Ok(Some(old.state))
    }
    fn prune(&mut self, now: Instant) {
        // Deferred execution keeps its identity until the pending intent is
        // cancelled or completed, even when the ordinary result TTL ends.
        self.results.retain(|e| {
            e.state == ActionState::Deferred || now.duration_since(e.accepted) < HOST_TTL
        });
    }
    fn reserve_room(&mut self) -> Result<(), &'static str> {
        if self.results.len() >= MAX_RESULTS {
            let index = self
                .results
                .iter()
                .position(|e| e.state != ActionState::Deferred)
                .ok_or("action_capacity")?;
            self.results.remove(index);
        }
        Ok(())
    }
    pub(crate) fn launch_result_terminal(&self, origin: InputOrigin, action: &str) -> bool {
        self.results
            .iter()
            .find(|e| e.origin == origin && e.request.id == action)
            .is_none_or(|e| e.state != ActionState::Deferred)
    }
    pub(crate) fn retire_launch_result(&mut self, origin: InputOrigin, action: &str) {
        debug_assert!(self.launch_result_terminal(origin, action));
        self.results
            .retain(|e| !(e.origin == origin && e.request.id == action));
    }
    pub(crate) fn finish(&mut self, authority: &ActivationAuthority, state: ActionState) {
        if let Some(entry) = self
            .results
            .iter_mut()
            .find(|e| e.origin == authority.origin && e.request.id == authority.action_id)
        {
            entry.state = state;
        }
    }
}

#[derive(Clone)]
pub(crate) struct ActivationAuthority {
    pub(crate) origin: InputOrigin,
    pub(crate) action_id: String,
    pub(crate) order: u64,
    pub(crate) started: Instant,
    pub(crate) choice: u64,
    pub(crate) launch_id: Option<u64>,
}
#[derive(Clone)]
pub struct PendingActivation {
    pub window: Window,
    pub(crate) authority: Option<ActivationAuthority>,
    pub(crate) close_after_restore: bool,
    pub(crate) confirmed_switcher: bool,
}

impl Luma {
    /// Actual fresh Escape delivered to a Shell popup, not a client command.
    /// Never touch the Dock return context or re-enter the seat lock here.
    pub(crate) fn window_menu_cancel_order(&self) -> u64 {
        self.shell_actions.window_cancel_order
    }
    pub(crate) fn note_window_menu_escape(&mut self, order: u64) {
        self.launch_intents.note_choice();
        self.shell_actions.note_window_cancel(order);
        let cancel = self
            .pending_activation
            .as_ref()
            .and_then(|p| p.authority.as_ref())
            .is_some_and(|a| {
                self.shell_actions.results.iter().any(|r| {
                    r.origin == a.origin
                        && r.request.id == a.action_id
                        && matches!(
                            r.request.action,
                            Action::ActivateWindow(_)
                                | Action::SetWindowState {
                                    operation: WindowOperation::Close,
                                    ..
                                }
                        )
                })
            });
        if cancel {
            self.cancel_pending_activation();
        }
    }
    pub(crate) fn cancel_pending_activation(&mut self) {
        if let Some(pending) = self.pending_activation.take() {
            if let Some(authority) = pending.authority {
                self.finish_shell_action(&authority, ActionState::Cancelled);
            }
        }
    }

    // Explicit physical choices retain their original entry order. Passive
    // popup restoration calls activate() without inventing a new input order.
    pub(crate) fn note_input_focus_choice(&mut self, edge: Option<GestureEdge<InputOrigin>>) {
        self.launch_intents.note_choice();
        self.cancel_dock_keyboard();
        self.cancel_pending_activation();
        if let Some(edge) = edge {
            self.shell_actions.note_focus_choice(edge.entry_order());
        }
    }
    /// Only at the synchronous host pointer entry, just after observe(). Even
    /// an unsupported button advances that counter. It may cancel older work
    /// without gaining a receipt or fabricating an authority-bearing edge.
    pub(crate) fn note_host_pointer_focus_choice(&mut self) {
        self.launch_intents.note_choice();
        self.cancel_dock_keyboard();
        self.cancel_pending_activation();
        self.shell_actions
            .note_focus_choice(self.shell_input.last_order());
        self.shell_actions.host_pointer_choice =
            Some((self.shell_input.last_order(), self.launch_intents.choice));
    }
    pub(crate) fn note_focus_choice_without_receipt(&mut self) {
        self.note_input_focus_choice(None);
        self.shell_actions
            .note_focus_choice(self.shell_input.last_order());
    }

    pub(crate) fn activation_authority_valid(&self, authority: &ActivationAuthority) -> bool {
        self.capture_shell_input_origin() == Some(authority.origin)
            && authority.started.elapsed() < HOST_TTL
            && self.shell_actions.focus_order == authority.order
            && self.launch_intents.choice == authority.choice
            && self.launch_intents.activation_valid(authority)
    }

    pub(crate) fn focus_choice_order(&self) -> u64 {
        self.shell_actions.focus_order
    }

    pub(crate) fn refresh_shell_actions(&mut self) {
        self.cancel_expired_files_window();
        self.launch_intents.prune_windows();
        self.refresh_launch_foreground();
        for (origin, id) in self.launch_intents.revoked_actions() {
            if let Some(e) = self.shell_actions.results.iter_mut().find(|e| {
                e.origin == origin && e.request.id == id && e.state == ActionState::Deferred
            }) {
                e.state = ActionState::Cancelled;
            }
        }
        if self
            .pending_activation
            .as_ref()
            .and_then(|p| p.authority.as_ref())
            .is_some_and(|a| !self.activation_authority_valid(a))
        {
            self.cancel_pending_activation();
        }
        self.shell_actions.prune(Instant::now());
    }

    pub(crate) fn finish_shell_action(
        &mut self,
        authority: &ActivationAuthority,
        state: ActionState,
    ) {
        self.shell_actions.finish(authority, state);
        self.launch_intents.finish_foreground(authority, state);
        if state == ActionState::Applied {
            if let Some(id) = authority.launch_id {
                self.remember_startup_focus(id);
            }
        }
    }

    pub(crate) fn close_window_for_user(
        &mut self,
        window: &Window,
        authority: Option<ActivationAuthority>,
    ) -> ActionState {
        let minimized = self.minimized_windows.contains_key(window);
        if !minimized && !self.request_window_close(window) {
            return ActionState::Failed;
        }
        let return_target = self.remote_focus_target();
        let focus = self.activate_with_authority(window, authority);
        if minimized && matches!(focus, ActionState::Applied | ActionState::Deferred) {
            return self.close_after_activation(window, focus);
        }
        if focus == ActionState::Deferred {
            // The ordinary close already reached the client. A later restore
            // must not change its result or take focus.
            self.cancel_pending_activation();
        }
        if focus != ActionState::Applied {
            if let Some(target) = return_target {
                self.restore_remote_focus(target);
            }
        }
        if minimized {
            focus
        } else {
            ActionState::Submitted
        }
    }

    pub(crate) fn shell_action(
        &mut self,
        peer_id: u64,
        pid: i32,
        value: &Value,
        reply: &mut Value,
    ) {
        reply["consumed"] = json!(false);
        reply["replayed"] = json!(false);
        let result = self.accept_shell_action(peer_id, pid, value);
        match result {
            Ok((id, state, replayed)) => {
                reply["status"] = json!("accepted");
                reply["action_id"] = json!(id);
                reply["action_state"] = json!(state.name());
                reply["consumed"] = json!(true);
                reply["replayed"] = json!(replayed);
                if let Some(origin) = self.capture_shell_input_origin() {
                    self.launch_intents.action_reply(&id, origin, reply);
                }
            }
            Err(reason) => reply["reason"] = json!(reason),
        }
    }

    fn accept_shell_action(
        &mut self,
        peer_id: u64,
        pid: i32,
        value: &Value,
    ) -> Result<(String, ActionState, bool), &'static str> {
        let registration = self
            .shell_identity
            .current()
            .filter(|r| r.peer_id == peer_id && r.pid == pid)
            .ok_or("shell_peer_mismatch")?;
        let request = Request::parse(value)?;
        if request.generation != registration.generation {
            return Err("shell_generation_mismatch");
        }
        let origin = self
            .capture_shell_input_origin()
            .ok_or("remote_input_not_active")?;
        self.refresh_shell_actions();
        if let Some(state) = self.shell_actions.replay(&request, origin)? {
            return Ok((request.id, state, true));
        }
        if matches!(request.action, Action::LockSession(_))
            && (!self.session_lock_available() || self.session_locked())
        {
            return Err("session_lock_unavailable");
        }
        if let (
            Action::ArmPointerMenu,
            Actor::PointerMenuPress {
                popup_context,
                press,
            },
        ) = (&request.action, &request.actor)
        {
            self.shell_actions.reserve_room()?;
            self.arm_pointer_menu(*popup_context, *press, origin)?;
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state: ActionState::Applied,
            });
            return Ok((id, ActionState::Applied, false));
        }
        if let Action::ConfirmSwitcher {
            generation,
            selection_revision,
            entry,
            window,
        } = &request.action
        {
            self.control_model();
            if !self.switcher.active
                || self.switcher.generation != *generation
                || self.switcher.selection_revision != *selection_revision
                || *selection_revision == u64::MAX
                || self
                    .switcher
                    .selected_entry()
                    .is_none_or(|e| e.id != *entry || e.window != *window)
            {
                return Err("switcher_selection_changed");
            }
        }
        if let Action::Preview(preview) = &request.action {
            self.control_model();
            let valid = match preview {
                Preview::Start {
                    previous_generation,
                    ..
                } => {
                    !self.switcher.active
                        && self.switcher.generation == *previous_generation
                        && *previous_generation < u64::MAX
                }
                Preview::Cycle {
                    generation, entry, ..
                } => {
                    self.switcher.active
                        && self.switcher.generation == *generation
                        && self.switcher.selected == Some(*entry)
                }
                Preview::Cancel { generation } => {
                    self.switcher.active && self.switcher.generation == *generation
                }
            };
            if !valid {
                return Err("switcher_selection_changed");
            }
        }
        if let Action::Workspace {
            revision,
            operation,
        } = &request.action
        {
            self.workspaces.check(*revision, operation)?;
            if let crate::workspaces::WorkspaceOperation::ShowOverview {
                overview_revision, ..
            } = operation
            {
                if self.overview.scene.is_some() || self.overview_revision() != *overview_revision {
                    return Err("overview_changed");
                }
            }
        }
        let target = match &request.action {
            Action::Preview(_) => None,
            Action::Overview {
                revision,
                operation,
            } => {
                self.refresh_overview();
                self.overview_action_target(*revision, *operation)?
            }
            Action::Workspace {
                operation: crate::workspaces::WorkspaceOperation::Move { window, .. },
                ..
            } => {
                let target = self
                    .window_ids
                    .iter()
                    .find(|(_, id)| **id == *window)
                    .map(|(w, _)| w.clone())
                    .filter(|w| {
                        self.mapped_windows.contains(w)
                            && !self.is_shell(w)
                            && !w.x11_surface().is_some_and(|x| x.is_override_redirect())
                    })
                    .ok_or("target_unavailable")?;
                Some(target)
            }
            Action::Workspace { .. }
            | Action::ArmPointerMenu
            | Action::LockSession(_)
            | Action::NotificationQuiet(_)
            | Action::DesktopVisibility { .. }
            | Action::DesktopOrder(_) => None,
            Action::OpenApplication(target) => {
                self.check_content_plan_source(target, request.content_source.as_ref())?;
                self.launch_intents
                    .check_plan_actor(target, &request.id, origin)?;
                self.launch_intents.check_target(target)?;
                None
            }
            action => {
                let id = match action {
                    Action::ActivateApplication(id) => self.applications.activation_target(*id),
                    Action::ActivateWindow(id)
                    | Action::RestoreMinimizedWindow(id)
                    | Action::OpenDockTrash(id) => Some(*id),
                    Action::SetWindowState { window, .. } => Some(*window),
                    Action::ConfirmSwitcher { window, .. } => Some(*window),
                    _ => unreachable!(),
                }
                .ok_or("target_unavailable")?;
                let w = self
                    .window_ids
                    .iter()
                    .find(|(_, n)| **n == id)
                    .map(|(w, _)| w.clone())
                    .ok_or("target_unavailable")?;
                if !self.mapped_windows.contains(&w)
                    || self.is_shell(&w)
                    || w.x11_surface().is_some_and(|x| x.is_override_redirect())
                {
                    return Err("target_unavailable");
                }
                if matches!(action, Action::RestoreMinimizedWindow(_))
                    && !self.minimized_windows.contains_key(&w)
                {
                    return Err("target_unavailable");
                }
                if matches!(action, Action::OpenDockTrash(_))
                    && self.files_window_receiver(&w).0 < 3
                {
                    return Err("target_unavailable");
                }
                if matches!(
                    action,
                    Action::SetWindowState {
                        operation: WindowOperation::Close,
                        ..
                    }
                ) && !self.can_request_window_close(&w)
                {
                    return Err("close_unavailable");
                }
                if let Action::SetWindowState { operation, .. } = action {
                    use crate::placement_protocol::Control;
                    let needed = match operation {
                        WindowOperation::Minimize => Some(Control::Minimize),
                        WindowOperation::Maximize => Some(Control::Maximize),
                        WindowOperation::Unmaximize => Some(Control::Unmaximize),
                        WindowOperation::Fullscreen => Some(Control::Fullscreen),
                        WindowOperation::Unfullscreen => Some(Control::Unfullscreen),
                        _ => None,
                    };
                    if needed.is_some_and(|control| !self.allows_control(&w, control)) {
                        return Err("target_unavailable");
                    }
                }
                if let Action::SetWindowState {
                    operation:
                        WindowOperation::MinimizeApplication(application)
                        | WindowOperation::RestoreApplication(application)
                        | WindowOperation::MoveApplicationHere { application, .. },
                    ..
                } = action
                {
                    self.control_model();
                    if self.applications.application_for(id) != Some(*application) {
                        return Err("target_unavailable");
                    }
                }
                if let Action::SetWindowState {
                    operation:
                        WindowOperation::MoveWindowHere(workspace)
                        | WindowOperation::MoveApplicationHere { workspace, .. },
                    ..
                } = action
                {
                    if self.workspaces.active != *workspace {
                        return Err("workspace_changed");
                    }
                }
                if let Action::SetWindowState {
                    operation: WindowOperation::MoveWindowToWorkspace(workspace),
                    ..
                } = action
                {
                    if !self.workspaces.contains(*workspace) || self.workspaces.active == *workspace
                    {
                        return Err("workspace_changed");
                    }
                }
                Some(w)
            }
        };
        let permit = match request.actor {
            Actor::PointerMenuPress { .. } => return Err("unsupported_action"),
            Actor::PointerMenuRelease {
                popup_context,
                release,
            } => Some(self.inspect_pointer_menu_release(popup_context, release, origin)?),
            Actor::Input {
                press,
                release,
                popup_context,
            } => {
                let p = if request.content_source.is_some()
                    && matches!(request.action, Action::OpenApplication(_))
                {
                    self.shell_input
                        .inspect_content_pair(press, release, origin, &self.seat)?
                } else if matches!(
                    request.action,
                    Action::ActivateApplication(_) | Action::RestoreMinimizedWindow(_)
                ) {
                    // Only a live keyboard entry into the Dock adds Return.
                    // Space and clicks still work without borrowing focus.
                    let pair = self
                        .shell_input
                        .inspect_window_pair(press, release, origin, &self.seat)?;
                    if pair.is_return_key()
                        && !self.focused_dock_accepts_return(&pair.surface, pair.press_order)
                    {
                        return Err("unsupported_trigger");
                    }
                    pair
                } else if matches!(
                    request.action,
                    Action::ActivateWindow(_)
                        | Action::SetWindowState { .. }
                        | Action::Preview(_)
                        | Action::Overview { .. }
                        | Action::ConfirmSwitcher { .. }
                        | Action::OpenApplication(_)
                        | Action::Workspace { .. }
                        | Action::LockSession(_)
                        | Action::NotificationQuiet(_)
                        | Action::DesktopVisibility { .. }
                        | Action::DesktopOrder(_)
                ) {
                    self.shell_input
                        .inspect_window_pair(press, release, origin, &self.seat)?
                } else {
                    self.shell_input
                        .inspect_pair(press, release, origin, &self.seat)?
                };
                if matches!(
                    request.action,
                    Action::RestoreMinimizedWindow(_) | Action::OpenDockTrash(_)
                ) && !self.space.elements().any(|window| {
                    self.is_dock(window)
                        && window
                            .toplevel()
                            .is_some_and(|top| top.wl_surface() == &p.surface)
                }) {
                    return Err("dock_surface_required");
                }
                if matches!(request.action, Action::Overview { .. })
                    && !self.space.elements().any(|window| {
                        self.is_overview_status(window)
                            && window
                                .toplevel()
                                .is_some_and(|top| top.wl_surface() == &p.surface)
                    })
                {
                    return Err("overview_surface_required");
                }
                if matches!(request.action, Action::OpenApplication(_)) {
                    if let Some(source) = &request.content_source {
                        self.validate_content_input(source, &p.surface)?;
                        if let Action::OpenApplication(target) = &request.action {
                            self.shell_input.check_content_plan_binding(
                                &p,
                                target.worker,
                                &target.plan,
                                true,
                            )?;
                        }
                    } else if let Some(context) = popup_context {
                        self.validate_launch_popup_surface(context, origin, &p.surface, Some(&p))?;
                    } else if !self.space.elements().any(|w| {
                        self.is_shell(w)
                            && w.toplevel().is_some_and(|t| t.wl_surface() == &p.surface)
                    }) {
                        return Err("popup_context_required");
                    }
                } else if let (
                    Action::Workspace { .. }
                    | Action::NotificationQuiet(_)
                    | Action::DesktopVisibility { .. }
                    | Action::DesktopOrder(_),
                    Some(context),
                ) = (&request.action, popup_context)
                {
                    self.validate_launch_popup_surface(context, origin, &p.surface, None)?;
                } else if let (Action::LockSession(entry), Some(context)) =
                    (&request.action, popup_context)
                {
                    self.validate_lock_popup(context, origin, Some(&p), *entry)?;
                }
                Some(p)
            }
            Actor::NativeAccessibility {
                invocation,
                popup_context,
            } => {
                if let Some(context) = popup_context {
                    if let Action::LockSession(entry) = &request.action {
                        self.validate_lock_popup(context, origin, None, *entry)?;
                    } else {
                        self.validate_popup_context(context, origin)?;
                    }
                }
                if origin.source != InputSource::Native {
                    return Err("unsupported_actor");
                }
                if self
                    .shell_actions
                    .native_high_water
                    .is_some_and(|(old, high)| old == origin && invocation <= high)
                {
                    return Err("invocation_consumed");
                }
                None
            }
        };
        let (order, started) = if let Some(permit) = &permit {
            if request.content_source.is_none()
                && permit
                    .surface
                    .client()
                    .and_then(|client| client.get_credentials(&self.display_handle).ok())
                    .map(|c| c.pid)
                    != Some(origin.shell.pid)
            {
                return Err("receipt_actor_mismatch");
            }
            let follows = if request.content_source.is_some() {
                self.shell_actions
                    .content_input_follows(permit.press_order, self.launch_intents.choice)
            } else if matches!(
                request.action,
                Action::ActivateWindow(_)
                    | Action::SetWindowState { .. }
                    | Action::Preview(_)
                    | Action::Overview { .. }
                    | Action::ConfirmSwitcher { .. }
                    | Action::OpenApplication(_)
                    | Action::Workspace { .. }
                    | Action::LockSession(_)
                    | Action::NotificationQuiet(_)
                    | Action::DesktopVisibility { .. }
                    | Action::DesktopOrder(_)
            ) {
                self.shell_actions.window_input_follows(permit.press_order)
            } else {
                permit.order > self.shell_actions.focus_order
            };
            if !follows {
                return Err("stale_focus_choice");
            }
            (permit.order, permit.started)
        } else {
            (self.shell_input.last_order(), Instant::now())
        };
        if self.launch_intents.choice == u64::MAX {
            return Err("focus_choice_exhausted");
        }
        self.shell_actions.reserve_room()?;
        // No target/focus/other seat mutation precedes this acceptance point.
        let layout_receipt_surface = match (&request.action, &permit) {
            (Action::SetWindowState { .. }, Some(permit)) => Some(permit.surface.clone()),
            _ => None,
        };
        if let Some(permit) = permit {
            self.shell_input.consume(permit, origin)?;
        }
        if let Actor::NativeAccessibility { invocation, .. } = request.actor {
            self.shell_actions.native_high_water = Some((origin, invocation));
        }
        if matches!(
            request.action,
            Action::NotificationQuiet(_)
                | Action::DesktopVisibility { .. }
                | Action::DesktopOrder(_)
        ) {
            // The Shell applies the preference after this one-shot authorization.
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state: ActionState::Submitted,
            });
            return Ok((id, ActionState::Submitted, false));
        }
        if matches!(request.action, Action::LockSession(_)) {
            self.start_session_lock();
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state: ActionState::Applied,
            });
            return Ok((id, ActionState::Applied, false));
        }
        if let Action::Overview { operation, .. } = &request.action {
            if !matches!(
                operation,
                OverviewAction::Activate | OverviewAction::CloseWindow(_)
            ) {
                if matches!(
                    operation,
                    OverviewAction::SwitchWorkspace(_)
                        | OverviewAction::CloseWorkspace(_)
                        | OverviewAction::MoveToOtherDisplay(_)
                ) {
                    self.note_focus_choice_without_receipt();
                }
                let state = if self.overview_panel_action(*operation) {
                    ActionState::Applied
                } else {
                    ActionState::Failed
                };
                let id = request.id.clone();
                self.shell_actions.results.push_back(ResultEntry {
                    request,
                    origin,
                    accepted: Instant::now(),
                    state,
                });
                return Ok((id, state, false));
            }
            if *operation == OverviewAction::Activate {
                self.cancel_overview();
                self.discard_pending_ime_keys();
                self.refresh_modal_pointer();
            }
        }
        if let Action::Workspace { operation, .. } = &request.action {
            use crate::workspaces::WorkspaceOperation;
            if !matches!(operation, WorkspaceOperation::ShowOverview { .. }) {
                self.note_focus_choice_without_receipt();
            }
            let applied = match *operation {
                WorkspaceOperation::Create => self.create_workspace(),
                WorkspaceOperation::Switch(id) => self.select_workspace(id),
                WorkspaceOperation::Close(id) => self.close_workspace(id),
                WorkspaceOperation::Rename {
                    workspace,
                    ref name,
                } => self.workspaces.rename(workspace, name),
                WorkspaceOperation::ShowDesktop(shown) => self.show_desktop(shown),
                WorkspaceOperation::ShowOverview {
                    scope,
                    window,
                    overview_revision,
                } => {
                    let opened = self.start_overview_from_menu(scope, window, overview_revision);
                    if opened {
                        self.note_focus_choice_without_receipt();
                    }
                    opened
                }
                WorkspaceOperation::Move { workspace, .. } => self.move_window_workspace(
                    target.as_ref().expect("validated workspace target"),
                    workspace,
                ),
            };
            let state = if applied {
                ActionState::Applied
            } else {
                ActionState::Failed
            };
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state,
            });
            return Ok((id, state, false));
        }
        if let Action::Preview(preview) = &request.action {
            let applied = match preview {
                Preview::Start { mode, .. } => self.start_switcher(mode, false, false),
                Preview::Cycle { reverse, .. } => self.switcher_command(
                    "switcher_cycle",
                    &json!({
                        "generation": self.switcher.generation, "reverse": reverse,
                    }),
                ),
                Preview::Cancel { .. } => self.switcher_command(
                    "switcher_cancel",
                    &json!({
                        "generation": self.switcher.generation,
                    }),
                ),
            };
            let state = if applied {
                ActionState::Applied
            } else {
                ActionState::Failed
            };
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state,
            });
            return Ok((id, state, false));
        }
        if let Action::SetWindowState { operation, .. } = &request.action {
            // Consume the original request before sending a client event.
            // "Submitted" only acknowledges delivery to the client protocol.
            self.continue_dock_context(origin, order);
            self.cancel_pending_activation();
            self.shell_actions.focus_order = order;
            self.launch_intents.note_choice();
            let window = target.as_ref().expect("window state target");
            let state = match operation {
                WindowOperation::Close => self.close_window_for_user(
                    window,
                    Some(ActivationAuthority {
                        origin,
                        action_id: request.id.clone(),
                        order,
                        started,
                        choice: self.launch_intents.choice,
                        launch_id: None,
                    }),
                ),
                WindowOperation::Minimize if self.minimize_window(window) => ActionState::Applied,
                WindowOperation::Minimize => ActionState::Failed,
                WindowOperation::MinimizeApplication(application) => {
                    if self.minimize_application_windows(*application) {
                        ActionState::Applied
                    } else {
                        ActionState::Failed
                    }
                }
                WindowOperation::RestoreApplication(application) => {
                    self.restore_application_windows(*application)
                }
                WindowOperation::MoveWindowHere(workspace) => {
                    if !self.on_current_workspace(window)
                        && self.move_window_workspace(window, *workspace)
                    {
                        ActionState::Applied
                    } else {
                        ActionState::Failed
                    }
                }
                WindowOperation::MoveWindowToWorkspace(workspace) => {
                    if self.window_workspace(window) != Some(*workspace)
                        && self.move_window_workspace(window, *workspace)
                    {
                        ActionState::Applied
                    } else {
                        ActionState::Failed
                    }
                }
                WindowOperation::MoveApplicationHere {
                    application,
                    workspace,
                } => {
                    if self.move_application_windows_here(*application, *workspace) {
                        ActionState::Applied
                    } else {
                        ActionState::Failed
                    }
                }
                WindowOperation::ApplicationOverview => {
                    if self.start_application_overview_from_dock(window) {
                        ActionState::Applied
                    } else {
                        ActionState::Failed
                    }
                }
                operation => {
                    let submitted = match *operation {
                        WindowOperation::OpenFiles(view) => self.request_files_window(
                            window,
                            ActivationAuthority {
                                origin,
                                action_id: request.id.clone(),
                                order,
                                started,
                                choice: self.launch_intents.choice,
                                launch_id: None,
                            },
                            view,
                        ),
                        WindowOperation::ArrangePair {
                            first,
                            second,
                            companion,
                        } => self.arrange_window_pair(window, first, second, Some(companion)),
                        _ => self.set_window_layout(window, operation.command()),
                    };
                    if submitted {
                        let context = match request.actor {
                            Actor::Input { popup_context, .. }
                            | Actor::NativeAccessibility { popup_context, .. } => popup_context,
                            Actor::PointerMenuRelease { popup_context, .. } => Some(popup_context),
                            Actor::PointerMenuPress { .. } => None,
                        };
                        let return_to = matches!(
                            operation,
                            WindowOperation::Maximize
                                | WindowOperation::Unmaximize
                                | WindowOperation::Fullscreen
                                | WindowOperation::Unfullscreen
                        )
                        .then_some(window);
                        self.dismiss_dock_menu_after_layout(
                            return_to,
                            context,
                            layout_receipt_surface.as_ref(),
                        );
                        ActionState::Submitted
                    } else {
                        ActionState::Failed
                    }
                }
            };
            let id = request.id.clone();
            self.shell_actions.results.push_back(ResultEntry {
                request,
                origin,
                accepted: Instant::now(),
                state,
            });
            return Ok((id, state, false));
        }
        let launch_context = if matches!(request.action, Action::OpenApplication(_))
            && request.content_source.is_none()
        {
            match request.actor {
                Actor::Input { popup_context, .. }
                | Actor::NativeAccessibility { popup_context, .. } => popup_context,
                _ => None,
            }
        } else {
            None
        };
        if let Some(context) = launch_context {
            self.continue_dock_context(origin, order);
            self.continue_launch_popup(context, origin, order);
        } else {
            self.cancel_dock_keyboard();
        }
        self.cancel_pending_activation();
        self.shell_actions.focus_order = order;
        let launch_target = if let Action::OpenApplication(target) = &request.action {
            Some(target.clone())
        } else {
            None
        };
        let launch_id = if let Some(target) = &launch_target {
            Some(self.launch_intents.accept(
                target.clone(),
                request.id.clone(),
                origin,
                started,
                order,
                self.workspaces.active,
            ))
        } else {
            self.launch_intents.note_choice();
            None
        };
        let authority = ActivationAuthority {
            origin,
            action_id: request.id.clone(),
            order,
            started,
            choice: self.launch_intents.choice,
            launch_id,
        };
        if matches!(request.action, Action::ConfirmSwitcher { .. }) {
            self.cancel_switcher_input();
            self.discard_pending_ime_keys();
        }
        let overview_close = matches!(
            request.action,
            Action::Overview {
                operation: OverviewAction::CloseWindow(_),
                ..
            }
        );
        let open_dock_trash = matches!(request.action, Action::OpenDockTrash(_));
        let id = request.id.clone();
        self.shell_actions.results.push_back(ResultEntry {
            request,
            origin,
            accepted: Instant::now(),
            state: ActionState::Deferred,
        });
        let state = if let Some(target) = &launch_target {
            self.promote_launch_plan(target);
            self.shell_actions
                .results
                .iter()
                .find(|e| e.origin == authority.origin && e.request.id == authority.action_id)
                .map(|e| e.state)
                .unwrap_or(ActionState::Deferred)
        } else if open_dock_trash {
            if self.request_files_window(
                target.as_ref().expect("validated Files target"),
                authority.clone(),
                FilesWindowView::Trash,
            ) {
                ActionState::Submitted
            } else {
                ActionState::Failed
            }
        } else if overview_close {
            self.close_window_from_overview(
                target.as_ref().expect("validated overview close target"),
                Some(authority.clone()),
            )
        } else {
            self.activate_with_authority(
                target.as_ref().expect("activation target"),
                Some(authority.clone()),
            )
        };
        self.finish_shell_action(&authority, state);
        Ok((id, state, false))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn content_accepts_only_its_own_pointer_choice_generation() {
        let mut actions = ShellActions::default();
        actions.note_focus_choice(10);
        actions.host_pointer_choice = Some((10, 2));
        assert!(!actions.window_input_follows(10));
        assert!(actions.content_input_follows(10, 2));
        assert!(!actions.content_input_follows(10, 3));
        actions.note_focus_choice(11);
        assert!(!actions.content_input_follows(10, 2));
        actions.focus_order = 10;
        actions.note_window_cancel(10);
        assert!(!actions.content_input_follows(10, 2));
    }
    #[test]
    fn content_source_only_binds_open_with_its_exact_input_pair() {
        let mut value = request();
        value["content_source"] = json!({"window":"1","instance_generation":"2","pid":123,"press":"9007199254740993","release":"18446744073709551615"});
        assert!(Request::parse(&value).is_err());
        value["action"] = json!({"type":"open_application","plan_id":"a".repeat(32),"worker_generation":"1","instance":"fixture","desktop_id":"fixture.desktop"});
        assert!(Request::parse(&value).is_ok());
        let mut changed = value.clone();
        changed["content_source"]["press"] = json!("3");
        assert!(Request::parse(&changed).is_err());
        value["actor"] = json!("native_accessibility");
        value.as_object_mut().unwrap().remove("trigger");
        value["invocation"] = json!("1");
        assert!(Request::parse(&value).is_err());
    }
    fn request() -> Value {
        json!({"command":"shell_action", "id":1, "epoch":"a", "action_id":"00000000000000000000000000000001", "shell_generation":"1", "actor":"input", "trigger":{"press":"9007199254740993", "release":"18446744073709551615"}, "action":{"type":"activate_window", "window":"1"}})
    }
    #[test]
    fn move_application_requires_the_original_application_and_workspace() {
        let mut value = request();
        let action = json!({"type":"set_window_state", "window":"2", "operation":"move_application_here",
                           "application":"3", "workspace":"9007199254740993"});
        value["action"] = action.clone();
        assert_eq!(
            Request::parse(&value).unwrap().action,
            Action::SetWindowState {
                window: 2,
                operation: WindowOperation::MoveApplicationHere {
                    application: 3,
                    workspace: 9007199254740993,
                },
            }
        );
        for field in ["application", "workspace"] {
            value["action"].as_object_mut().unwrap().remove(field);
            assert!(Request::parse(&value).is_err());
            value["action"] = action.clone();
        }
        value["action"]["companion"] = json!("4");
        assert!(Request::parse(&value).is_err());
        value["action"] = action;
        value["action"]["operation"] = json!("restore_application");
        assert!(Request::parse(&value).is_err());
    }
    #[test]
    fn move_window_here_requires_the_original_window_and_workspace_only() {
        let mut value = request();
        let action = json!({"type":"set_window_state", "window":"2", "operation":"move_window_here",
                           "workspace":"9007199254740993"});
        value["action"] = action.clone();
        assert_eq!(
            Request::parse(&value).unwrap().action,
            Action::SetWindowState {
                window: 2,
                operation: WindowOperation::MoveWindowHere(9007199254740993),
            }
        );
        for field in ["window", "workspace"] {
            value["action"].as_object_mut().unwrap().remove(field);
            assert!(Request::parse(&value).is_err());
            value["action"] = action.clone();
        }
        for field in ["application", "companion"] {
            value["action"][field] = json!("4");
            assert!(Request::parse(&value).is_err());
            value["action"] = action.clone();
        }
    }

    #[test]
    fn move_to_workspace_keeps_the_named_destination_separate_from_move_here() {
        let mut value = request();
        value["action"] = json!({"type":"set_window_state", "window":"2", "operation":"move_window_to_workspace",
                                 "workspace":"9007199254740993"});
        assert_eq!(
            Request::parse(&value).unwrap().action,
            Action::SetWindowState {
                window: 2,
                operation: WindowOperation::MoveWindowToWorkspace(9007199254740993),
            }
        );
        for invalid in [json!(0), json!("0"), json!("01"), Value::Null] {
            value["action"]["workspace"] = invalid;
            assert!(Request::parse(&value).is_err());
        }
    }
    #[test]
    fn lock_session_requires_a_popup_for_every_supported_actor() {
        for (action, entry) in [
            (json!({"type":"lock_session"}), LockEntry::MenuBar),
            (
                json!({"type":"lock_session","source":"launcher"}),
                LockEntry::Launcher,
            ),
        ] {
            let mut value = request();
            value["action"] = action;
            assert_eq!(Request::parse(&value), Err("popup_context_required"));
            value["popup_context"] = json!("2");
            assert_eq!(
                Request::parse(&value).unwrap().action,
                Action::LockSession(entry)
            );

            value["actor"] = json!("native_accessibility");
            value["invocation"] = json!("3");
            value.as_object_mut().unwrap().remove("trigger");
            assert_eq!(
                Request::parse(&value).unwrap().action,
                Action::LockSession(entry)
            );
            value.as_object_mut().unwrap().remove("popup_context");
            assert_eq!(Request::parse(&value), Err("popup_context_required"));
        }
        let mut value = request();
        value["popup_context"] = json!("2");
        value["action"] = json!({"type":"lock_session","source":"unknown"});
        assert_eq!(Request::parse(&value), Err("unsupported_lock_source"));
    }
    #[test]
    fn desktop_order_requires_a_popup_and_known_sort_key() {
        let mut value = request();
        for key in ["name", "modified", "size", "extension"] {
            value["action"] = json!({"type":"desktop_order","order":key});
            assert_eq!(Request::parse(&value), Err("popup_context_required"));
            value["popup_context"] = json!("2");
            assert_eq!(
                Request::parse(&value).unwrap().action,
                Action::DesktopOrder(key)
            );
            value.as_object_mut().unwrap().remove("popup_context");
        }
        value["popup_context"] = json!("2");
        value["action"]["order"] = json!("unknown");
        assert_eq!(Request::parse(&value), Err("invalid_desktop_order"));
    }

    #[test]
    fn desktop_visibility_requires_a_popup_and_an_exact_boolean() {
        for kind in ["desktop_items", "desktop_calendar"] {
            let mut value = request();
            value["action"] = json!({"type": kind, "enabled": true});
            assert_eq!(Request::parse(&value), Err("popup_context_required"));
            value["popup_context"] = json!("2");
            assert_eq!(
                Request::parse(&value).unwrap().action,
                Action::DesktopVisibility {
                    calendar: kind == "desktop_calendar",
                    enabled: true,
                }
            );
            value["action"]["enabled"] = json!("false");
            assert_eq!(Request::parse(&value), Err("invalid_desktop_visibility"));
        }
    }

    #[test]
    fn notification_preference_requires_a_popup_and_an_exact_boolean() {
        let mut value = request();
        value["action"] = json!({"type":"notification_quiet","enabled":true});
        assert_eq!(Request::parse(&value), Err("popup_context_required"));
        value["popup_context"] = json!("2");
        assert_eq!(
            Request::parse(&value).unwrap().action,
            Action::NotificationQuiet(true)
        );
        value["action"]["enabled"] = json!("false");
        assert_eq!(
            Request::parse(&value),
            Err("invalid_notification_preference")
        );
        value["action"]["enabled"] = json!(false);
        value["action"]["unexpected"] = json!(true);
        assert!(Request::parse(&value).is_err());
        value["action"]
            .as_object_mut()
            .unwrap()
            .remove("unexpected");
        value["actor"] = json!("native_accessibility");
        value["invocation"] = json!("3");
        value.as_object_mut().unwrap().remove("trigger");
        assert_eq!(
            Request::parse(&value).unwrap().action,
            Action::NotificationQuiet(false)
        );
        value.as_object_mut().unwrap().remove("popup_context");
        assert_eq!(Request::parse(&value), Err("popup_context_required"));
    }
    #[test]
    fn workspace_intent_binds_revision_and_exact_target_fields() {
        let mut value = request();
        value["action"] = json!({"type":"workspace","revision":"1","operation":"move","workspace":"2","window":"3"});
        assert!(Request::parse(&value).is_ok());
        value["action"]["revision"] = json!("01");
        assert!(Request::parse(&value).is_err());
        value["action"]["revision"] = json!("1");
        value["action"]["operation"] = json!("switch");
        assert!(Request::parse(&value).is_err()); // switch cannot hide a window target
        value["action"].as_object_mut().unwrap().remove("window");
        assert!(Request::parse(&value).is_ok());
    }

    #[test]
    fn search_popup_context_accepts_only_declared_workspace_operations() {
        use crate::workspaces::WorkspaceOperation;
        let mut value = request();
        value["popup_context"] = json!("3");
        value["action"] = json!({"type":"workspace","revision":"1","operation":"show_desktop"});
        assert!(Request::parse(&value).is_ok());
        value["action"] =
            json!({"type":"workspace","revision":"1","operation":"switch","workspace":"4"});
        assert!(Request::parse(&value).is_ok());
        value["action"] = json!({"type":"workspace","revision":"1","operation":"create"});
        assert!(matches!(
            Request::parse(&value).unwrap().action,
            Action::Workspace {
                operation: WorkspaceOperation::Create,
                ..
            }
        ));
        value["action"] =
            json!({"type":"workspace","revision":"1","operation":"close","workspace":"4"});
        assert_eq!(Request::parse(&value), Err("invalid_action_request"));
        value["action"] = json!({"type":"workspace","revision":"1","operation":"move","workspace":"4","window":"1"});
        assert_eq!(Request::parse(&value), Err("invalid_action_request"));
    }

    #[test]
    fn window_state_has_a_closed_operation_set_and_original_popup_actor_rules() {
        let mut value = request();
        value["action"] =
            json!({"type":"set_window_state", "window":"9007199254740993", "operation":"maximize"});
        assert!(Request::parse(&value).is_ok());
        value["action"]["operation"] = json!("close");
        assert!(Request::parse(&value).is_ok());
        for operation in [json!("toggle"), json!("activate"), json!(1), Value::Null] {
            value["action"]["operation"] = operation;
            assert!(Request::parse(&value).is_err());
        }
        value["action"]["operation"] = json!("minimize");
        value["popup_context"] = json!("1");
        assert!(Request::parse(&value).is_err());
        value["actor"] = json!("native_accessibility");
        value["invocation"] = json!("1");
        value.as_object_mut().unwrap().remove("trigger");
        assert!(Request::parse(&value).is_ok());
        value.as_object_mut().unwrap().remove("popup_context");
        assert_eq!(Request::parse(&value), Err("popup_context_required"));
    }

    #[test]
    fn a_submitted_layout_cannot_be_replayed_as_a_different_operation() {
        let origin = InputOrigin {
            source: InputSource::Native,
            shell: crate::shell_identity::ShellRegistration {
                peer_id: 1,
                pid: 1,
                generation: 1,
            },
        };
        let mut value = request();
        value["action"] = json!({"type":"set_window_state", "window":"1", "operation":"maximize"});
        let request = Request::parse(&value).unwrap();
        let mut actions = ShellActions::default();
        actions.results.push_back(ResultEntry {
            request: request.clone(),
            origin,
            accepted: Instant::now(),
            state: ActionState::Submitted,
        });
        assert_eq!(
            actions.replay(&request, origin),
            Ok(Some(ActionState::Submitted))
        );
        value["action"]["operation"] = json!("fullscreen");
        assert_eq!(
            actions.replay(&Request::parse(&value).unwrap(), origin),
            Err("action_id_conflict")
        );
        actions.prune(Instant::now() + HOST_TTL);
        assert!(actions.results.is_empty());
    }
    #[test]
    fn counters_are_exact_canonical_strings() {
        assert!(Request::parse(&request()).is_ok());
        for invalid in [
            json!(1),
            json!(1.0),
            json!(true),
            json!("0"),
            json!("01"),
            json!("+1"),
            json!("-1"),
            json!("18446744073709551616"),
            json!(" 1"),
            json!("１"),
        ] {
            let mut value = request();
            value["trigger"]["press"] = invalid;
            assert!(Request::parse(&value).is_err());
        }
    }
    #[test]
    fn actor_and_payload_cannot_hide_another_intent() {
        let mut value = request();
        value["action"]["window"] = json!("2");
        assert_ne!(Request::parse(&request()), Request::parse(&value));
        value["action"]["extra"] = json!(1);
        assert!(Request::parse(&value).is_err());
        let mut value = request();
        value["actor"] = json!("native_accessibility");
        value["invocation"] = json!("1");
        assert!(Request::parse(&value).is_err());
        value.as_object_mut().unwrap().remove("trigger");
        assert!(Request::parse(&value).is_err());
        value["popup_context"] = json!("1");
        assert!(Request::parse(&value).is_ok());
    }

    #[test]
    fn popup_context_is_exact_and_only_valid_for_native_window_actor() {
        let mut value = request();
        value["popup_context"] = json!("1");
        assert!(Request::parse(&value).is_err()); // input cannot borrow AT context
        value["actor"] = json!("native_accessibility");
        value["invocation"] = json!("1");
        value.as_object_mut().unwrap().remove("trigger");
        for invalid in [
            json!(1),
            json!("0"),
            json!("01"),
            json!("18446744073709551616"),
        ] {
            value["popup_context"] = invalid;
            assert!(Request::parse(&value).is_err());
        }
        value["popup_context"] = json!("18446744073709551615");
        assert!(Request::parse(&value).is_ok());
        value["action"] = json!({"type":"activate_application","application":"1"});
        assert!(Request::parse(&value).is_err());
        value.as_object_mut().unwrap().remove("popup_context");
        assert!(Request::parse(&value).is_ok()); // original Dock AT wire unchanged
    }

    #[test]
    fn window_press_before_escape_cannot_gain_permission_from_a_later_release() {
        use crate::shell_gestures::{GestureKind, GestureTracker};
        let now = Instant::now();
        let origin = Some(1u64);
        let mut input = GestureTracker::new();
        let press = input
            .observe(origin, GestureKind::Key, 57, true, now)
            .unwrap();
        let escape = input
            .observe(origin, GestureKind::Key, 1, true, now)
            .unwrap();
        let release = input
            .observe(origin, GestureKind::Key, 57, false, now)
            .unwrap();
        let mut actions = ShellActions::default();
        actions.note_window_cancel(escape.entry_order());
        assert!(input.inspect_pair(press, release, origin, now).is_ok());
        assert!(release.entry_order() > actions.window_cancel_order);
        assert!(!actions.window_input_follows(press.entry_order()));
        actions.note_window_cancel(press.entry_order()); // cannot rewind cancellation
        let fresh = input
            .observe(origin, GestureKind::Key, 57, true, now)
            .unwrap();
        assert!(actions.window_input_follows(fresh.entry_order()));
        assert_eq!(actions.focus_order, 0); // Dock return order was not cancelled
    }

    #[test]
    fn unsupported_host_button_still_supersedes_older_focus_intentions() {
        use crate::shell_gestures::{GestureKind, GestureTracker};
        let now = Instant::now();
        let origin = Some(InputOrigin {
            source: InputSource::Native,
            shell: crate::shell_identity::ShellRegistration {
                peer_id: 1,
                pid: 1,
                generation: 1,
            },
        });
        let mut input = GestureTracker::new();
        let press = input
            .observe(origin, GestureKind::Button, 0x110, true, now)
            .unwrap();
        let release = input
            .observe(origin, GestureKind::Button, 0x110, false, now)
            .unwrap();
        // winit Other(21) is outside our receipt code domain but can choose an
        // external window. No receipt exists for this press; its order remains.
        assert!(input
            .observe(origin, GestureKind::Button, 0x120, true, now)
            .is_none());
        let mut actions = ShellActions::default();
        actions.note_focus_choice(input.last_order());
        assert!(release.entry_order() < actions.focus_order);
        assert!(input.inspect_pair(press, release, origin, now).is_ok());
        // An unrelated older choice cannot move the barrier backwards.
        actions.note_focus_choice(press.entry_order());
        assert_eq!(actions.focus_order, input.last_order());
    }
}

#[cfg(test)]
mod pointer_menu_request_tests {
    use super::*;
    fn packet(actor: &str, action: Value, trigger: Value) -> Value {
        json!({"command":"shell_action", "id":1, "epoch":"a",
            "action_id":"00000000000000000000000000000001", "shell_generation":"1",
            "actor":actor, "popup_context":"3", "trigger":trigger, "action":action})
    }
    #[test]
    fn pointer_menu_actors_have_disjoint_operations_and_exact_edges() {
        let arm = packet(
            "pointer_menu_press",
            json!({"type":"arm_pointer_menu"}),
            json!({"press":"1"}),
        );
        assert!(Request::parse(&arm).is_ok());
        let release = packet(
            "pointer_menu_release",
            json!({"type":"set_window_state","window":"4","operation":"maximize"}),
            json!({"release":"2"}),
        );
        assert!(Request::parse(&release).is_ok());
        let mut bad = arm.clone();
        bad["action"] = release["action"].clone();
        assert!(Request::parse(&bad).is_err());
        let mut bad = release.clone();
        bad["action"] = arm["action"].clone();
        assert!(Request::parse(&bad).is_err());
        let mut bad = release.clone();
        bad["action"] = json!({"type":"activate_application","application":"4"});
        assert!(Request::parse(&bad).is_err());
        let mut bad = arm;
        bad["trigger"]["release"] = json!("2");
        assert!(Request::parse(&bad).is_err());
        let mut bad = release;
        bad["trigger"]["press"] = json!("1");
        assert!(Request::parse(&bad).is_err());
    }
    #[test]
    fn pointer_menu_actor_never_uses_native_at_or_missing_context_fallback() {
        let release = packet(
            "pointer_menu_release",
            json!({"type":"workspace","revision":"1","operation":"create"}),
            json!({"release":"2"}),
        );
        assert!(Request::parse(&release).is_ok());
        let mut bad = release.clone();
        bad.as_object_mut().unwrap().remove("popup_context");
        assert!(Request::parse(&bad).is_err());
        let mut bad = release;
        bad["invocation"] = json!("1");
        assert!(Request::parse(&bad).is_err());
        let mut bad = packet(
            "native_accessibility",
            json!({"type":"arm_pointer_menu"}),
            Value::Null,
        );
        bad.as_object_mut().unwrap().remove("trigger");
        bad["invocation"] = json!("1");
        assert!(Request::parse(&bad).is_err());
    }
}
