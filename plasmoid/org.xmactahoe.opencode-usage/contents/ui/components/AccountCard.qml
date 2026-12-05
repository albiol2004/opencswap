import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
import org.kde.plasma.components as PlasmaComponents3

Rectangle {
    id: root

    property var account: ({})
    property int tick: 0
    property bool busy: false
    property bool confirmRemove: false

    signal switchRequested(int slot)
    signal toggleDisabledRequested(int slot, bool currentlyDisabled)
    signal removeRequested(int slot)
    signal openConsoleRequested(string url)

    readonly property bool isActive: !!account.active
    readonly property bool isDisabled: !!account.disabled
    readonly property bool isQuarantined: !!account.quarantined
    readonly property bool isOk: !!account.ok
    readonly property bool isStale: !!account.stale
    readonly property string errText: account.error || ""
    readonly property var rolling: account.rolling || ({ "percent": 0, "limited": false, "resetsAt": 0 })
    readonly property var weekly: account.weekly || ({ "percent": 0, "limited": false, "resetsAt": 0 })
    readonly property var monthly: account.monthly || ({ "percent": 0, "limited": false, "resetsAt": 0 })

    implicitHeight: cardCol.implicitHeight + 20
    radius: 16
    color: isActive ? Qt.rgba(0.04, 0.52, 1.0, 0.14) : Qt.rgba(1, 1, 1, 0.05)
    border.width: 1
    border.color: isActive ? Qt.rgba(0.04, 0.52, 1.0, 0.55) : Qt.rgba(1, 1, 1, 0.10)

    ColumnLayout {
        id: cardCol
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: 10
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            spacing: 6

            Rectangle {
                implicitWidth: slotText.implicitWidth + 10
                implicitHeight: 18
                radius: 9
                color: root.isActive ? "#0a84ff" : Qt.rgba(1, 1, 1, 0.12)

                Text {
                    id: slotText
                    anchors.centerIn: parent
                    text: "#" + (account.slot || "?")
                    color: "#f2f2f7"
                    font.pixelSize: 10
                    font.weight: Font.DemiBold
                }
            }

            ColumnLayout {
                Layout.fillWidth: true
                spacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 5

                    Text {
                        Layout.fillWidth: true
                        text: account.displayName || account.email || account.label || "Account"
                        color: "#f2f2f7"
                        font.pixelSize: 12
                        font.weight: Font.DemiBold
                        elide: Text.ElideRight
                    }

                    Rectangle {
                        visible: root.isActive
                        implicitWidth: activeLbl.implicitWidth + 10
                        implicitHeight: 16
                        radius: 8
                        color: Qt.rgba(0.19, 0.82, 0.35, 0.22)
                        border.width: 1
                        border.color: "#30d158"

                        Text {
                            id: activeLbl
                            anchors.centerIn: parent
                            text: "ACTIVE"
                            color: "#30d158"
                            font.pixelSize: 8
                            font.weight: Font.Bold
                        }
                    }

                    Rectangle {
                        visible: root.isDisabled
                        implicitWidth: disLbl.implicitWidth + 10
                        implicitHeight: 16
                        radius: 8
                        color: Qt.rgba(1.0, 0.84, 0.04, 0.18)
                        border.width: 1
                        border.color: "#ffd60a"

                        Text {
                            id: disLbl
                            anchors.centerIn: parent
                            text: "PAUSED"
                            color: "#ffd60a"
                            font.pixelSize: 8
                            font.weight: Font.Bold
                        }
                    }

                    Rectangle {
                        visible: root.isQuarantined
                        implicitWidth: qLbl.implicitWidth + 10
                        implicitHeight: 16
                        radius: 8
                        color: Qt.rgba(1.0, 0.27, 0.23, 0.22)
                        border.width: 1
                        border.color: "#ff453a"

                        Text {
                            id: qLbl
                            anchors.centerIn: parent
                            text: "RE-LOGIN"
                            color: "#ff453a"
                            font.pixelSize: 8
                            font.weight: Font.Bold
                        }
                    }
                }

                Text {
                    Layout.fillWidth: true
                    text: {
                        var parts = [];
                        if (account.orgName)
                            parts.push(account.orgName);
                        if (account.email && account.displayName !== account.email)
                            parts.push(account.email);
                        if (account.kind === "api_key")
                            parts.push("API Key");
                        return parts.join(" · ");
                    }
                    visible: text !== ""
                    color: "#8e8e93"
                    font.pixelSize: 9
                    elide: Text.ElideRight
                }
            }

            PlasmaComponents3.Button {
                visible: !root.isActive && !root.confirmRemove
                text: "Use"
                enabled: !root.busy
                font.pixelSize: 10
                implicitHeight: 24
                onClicked: root.switchRequested(account.slot)
                QQC2.ToolTip.text: "Switch OpenCode to this account"
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.delay: 500
            }

            PlasmaComponents3.ToolButton {
                visible: !root.confirmRemove
                icon.name: root.isDisabled ? "media-playback-start" : "media-playback-pause"
                icon.width: 14
                icon.height: 14
                flat: true
                enabled: !root.busy
                onClicked: root.toggleDisabledRequested(account.slot, root.isDisabled)
                QQC2.ToolTip.text: root.isDisabled ? "Enable in auto-switch rotation" : "Pause from auto-switch rotation"
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.delay: 500
            }

            PlasmaComponents3.ToolButton {
                visible: !root.confirmRemove
                icon.name: "edit-delete"
                icon.width: 14
                icon.height: 14
                flat: true
                enabled: !root.busy
                onClicked: root.confirmRemove = true
                QQC2.ToolTip.text: "Remove account"
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.delay: 500
            }

            RowLayout {
                visible: root.confirmRemove
                spacing: 4

                PlasmaComponents3.Button {
                    text: "Remove"
                    enabled: !root.busy
                    font.pixelSize: 9
                    implicitHeight: 22
                    onClicked: {
                        root.confirmRemove = false;
                        root.removeRequested(account.slot);
                    }
                }

                PlasmaComponents3.Button {
                    text: "Cancel"
                    flat: true
                    font.pixelSize: 9
                    implicitHeight: 22
                    onClicked: root.confirmRemove = false
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 6
            visible: account.kind !== "api_key" && (root.isOk || root.isStale)

            GaugeCard {
                Layout.fillWidth: true
                Layout.preferredWidth: 96
                title: "5-hour"
                percent: Number(root.rolling.percent) || 0
                limited: !!root.rolling.limited
                resetsAt: Number(root.rolling.resetsAt) || 0
                accent: "#0a84ff"
                tick: root.tick
            }

            GaugeCard {
                Layout.fillWidth: true
                Layout.preferredWidth: 96
                title: "Weekly"
                percent: Number(root.weekly.percent) || 0
                limited: !!root.weekly.limited
                resetsAt: Number(root.weekly.resetsAt) || 0
                accent: "#30d158"
                tick: root.tick
            }

            GaugeCard {
                Layout.fillWidth: true
                Layout.preferredWidth: 96
                title: "Monthly"
                percent: Number(root.monthly.percent) || 0
                limited: !!root.monthly.limited
                resetsAt: Number(root.monthly.resetsAt) || 0
                accent: "#bf5af2"
                tick: root.tick
            }
        }

        RowLayout {
            Layout.fillWidth: true
            visible: root.errText !== "" || account.kind === "api_key"
            spacing: 6

            Text {
                Layout.fillWidth: true
                text: account.kind === "api_key"
                    ? "API-key account (no Go quota windows)"
                    : root.errText
                color: root.isQuarantined ? "#ff453a" : "#ff9f0a"
                font.pixelSize: 10
                wrapMode: Text.WordWrap
            }

            PlasmaComponents3.ToolButton {
                visible: !!account.consoleURL
                text: "Console"
                flat: true
                font.pixelSize: 9
                onClicked: root.openConsoleRequested(account.consoleURL)
            }
        }
    }
}
