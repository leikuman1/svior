import QtQuick

Item {
    id: root
    property string name: "home"
    property color color: "#52647b"
    implicitWidth: 20
    implicitHeight: 20
    onNameChanged: drawing.requestPaint()
    onColorChanged: drawing.requestPaint()
    Canvas {
        id: drawing
        anchors.fill: parent
        onPaint: {
            let c = getContext("2d")
            c.reset()
            c.scale(width / 24, height / 24)
            c.strokeStyle = root.color
            c.fillStyle = root.color
            c.lineWidth = 1.65
            c.lineCap = "round"
            c.lineJoin = "round"
            function path(points, close) {
                c.beginPath(); c.moveTo(points[0][0], points[0][1])
                for (let i = 1; i < points.length; ++i) c.lineTo(points[i][0], points[i][1])
                if (close) c.closePath()
                c.stroke()
            }
            function circle(x, y, r) { c.beginPath(); c.arc(x,y,r,0,Math.PI*2); c.stroke() }
            switch (root.name) {
            case "home": path([[3,10],[12,3],[21,10]]); path([[5,9],[5,21],[10,21],[10,14],[14,14],[14,21],[19,21],[19,9]]); break
            case "goal": circle(12,12,9); circle(12,12,5); path([[12,12],[21,3]]); break
            case "clock": circle(12,12,9); path([[12,6],[12,12],[16,14]]); break
            case "settings": circle(12,12,8); circle(12,12,3); path([[12,1],[12,4]]); path([[12,20],[12,23]]); path([[1,12],[4,12]]); path([[20,12],[23,12]]); break
            case "bot": c.strokeRect(4,7,16,13); path([[12,3],[12,7]]); circle(12,3,1); path([[8,12],[8,14]]); path([[16,12],[16,14]]); path([[9,17],[15,17]]); break
            case "list": path([[8,5],[21,5]]); path([[8,12],[21,12]]); path([[8,19],[21,19]]); circle(3,5,0.5); circle(3,12,0.5); circle(3,19,0.5); break
            case "terminal": c.strokeRect(2,4,20,16); path([[6,9],[9,12],[6,15]]); path([[12,16],[17,16]]); break
            case "check": path([[5,12],[10,17],[20,6]]); break
            case "play": path([[8,5],[19,12],[8,19]],true); break
            case "pause": path([[8,5],[8,19]]); path([[16,5],[16,19]]); break
            case "stop": c.strokeRect(6,6,12,12); break
            case "send": path([[3,10],[21,3],[14,21],[11,13],[3,10]],true); path([[11,13],[21,3]]); break
            case "edit": path([[4,16],[16,4],[20,8],[8,20],[3,21],[4,16]],true); path([[14,6],[18,10]]); break
            case "plus": path([[12,5],[12,19]]); path([[5,12],[19,12]]); break
            case "close": path([[6,6],[18,18]]); path([[18,6],[6,18]]); break
            case "chevron": path([[8,5],[15,12],[8,19]]); break
            case "alert": path([[12,3],[22,21],[2,21]],true); path([[12,9],[12,14]]); circle(12,18,0.5); break
            case "refresh": c.beginPath(); c.arc(12,12,8,0.4,5.6); c.stroke(); path([[20,4],[20,9],[15,9]]); break
            case "book": path([[12,6],[8,4],[2,4],[2,19],[8,19],[12,21],[16,19],[22,19],[22,4],[16,4],[12,6],[12,21]]); break
            case "code": path([[8,6],[2,12],[8,18]]); path([[16,6],[22,12],[16,18]]); path([[14,3],[10,21]]); break
            case "layers": path([[12,3],[22,9],[12,15],[2,9]],true); path([[2,13],[12,19],[22,13]]); path([[2,17],[12,23],[22,17]]); break
            default: circle(12,12,8)
            }
        }
    }
}
