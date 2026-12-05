import QtQuick
import org.kde.kirigami as Kirigami

Item {
    id: root

    property real value: 0
    property bool stale: false
    property real lineWidth: 2.6
    property color fillColor: "#30d158"
    property color trackColor: Qt.rgba(Kirigami.Theme.textColor.r,
                                      Kirigami.Theme.textColor.g,
                                      Kirigami.Theme.textColor.b, 0.20)

    implicitWidth: 22
    implicitHeight: 22
    opacity: stale ? 0.55 : 1.0

    Behavior on opacity {
        NumberAnimation { duration: 180; easing.type: Easing.OutCubic }
    }

    onValueChanged: canvas.requestPaint()
    onLineWidthChanged: canvas.requestPaint()
    onFillColorChanged: canvas.requestPaint()
    onTrackColorChanged: canvas.requestPaint()

    Canvas {
        id: canvas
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
            var lw = root.lineWidth;
            var radius = size / 2 - lw / 2 - 0.5;
            if (radius <= 0)
                return;

            ctx.lineCap = "round";

            // Unfilled track.
            ctx.beginPath();
            ctx.arc(cx, cy, radius, -Math.PI / 2, Math.PI * 3 / 2);
            ctx.strokeStyle = root.trackColor;
            ctx.lineWidth = lw;
            ctx.stroke();

            // Highest usage window, filled clockwise from 12 o'clock.
            var p = Math.max(0, Math.min(100, Number(root.value) || 0)) / 100;
            if (p > 0.004) {
                ctx.beginPath();
                ctx.arc(cx, cy, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * p);
                ctx.strokeStyle = root.fillColor;
                ctx.lineWidth = lw;
                ctx.stroke();
            }
        }
    }
}
