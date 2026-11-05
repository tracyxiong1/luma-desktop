import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    visible: true
    width: 520
    height: 110
    title: "Luma"
    color: "#e8edf4"
    RowLayout {
        anchors.centerIn: parent
        spacing: 24
        Rectangle {
            width: 54; height: 54; radius: 16; color: "#5067da"
            Text { anchors.centerIn: parent; text: "L"; font.pixelSize: 32; color: "white" }
        }
        ColumnLayout {
            Label { text: "Luma"; color: "#1f2c42"; font.pixelSize: 24; font.bold: true }
            Label { text: "Your space, in focus."; color: "#5b6c81" }
        }
    }
}
