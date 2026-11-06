import QtQuick
import QtQuick.Controls
import ".."

ComboBox {
    id: control
    implicitHeight: 32
    font.pixelSize: 12
    hoverEnabled: true
    leftPadding: 10
    rightPadding: 28
    contentItem: Text {
        text: control.displayText
        font: control.font
        color: Theme.ink
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }
    indicator: Icon {
        x: control.width - width - 10
        y: (control.height - height) / 2
        width: 11; height: 11
        name: "chevron"
        rotation: 90
        color: Theme.secondary
    }
    background: Rectangle {
        radius: 6
        color: control.down ? Theme.accentSoft : control.hovered ? "#f0f5fc" : "#f8fafd"
        border.color: control.activeFocus ? Theme.accent : Theme.border
        border.width: control.activeFocus ? 2 : 1
    }
}
