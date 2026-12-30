import QtQuick
import QtQuick.Controls

Drawer {
    id: drawer
    required property bool reduceMotion
    popupType: Popup.Item
    interactive: false
    focus: true
    closePolicy: Popup.CloseOnPressOutside

    // Drawer needs a transition to set its final position. Apply that change
    // immediately, restoring the style's original transitions when motion returns.
    Binding on enter {
        when: drawer.reduceMotion
        value: Transition { PropertyAction {} }
    }
    Binding on exit {
        when: drawer.reduceMotion
        value: Transition { PropertyAction {} }
    }
}
