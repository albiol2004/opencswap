import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root

    property string title: ""
    property real percent: 0
    property bool limited: false
    property real resetsAt: 0
    property color accent: "#0a84ff"
    property int tick: 0

    implicitWidth: 112
    implicitHeight: 148
    radius: 15
    color: Qt.rgba(0, 0, 0, 0.42)
    border.width: 1
    border.color: Qt.rgba(1, 1, 1, 0.10)

    onPercentChanged: ring.requestPaint()
    onAccentChanged: ring.requestPaint()
    onLimitedChanged: ring.requestPaint()

    function formatRemaining(ms) {
        if (!ms)
            return "No reset info";
        var diff = Number(ms) - Date.now();
        if (diff <= 0)
            return "Resetting now";
        var s = Math.floor(diff / 1000);
        var d = Math.floor(s / 86400);
        s %= 86400;
        var h = Math.floor(s / 3600);
        s %= 3600;
        var m = Math.floor(s / 60);
        if (d > 0)
            return "Resets " + d + "d " + h + "h";
        if (h > 0)
            return "Resets " + h + "h " + m + "m";
        return "Resets " + m + "m";
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 8
        spacing: 2

        Item {
            Layout.fillWidth: true
            Layout.preferredHeight: 72

            Canvas {
                id: ring
                anchors.fill: parent
                antialiasing: true
                onWidthChanged: requestPaint()
                onHeightChanged: requestPaint()

                onPaint: {
                    var ctx = getContext("2d");
                    ctx.clearRect(0, 0, width, height);
                    var size = Math.min(width, height);
                    var cx = width / 2;
                    var cy = height / 2;
                    var lw = 5;
                    var radius = size / 2 - lw / 2 - 1;
                    if (radius <= 0)
                        return;

                    ctx.lineCap = "round";

                    ctx.beginPath();
                    ctx.arc(cx, cy, radius, -Math.PI / 2, Math.PI * 3 / 2);
                    ctx.strokeStyle = Qt.rgba(1, 1, 1, 0.16);
                    ctx.lineWidth = lw;
                    ctx.stroke();

                    var p = Math.max(0, Math.min(100, Number(root.percent)) || 0) / 100;
                    if (p > 0.004) {
                        ctx.beginPath();
                        ctx.arc(cx, cy, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * p);
                        ctx.strokeStyle = root.limited ? "#ff453a" : root.accent;
                        ctx.lineWidth = lw;
                        ctx.stroke();
                    }
                }
            }

            Text {
                anchors.centerIn: parent
                text: Math.round(Number(root.percent) || 0) + "%"
                color: root.limited ? "#ff453a" : "#f2f2f7"
                font.pixelSize: 16
                font.weight: Font.DemiBold
            }
        }

        Text {
            Layout.fillWidth: true
            text: root.title
            color: "#f2f2f7"
            font.pixelSize: 11
            font.weight: Font.DemiBold
            horizontalAlignment: Text.AlignHCenter
        }

        Text {
            Layout.fillWidth: true
            text: root.limited ? "Rate limited" : "used"
            color: root.limited ? "#ff453a" : "#8e8e93"
            font.pixelSize: 8
            horizontalAlignment: Text.AlignHCenter
        }

        Text {
            Layout.fillWidth: true
            text: {
                void(root.tick);
                return root.formatRemaining(root.resetsAt);
            }
            color: "#a1a1a6"
            font.pixelSize: 8
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
        }
    }
}
