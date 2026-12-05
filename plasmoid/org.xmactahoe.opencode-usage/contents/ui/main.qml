import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
import org.kde.plasma.plasmoid
import org.kde.plasma.components as PlasmaComponents3
import org.kde.plasma.plasma5support as Plasma5Support

import "components" as Components

PlasmoidItem {
    id: root

    readonly property string ocswapBin: "ocswap"

    property var accounts: []
    property var rolling: ({ "percent": 0, "limited": false, "resetsAt": 0 })
    property var weekly: ({ "percent": 0, "limited": false, "resetsAt": 0 })
    property var monthly: ({ "percent": 0, "limited": false, "resetsAt": 0 })
    property bool stale: false
    property bool refreshing: false
    property bool actionBusy: false
    property real updated: 0
    property string workspaceName: ""
    property string consoleURL: ""
    property string errorText: ""
    property string statusBanner: ""
    property bool autoActive: false
    property real threshold: 90
    property string strategy: "best"
    property int tick: 0

    // Interactive OAuth login state
    property bool loginInProgress: false
    property string loginAttemptId: ""
    property string loginUrl: ""
    property string loginCode: ""
    property string loginInstructions: ""
    property string loginError: ""

    // API key drawer state
    property bool showAddKeyDrawer: false

    readonly property var averageStats: {
        var count = 0;
        var sumR = 0;
        var sumW = 0;
        var sumM = 0;
        for (var i = 0; i < accounts.length; i++) {
            var a = accounts[i];
            if (a && a.kind !== "api_key" && (a.ok || a.stale)) {
                sumR += Number((a.rolling || {}).percent) || 0;
                sumW += Number((a.weekly || {}).percent) || 0;
                sumM += Number((a.monthly || {}).percent) || 0;
                count++;
            }
        }
        if (count === 0) {
            return {
                "count": 0,
                "rolling": Number(rolling.percent) || 0,
                "weekly": Number(weekly.percent) || 0,
                "monthly": Number(monthly.percent) || 0
            };
        }
        return {
            "count": count,
            "rolling": sumR / count,
            "weekly": sumW / count,
            "monthly": sumM / count
        };
    }

    readonly property real highestPercent: Math.max(averageStats.rolling,
                                                   averageStats.weekly,
                                                   averageStats.monthly)

    readonly property string highestLabel: {
        var r = averageStats.rolling;
        var w = averageStats.weekly;
        var m = averageStats.monthly;
        if (w >= r && w >= m)
            return "Weekly";
        if (m >= r && m >= w)
            return "Monthly";
        return "5-hour";
    }

    function thresholdColor(value) {
        var v = Number(value) || 0;
        if (v >= 85)
            return "#ff453a";
        if (v >= 70)
            return "#ffd60a";
        return "#30d158";
    }

    function shellQuote(str) {
        return "'" + String(str).replace(/'/g, "'\\''") + "'";
    }

    function usageSummary() {
        if (errorText !== "" && accounts.length === 0)
            return errorText;
        var lines = [];
        if (accounts.length > 0) {
            for (var i = 0; i < accounts.length; i++) {
                var a = accounts[i];
                var tag = a.active ? "★ " : "  ";
                var name = a.displayName || a.email || a.label || ("#" + a.slot);
                if (a.ok || a.stale) {
                    var r = Math.round(Number((a.rolling || {}).percent) || 0);
                    var w = Math.round(Number((a.weekly || {}).percent) || 0);
                    var m = Math.round(Number((a.monthly || {}).percent) || 0);
                    lines.push(tag + "#" + a.slot + " " + name + ": 5h " + r + "% · 7d " + w + "% · 30d " + m + "%");
                } else {
                    lines.push(tag + "#" + a.slot + " " + name + ": " + (a.error || "unavailable"));
                }
            }
            if (averageStats.count > 1) {
                lines.push("Avg: 5h " + Math.round(averageStats.rolling) + "% · 7d "
                           + Math.round(averageStats.weekly) + "% · 30d "
                           + Math.round(averageStats.monthly) + "% (Highest: "
                           + highestLabel + " " + Math.round(highestPercent) + "%)");
            }
            lines.push("Auto-switch: " + (autoActive ? "ON" : "OFF") + " (" + strategy + " @ " + Math.round(threshold) + "%)");
            return lines.join("\n");
        }
        return highestLabel + " highest " + Math.round(highestPercent) + "% · 5h "
            + Math.round(rolling.percent) + "% · Weekly "
            + Math.round(weekly.percent) + "% · Monthly "
            + Math.round(monthly.percent) + "%";
    }

    preferredRepresentation: compactRepresentation
    toolTipMainText: "OpenCode Go (" + accounts.length + (accounts.length === 1 ? " account)" : " accounts)")
    toolTipSubText: usageSummary()

    Plasma5Support.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []
        property var callbacks: ({})

        onNewData: function(sourceName, data) {
            var cb = callbacks[sourceName];
            delete callbacks[sourceName];
            disconnectSource(sourceName);
            var out = data["stdout"] || "";
            var err = data["stderr"] || "";
            var code = data["exit code"];
            if (cb !== undefined) {
                cb(out, err, code);
            }
        }

        function exec(cmd, callback) {
            callbacks[cmd] = callback;
            connectSource(cmd);
        }
    }

    Timer {
        interval: 2 * 60 * 1000
        running: true
        repeat: true
        onTriggered: root.refreshUsage(false)
    }

    Timer {
        interval: 60 * 1000
        running: true
        repeat: true
        onTriggered: root.tick++
    }

    Timer {
        id: loginPollTimer
        interval: 1500
        running: root.loginInProgress && root.loginAttemptId !== ""
        repeat: true
        onTriggered: root.pollLogin()
    }

    Component.onCompleted: refreshUsage(false)

    function applyPayload(u) {
        if (!u)
            return;
        root.accounts = Array.isArray(u.accounts) ? u.accounts : [];
        root.rolling = u.rolling || root.rolling;
        root.weekly = u.weekly || root.weekly;
        root.monthly = u.monthly || root.monthly;
        root.updated = Number(u.updated) || Date.now();
        root.stale = !!u.stale;
        root.workspaceName = u.workspace || "";
        root.consoleURL = u.consoleURL || "";
        root.autoActive = !!u.autoServiceActive;
        if (u.threshold !== undefined)
            root.threshold = Number(u.threshold) || 90;
        if (u.strategy)
            root.strategy = String(u.strategy);

        if (!u.ok && root.accounts.length === 0) {
            root.errorText = u.error || "Usage unavailable";
        } else if (root.stale) {
            root.errorText = u.error || "Offline — showing cached data";
        } else {
            root.errorText = "";
        }
    }

    function refreshUsage(force) {
        if (refreshing)
            return;
        refreshing = true;
        var cmd = ocswapBin + (force ? " widget-data --refresh --json" : " widget-data --json");
        executable.exec(cmd, function(stdout, stderr) {
            root.refreshing = false;
            var text = (stdout || "").trim();
            if (text.length === 0) {
                root.errorText = (stderr || "").trim() || "ocswap returned no data";
                return;
            }
            try {
                var u = JSON.parse(text);
                if (u.error && !u.accounts) {
                    root.errorText = (typeof u.error === "object" ? u.error.message : u.error) || "Usage unavailable";
                    return;
                }
                root.applyPayload(u);
            } catch (e) {
                root.errorText = "Could not parse ocswap output";
            }
        });
    }

    function runAction(args, statusMsg, refreshAfter) {
        if (actionBusy)
            return;
        actionBusy = true;
        statusBanner = "";
        var cmd = ocswapBin + " " + args;
        executable.exec(cmd, function(stdout, stderr, exitCode) {
            root.actionBusy = false;
            var text = (stdout || "").trim();
            try {
                var res = text.length > 0 ? JSON.parse(text) : {};
                if (res.error) {
                    root.statusBanner = res.error.message || String(res.error);
                } else if (exitCode !== 0) {
                    root.statusBanner = (stderr || "").trim() || ("Action failed (exit " + exitCode + ")");
                } else if (statusMsg) {
                    root.statusBanner = statusMsg;
                }
            } catch (e) {
                if (exitCode !== 0)
                    root.statusBanner = (stderr || text || "Action failed");
            }
            if (refreshAfter)
                root.refreshUsage(false);
        });
    }

    function startLogin() {
        if (loginInProgress || actionBusy)
            return;
        actionBusy = true;
        loginError = "";
        statusBanner = "";
        executable.exec(ocswapBin + " login --start --json", function(stdout, stderr, exitCode) {
            root.actionBusy = false;
            var text = (stdout || "").trim();
            try {
                var res = JSON.parse(text);
                if (res.error) {
                    root.loginError = res.error.message || String(res.error);
                    return;
                }
                root.loginAttemptId = res.attemptID || "";
                root.loginUrl = res.url || "";
                root.loginCode = res.code || "";
                root.loginInstructions = res.instructions || "";
                root.loginInProgress = root.loginAttemptId !== "";
                if (root.loginUrl !== "")
                    Qt.openUrlExternally(root.loginUrl);
            } catch (e) {
                root.loginError = (stderr || "").trim() || "Failed to start OpenCode login";
            }
        });
    }

    function pollLogin() {
        if (!loginInProgress || loginAttemptId === "")
            return;
        var cmd = ocswapBin + " login --poll " + shellQuote(loginAttemptId) + " --json";
        executable.exec(cmd, function(stdout) {
            var text = (stdout || "").trim();
            if (!text)
                return;
            try {
                var res = JSON.parse(text);
                if (res.status === "pending")
                    return;
                root.loginInProgress = false;
                root.loginAttemptId = "";
                if (res.status === "complete") {
                    root.loginUrl = "";
                    root.loginCode = "";
                    root.loginInstructions = "";
                    root.statusBanner = "Account added!";
                    root.refreshUsage(true);
                } else {
                    root.loginError = res.message || ("Login " + res.status);
                }
            } catch (e) {
                // Keep polling on transient parse hiccup
            }
        });
    }

    function cancelLogin() {
        var aid = loginAttemptId;
        loginInProgress = false;
        loginAttemptId = "";
        loginUrl = "";
        loginCode = "";
        loginInstructions = "";
        if (aid !== "")
            executable.exec(ocswapBin + " login --cancel " + shellQuote(aid) + " --json", function() {});
    }

    function submitApiKey(apiKey, label) {
        var trimmed = (apiKey || "").trim();
        if (trimmed === "")
            return;
        var args = "add-key " + shellQuote(trimmed) + " --json";
        if (label && label.trim() !== "")
            args = "add-key " + shellQuote(trimmed) + " --label " + shellQuote(label.trim()) + " --json";
        showAddKeyDrawer = false;
        runAction(args, "API key connected", true);
    }

    compactRepresentation: MouseArea {
        id: compact
        implicitWidth: 24
        implicitHeight: 24
        Layout.minimumWidth: 22
        Layout.maximumWidth: 26
        Layout.preferredWidth: 24
        Layout.minimumHeight: 22
        Layout.maximumHeight: 26
        Layout.preferredHeight: 24
        hoverEnabled: true
        acceptedButtons: Qt.LeftButton

        onClicked: root.expanded = !root.expanded

        Components.Wheel {
            anchors.fill: parent
            anchors.margins: 1
            value: root.highestPercent
            fillColor: (root.errorText !== "" && root.accounts.length === 0) ? "#8e8e93" : root.thresholdColor(root.highestPercent)
            stale: root.stale || (root.errorText !== "" && root.accounts.length === 0)
            lineWidth: 2.6
        }

        Rectangle {
            visible: root.autoActive
            width: 6
            height: 6
            radius: 3
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            color: "#30d158"
            border.width: 1
            border.color: "#1c1c1e"
        }
    }

    fullRepresentation: Item {
        id: full
        implicitWidth: 540
        implicitHeight: Math.min(780, Math.max(460, 185 + root.accounts.length * 225))
        Layout.minimumWidth: 460
        Layout.preferredWidth: 540
        Layout.minimumHeight: 420
        Layout.preferredHeight: implicitHeight

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 12

            // Header bar
            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                Components.Wheel {
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    value: root.highestPercent
                    fillColor: root.errorText !== "" && root.accounts.length === 0
                        ? "#8e8e93"
                        : root.thresholdColor(root.highestPercent)
                    stale: root.stale
                    lineWidth: 3.0
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 1

                    Text {
                        text: "OpenCode Go Accounts"
                        color: "#f2f2f7"
                        font.pixelSize: 15
                        font.weight: Font.DemiBold
                    }

                    Text {
                        Layout.fillWidth: true
                        text: root.errorText !== ""
                            ? root.errorText
                            : (root.accounts.length + (root.accounts.length === 1 ? " account" : " accounts")
                                + " · " + (root.averageStats.count > 1 ? "Avg " : "")
                                + root.highestLabel + " " + Math.round(root.highestPercent) + "%")
                        color: root.errorText !== "" ? "#ff9f0a" : "#8e8e93"
                        font.pixelSize: 10
                        elide: Text.ElideRight
                    }
                }

                // Auto-switch toggle pill
                Rectangle {
                    implicitWidth: autoRow.implicitWidth + 14
                    implicitHeight: 24
                    radius: 12
                    color: root.autoActive ? Qt.rgba(0.19, 0.82, 0.35, 0.20) : Qt.rgba(1, 1, 1, 0.08)
                    border.width: 1
                    border.color: root.autoActive ? "#30d158" : Qt.rgba(1, 1, 1, 0.16)

                    RowLayout {
                        id: autoRow
                        anchors.centerIn: parent
                        spacing: 5

                        Rectangle {
                            implicitWidth: 7
                            implicitHeight: 7
                            radius: 3.5
                            color: root.autoActive ? "#30d158" : "#8e8e93"
                        }

                        Text {
                            text: root.autoActive ? "Auto ON" : "Auto OFF"
                            color: root.autoActive ? "#30d158" : "#d1d1d6"
                            font.pixelSize: 10
                            font.weight: Font.DemiBold
                        }
                    }

                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        enabled: !root.actionBusy
                        onClicked: root.runAction(
                            "service toggle --json",
                            root.autoActive ? "Auto-switch paused" : "Auto-switch started",
                            true
                        )
                        QQC2.ToolTip.text: "Toggle opencswap-auto service (" + root.strategy + " @ " + Math.round(root.threshold) + "%)"
                        QQC2.ToolTip.visible: containsMouse
                        QQC2.ToolTip.delay: 500
                        hoverEnabled: true
                    }
                }

                PlasmaComponents3.ToolButton {
                    icon.name: "view-refresh"
                    icon.width: 16
                    icon.height: 16
                    flat: true
                    enabled: !root.refreshing
                    onClicked: root.refreshUsage(true)
                    QQC2.ToolTip.text: "Refresh all accounts"
                    QQC2.ToolTip.visible: hovered
                    QQC2.ToolTip.delay: 500
                }
            }

            // Action toolbar: + Login, + API Key, Sync, Rotate
            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                PlasmaComponents3.Button {
                    text: "+ Login"
                    icon.name: "list-add-user"
                    enabled: !root.loginInProgress && !root.actionBusy
                    font.pixelSize: 10
                    implicitHeight: 26
                    onClicked: root.startLogin()
                    QQC2.ToolTip.text: "Sign in to another OpenCode account via browser"
                    QQC2.ToolTip.visible: hovered
                    QQC2.ToolTip.delay: 500
                }

                PlasmaComponents3.Button {
                    text: "+ Key"
                    flat: !root.showAddKeyDrawer
                    enabled: !root.actionBusy
                    font.pixelSize: 10
                    implicitHeight: 26
                    onClicked: root.showAddKeyDrawer = !root.showAddKeyDrawer
                    QQC2.ToolTip.text: "Add an OpenCode Console API key"
                    QQC2.ToolTip.visible: hovered
                    QQC2.ToolTip.delay: 500
                }

                PlasmaComponents3.Button {
                    text: "Sync"
                    flat: true
                    enabled: !root.actionBusy
                    font.pixelSize: 10
                    implicitHeight: 26
                    onClicked: root.runAction("add --json", "Synced OpenCode accounts", true)
                    QQC2.ToolTip.text: "Capture accounts logged in via OpenCode CLI"
                    QQC2.ToolTip.visible: hovered
                    QQC2.ToolTip.delay: 500
                }

                Item { Layout.fillWidth: true }

                PlasmaComponents3.Button {
                    text: "Best"
                    visible: root.accounts.length > 1
                    flat: true
                    enabled: !root.actionBusy
                    font.pixelSize: 10
                    implicitHeight: 26
                    onClicked: root.runAction("switch --strategy best --json", "Switched to best account", true)
                    QQC2.ToolTip.text: "Switch to account with most remaining quota"
                    QQC2.ToolTip.visible: hovered
                    QQC2.ToolTip.delay: 500
                }
            }

            // OAuth Login Banner (visible while logging in or on login error)
            Rectangle {
                Layout.fillWidth: true
                visible: root.loginInProgress || root.loginError !== ""
                implicitHeight: loginCol.implicitHeight + 16
                radius: 12
                color: root.loginError !== "" ? Qt.rgba(1.0, 0.27, 0.23, 0.14) : Qt.rgba(0.04, 0.52, 1.0, 0.14)
                border.width: 1
                border.color: root.loginError !== "" ? "#ff453a" : "#0a84ff"

                ColumnLayout {
                    id: loginCol
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 6

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        Text {
                            Layout.fillWidth: true
                            text: root.loginError !== ""
                                ? root.loginError
                                : "Waiting for OpenCode browser authorization…"
                            color: root.loginError !== "" ? "#ff453a" : "#f2f2f7"
                            font.pixelSize: 11
                            font.weight: Font.DemiBold
                            wrapMode: Text.WordWrap
                        }

                        PlasmaComponents3.Button {
                            text: root.loginInProgress ? "Cancel" : "Dismiss"
                            flat: true
                            font.pixelSize: 9
                            implicitHeight: 22
                            onClicked: {
                                root.loginError = "";
                                if (root.loginInProgress)
                                    root.cancelLogin();
                            }
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        visible: root.loginInProgress && (root.loginCode !== "" || root.loginUrl !== "")
                        spacing: 8

                        Rectangle {
                            visible: root.loginCode !== ""
                            implicitWidth: codeTxt.implicitWidth + 14
                            implicitHeight: 24
                            radius: 6
                            color: Qt.rgba(0, 0, 0, 0.45)

                            Text {
                                id: codeTxt
                                anchors.centerIn: parent
                                text: root.loginCode
                                color: "#ffd60a"
                                font.family: "monospace"
                                font.pixelSize: 12
                                font.weight: Font.Bold
                            }
                        }

                        PlasmaComponents3.Button {
                            visible: root.loginUrl !== ""
                            text: "Open Browser"
                            font.pixelSize: 10
                            implicitHeight: 24
                            onClicked: Qt.openUrlExternally(root.loginUrl)
                        }
                    }
                }
            }

            // Optional API Key Drawer
            Rectangle {
                Layout.fillWidth: true
                visible: root.showAddKeyDrawer
                implicitHeight: keyCol.implicitHeight + 16
                radius: 12
                color: Qt.rgba(1, 1, 1, 0.06)
                border.width: 1
                border.color: Qt.rgba(1, 1, 1, 0.14)

                ColumnLayout {
                    id: keyCol
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 6

                    PlasmaComponents3.TextField {
                        id: apiKeyInput
                        Layout.fillWidth: true
                        placeholderText: "OpenCode Console API key"
                        echoMode: TextInput.Password
                        font.pixelSize: 11
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        PlasmaComponents3.TextField {
                            id: apiLabelInput
                            Layout.fillWidth: true
                            placeholderText: "Optional label (e.g. Work)"
                            font.pixelSize: 11
                        }

                        PlasmaComponents3.Button {
                            text: "Connect"
                            font.pixelSize: 10
                            enabled: apiKeyInput.text.trim() !== "" && !root.actionBusy
                            onClicked: {
                                root.submitApiKey(apiKeyInput.text, apiLabelInput.text);
                                apiKeyInput.text = "";
                                apiLabelInput.text = "";
                            }
                        }
                    }
                }
            }

            // Status / feedback banner
            Text {
                Layout.fillWidth: true
                visible: root.statusBanner !== ""
                text: root.statusBanner
                color: "#30d158"
                font.pixelSize: 10
                elide: Text.ElideRight
            }

            // Scrollable list of ALL added accounts and their gauges
            QQC2.ScrollView {
                id: accountsScroll
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                QQC2.ScrollBar.horizontal.policy: QQC2.ScrollBar.AlwaysOff

                ColumnLayout {
                    width: accountsScroll.availableWidth
                    spacing: 8

                    Repeater {
                        model: root.accounts
                        delegate: Components.AccountCard {
                            Layout.fillWidth: true
                            account: modelData
                            tick: root.tick
                            busy: root.actionBusy
                            onSwitchRequested: function(slot) {
                                root.runAction("switch " + slot + " --json", "Switched to Account #" + slot, true);
                            }
                            onToggleDisabledRequested: function(slot, currentlyDisabled) {
                                var verb = currentlyDisabled ? "enable" : "disable";
                                root.runAction(verb + " " + slot + " --json", "", true);
                            }
                            onRemoveRequested: function(slot) {
                                root.runAction("remove " + slot + " --json", "Removed Account #" + slot, true);
                            }
                            onOpenConsoleRequested: function(url) {
                                Qt.openUrlExternally(url);
                            }
                        }
                    }

                    Rectangle {
                        Layout.fillWidth: true
                        visible: root.accounts.length === 0
                        implicitHeight: 90
                        radius: 14
                        color: Qt.rgba(1, 1, 1, 0.04)
                        border.width: 1
                        border.color: Qt.rgba(1, 1, 1, 0.08)

                        ColumnLayout {
                            anchors.centerIn: parent
                            spacing: 6

                            Text {
                                Layout.alignment: Qt.AlignHCenter
                                text: "No OpenCode accounts added yet"
                                color: "#d1d1d6"
                                font.pixelSize: 12
                                font.weight: Font.Medium
                            }

                            Text {
                                Layout.alignment: Qt.AlignHCenter
                                text: "Click '+ Login' above to sign in to an account"
                                color: "#8e8e93"
                                font.pixelSize: 10
                            }
                        }
                    }
                }
            }

            // Footer
            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                Text {
                    Layout.fillWidth: true
                    text: root.updated > 0
                        ? ((root.stale ? "Offline · " : "") + "Updated " + Qt.formatTime(new Date(root.updated), "h:mm AP")
                           + " · Auto " + Math.round(root.threshold) + "%")
                        : "Loading usage…"
                    color: root.errorText !== "" ? "#ff9f0a" : "#8e8e93"
                    font.pixelSize: 9
                    elide: Text.ElideRight
                }

                PlasmaComponents3.ToolButton {
                    text: "Open Console"
                    visible: root.consoleURL !== ""
                    flat: true
                    font.pixelSize: 9
                    onClicked: Qt.openUrlExternally(root.consoleURL)
                }
            }
        }
    }
}
