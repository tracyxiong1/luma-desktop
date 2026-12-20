import QtQuick
import QtQuick.Controls

Label {
    required property var supply
    wrapMode: Text.WordWrap
    property bool compact: false
    Accessible.name: details
    text: compact && supply.status === "unavailable" ? qsTr("Unavailable") : details
    readonly property string details: {
        if (supply.status === "loading") return qsTr("Checking power status…")
        if (supply.status === "unavailable") return qsTr("Battery status unavailable")
        if (supply.status === "absent") return qsTr("No battery or UPS detected")
        const device = supply.ups ? qsTr("UPS") : qsTr("Battery")
        const states = [qsTr("Status unknown"), qsTr("Charging"), qsTr("Discharging"),
            qsTr("Empty"), qsTr("Fully charged"), qsTr("Waiting to charge"), qsTr("Waiting to discharge")]
        const state = states[supply.state]
        if (supply.warning === 3)
            return supply.percentage < 0 ? qsTr("%1 low · %2").arg(device).arg(state)
                : qsTr("%1 %2% · Low · %3").arg(device).arg(supply.percentage).arg(state)
        if (supply.warning >= 4)
            return supply.percentage < 0 ? qsTr("%1 critical · %2").arg(device).arg(state)
                : qsTr("%1 %2% · Critical · %3").arg(device).arg(supply.percentage).arg(state)
        return supply.percentage < 0 ? qsTr("%1 · %2").arg(device).arg(state)
            : qsTr("%1 %2% · %3").arg(device).arg(supply.percentage).arg(state)
    }
}
