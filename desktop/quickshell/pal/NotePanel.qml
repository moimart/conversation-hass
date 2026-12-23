import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io

// Add to PAL's bucket list: type or paste text; Ctrl+V of a picture or of files
// copied in the file manager attaches them; drop files on it; or "Attach".
// Ctrl+Enter adds it, Esc closes.
FocusScope {
    id: p
    property var theme
    property var app
    property var files: []              // [{path, name, image}]
    property bool sending: false
    property string message: ""
    property bool failed: false
    readonly property string pasteDir: (Quickshell.env("TMPDIR") || "/tmp") + "/pal-paste"
    implicitHeight: col.implicitHeight
    focus: true

    function addPaths(paths) {
        const add = [];
        for (let raw of paths) {
            let path = String(raw).trim();
            if (!path || path.startsWith("#"))
                continue;
            if (path.startsWith("file://"))
                path = decodeURIComponent(path.slice(7));
            if (files.some(f => f.path === path))
                continue;
            const name = path.split("/").pop();
            add.push({ path, name, image: /\.(png|jpe?g|gif|webp|heic|bmp)$/i.test(name) });
        }
        files = files.concat(add);
    }

    function submit() {
        if (sending || (!editor.text.trim() && files.length === 0))
            return;
        sending = true;
        failed = false;
        message = files.length ? `Adding and uploading ${files.length}…` : "Adding…";
        app.send({ op: "bucket", text: editor.text, files: files.map(f => f.path) });
    }

    Connections {
        target: p.app
        function onResult(op, ok, msg) {
            if (op !== "bucket")
                return;
            p.sending = false;
            p.failed = !ok;
            p.message = msg || (ok ? "Added." : "That didn't work.");
            if (ok) {
                editor.text = "";
                p.files = [];
                closeLater.start();
            }
        }
    }
    Timer {
        id: closeLater
        interval: 900
        onTriggered: p.app.mode = ""
    }

    // Ctrl+V: what's on the clipboard decides (files > picture > text)
    Process {
        id: clipTypes
        command: ["wl-paste", "--list-types"]
        property string types: ""
        stdout: StdioCollector { onStreamFinished: clipTypes.types = text }
        onExited: {
            const t = types.split("\n");
            if (t.includes("text/uri-list")) {
                clipFiles.running = true;
            } else {
                const img = t.find(x => x.startsWith("image/png")) || t.find(x => x.startsWith("image/"));
                if (img) {
                    const ext = img.split("/")[1].split(";")[0].replace("jpeg", "jpg");
                    clipImage.target = `${p.pasteDir}/Pasted ${Qt.formatDateTime(new Date(), "yyyy-MM-dd hh.mm.ss")}.${ext}`;
                    clipImage.command = ["sh", "-c", 'mkdir -p "$(dirname "$2")" && wl-paste --type "$1" > "$2"', "sh", img, clipImage.target];
                    clipImage.running = true;
                } else {
                    editor.paste();
                }
            }
        }
    }
    Process {
        id: clipFiles
        command: ["wl-paste", "--type", "text/uri-list"]
        stdout: StdioCollector { onStreamFinished: p.addPaths(text.split("\n")) }
    }
    Process {
        id: clipImage
        property string target: ""
        onExited: code => { if (code === 0) p.addPaths([target]); }
    }
    Process {
        id: picker
        command: ["zenity", "--file-selection", "--multiple", "--separator=\n", "--title=Attach to the bucket list"]
        stdout: StdioCollector { onStreamFinished: p.addPaths(text.split("\n")) }
    }

    DropArea {
        id: drop
        anchors.fill: parent
        onDropped: d => { if (d.hasUrls) p.addPaths(d.urls); }
    }

    ColumnLayout {
        id: col
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: 14

        RowLayout {
            spacing: 10
            Text {
                text: "checklist"
                font.family: "Material Symbols Rounded"
                font.pixelSize: 26
                color: p.theme.primary
            }
            Text {
                text: "Add to the bucket list"
                font.family: "GoogleSansFlex"
                font.pixelSize: 22
                color: p.theme.fgSurface
                Layout.fillWidth: true
            }
            Text {
                text: "Paste or drop pictures and files"
                font.family: "GoogleSansFlex"
                font.pixelSize: 12
                color: p.theme.fgSurfaceVariant
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 150
            radius: 16
            color: p.theme.surfaceContainerHighest
            border.width: drop.containsDrag || editor.activeFocus ? 2 : 0
            border.color: p.theme.primary

            Flickable {
                id: flick
                anchors.fill: parent
                anchors.margins: 14
                contentHeight: editor.implicitHeight
                clip: true
                boundsBehavior: Flickable.StopAtBounds

                TextEdit {
                    id: editor
                    width: flick.width
                    focus: true
                    wrapMode: TextEdit.Wrap
                    font.family: "GoogleSansFlex"
                    font.pixelSize: 16
                    color: p.theme.fgSurface
                    selectionColor: p.theme.primary
                    selectedTextColor: p.theme.fgPrimary
                    selectByMouse: true
                    Component.onCompleted: forceActiveFocus()
                    onCursorRectangleChanged: {
                        if (cursorRectangle.y + cursorRectangle.height > flick.contentY + flick.height)
                            flick.contentY = cursorRectangle.y + cursorRectangle.height - flick.height;
                    }
                    Keys.onPressed: e => {
                        if (e.key === Qt.Key_V && (e.modifiers & Qt.ControlModifier)) {
                            clipTypes.running = true;
                            e.accepted = true;
                        } else if ((e.key === Qt.Key_Return || e.key === Qt.Key_Enter) && (e.modifiers & Qt.ControlModifier)) {
                            p.submit();
                            e.accepted = true;
                        } else if (e.key === Qt.Key_Escape) {
                            p.app.mode = "";
                            e.accepted = true;
                        }
                    }
                    Text {
                        visible: !editor.text && !editor.preeditText
                        text: "What do you want to do, see or not forget?"
                        font: editor.font
                        color: p.theme.fgSurfaceVariant
                        opacity: 0.7
                    }
                }
            }
        }

        Flow {
            Layout.fillWidth: true
            spacing: 8
            visible: p.files.length > 0
            Repeater {
                model: p.files
                Rectangle {
                    required property var modelData
                    required property int index
                    height: 44
                    width: chip.implicitWidth + 16
                    radius: 12
                    color: p.theme.secondaryContainer
                    Row {
                        id: chip
                        anchors.verticalCenter: parent.verticalCenter
                        x: 6
                        spacing: 8
                        Image {
                            visible: modelData.image
                            source: modelData.image ? "file://" + modelData.path : ""
                            width: 32; height: 32
                            fillMode: Image.PreserveAspectCrop
                            sourceSize.width: 64
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Text {
                            visible: !modelData.image
                            text: "description"
                            font.family: "Material Symbols Rounded"
                            font.pixelSize: 22
                            color: p.theme.fgSecondaryContainer
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Text {
                            text: modelData.name
                            elide: Text.ElideMiddle
                            width: Math.min(implicitWidth, 180)
                            font.family: "GoogleSansFlex"
                            font.pixelSize: 13
                            color: p.theme.fgSecondaryContainer
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Text {
                            text: "close"
                            font.family: "Material Symbols Rounded"
                            font.pixelSize: 18
                            color: p.theme.fgSecondaryContainer
                            anchors.verticalCenter: parent.verticalCenter
                            MouseArea {
                                anchors.fill: parent
                                anchors.margins: -6
                                cursorShape: Qt.PointingHandCursor
                                onClicked: p.files = p.files.filter((_, i) => i !== index)
                            }
                        }
                    }
                }
            }
        }

        RowLayout {
            spacing: 8
            MButton {
                theme: p.theme
                kind: "text"
                icon: "attach_file"
                text: "Attach"
                onClicked: picker.running = true
            }
            Text {
                text: p.message
                visible: p.message !== ""
                elide: Text.ElideRight
                Layout.fillWidth: true
                font.family: "GoogleSansFlex"
                font.pixelSize: 13
                color: p.failed ? p.theme.err : p.theme.fgSurfaceVariant
            }
            Item { Layout.fillWidth: p.message === "" }
            MButton {
                theme: p.theme
                kind: "text"
                text: "Cancel"
                onClicked: p.app.mode = ""
            }
            MButton {
                theme: p.theme
                icon: "add"
                text: "Add"
                busy: p.sending
                enabled: editor.text.trim() !== "" || p.files.length > 0
                onClicked: p.submit()
            }
        }
    }
}
