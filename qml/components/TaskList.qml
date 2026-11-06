import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

Panel {
    id: root
    required property QtObject bridge
    signal taskOpened()
    ColumnLayout {
        anchors.fill: parent
        spacing: 0
        RowLayout {
            Layout.fillWidth: true
            Layout.margins: 16
            spacing: 9
            Icon { name: "list"; color: Theme.accent }
            Text { text: "任务计划"; color: Theme.ink; font.pixelSize: 15; font.weight: Font.DemiBold }
            Text { text: root.bridge.totalCount.toString().padStart(2,"0"); color: Theme.secondary; font.pixelSize: 11 }
            Item { Layout.fillWidth: true }
            Text { text: "TASK BOARD"; color: Theme.secondary; font.pixelSize: 9; font.letterSpacing: 0.7 }
        }
        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
        ListView {
            id: taskList
            objectName: "taskList"
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: root.bridge.tasks
            reuseItems: true
            boundsBehavior: Flickable.StopAtBounds
            function revealCurrentTask() {
                forceLayout()
                positionViewAtIndex(4, ListView.Center)
            }
            onHeightChanged: Qt.callLater(revealCurrentTask)
            onCountChanged: Qt.callLater(revealCurrentTask)
            Component.onCompleted: Qt.callLater(revealCurrentTask)
            ScrollBar.vertical: ScrollBar { }
            WheelHandler {
                target: null
                onWheel: wheel => {
                    const delta = wheel.pixelDelta.y || wheel.angleDelta.y / 120 * 56
                    taskList.contentY = Math.max(taskList.originY, Math.min(taskList.originY + Math.max(0, taskList.contentHeight - taskList.height), taskList.contentY - delta))
                    wheel.accepted = true
                }
            }
            delegate: ItemDelegate {
                id: task
                required property int index
                required property int taskId
                required property string title
                required property string description
                required property string status
                required property string statusLabel
                required property string duration
                width: taskList.width
                height: 56
                hoverEnabled: true
                Accessible.name: title + "，" + statusLabel
                contentItem: RowLayout {
                    spacing: 11
                    Rectangle {
                        width: 25; height: 25; radius: 13
                        color: task.status === "completed" ? Theme.goodSoft : task.status === "running" ? Theme.accentSoft : "transparent"
                        border.width: task.status === "pending" ? 1 : 0
                        border.color: Theme.border
                        Icon { anchors.centerIn: parent; width: 16; height: 16; name: Theme.statusIcon(task.status); color: Theme.statusColor(task.status) }
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 5
                        Text { text: task.title; color: task.status === "running" ? Theme.accent : Theme.ink; font.pixelSize: 13; font.weight: task.status === "running" ? Font.DemiBold : Font.Normal; elide: Text.ElideRight; Layout.fillWidth: true }
                        Text { text: task.statusLabel + "  ·  " + task.duration; color: Theme.secondary; font.pixelSize: 10 }
                    }
                    Icon { name: "chevron"; width: 13; height: 13; color: task.hovered ? Theme.accent : Theme.muted }
                }
                leftPadding: 16
                rightPadding: 14
                topPadding: 0
                bottomPadding: 0
                background: Rectangle {
                    color: task.down ? "#d9e5f5" : task.status === "running" ? "#edf2fc" : task.hovered ? "#f2f6fb" : "transparent"
                    border.width: task.activeFocus ? 2 : 0
                    border.color: Theme.accent
                    Rectangle { width: 3; height: parent.height - 18; y: 9; radius: 1; color: Theme.accent; visible: task.status === "running" }
                    Rectangle { anchors.bottom: parent.bottom; anchors.left: parent.left; anchors.right: parent.right; anchors.leftMargin: 52; height: 1; color: "#e6ecf4" }
                }
                onClicked: { root.bridge.selectTask(index); root.taskOpened() }
            }
        }
        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
        Text { text: "点击任务查看详情  ·  模拟计划"; color: Theme.secondary; font.pixelSize: 10; Layout.margins: 14 }
    }
}
