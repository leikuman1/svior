pragma Singleton
import QtQuick

QtObject {
    readonly property color canvas: "#edf3fa"
    readonly property color surface: "#edffffff"
    readonly property color subtle: "#eaf0f8"
    readonly property color border: "#d6e0ee"
    readonly property color ink: "#23364e"
    readonly property color secondary: "#52647b"
    readonly property color muted: "#64748b"
    readonly property color accent: "#3c649d"
    readonly property color accentSoft: "#e2ebfa"
    readonly property color good: "#28634b"
    readonly property color goodSoft: "#e6f2eb"
    readonly property color warning: "#805817"
    readonly property color warningSoft: "#fcf5e5"
    readonly property color danger: "#a34232"
    readonly property color dangerSoft: "#faeee8"
    readonly property int radius: 12
    readonly property int smallRadius: 7
    readonly property int space: 16
    readonly property int body: 13
    readonly property int small: 11
    readonly property int heading: 16

    function statusColor(status) {
        if (status === "completed") return good
        if (status === "failed") return danger
        if (status === "running") return accent
        return muted
    }
    function statusIcon(status) {
        if (status === "completed") return "check"
        if (status === "failed") return "alert"
        if (status === "running") return "play"
        return "clock"
    }
}
