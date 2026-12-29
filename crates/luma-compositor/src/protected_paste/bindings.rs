//! Clipboard conventions for applications with known text-paste shortcuts.
use crate::{focus::KeyboardFocus, ime_gate::chromium_app_id};

pub(crate) fn chromium_clipboard_window(focus: &KeyboardFocus) -> bool {
    focus.wayland_app_matches(chromium_clipboard_id)
}

// Edge shares Chromium's clipboard behavior. This says nothing about its
// touchpad, wheel units, or support for scroll previews.
fn chromium_clipboard_id(id: &str) -> bool {
    chromium_app_id(id)
        || matches!(
            id,
            "microsoft-edge" | "microsoft-edge-stable" | "com.microsoft.Edge"
        )
        || id.starts_with("msedge-")
}

// Wayland does not declare the meaning of Ctrl+V. Only preflight a
// sensitive offer on a known paste binding. A terminal's quoted insert
// or an editor's Ctrl+Shift+V preview must not consume a one-shot source.
pub(crate) fn paste_binding(focus: &KeyboardFocus, shift: bool) -> bool {
    match focus {
        KeyboardFocus::Wayland(_) => focus.wayland_app_matches(|id| text_paste_binding(id, shift)),
        KeyboardFocus::X11(_, window) => {
            !shift && window.instance() == "xfw" && window.class() == "Xfe"
        }
    }
}

fn text_paste_binding(id: &str, shift: bool) -> bool {
    chromium_clipboard_id(id)
        || matches!(id, "epiphany" | "org.gnome.Epiphany" | "org.kde.falkon")
        || (!shift
            && matches!(
                id,
                // Notes uses StandardKey.Paste in Probe.qml.
                "org.luma.Probe"
                    // The official Code package uses its desktop entry ID.
                    // Code outside the installation tree falls back to "code".
                    | "code"
                    | "com.microsoft.VSCode"
                    | "gedit"
                    | "org.gnome.gedit"
                    | "mousepad"
                    | "org.xfce.mousepad"
                    | "geany"
            ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clipboard_support_does_not_opt_edge_into_chromium_pointer_handling() {
        for id in [
            "microsoft-edge",
            "microsoft-edge-stable",
            "com.microsoft.Edge",
            "msedge-app-Default",
        ] {
            assert!(chromium_clipboard_id(id));
            assert!(!chromium_app_id(id));
        }
    }

    #[test]
    fn only_recognized_paste_chords_can_read_sensitive_text() {
        for id in [
            "google-chrome",
            "chromium",
            "microsoft-edge",
            "msedge-app-Default",
            "epiphany",
            "org.kde.falkon",
        ] {
            assert!(text_paste_binding(id, true) && text_paste_binding(id, false));
        }
        for id in [
            "org.luma.Probe",
            "code",
            "com.microsoft.VSCode",
            "mousepad",
            "gedit",
            "geany",
        ] {
            assert!(text_paste_binding(id, false) && !text_paste_binding(id, true));
        }
        for id in [
            "org.gnome.Terminal",
            "xterm",
            "org.luma.Terminal",
            "",
            "xyz-code",
            "com.microsoft.VSCode.UrlHandler",
        ] {
            assert!(!text_paste_binding(id, false) && !text_paste_binding(id, true));
        }
    }
}
