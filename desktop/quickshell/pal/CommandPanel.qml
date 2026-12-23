import QtQuick
import QtQuick.Layouts

// Tell PAL something. PAL's answer (and any picture it shows) lands here, and
// this panel comes forward with the keyboard; PAL also says it out loud.
// A ringing alarm shows on top with Stop / Snooze.
FocusScope {
    id: p
    property var theme
    property var app
    implicitHeight: col.implicitHeight
    focus: true

    ColumnLayout {
        id: col
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: 14

        Rectangle {                      // a ringing alarm
            visible: p.app.alarm !== null
            Layout.fillWidth: true
            implicitHeight: alarmCol.implicitHeight + 32
            radius: 20
            color: p.theme.primaryContainer
            ColumnLayout {
                id: alarmCol
                anchors.centerIn: parent
                spacing: 8
                Text {
                    Layout.alignment: Qt.AlignHCenter
                    text: p.app.alarm ? p.app.alarm.time : ""
                    font.family: "GoogleSansFlex"
                    font.pixelSize: 48
                    font.weight: Font.Light
                    color: p.theme.fgPrimaryContainer
                }
                Text {
                    Layout.alignment: Qt.AlignHCenter
                    text: p.app.alarm ? (p.app.alarm.label || "Alarm") : ""
                    font.family: "GoogleSansFlex"
                    font.pixelSize: 16
                    color: p.theme.fgPrimaryContainer
                }
                RowLayout {
                    Layout.alignment: Qt.AlignHCenter
                    spacing: 10
                    MButton {
                        theme: p.theme
                        kind: "tonal"
                        icon: "snooze"
                        text: `Snooze ${p.app.alarm?.snooze_min || 9} min`
                        onClicked: { p.app.send({ op: "alarm_stop", alarm_id: p.app.alarm.alarm_id, action: "snooze" }); p.app.alarm = null; }
                    }
                    MButton {
                        theme: p.theme
                        icon: "alarm_off"
                        text: "Stop"
                        onClicked: { p.app.send({ op: "alarm_stop", alarm_id: p.app.alarm.alarm_id, action: "stop" }); p.app.alarm = null; }
                    }
                }
            }
        }

        ListView {
            id: list
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(contentHeight, 380)
            visible: p.app.lines.length > 0 || p.app.busy
            clip: true
            spacing: 10
            model: p.app.lines
            onCountChanged: Qt.callLater(() => list.positionViewAtEnd())
            footer: Item {
                width: list.width
                height: p.app.busy ? 36 : 0
                Text {
                    visible: p.app.busy
                    anchors.verticalCenter: parent.verticalCenter
                    text: "PAL is thinking…"
                    font.family: "GoogleSansFlex"
                    font.pixelSize: 14
                    color: p.theme.fgSurfaceVariant
                }
            }
            delegate: Item {
                required property var modelData
                width: list.width
                height: bubble.height
                Rectangle {
                    id: bubble
                    readonly property bool mine: modelData.who === "me"
                    anchors.right: mine ? parent.right : undefined
                    width: Math.min(list.width * 0.82, Math.max(txt.implicitWidth, pic.visible ? pic.width : 0) + 28)
                    height: inner.implicitHeight + 20
                    radius: 18
                    color: mine ? p.theme.primaryContainer : p.theme.surfaceContainerHighest
                    Column {
                        id: inner
                        x: 14
                        y: 10
                        spacing: 8
                        Image {
                            id: pic
                            visible: modelData.image !== ""
                            source: modelData.image
                            width: Math.min(list.width * 0.82 - 28, 420)
                            fillMode: Image.PreserveAspectFit
                            asynchronous: true
                        }
                        TextEdit {
                            id: txt
                            visible: modelData.text !== ""
                            text: modelData.text
                            readOnly: true
                            selectByMouse: true
                            wrapMode: Text.Wrap
                            width: Math.min(implicitWidth, list.width * 0.82 - 28)
                            font.family: "GoogleSansFlex"
                            font.pixelSize: 15
                            color: modelData.who === "note" ? p.theme.err
                                 : bubble.mine ? p.theme.fgPrimaryContainer : p.theme.fgSurface
                        }
                    }
                }
            }
        }

        Rectangle {
            Layout.fillWidth: true
            implicitHeight: 56
            radius: 28
            color: p.theme.surfaceContainerHighest
            border.width: input.activeFocus ? 2 : 0
            border.color: p.theme.primary
            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 18
                anchors.rightMargin: 8
                spacing: 10
                Text {
                    text: "auto_awesome"
                    font.family: "Material Symbols Rounded"
                    font.pixelSize: 22
                    color: p.theme.primary
                }
                TextInput {
                    id: input
                    Layout.fillWidth: true
                    focus: true
                    font.family: "GoogleSansFlex"
                    font.pixelSize: 17
                    color: p.theme.fgSurface
                    selectionColor: p.theme.primary
                    selectedTextColor: p.theme.fgPrimary
                    clip: true
                    Component.onCompleted: forceActiveFocus()
                    onAccepted: { p.app.ask(text); text = ""; }
                    Keys.onEscapePressed: p.app.mode = ""
                    Text {
                        visible: !input.text
                        text: "Tell PAL…"
                        font: input.font
                        color: p.theme.fgSurfaceVariant
                        opacity: 0.7
                    }
                }
                MButton {
                    theme: p.theme
                    kind: "text"
                    icon: "open_in_new"
                    implicitWidth: 40
                    onClicked: p.app.openWindow()
                }
                Text {
                    visible: !p.app.connected
                    text: "cloud_off"
                    font.family: "Material Symbols Rounded"
                    font.pixelSize: 20
                    color: p.theme.fgSurfaceVariant
                }
                MButton {
                    theme: p.theme
                    icon: "arrow_upward"
                    implicitWidth: 40
                    enabled: input.text.trim() !== ""
                    onClicked: { p.app.ask(input.text); input.text = ""; }
                }
            }
        }
    }
}
