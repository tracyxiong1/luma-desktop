import QtQuick
import QtQuick.Controls

Label {
    required property var supply
    wrapMode: Text.WordWrap
    property bool compact: false
    function duration(seconds) {
        if (seconds < 60) return qsTr("less than 1 min")
        const minutes = Math.floor(seconds / 60)
        const hours = Math.floor(minutes / 60)
        if (hours === 0) return qsTr("%1 min").arg(minutes)
        return qsTr("%1 h %2 min").arg(hours).arg(minutes % 60)
    }

    readonly property string sourceText: supply.status !== "ready" || typeof supply.on_battery !== "boolean"
        ? "" : supply.on_battery ? qsTr("Running on battery power") : qsTr("Connected to external power")
    readonly property string estimateText: supply.status !== "ready" || !(supply.estimate_seconds > 0)
        ? "" : supply.state === 1
            ? qsTr("Estimated time to full charge · %1").arg(duration(supply.estimate_seconds))
            : qsTr("Estimated time remaining · %1").arg(duration(supply.estimate_seconds))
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
