import QtQuick

// Paint at a fixed design resolution so hover scaling never resamples a small icon.
Item {
    id: artwork
    required property string glyph
    readonly property bool supported: ["launcher", "apps", "windows", "desktops", "top-menus",
        "Files", "Notes", "Settings", "Terminal", "trash", "full"].includes(glyph)
    visible: supported
    Accessible.ignored: true
    Canvas {
        anchors.centerIn: parent
        // Pad the texture for the shadow without changing the artwork or hit box.
        width: 200
        height: width
        scale: artwork.width / 160
        readonly property string glyph: artwork.glyph
        onGlyphChanged: requestPaint()
        onPaint: {
            const p = getContext("2d")
            p.reset()
            p.translate(20, 20)
            p.scale(2.5, 2.5)
            p.lineJoin = "round"
            p.lineCap = "round"
            function gradient(a, b, top = 2, bottom = 62) {
                const g = p.createLinearGradient(0, top, 0, bottom)
                g.addColorStop(0, a)
                g.addColorStop(1, b)
                return g
            }
            function rect(x, y, w, h, r, fill, edge = "", weight = 1) {
                p.beginPath()
                p.roundedRect(x, y, w, h, r, r)
                p.fillStyle = fill
                p.fill()
                if (edge) {
                    p.lineWidth = weight
                    p.strokeStyle = edge
                    p.stroke()
                }
            }
            function dot(x, y, r, fill) {
                p.beginPath()
                p.arc(x, y, r, 0, Math.PI * 2)
                p.fillStyle = fill
                p.fill()
            }
            function line(a, b, c, d, color, weight) {
                p.beginPath()
                p.moveTo(a, b)
                p.lineTo(c, d)
                p.strokeStyle = color
                p.lineWidth = weight
                p.stroke()
            }
            // Continuous corners flatten gradually into the straight edges.
            function outline() {
                p.beginPath()
                p.moveTo(32, 2)
                for (let i = 0; i < 4; ++i) {
                    p.lineTo(39, 2)
                    p.bezierCurveTo(56, 2, 62, 8, 62, 25)
                    p.lineTo(62, 32)
                    p.translate(32, 32)
                    p.rotate(Math.PI / 2)
                    p.translate(-32, -32)
                }
                p.closePath()
            }
            function tile(a, b) {
                p.save()
                p.translate(0, 1.5)
                p.shadowColor = "#66041124"
                p.shadowOffsetY = 4
                p.shadowBlur = 10
                outline()
                p.fillStyle = "#65061123"
                p.fill()
                p.restore()
                outline()
                p.fillStyle = gradient(a, b)
                p.fill()
                p.save()
                p.clip()
                const glow = p.createRadialGradient(23, -16, 0, 23, -16, 60)
                glow.addColorStop(0, "#75ffffff")
                glow.addColorStop(1, "#00ffffff")
                p.fillStyle = glow
                p.fillRect(0, 0, 64, 64)
                p.restore()
            }
            switch (glyph) {
            case "launcher":
                tile("#ffffff", "#d3ddec")
                const colors = ["#ff6555", "#fca80a", "#53c947", "#32c8fa", "#2681fb", "#6c61eb",
                    "#f93d79", "#875ee5", "#16bfb2"]
                for (let i=0; i<9; ++i) {
                    const x=12+14*(i%3), y=12+14*Math.floor(i/3)
                    rect(x,y,12,12,3.6,colors[i])
                    rect(x+1,y+1,10,5,2.5,gradient("#58ffffff","transparent",y,y+6))
                }
                break
            case "apps":
                tile("#6863fa", "#3013b3")
                for (let i=0; i<3; ++i) {
                    const x=10+10*i, y=24-6*i
                    rect(x,y+2,24,28,6,"#3008257b")
                    rect(x,y,24,28,6,gradient(["#68edfc","#bc98ff","#fff3ff"][i],
                        ["#00acff","#7642ff","#ffa0f5"][i],y,y+28),"#aeffffff")
                }
                break
            case "windows":
                tile("#546b84", "#18202b")
                rect(9,12,46,36,4,"#0b1627","#aacbe0")
                rect(12,15,40,30,2,gradient("#23bff5","#1151c1"))
                rect(16,18,23,14,2,"#e7f7ff")
                rect(28,26,20,15,2,"#ff9c42","#ffedbc")
                line(27,52,37,52,"#d7e7f7",4)
                break
            case "desktops":
                tile("#78d8f8", "#025add")
                p.save()
                outline()
                p.clip()
                dot(46,18,8,"#fff1ae")
                for (let i=0; i<3; ++i) {
                    p.beginPath()
                    p.moveTo(-2,26+12*i)
                    p.bezierCurveTo(27,12+14*i,34,61-8*i,68,21+10*i)
                    p.lineTo(68,66)
                    p.lineTo(-2,66)
                    p.fillStyle=["#acef99","#28c1a7","#066594"][i]
                    p.fill()
                }
                p.restore()
                break
            case "top-menus":
                tile("#ffae53", "#ff3d33")
                rect(11,12,42,40,8,"#fffaf6")
                for(let i=0; i<3; ++i) {
                    dot(19,22+10*i,2.3,"#ff6b33")
                    line(26,22+10*i,44,22+10*i,"#db7757",2.8)
                }
                break
            case "Files":
                tile("#75dcff","#0088ff")
                p.beginPath()
                p.moveTo(37,2)
                p.lineTo(39,2)
                p.bezierCurveTo(56,2,62,8,62,25)
                p.lineTo(62,39)
                p.bezierCurveTo(62,56,56,62,39,62)
                p.lineTo(38,62)
                p.quadraticCurveTo(33,49,35,36)
                p.lineTo(26,36)
                p.quadraticCurveTo(28,18,37,2)
                p.fillStyle=gradient("#fbffff","#bbdeff")
                p.fill()
                line(18,19,18,25,"#052c56",3)
                line(46,19,46,25,"#052c56",3)
                p.beginPath()
                p.moveTo(13,40)
                p.quadraticCurveTo(30,55,51,40)
                p.strokeStyle="#052c56"
                p.lineWidth=2.7
                p.stroke()
                break
            case "Notes":
                tile("#ffffff","#e6e7e9")
                p.save()
                outline()
                p.clip()
                rect(2,2,60,19,0,gradient("#ffe980","#ffbd00",2,21))
                rect(2,21,60,7,0,"white")
                for(let i=0; i<3; ++i) line(3,29+10*i,61,29+10*i,"#bbbfc1",0.9)
                p.restore()
                break
            case "Terminal":
                tile("#50555d","#121318")
                rect(5,5,54,54,12,gradient("#30343d","#08080b"),"#76818d")
                line(15,18,25,27,"white",3.6)
                line(15,36,25,27,"white",3.6)
                line(30,37,44,37,"#f2f6ff",3)
                break
            case "Settings":
                tile("#edf1f5","#8b929e")
                dot(32,32,25,"#677585")
                dot(32,32,23,"#242a34")
                p.save()
                p.translate(32,32)
                for(let i=0; i<30; ++i) {
                    line(0,15,0,22,"#cdd2db",1.5)
                    p.rotate(Math.PI/15)
                }
                for(let i=0; i<3; ++i) {
                    line(0,3,0,19,"#eff1f4",4)
                    p.rotate(Math.PI*2/3)
                }
                p.restore()
                dot(32,32,13,"#747b84")
                dot(32,32,12,gradient("#fff","#adb8c3",20,44))
                dot(32,32,8,"#343b46")
                break
            case "trash":
            case "full":
                p.beginPath()
                p.moveTo(8,10)
                p.lineTo(56,10)
                p.lineTo(51,55)
                p.bezierCurveTo(50,63,14,63,13,55)
                p.closePath()
                const metal = p.createLinearGradient(8,0,56,0)
                ;["#a3adba","#f6fafb","#c4ccd3","#f0f7ff","#8f9ca9"].forEach((c,i)=>metal.addColorStop(i/4,c))
                p.fillStyle=metal
                p.fill()
                for(let i=0; i<7; ++i) line(14+i*6,21,18+i*4.7,53,"#38445468",1.8)
                rect(8,5,48,12,6,"#fbfdff")
                rect(10,7,44,8,4,"#83909d")
                if (glyph === "full") {
                    rect(16,2,21,11,2,"#ffffff")
                    rect(34,5,14,9,2,"#c6dcfb")
                }
                break
            }
            if (glyph !== "trash" && glyph !== "full") {
                outline()
                const rim = gradient("#baffffff", "#62ffffff")
                rim.addColorStop(0.46, "#28ffffff")
                p.strokeStyle = rim
                p.lineWidth = 1.2
                p.stroke()
            }
        }
    }
}
