import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

ScrollView {
    id: root
    required property QtObject bridge
    clip: true
    contentWidth: availableWidth
    ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
    ColumnLayout {
        width: root.availableWidth
        spacing: 14
        Panel {
            Layout.fillWidth: true
            implicitHeight: runtimeColumn.implicitHeight + 32
            ColumnLayout {
                id: runtimeColumn
                anchors.fill: parent
                anchors.margins: 16
                spacing: 14
                RowLayout {
                    spacing: 8
                    Icon { name: "terminal"; color: Theme.accent }
                    Text { text: "Claude Code Runtime"; color: Theme.ink; font.pixelSize: 14; font.weight: Font.DemiBold }
                }
                Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
                RowLayout {
                    Rectangle { width: 7; height: 7; radius: 4; color: Theme.muted }
                    Text { text: "未连接 · 模拟运行时"; color: Theme.secondary; font.pixelSize: 12 }
                }
                GridLayout {
                    columns: 2
                    columnSpacing: 10
                    rowSpacing: 12
                    Text { text: "Session ID"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.sessionId; color: Theme.ink; font.pixelSize: 10; wrapMode: Text.WrapAnywhere; Layout.fillWidth: true; Layout.maximumWidth: 170 }
                    Text { text: "工作目录"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.workDirectory; color: Theme.ink; font.pixelSize: 11; wrapMode: Text.WrapAnywhere; Layout.fillWidth: true; Layout.maximumWidth: 170 }
                    Text { text: "执行模式"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: "Auto Mode · Demo"; color: Theme.ink; font.pixelSize: 11 }
                    Text { text: "运行时间"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.elapsedText; color: Theme.ink; font.pixelSize: 11 }
                    Text { text: "本轮 Token"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.tokensText; color: Theme.ink; font.pixelSize: 11 }
                    Text { text: "累计 Token"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.totalTokensText; color: Theme.ink; font.pixelSize: 11 }
                    Text { text: "成本估计"; color: Theme.secondary; font.pixelSize: 11 }
                    Text { text: root.bridge.costText + "（模拟）"; color: Theme.ink; font.pixelSize: 12; font.weight: Font.DemiBold }
                }
            }
        }
        ActionButton {
            objectName: "triggerApprovalButton"
            Layout.fillWidth: true
            text: "模拟一次审批请求"
            glyph: "plus"
            enabled: root.bridge.runState !== "ended" && !root.bridge.approvalPending
            onClicked: root.bridge.triggerApproval()
        }
        Panel {
            visible: root.bridge.approvalPending
            Layout.fillWidth: true
            implicitHeight: approvalColumn.implicitHeight + 30
            color: "#f5fffaf0"
            border.color: "#deceab"
            ColumnLayout {
                id: approvalColumn
                anchors.fill: parent
                anchors.margins: 15
                spacing: 11
                RowLayout {
                    Icon { name: "alert"; color: Theme.warning; width: 19; height: 19 }
                    Text { text: "工具使用审批"; color: Theme.ink; font.pixelSize: 14; font.weight: Font.DemiBold }
                    Item { Layout.fillWidth: true }
                    Text { text: "DEMO"; color: Theme.warning; font.pixelSize: 9 }
                }
                Text { text: root.bridge.approvalDescription; color: Theme.secondary; font.pixelSize: 12; wrapMode: Text.Wrap; Layout.fillWidth: true }
                Text { text: root.bridge.approvalTool; color: Theme.ink; font.pixelSize: 12; font.weight: Font.DemiBold }
                Rectangle {
                    Layout.fillWidth: true
                    implicitHeight: argumentText.implicitHeight + 18
                    color: "#edf1f8"; radius: 6
                    Text { id: argumentText; anchors.fill: parent; anchors.margins: 9; text: root.bridge.approvalArguments; font.family: "Consolas"; font.pixelSize: 11; color: Theme.ink; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText }
                }
                Text { text: "仅模拟审批，不执行命令。"; color: Theme.secondary; font.pixelSize: 10 }
                RowLayout {
                    spacing: 9
                    ActionButton { objectName: "allowApprovalButton"; Layout.fillWidth: true; text: "允许"; glyph: "check"; primary: true; onClicked: root.bridge.resolveApproval(true) }
                    ActionButton { objectName: "denyApprovalButton"; Layout.fillWidth: true; text: "拒绝"; glyph: "close"; danger: true; onClicked: root.bridge.resolveApproval(false) }
                }
            }
        }
        Panel {
            Layout.fillWidth: true
            implicitHeight: policyColumn.implicitHeight + 32
            ColumnLayout {
                id: policyColumn
                anchors.fill: parent
                anchors.margins: 16
                spacing: 13
                RowLayout {
                    Icon { name: "settings"; color: Theme.accent }
                    Text { text: "运行策略"; color: Theme.ink; font.pixelSize: 14; font.weight: Font.DemiBold }
                }
                Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
                GridLayout {
                    columns: 2
                    columnSpacing: 10
                    rowSpacing: 9
                    Text { text: "最大运行时长"; color: Theme.secondary; font.pixelSize: 12 }
                    PolicyCombo {
                        objectName: "maxHoursCombo"
                        Layout.fillWidth: true
                        model: [1, 2, 4, 8, 12, 24]
                        currentIndex: model.indexOf(root.bridge.maxHours)
                        displayText: currentValue + " 小时"
                        implicitHeight: 32
                        font.pixelSize: 12
                        Accessible.name: "最大运行时长"
                        onActivated: root.bridge.setPolicy(currentValue, root.bridge.retries, root.bridge.budget, root.bridge.autoFinish)
                    }
                    Text { text: "失败重试次数"; color: Theme.secondary; font.pixelSize: 12 }
                    PolicyCombo {
                        Layout.fillWidth: true
                        model: [0, 1, 2, 3, 5, 10]
                        currentIndex: model.indexOf(root.bridge.retries)
                        displayText: currentValue + " 次"
                        implicitHeight: 32
                        font.pixelSize: 12
                        Accessible.name: "失败重试次数"
                        onActivated: root.bridge.setPolicy(root.bridge.maxHours, currentValue, root.bridge.budget, root.bridge.autoFinish)
                    }
                    Text { text: "预算上限"; color: Theme.secondary; font.pixelSize: 12 }
                    PolicyCombo {
                        Layout.fillWidth: true
                        model: [1, 5, 10, 20, 50, 100]
                        currentIndex: model.indexOf(root.bridge.budget)
                        displayText: "$ " + currentValue + ".00"
                        implicitHeight: 32
                        font.pixelSize: 12
                        Accessible.name: "预算上限"
                        onActivated: root.bridge.setPolicy(root.bridge.maxHours, root.bridge.retries, currentValue, root.bridge.autoFinish)
                    }
                }
                CheckBox {
                    text: "目标完成后自动结束"
                    checked: root.bridge.autoFinish
                    font.pixelSize: 12
                    onClicked: root.bridge.setPolicy(root.bridge.maxHours, root.bridge.retries, root.bridge.budget, checked)
                }
                Text { text: "策略仅用于展示，尚未接入调度。"; color: Theme.secondary; font.pixelSize: 10; wrapMode: Text.Wrap; Layout.fillWidth: true }
            }
        }
        Text { text: "所有任务、用量和执行事件均为模拟数据。"; color: Theme.secondary; font.pixelSize: 10; wrapMode: Text.Wrap; Layout.fillWidth: true; Layout.leftMargin: 5; Layout.bottomMargin: 12 }
    }
}
