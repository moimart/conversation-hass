import QtQuick

// A Material 3 button: filled (primary), tonal, or text. `icon` is a Material
// Symbols name (the caelestia icon font).
Rectangle {
    id: b
    property var theme
    property string text: ""
    property string icon: ""
    property string kind: "filled"      // filled | tonal | text
    property bool busy: false
    signal clicked()

    readonly property color fg: kind === "filled" ? theme.fgPrimary : kind === "tonal" ? theme.fgSecondaryContainer : theme.primary
    implicitHeight: 40
    implicitWidth: row.implicitWidth + 32
    radius: height / 2
    opacity: enabled ? 1 : 0.38
    color: kind === "filled" ? theme.primary : kind === "tonal" ? theme.secondaryContainer : "transparent"

    Rectangle {                         // state layer
        anchors.fill: parent
        radius: parent.radius
        color: b.fg
        opacity: mouse.pressed ? 0.16 : mouse.containsMouse ? 0.08 : 0
    }
    Row {
        id: row
        anchors.centerIn: parent
        spacing: 8
        Text {
            visible: b.icon !== "" || b.busy
            text: b.busy ? "progress_activity" : b.icon
            font.family: "Material Symbols Rounded"
            font.pixelSize: 20
            color: b.fg
            anchors.verticalCenter: parent.verticalCenter
            RotationAnimation on rotation { running: b.busy; loops: Animation.Infinite; from: 0; to: 360; duration: 900 }
        }
        Text {
            visible: b.text !== ""
            text: b.text
            font.family: "GoogleSansFlex"
            font.pixelSize: 14
            font.weight: Font.Medium
            color: b.fg
            anchors.verticalCenter: parent.verticalCenter
        }
    }
    MouseArea {
        id: mouse
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: if (b.enabled && !b.busy) b.clicked()
    }
}
