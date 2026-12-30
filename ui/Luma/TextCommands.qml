pragma Singleton
import QtQuick

QtObject {
    // Handle only the Command chords left after application shortcuts and
    // field-specific commands. On Linux unmatched Meta keys can insert text.
    // Use the focused editor's own editing, undo and clipboard operations.
    function handle(field, event) {
        const meta = Qt.MetaModifier
        if (!(event.modifiers & meta) || event.key === Qt.Key_Meta) return
        event.accepted = true
        // Fcitx sees input first. While it is composing, suppress only the
        // residual key event: dispatching it to TextInput can append a letter.
        if (field.inputMethodComposing || event.isAutoRepeat) return
        if (event.modifiers === (meta | Qt.ShiftModifier) && event.key === Qt.Key_Z) {
            if (!field.readOnly && field.canRedo) field.redo()
        } else if (event.modifiers === meta) {
            switch (event.key) {
            case Qt.Key_A: field.selectAll(); break
            case Qt.Key_C: field.copy(); break
            case Qt.Key_X: if (!field.readOnly) field.cut(); break
            case Qt.Key_V: if (!field.readOnly && field.canPaste) field.paste(); break
            case Qt.Key_Z: if (!field.readOnly && field.canUndo) field.undo(); break
            case Qt.Key_Backspace:
                // Delete to the start only in a single-line editor. A
                // multi-line document must never lose previous paragraphs.
                if (!field.readOnly && field instanceof TextInput) {
                    // Qt knows the actual selection after undo even when the
                    // exposed selection bounds have not been refreshed yet.
                    if (field.selectedText.length) event.accepted = false
                    else field.remove(0, field.cursorPosition)
                }
                break
            }
        }
    }
}
