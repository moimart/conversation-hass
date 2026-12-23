import QtQuick
import QtQuick.Layouts

// Pairing (like a phone: PAL shows a 6-digit code, type it here) and options.
FocusScope {
    id: p
    property var theme
    property var app
    property string status: ""
    property bool working: false
    implicitHeight: col.implicitHeight
    focus: true

    Component.onCompleted: {
        address.input.text = app.home;
        name.input.text = app.deviceName;
        if (!app.paired && !app.home)
            app.send({ op: "find" });
    }

    Connections {
        target: p.app
        function onFound(home) {
            if (home && !address.input.text)
                address.input.text = home;
        }
        function onResult(op, ok, msg) {
            if (op !== "pair" && op !== "pair_request" && op !== "unpair")
                return;
            p.working = false;
            p.status = ok ? msg : "That didn't work: " + msg;
            if (op === "pair" && ok)
                code.input.text = "";
        }
    }

    component Field: Rectangle {
        property alias input: ti
        property string hint: ""
        implicitHeight: 48
        radius: 12
        color: p.theme.surfaceContainerHighest
        border.width: ti.activeFocus ? 2 : 0
        border.color: p.theme.primary
        TextInput {
            id: ti
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            verticalAlignment: TextInput.AlignVCenter
            font.family: "GoogleSansFlex"
            font.pixelSize: 15
            color: p.theme.fgSurface
            clip: true
            Keys.onEscapePressed: p.app.mode = ""
            Text {
                anchors.verticalCenter: parent.verticalCenter
                visible: !ti.text
                text: hint
                font: ti.font
                color: p.theme.fgSurfaceVariant
                opacity: 0.7
            }
        }
    }

    component Label: Text {
        font.family: "GoogleSansFlex"
        font.pixelSize: 14
        color: p.theme.fgSurfaceVariant
    }

    ColumnLayout {
        id: col
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: 12

        RowLayout {
            spacing: 10
            Text {
                text: "hub"
                font.family: "Material Symbols Rounded"
                font.pixelSize: 26
                color: p.theme.primary
            }
            Text {
                text: "PAL on this computer"
                font.family: "GoogleSansFlex"
                font.pixelSize: 22
                color: p.theme.fgSurface
                Layout.fillWidth: true
            }
            MButton { theme: p.theme; kind: "text"; icon: "close"; onClicked: p.app.mode = "" }
        }

        // paired
        ColumnLayout {
            visible: p.app.paired
            spacing: 8
            Label { text: `Paired as ${p.app.deviceName}` }
            Label { text: `Home: ${p.app.home}` + (p.app.gateway ? `   ·   Away: ${p.app.gateway}` : "") }
            Label { text: p.app.connected ? "Connected to PAL" : "Not connected right now" }
            RowLayout {
                spacing: 8
                MButton {
                    theme: p.theme
                    kind: "tonal"
                    icon: p.app.speak ? "volume_up" : "volume_off"
                    text: p.app.speak ? "Says answers out loud" : "Answers are silent"
                    onClicked: p.app.send({ op: "speak", on: !p.app.speak })
                }
                MButton {
                    theme: p.theme
                    kind: "tonal"
                    icon: "open_in_new"
                    text: "Open the PAL window"
                    onClicked: p.app.openWindow()
                }
                MButton {
                    theme: p.theme
                    kind: "text"
                    icon: "link_off"
                    text: "Unpair"
                    onClicked: p.app.send({ op: "unpair" })
                }
            }
        }

        // not paired
        ColumnLayout {
            visible: !p.app.paired
            spacing: 10
            Label { text: "Pair this computer with PAL, like a phone." }
            Field { id: name; Layout.fillWidth: true; hint: "Name for this computer" }
            RowLayout {
                spacing: 8
                Field { id: address; Layout.fillWidth: true; hint: "PAL address, e.g. http://192.168.1.20:8765" }
                MButton { theme: p.theme; kind: "text"; icon: "search"; text: "Find"; onClicked: p.app.send({ op: "find" }) }
            }
            RowLayout {
                spacing: 8
                MButton {
                    theme: p.theme
                    kind: "tonal"
                    text: "Show a code on PAL"
                    enabled: address.input.text !== "" && !p.working
                    onClicked: { p.working = true; p.status = "Asking PAL…"; p.app.send({ op: "pair_request", home: address.input.text }); }
                }
                Field { id: code; Layout.preferredWidth: 140; hint: "6-digit code" }
                MButton {
                    theme: p.theme
                    text: "Pair"
                    busy: p.working
                    enabled: code.input.text.replace(/\D/g, "").length === 6 && address.input.text !== ""
                    onClicked: {
                        p.working = true;
                        p.status = "Pairing…";
                        p.app.send({ op: "pair", home: address.input.text, code: code.input.text, name: name.input.text });
                    }
                }
            }
        }

        Label {
            visible: p.status !== ""
            text: p.status
            wrapMode: Text.Wrap
            Layout.fillWidth: true
        }
        Label {
            text: "Shortcuts: bind the global shortcuts pal:note, pal:command and pal:window in Hyprland, or run\n`qs -c pal ipc call pal note|command|window|settings` from any keybind."
            font.pixelSize: 12
            opacity: 0.8
            wrapMode: Text.Wrap
            Layout.fillWidth: true
        }
    }
}
