import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

Panel {
    id: root
    required property QtObject bridge
    property bool followLatest: true
    Connections {
        target: root.bridge.activities
        function onModelReset() {
            root.followLatest = true
            Qt.callLater(logList.positionViewAtEnd)
        }
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 0
        RowLayout {
            Layout.fillWidth: true
            Layout.margins: 14
            spacing: 9
            Icon { name: "terminal"; color: Theme.accent }
            Text { text: "执行日志"; color: Theme.ink; font.pixelSize: 15; font.weight: Font.DemiBold }
            Item { Layout.fillWidth: true }
            ActionButton {
                objectName: "followLogsButton"
                text: root.followLatest ? "跟随最新" : "已停止跟随"
                quiet: true
                implicitHeight: 27
                font.pixelSize: 10
                onClicked: { root.followLatest = !root.followLatest; if (root.followLatest) logList.positionViewAtEnd() }
            }
        }
        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
        ListView {
            id: logList
            objectName: "activityList"
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: root.bridge.activities
            reuseItems: true
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar { }
            WheelHandler {
                target: null
                onWheel: wheel => {
                    const delta = wheel.pixelDelta.y || wheel.angleDelta.y / 120 * 56
                    logList.contentY = Math.max(logList.originY, Math.min(logList.originY + Math.max(0, logList.contentHeight - logList.height), logList.contentY - delta))
                    root.followLatest = false
                    wheel.accepted = true
                }
            }
            onMovementStarted: root.followLatest = false
            onCountChanged: if (root.followLatest) Qt.callLater(positionViewAtEnd)
            delegate: ItemDelegate {
                id: event
                required property int eventId
                required property string time
                required property string source
                required property string kind
                required property string summary
                required property string detail
                property bool expanded: false
                width: logList.width
                height: eventColumn.implicitHeight + 26
                hoverEnabled: true
                Accessible.name: time + " " + source + " " + summary + (expanded ? "，收起详情" : "，展开详情")
                ListView.onReused: expanded = false
                onClicked: expanded = !expanded
                leftPadding: 15
                rightPadding: 15
                topPadding: 13
                bottomPadding: 13
                contentItem: ColumnLayout {
                    id: eventColumn
                    spacing: 7
                    RowLayout {
                        spacing: 7
                        Rectangle {
                            width: 22; height: 22; radius: 6
                            color: event.kind === "error" ? Theme.dangerSoft : event.kind === "success" ? Theme.goodSoft : Theme.accentSoft
                            Icon { anchors.centerIn: parent; width: 13; height: 13; name: event.source === "Bot" ? "bot" : event.kind === "error" ? "alert" : event.kind === "success" ? "check" : "terminal"; color: event.kind === "error" ? Theme.danger : event.kind === "success" ? Theme.good : Theme.accent }
                        }
                        Text { text: event.source; color: Theme.ink; font.pixelSize: 11; font.weight: Font.DemiBold }
                        Item { Layout.fillWidth: true }
                        Text { text: event.time; color: Theme.secondary; font.pixelSize: 10 }
                        Icon { name: "chevron"; rotation: event.expanded ? 90 : 0; width: 11; height: 11; color: Theme.secondary }
                    }
                    Text { text: event.summary; color: Theme.ink; font.pixelSize: 12; wrapMode: Text.Wrap; Layout.fillWidth: true; lineHeight: 1.4 }
                    Rectangle {
                        visible: event.expanded
                        Layout.fillWidth: true
                        implicitHeight: detailText.implicitHeight + 20
                        color: "#edf2f8"
                        radius: 6
                        Text { id: detailText; anchors.fill: parent; anchors.margins: 10; text: event.detail; color: Theme.secondary; font.pixelSize: 11; font.family: "Consolas"; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText; lineHeight: 1.4 }
                    }
                }
                background: Rectangle {
                    color: event.down ? Theme.accentSoft : event.hovered ? "#f3f6fb" : "transparent"
                    border.width: event.activeFocus ? 2 : 0
                    border.color: Theme.accent
                    Rectangle { anchors.bottom: parent.bottom; anchors.left: parent.left; anchors.right: parent.right; anchors.margins: 15; height: 1; color: "#e6ecf4" }
                }
            }
        }
        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
        Text { text: "模拟事件  ·  点击展开调用与结果"; color: Theme.secondary; font.pixelSize: 10; Layout.margins: 14 }
    }
}
