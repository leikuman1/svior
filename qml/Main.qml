import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "components"

ApplicationWindow {
    id: window
    objectName: "mainWindow"
    width: 1440
    height: 900
    minimumWidth: 840
    minimumHeight: 640
    visible: true
    title: "Goal Bot · Demo"
    color: Theme.canvas
    font.family: appFont
    font.pixelSize: Theme.body
    property int page: 0
    property bool narrow: width < 1220
    property bool compact: width < 1020
    property bool showArtwork: true
    property var pageNames: ["工作台", "目标 Goals", "历史任务", "设置"]

    background: Item {
        Rectangle { anchors.fill: parent; color: Theme.canvas }
        Image { anchors.fill: parent; source: backgroundUrl; fillMode: Image.PreserveAspectCrop; asynchronous: true; sourceSize.width: 1920; opacity: window.showArtwork ? 0.8 : 0; visible: status === Image.Ready }
        Rectangle { anchors.fill: parent; color: "#5ceef3fa" }
    }

    Sidebar {
        id: sidebar
        anchors.left: parent.left
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        width: window.compact ? 76 : 212
        currentPage: window.page
        compact: window.compact
        onNavigate: page => window.page = page
        onQuickGoal: (title, description) => window.openEditor(title, description)
    }
    Rectangle { anchors.left: sidebar.right; anchors.top: parent.top; anchors.bottom: parent.bottom; width: 1; color: "#99d6e0ee" }

    Item {
        id: workspace
        anchors.left: sidebar.right
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.bottom: operationBar.top
        anchors.leftMargin: 22
        anchors.rightMargin: 22
        anchors.topMargin: 16
        anchors.bottomMargin: 14

        RowLayout {
            id: pageHeader
            anchors.top: parent.top
            anchors.left: parent.left
            anchors.right: parent.right
            height: 37
            spacing: 10
            Text { text: window.pageNames[window.page]; color: Theme.ink; font.pixelSize: 15; font.weight: Font.DemiBold }
            Rectangle {
                implicitWidth: demoLabel.implicitWidth + 15; height: 22; radius: 5; color: "#dfe9f8"; border.color: "#c7d7ee"
                Text { id: demoLabel; anchors.centerIn: parent; text: "DEMO"; color: Theme.accent; font.pixelSize: 9; font.weight: Font.Bold; font.letterSpacing: 1 }
            }
            Text { visible: !window.compact; text: "长期目标 · 持续推进"; color: Theme.secondary; font.pixelSize: 11 }
            Item { Layout.fillWidth: true }
            Text { visible: !window.compact; text: "本地原型 / 未连接 Claude Code"; color: Theme.secondary; font.pixelSize: 10 }
            ActionButton { visible: window.narrow; objectName: "openRuntimeButton"; text: demo.approvalPending ? "状态 · 1 待审批" : "运行状态"; glyph: "terminal"; implicitHeight: 30; onClicked: runtimeDrawer.open() }
        }

        RowLayout {
            anchors.top: pageHeader.bottom
            anchors.topMargin: 12
            anchors.bottom: parent.bottom
            anchors.left: parent.left
            anchors.right: parent.right
            spacing: 18

            StackLayout {
                id: pages
                Layout.fillWidth: true
                Layout.fillHeight: true
                currentIndex: window.page
                Flickable {
                    id: dashboard
                    objectName: "dashboardViewport"
                    property real availableWidth: width
                    clip: true
                    contentWidth: width
                    contentHeight: dashboardColumn.implicitHeight
                    boundsBehavior: Flickable.StopAtBounds
                    ScrollBar.vertical: ScrollBar { }
                    WheelHandler {
                        target: null
                        onWheel: wheel => {
                            const delta = wheel.pixelDelta.y || wheel.angleDelta.y / 120 * 56
                            dashboard.contentY = Math.max(0, Math.min(Math.max(0, dashboard.contentHeight - dashboard.height), dashboard.contentY - delta))
                            wheel.accepted = true
                        }
                    }
                    ColumnLayout {
                        id: dashboardColumn
                        width: dashboard.availableWidth
                        spacing: 14
                        GoalCard { id: goalCard; Layout.fillWidth: true; bridge: demo; onEditRequested: window.openEditor(demo.goalTitle, demo.goalDescription) }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: 4
                            columnSpacing: 10
                            Repeater {
                                model: [
                                    {label:"已完成", value:demo.completedCount, icon:"check", tint:Theme.goodSoft, ink:Theme.good},
                                    {label:"执行中", value:demo.runningCount, icon:"play", tint:Theme.accentSoft, ink:Theme.accent},
                                    {label:"待执行", value:demo.pendingCount, icon:"clock", tint:Theme.subtle, ink:Theme.secondary},
                                    {label:"需人工处理", value:demo.humanCount, icon:"alert", tint:Theme.warningSoft, ink:Theme.warning}
                                ]
                                delegate: Panel {
                                    required property var modelData
                                    Layout.fillWidth: true
                                    implicitHeight: 76
                                    RowLayout {
                                        anchors.fill: parent
                                        anchors.margins: 12
                                        spacing: 10
                                        Rectangle {
                                            visible: dashboard.availableWidth > 660
                                            width: 30; height: 30; radius: 8; color: modelData.tint
                                            Icon { anchors.centerIn: parent; width: 18; height: 18; name: modelData.icon; color: modelData.ink }
                                        }
                                        ColumnLayout {
                                            spacing: 3
                                            Text { text: modelData.value; color: Theme.ink; font.pixelSize: 23; font.weight: Font.DemiBold }
                                            Text { text: modelData.label; color: Theme.secondary; font.pixelSize: 10 }
                                        }
                                    }
                                }
                            }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: window.compact ? 1 : 2
                            rowSpacing: 14
                            columnSpacing: 14
                            TaskList {
                                Layout.fillWidth: true
                                Layout.preferredWidth: 340
                                Layout.preferredHeight: Math.max(350, dashboard.height - goalCard.implicitHeight - 104)
                                bridge: demo
                                onTaskOpened: taskDialog.open()
                            }
                            ActivityLog {
                                Layout.fillWidth: true
                                Layout.preferredWidth: 435
                                Layout.preferredHeight: Math.max(350, dashboard.height - goalCard.implicitHeight - 104)
                                bridge: demo
                            }
                        }
                    }
                }
                Item {
                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 16
                        GoalCard { Layout.fillWidth: true; bridge: demo; onEditRequested: window.openEditor(demo.goalTitle, demo.goalDescription) }
                        Panel {
                            Layout.fillWidth: true
                            implicitHeight: goalsColumn.implicitHeight + 40
                            ColumnLayout {
                                id: goalsColumn
                                anchors.fill: parent
                                anchors.margins: 20
                                spacing: 12
                                Text { text: "一个目标，一条清晰的前进路线。"; color: Theme.ink; font.pixelSize: 17; font.weight: Font.DemiBold; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                Text { text: "第一阶段演示单个长期目标。你可以编辑目标，或从左侧快捷入口选择一个目标模板。"; color: Theme.secondary; font.pixelSize: 13; wrapMode: Text.Wrap; Layout.fillWidth: true; lineHeight: 1.6 }
                                ActionButton { text: "返回工作台"; glyph: "home"; onClicked: window.page = 0 }
                            }
                        }
                        Item { Layout.fillHeight: true }
                    }
                }
                Panel {
                    ColumnLayout {
                        anchors.centerIn: parent
                        width: Math.min(parent.width - 64, 420)
                        spacing: 18
                        Icon { name: "clock"; width: 40; height: 40; color: Theme.accent; Layout.alignment: Qt.AlignHCenter }
                        Text { text: "历史，会从第一个目标开始。"; color: Theme.ink; font.pixelSize: 18; font.weight: Font.DemiBold; wrapMode: Text.Wrap; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter }
                        Text { text: "当前为无持久化的桌面原型。结束演示目标后，状态会保留到本次窗口关闭；历史记录将在后续阶段接入。"; color: Theme.secondary; font.pixelSize: 13; wrapMode: Text.Wrap; Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter; lineHeight: 1.6 }
                        ActionButton { text: "查看当前目标"; Layout.alignment: Qt.AlignHCenter; onClicked: window.page = 0 }
                    }
                }
                ScrollView {
                    id: settingsView
                    contentWidth: availableWidth
                    clip: true
                    Panel {
                        width: settingsView.availableWidth
                        implicitHeight: settingsColumn.implicitHeight + 44
                        ColumnLayout {
                            id: settingsColumn
                            anchors.fill: parent
                            anchors.margins: 22
                            spacing: 18
                            Text { text: "原型设置"; color: Theme.ink; font.pixelSize: 20; font.weight: Font.DemiBold }
                            Text { text: "GOAL BOT  /  PHASE 01"; color: Theme.secondary; font.pixelSize: 10; font.letterSpacing: 1 }
                            Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }
                            CheckBox { text: "显示水彩背景"; checked: window.showArtwork; onClicked: window.showArtwork = checked }
                            Text { text: "界面使用即时状态反馈，不播放装饰性动画。运行策略可在右侧状态栏中调整，所有设置仅保留在本次运行中。"; color: Theme.secondary; wrapMode: Text.Wrap; Layout.fillWidth: true; lineHeight: 1.6 }
                            Text { text: "演示数据"; color: Theme.ink; font.pixelSize: 15; font.weight: Font.DemiBold }
                            Text { text: "重置将恢复示例目标、任务、日志与运行策略。此操作只影响本地 Demo。"; color: Theme.secondary; wrapMode: Text.Wrap; Layout.fillWidth: true; lineHeight: 1.6 }
                            ActionButton { objectName: "resetDemoButton"; text: "重置演示"; glyph: "refresh"; onClicked: { demo.resetDemo(); window.page = 0 } }
                            Text { text: "PySide6 · Qt Quick / QML\n未接入 Agent SDK、真实工具执行或任务调度。"; color: Theme.secondary; font.pixelSize: 11; lineHeight: 1.8; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        }
                    }
                }
            }
            RuntimePanel {
                id: runtime
                visible: !window.narrow
                Layout.preferredWidth: 292
                Layout.minimumWidth: 292
                Layout.fillHeight: true
                bridge: demo
            }
        }
    }

    Panel {
        id: operationBar
        anchors.left: sidebar.right
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.leftMargin: 22
        anchors.rightMargin: 22
        anchors.bottomMargin: 18
        height: window.compact ? 102 : 72
        GridLayout {
            anchors.fill: parent
            anchors.margins: 14
            columns: window.compact ? 1 : 2
            columnSpacing: 18
            rowSpacing: 8
            RowLayout {
                spacing: 8
                ActionButton { objectName: "pauseButton"; text: "暂停"; glyph: "pause"; enabled: demo.runState === "running"; onClicked: demo.pause() }
                ActionButton { objectName: "resumeButton"; text: "继续"; glyph: "play"; enabled: demo.runState === "paused"; onClicked: demo.resume() }
                ActionButton { objectName: "endGoalButton"; text: "结束目标"; glyph: "stop"; danger: true; enabled: demo.runState !== "ended"; onClicked: endDialog.open() }
                Item { Layout.fillWidth: window.compact }
                Text { visible: window.compact; text: "模拟运行"; color: Theme.secondary; font.pixelSize: 10 }
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                TextField {
                    id: instruction
                    objectName: "instructionInput"
                    Layout.fillWidth: true
                    implicitHeight: 38
                    placeholderText: demo.runState === "ended" ? "目标已结束，可在设置中重置演示" : "向 Bot 提供补充指令、修改目标或反馈…"
                    maximumLength: 2000
                    enabled: demo.runState !== "ended"
                    selectByMouse: true
                    Accessible.name: "向 Bot 发送补充指令"
                    onAccepted: window.submitInstruction()
                    color: Theme.ink
                    background: Rectangle { radius: 7; color: "#aaffffff"; border.color: instruction.activeFocus ? Theme.accent : Theme.border; border.width: instruction.activeFocus ? 2 : 1 }
                }
                ActionButton { objectName: "sendInstructionButton"; glyph: "send"; text: "发送"; primary: true; enabled: instruction.enabled && instruction.text.trim().length > 0; onClicked: window.submitInstruction() }
            }
        }
    }

    Drawer {
        id: runtimeDrawer
        enter: Transition { }
        exit: Transition { }
        edge: Qt.RightEdge
        width: 330
        height: window.height
        background: Rectangle { color: Theme.canvas }
        RuntimePanel { anchors.fill: parent; anchors.margins: 16; bridge: demo }
    }
    Dialog {
        id: taskDialog
        objectName: "taskDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(window.width - 64, 560)
        modal: true
        title: "任务详情 · Demo"
        padding: 20
        background: Panel { color: "#fbfdff" }
        standardButtons: Dialog.Close
        ColumnLayout {
            width: parent.width
            spacing: 14
            Text { text: demo.selectedTask.title || ""; font.pixelSize: 20; font.weight: Font.DemiBold; color: Theme.ink; wrapMode: Text.Wrap; Layout.fillWidth: true }
            Text { text: (demo.selectedTask.statusLabel || "") + "  ·  " + (demo.selectedTask.duration || ""); color: Theme.statusColor(demo.selectedTask.status); font.pixelSize: 12 }
            Text { text: demo.selectedTask.description || ""; color: Theme.secondary; wrapMode: Text.Wrap; Layout.fillWidth: true; lineHeight: 1.5 }
            Rectangle { height: 1; color: Theme.border; Layout.fillWidth: true }
            Text { text: demo.selectedTask.detail || ""; color: Theme.ink; wrapMode: Text.Wrap; textFormat: Text.PlainText; Layout.fillWidth: true; lineHeight: 1.6 }
        }
    }
    Dialog {
        id: editDialog
        objectName: "editGoalDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(window.width - 64, 570)
        modal: true
        title: "编辑目标 · Demo"
        padding: 20
        background: Panel { color: "#fbfdff" }
        ColumnLayout {
            width: parent.width
            spacing: 12
            Label { text: "目标标题"; color: Theme.ink }
            TextField { id: goalTitleInput; objectName: "goalTitleInput"; Layout.fillWidth: true; maximumLength: 120; selectByMouse: true; Accessible.name: "目标标题" }
            Label { text: "目标描述"; color: Theme.ink }
            ScrollView {
                Layout.fillWidth: true
                Layout.preferredHeight: 112
                TextArea { id: goalDescriptionInput; objectName: "goalDescriptionInput"; wrapMode: TextEdit.Wrap; selectByMouse: true; Accessible.name: "目标描述" }
            }
            Text { text: "修改只更新演示目标，不会触发真实任务。描述最多 1000 字。"; color: Theme.secondary; font.pixelSize: 11; wrapMode: Text.Wrap; Layout.fillWidth: true }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                spacing: 9
                ActionButton { text: "取消"; onClicked: editDialog.close() }
                ActionButton { objectName: "saveGoalButton"; text: "保存目标"; primary: true; enabled: goalTitleInput.text.trim().length > 0 && goalDescriptionInput.text.length <= 1000; onClicked: { if (demo.updateGoal(goalTitleInput.text, goalDescriptionInput.text)) editDialog.close() } }
            }
        }
    }
    Dialog {
        id: endDialog
        objectName: "endGoalDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(window.width - 64, 430)
        modal: true
        title: "结束当前演示目标？"
        padding: 20
        background: Panel { color: "#fbfdff" }
        ColumnLayout {
            width: parent.width
            spacing: 16
            Label { text: "结束后会停止模拟计时，并关闭待处理审批。你可以在设置中重置演示。"; wrapMode: Text.Wrap; color: Theme.secondary; Layout.fillWidth: true }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                spacing: 9
                ActionButton { text: "取消"; onClicked: endDialog.close() }
                ActionButton { objectName: "confirmEndGoalButton"; text: "结束目标"; danger: true; onClicked: { demo.endGoal(); endDialog.close() } }
            }
        }
    }
    Rectangle {
        visible: demo.toast.length > 0
        anchors.horizontalCenter: operationBar.horizontalCenter
        anchors.bottom: operationBar.top
        anchors.bottomMargin: 12
        width: Math.min(toastText.implicitWidth + 36, workspace.width)
        height: toastText.implicitHeight + 24
        radius: 9
        color: Theme.ink
        z: 10
        Text { id: toastText; anchors.centerIn: parent; width: Math.min(implicitWidth, workspace.width - 36); text: demo.toast; color: "white"; font.pixelSize: 12; wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter }
    }
    function openEditor(title, description) {
        goalTitleInput.text = title
        goalDescriptionInput.text = description
        editDialog.open()
        goalTitleInput.forceActiveFocus()
    }
    function submitInstruction() {
        if (demo.sendInstruction(instruction.text)) instruction.clear()
    }
}
