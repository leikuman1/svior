import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

Button {
    id: control
    property string glyph: ""
    property bool primary: false
    property bool danger: false
    property bool quiet: false
    implicitHeight: 36
    implicitWidth: Math.max(36, contents.implicitWidth + 24)
    padding: 10
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    Accessible.name: text
    opacity: enabled ? 1 : 0.42
    contentItem: RowLayout {
        id: contents
        spacing: 7
        Icon {
            visible: control.glyph !== ""
            name: control.glyph
            color: control.primary ? "white" : (control.danger ? Theme.danger : Theme.accent)
            implicitWidth: 17
            implicitHeight: 17
        }
        Text {
            visible: control.text !== ""
            text: control.text
            font: control.font
            color: control.primary ? "white" : (control.danger ? Theme.danger : Theme.ink)
            horizontalAlignment: Text.AlignHCenter
            Layout.fillWidth: true
        }
    }
    background: Rectangle {
        radius: Theme.smallRadius
        color: control.primary ? (control.down ? "#2f507f" : control.hovered ? "#345b91" : Theme.accent)
             : control.down ? Theme.accentSoft : control.hovered ? "#eef3fa" : control.quiet ? "transparent" : "#bfffffff"
        border.color: control.activeFocus ? Theme.accent : control.quiet ? "transparent" : Theme.border
        border.width: control.activeFocus ? 2 : 1
    }
}
