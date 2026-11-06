import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

Panel {
    id: root
    required property QtObject bridge
    signal editRequested()
    implicitHeight: Math.max(content.implicitHeight + 36, 188)
    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: 18
        spacing: 16
        RowLayout {
            spacing: 13
            Rectangle {
                width: 42; height: 42; radius: 10; color: Theme.accentSoft
                Icon { anchors.centerIn: parent; name: "goal"; color: Theme.accent; width: 26; height: 26 }
            }
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 6
                Text { text: "当前目标  /  CURRENT GOAL"; color: Theme.secondary; font.pixelSize: 10; font.letterSpacing: 1 }
                Text { text: root.bridge.goalTitle; color: Theme.ink; font.pixelSize: 21; font.weight: Font.DemiBold; wrapMode: Text.Wrap; Layout.fillWidth: true }
            }
            ActionButton { objectName: "editGoalButton"; text: "编辑"; glyph: "edit"; onClicked: root.editRequested() }
        }
        Text { text: root.bridge.goalDescription; color: Theme.secondary; font.pixelSize: 13; wrapMode: Text.Wrap; Layout.fillWidth: true; maximumLineCount: 3; elide: Text.ElideRight; lineHeight: 1.35 }
        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
        RowLayout {
            spacing: 12
            Rectangle {
                implicitWidth: stateRow.implicitWidth + 20; implicitHeight: 29; radius: 6
                color: root.bridge.runState === "running" ? Theme.goodSoft : Theme.subtle
                RowLayout {
                    id: stateRow
                    anchors.centerIn: parent
                    spacing: 5
                    Icon { name: root.bridge.runState === "running" ? "play" : root.bridge.runState === "paused" ? "pause" : "stop"; color: root.bridge.runState === "running" ? Theme.good : Theme.secondary; width: 14; height: 14 }
                    Text { text: root.bridge.runStateLabel; color: root.bridge.runState === "running" ? Theme.good : Theme.secondary; font.pixelSize: 12; font.weight: Font.DemiBold }
                }
            }
            Text { visible: root.width > 570; text: "已运行 " + root.bridge.elapsedText; color: Theme.secondary; font.pixelSize: 12 }
            Item { Layout.fillWidth: true }
            Text { text: root.bridge.completedCount + " / " + root.bridge.totalCount + " 已完成"; color: Theme.secondary; font.pixelSize: 12 }
            ProgressBar {
                id: progress
                Layout.preferredWidth: Math.max(60, Math.min(140, root.width * 0.18))
                value: root.bridge.progress
                Accessible.name: "目标完成进度"
                background: Rectangle { implicitHeight: 6; radius: 3; color: "#dce5f3" }
                contentItem: Item { implicitHeight: 6; Rectangle { width: progress.visualPosition * parent.width; height: parent.height; radius: 3; color: Theme.accent } }
            }
            Text { text: Math.round(root.bridge.progress * 100) + "%"; color: Theme.ink; font.pixelSize: 13; font.weight: Font.DemiBold }
        }
    }
}
