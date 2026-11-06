import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

Item {
    id: root
    property int currentPage: 0
    property bool compact: false
    signal navigate(int page)
    signal quickGoal(string title, string description)
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: root.compact ? 10 : 16
        spacing: 8
        RowLayout {
            Layout.topMargin: 6
            Layout.bottomMargin: 25
            Layout.alignment: root.compact ? Qt.AlignHCenter : Qt.AlignLeft
            spacing: 10
            Rectangle {
                width: 34; height: 34; radius: 9; color: Theme.accent
                Icon { anchors.centerIn: parent; name: "bot"; color: "white"; width: 22; height: 22 }
            }
            Text { visible: !root.compact; text: "Goal Bot"; color: Theme.ink; font.pixelSize: 21; font.weight: Font.DemiBold }
        }
        Repeater {
            model: [ {label:"工作台", icon:"home"}, {label:"目标 Goals", icon:"goal"}, {label:"历史任务", icon:"clock"}, {label:"设置", icon:"settings"} ]
            delegate: Button {
                id: nav
                required property int index
                required property var modelData
                objectName: "nav" + index
                Layout.fillWidth: true
                implicitHeight: 45
                hoverEnabled: true
                text: modelData.label
                Accessible.name: text
                ToolTip.visible: hovered && root.compact
                ToolTip.text: text
                contentItem: RowLayout {
                    spacing: 12
                    Icon { name: nav.modelData.icon; color: root.currentPage === nav.index ? Theme.accent : Theme.secondary; Layout.alignment: Qt.AlignHCenter }
                    Text { visible: !root.compact; text: nav.text; color: root.currentPage === nav.index ? Theme.accent : Theme.ink; font.pixelSize: 14; font.weight: root.currentPage === nav.index ? Font.DemiBold : Font.Normal; Layout.fillWidth: true }
                }
                background: Rectangle { radius: 8; color: nav.down ? "#cddcf1" : root.currentPage === nav.index ? "#dbe6f7" : nav.hovered ? "#caffffff" : "transparent"; border.width: nav.activeFocus ? 2 : 0; border.color: Theme.accent }
                onClicked: root.navigate(index)
            }
        }
        Rectangle { visible: !root.compact; Layout.fillWidth: true; Layout.topMargin: 14; Layout.bottomMargin: 10; height: 1; color: Theme.border }
        Text { visible: !root.compact; text: "快捷目标"; color: Theme.secondary; font.pixelSize: 11; font.weight: Font.DemiBold; Layout.leftMargin: 10; Layout.bottomMargin: 4 }
        Repeater {
            model: [{label:"开发新功能",icon:"code",desc:"梳理需求、实现功能并补充测试。"},{label:"修复 Bug",icon:"settings",desc:"复现问题、分析原因并验证修复。"},{label:"运行测试并修复",icon:"check",desc:"检查测试配置，修复失败项并重新验证。"},{label:"阅读并总结项目",icon:"book",desc:"理解项目结构，整理架构与使用说明。"}]
            delegate: ActionButton {
                required property var modelData
                visible: !root.compact
                Layout.fillWidth: true
                text: modelData.label
                glyph: modelData.icon
                implicitHeight: 38
                onClicked: root.quickGoal(modelData.label, modelData.desc)
            }
        }
        Item { Layout.fillHeight: true }
        Text { visible: !root.compact; text: "让每一个目标，\n都有安静前行的力量。"; color: Theme.secondary; font.pixelSize: 12; lineHeight: 1.7; Layout.leftMargin: 9; Layout.bottomMargin: 14 }
        Text { text: root.compact ? "DEMO" : "GOAL BOT  /  PHASE 01"; color: Theme.secondary; font.pixelSize: 9; font.letterSpacing: 1; Layout.alignment: root.compact ? Qt.AlignHCenter : Qt.AlignLeft }
    }
}
