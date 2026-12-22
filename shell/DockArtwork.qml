import QtQuick

// Size the backing image from layout only. Hover transforms reuse it.
Item {
    id: artwork
    required property string glyph
    property bool dark: false
    property int monogramVariant: 0
    property color monogramColor: "transparent"
    readonly property bool supported: ["monogram", "launcher", "apps", "windows", "desktops", "top-menus",
        "Files", "Notes", "Settings", "Terminal", "trash", "full"].includes(glyph)
    // The default strip can be mapped before Canvas uploads its first texture.
    // Use the same 2x artwork, including the shadow margin, synchronously.
    // Select fine details from the resting physical size, independent of hover.
    property bool usePrerendered: true
    readonly property bool defaultSize: width === (glyph === "trash" || glyph === "full" ? 53 : 48)
    property real samplesPerPixel: 2
    readonly property real physicalSize: width * Screen.devicePixelRatio
    readonly property bool compactTerminal: glyph === "Terminal" && width >= 20 && width < 40
    readonly property bool compactGrid: glyph === "launcher" && physicalSize < 40
    readonly property int gearTeeth: physicalSize < 36 ? 12 : physicalSize < 46 ? 16 : 20
    readonly property int textureSize: {
        if (glyph === "trash" || glyph === "full") return 53
        if (compactGrid) return 32
        if (compactTerminal) return 36
        if (glyph === "Settings" && gearTeeth < 20)
            return gearTeeth === 12 ? 32 : physicalSize < 40 ? 36 : 44
        return 48
    }
    // Fixed-size grid icons at 2x display the bundled texture pixel-for-pixel.
    // Magnifying Dock icons still need the extra Canvas resolution.
    property bool fixedSizeTile: false
    readonly property bool exactTexture: (defaultSize && Screen.devicePixelRatio === 1 && samplesPerPixel === 2)
        || (fixedSizeTile && defaultSize && Screen.devicePixelRatio === 2)
        || compactTerminal || (glyph === "launcher" && width < 40) || (glyph === "Settings" && width < 46)
    readonly property bool ready: !supported || monogram.status === Loader.Ready || tileImage.status === Image.Ready || raster.paintedOnce
    visible: supported
    Accessible.ignored: true
    Loader {
        id: monogram
        anchors.fill: parent
        active: artwork.glyph === "monogram"
        sourceComponent: MonogramTile {
            base: artwork.monogramColor
            variant: artwork.monogramVariant
        }
    }
    Image {
        id: tileImage
        // Avoid rounding odd-width fitted tiles half a pixel off the gear axis.
        // Other textures must match the pixel-aligned Canvas they replace.
        readonly property bool fitted: artwork.compactTerminal || artwork.glyph === "Settings" || artwork.glyph === "launcher"
        x: fitted ? (parent.width - width) / 2 : Math.round((parent.width - width) / 2)
        y: fitted ? (parent.height - height) / 2 : Math.round((parent.height - height) / 2)
        // Match the texture's native geometry, including the rounded Trash margin.
        readonly property string variant: artwork.compactGrid || artwork.compactTerminal ? "-compact"
            : artwork.glyph === "Settings" && artwork.textureSize < 48 ? "-" + artwork.textureSize : ""
        width: 2 * Math.ceil(artwork.textureSize * 1.25)
        height: width
        scale: artwork.width / (2 * artwork.textureSize)
        readonly property bool alternate: artwork.dark && ["launcher", "Files", "Notes", "Settings", "Terminal"].includes(artwork.glyph)
        source: artwork.usePrerendered && artwork.supported && artwork.glyph !== "monogram"
            && (artwork.exactTexture || !raster.paintedOnce)
            ? "../ui/icons/dock-" + artwork.glyph.toLowerCase() + variant
                + (alternate ? "-dark" : "") + ".png" : ""
        asynchronous: false
    }
    Canvas {
        id: raster
        visible: !monogram.active && (!artwork.exactTexture || tileImage.status !== Image.Ready)
        onVisibleChanged: if (visible) requestPaint()
        property bool paintedOnce: false
        onPainted: paintedOnce = true
        antialiasing: true
        smooth: true
        anchors.centerIn: parent
        // Cover the full hover scale without repainting during motion. Round the
        // shadow margins symmetrically to keep the tile centered on the grid.
        readonly property real rasterScale: artwork.samplesPerPixel
            * Math.max(1, Math.round(artwork.width)) / 64
        width: artwork.exactTexture && tileImage.status === Image.Ready ? 0 : 2 * Math.ceil(40 * rasterScale)
        onRasterScaleChanged: requestPaint()
        height: width
        scale: artwork.width / (64 * rasterScale)
        readonly property bool dark: artwork.dark
        onDarkChanged: requestPaint()
        readonly property string glyph: artwork.glyph
        onGlyphChanged: requestPaint()
        onPaint: {
            const p = getContext("2d")
            p.reset()
            p.scale(rasterScale, rasterScale)
            const margin = width / (2 * rasterScale) - 32
            p.translate(margin, margin)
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
            function tile(a, b, darkTop = a, darkBottom = b) {
                p.save()
                p.translate(0, 1.5)
                p.shadowColor = "#66041124"
                p.shadowOffsetY = 1.6 * rasterScale
                p.shadowBlur = 4 * rasterScale
                outline()
                p.fillStyle = "#65061123"
                p.fill()
                p.restore()
                outline()
                p.fillStyle = dark ? gradient(darkTop, darkBottom) : gradient(a, b)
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
            case "launcher": {
                tile("#ffffff", "#bac7dc", "#303648", "#080c17")
                const colors = [["#ff8767","#ed253c"], ["#ffcf40","#ff8304"], ["#80eb69","#16ae55"],
                    ["#38dcff","#087ae9"], ["#539fff","#244de5"], ["#9398ff","#5343cf"],
                    ["#ff84b1","#ee2166"], ["#cf8cff","#7632db"], ["#32e7cb","#009498"]]
                for (let i=0; i<9; ++i) {
                    const x=10+15*(i%3), y=10+15*Math.floor(i/3)
                    rect(x,y+1,14,14,4.3,"#47102a52")
                    rect(x,y,14,14,4.3,gradient(colors[i][0],colors[i][1],y,y+14),"#caffffff",0.9)
                }
                // At compact sizes each cell is just six pixels across.
                if (artwork.compactGrid) break
                const ink = "#f5ffffff"
                // Play, notes and messages.
                p.beginPath()
                p.moveTo(15,13); p.lineTo(21,17); p.lineTo(15,21)
                p.closePath()
                p.fillStyle = ink
                p.fill()
                line(29,15,35,15,ink,1.8)
                line(29,19,33,19,ink,1.8)
                rect(43,13.5,8,6,3,ink)
                line(45,19,44.5,20,ink,1.6)
                // Mail, clock and a compact command prompt.
                rect(13,29,8,6,1.5,ink)
                line(13,29,17,32,"#218ced",1.2)
                line(17,32,21,29,"#218ced",1.2)
                dot(32,32,4.5,ink)
                line(32,29,32,32,"#1949ad",1.4)
                line(32,32,34,33,"#1949ad",1.4)
                line(44,29,47,32,ink,1.8)
                line(47,32,44,35,ink,1.8)
                line(48,35,50,35,ink,1.6)
                // Music, camera and a checkmark.
                dot(16,49,2.3,ink)
                line(17.5,49,17.5,44,ink,1.6)
                line(17.5,44,20,43.5,ink,1.8)
                rect(27.5,44,9,6.5,2,ink)
                dot(32,47,2,"#9544df")
                line(44,47,46,49,ink,2)
                line(46,49,50,44,ink,2)
                break
            }
            case "apps":
                tile("#836bff", "#24118e")
                // Fan the application cards around the same lower edge.
                for (const [x,y,angle,top,bottom] of [
                        [20,34,-0.32,"#83ffff","#006fff"],
                        [32,29,0,"#ffb0fa","#a722ed"],
                        [43,34,0.32,"#ffffff","#bdcfff"]]) {
                    p.save()
                    p.translate(x,y)
                    p.rotate(angle)
                    // The next card casts its shadow onto the preceding one.
                    p.save()
                    p.shadowColor = "#aa160454"
                    p.shadowOffsetX = -1.5 * rasterScale
                    p.shadowOffsetY = 2 * rasterScale
                    p.shadowBlur = 3 * rasterScale
                    rect(-12,-15,24,32,6,"#93110862")
                    p.restore()
                    rect(-12,-16,24,32,6,gradient(top,bottom,-16,16),"#caffffff")
                    p.clip()
                    p.beginPath()
                    p.moveTo(-13,-17)
                    p.lineTo(13,-17)
                    p.lineTo(13,-8)
                    p.bezierCurveTo(7,-1,-5,-4,-13,5)
                    p.closePath()
                    p.fillStyle = gradient("#08ffffff","#76ffffff",-16,4)
                    p.fill()
                    line(-6,14.5,6,14.5,"#82ffffff",1)
                    p.restore()
                }
                // Use the same curved rays as the system menu mark.
                p.save()
                p.translate(43,34)
                p.rotate(0.32)
                const mark = gradient("#c954ff","#4025db",-9,9)
                p.beginPath()
                p.moveTo(0,-9)
                for (let i=0; i<4; ++i) {
                    p.bezierCurveTo(1.5,-3.25,3.25,-1.5,9,0)
                    p.rotate(Math.PI/2)
                }
                p.strokeStyle = "#adffffff"
                p.lineWidth = 1.6
                p.stroke()
                p.fillStyle = mark
                p.fill()
                p.restore()
                break
            case "windows":
                tile("#43c8ff", "#172dbc")
                // Three miniature windows. Keep broad silhouettes at small sizes
                // and reuse the Dock raster when the pointer magnifies the tile.
                for (const [x,y,w,h,top,bottom,foreground] of [
                        [8,11,33,21,"#ffffff","#d3eaff"],
                        [8,35,17,17,"#ac69fa","#4810aa"],
                        [28,25,28,28,"#ffe27d","#ff5420",true]]) {
                    if (foreground) {
                        // Cast the landscape window's shadow over the Files pane.
                        p.save()
                        p.shadowColor = "#85132972"
                        p.shadowOffsetX = -1.5 * rasterScale
                        p.shadowOffsetY = 2 * rasterScale
                        p.shadowBlur = 3 * rasterScale
                        rect(x,y,w,h,4,"#391349")
                        p.restore()
                    }
                    rect(x-1,y+2,w+2,h+1,5,"#40201976")
                    rect(x,y+1,w,h,4,"#80201e81")
                    rect(x,y,w,h,4,gradient(top,bottom,y,y+h),"#f5ffffff",1.3)
                    rect(x+1,y+1,w-2,5,2,"#eaffffff")
                    for (let n=0; n<3; ++n)
                        dot(x+4+3.5*n,y+3.5,1.25,["#ff564c","#ffb318","#20bd4a"][n])
                }
                // Files sidebar, two document rows and a bright landscape.
                rect(9,17,7,14,2,gradient("#54bdff","#1971ea",17,31))
                line(20,21,32,21,"#6798d9",2)
                line(20,26,25,26,"#94b6e8",2)
                // A continuous chevron survives downsampling better than two
                // separate strokes. Leave the smallest fitted tiles uncluttered.
                if (artwork.width >= 36) {
                    p.save()
                    p.beginPath()
                    p.moveTo(12,43)
                    p.lineTo(15,46)
                    p.lineTo(12,49)
                    p.lineWidth = 1.9
                    p.strokeStyle = "#ffffff"
                    p.stroke()
                    line(17.5,49,21,49,"#ffffff",1.9)
                    p.restore()
                }
                dot(47,38,4,"#fffae3")
                p.beginPath()
                p.moveTo(29,47)
                p.bezierCurveTo(37,35,40,49,55,42)
                p.lineTo(55,49)
                p.quadraticCurveTo(55,52,52,52)
                p.lineTo(32,52)
                p.quadraticCurveTo(29,52,29,49)
                p.fillStyle = gradient("#ff6636","#db145b",42,52)
                p.fill()
                break
            case "desktops":
                // Echo the coastal wallpaper. Keep the bright horizon and
                // foreground headland distinct even in the narrow Dock.
                tile("#145dec", "#ffceb0")
                p.save()
                outline()
                p.clip()
                const sky = gradient("#225cff", "#ffce95", 2, 32)
                sky.addColorStop(0.46, "#709cfe")
                sky.addColorStop(0.78, "#ffaba5")
                p.fillStyle = sky
                p.fillRect(0,0,64,33)
                const sun = p.createRadialGradient(42,22,4,42,22,21)
                sun.addColorStop(0,"#ffffda67")
                sun.addColorStop(1,"#00ff936e")
                dot(42,22,21,sun)
                dot(42,22,6,gradient("#ffffff","#fff6bf",16,28))
                const water = gradient("#ffdfba","#144bc4",32,62)
                water.addColorStop(0.26,"#60d2f9")
                water.addColorStop(0.52,"#128ff2")
                p.fillStyle = water
                p.fillRect(0,32,64,32)
                const reflection = p.createRadialGradient(42,32,1,42,32,14)
                reflection.addColorStop(0,"#fffff5a8")
                reflection.addColorStop(1,"#00ffab97")
                dot(42,32,14,reflection)
                for (const [y, x, w] of [[32,36,12],[35,38,7],[38,40,5],[41,39,3]])
                    line(x,y,x+w,y,"#bffffcea",1.2)
                // Overlap the shorelines to keep a clear silhouette at 1x.
                p.beginPath()
                p.moveTo(0,20)
                p.bezierCurveTo(18,17,22,29,37,32)
                p.lineTo(0,32)
                p.fillStyle = gradient("#765fc0","#455ca8",18,32)
                p.fill()
                p.beginPath()
                p.moveTo(64,26)
                p.bezierCurveTo(55,26,53,31,47,33)
                p.lineTo(64,34)
                p.fillStyle = "#645ea8"
                p.fill()
                p.beginPath()
                p.moveTo(0,27)
                p.bezierCurveTo(12,27,18,36,29,39)
                p.lineTo(0,42)
                p.fillStyle = gradient("#219ba9","#144692",27,41)
                p.fill()
                p.beginPath()
                p.moveTo(64,38)
                p.bezierCurveTo(47,40,55,47,29,50)
                p.bezierCurveTo(17,52,15,58,4,60)
                p.lineTo(0,64)
                p.lineTo(64,64)
                p.fillStyle = gradient("#4affbf","#064d7b",38,61)
                p.fill()
                p.restore()
                break
            case "top-menus":
                tile("#ffae37", "#e7174c")
                // A single frosted menu keeps the selected row readable at small sizes.
                rect(10,15,44,40,10,"#298c1032")
                rect(11,14,42,39,9,"#558c1032")
                rect(11,12,42,39,9,gradient("#ffffff","#ffd5cb",12,51),"#f0ffffff",1.2)
                line(19,20,38,20,"#da4a28",3.6)
                line(19,43,28,43,"#ce3041",3.6)
                rect(7,26,50,14,7,"#558f1630")
                rect(7,24,50,14,7,gradient("#ff9642","#f52a39",24,38),"#fff5ef",1.3)
                line(17,31,31,31,"#ffffff",3.6)
                p.save()
                // Keep the pointer clear of the tile rim at rest and at full zoom.
                p.translate(35,30)
                p.rotate(-0.25)
                p.beginPath()
                p.moveTo(0,0)
                p.lineTo(0,18)
                p.lineTo(5,14)
                p.lineTo(8,22)
                p.lineTo(13,20)
                p.lineTo(10,12)
                p.lineTo(17,12)
                p.closePath()
                p.save()
                p.shadowColor = "#700e1325"
                p.shadowBlur = Math.round(2 * rasterScale)
                p.shadowOffsetY = 1.5 * rasterScale
                p.lineWidth = 2.8
                p.strokeStyle = "#ffffff"
                p.stroke()
                p.restore()
                p.fillStyle = gradient("#434655","#10121c",0,19)
                p.fill()
                p.restore()
                break
            case "Files":
                tile("#ffffff", "#e3edfa", "#29364b", "#060b14")
                // Float the blue profile above a continuous porcelain base.
                p.save()
                p.beginPath()
                p.moveTo(36, 6)
                p.bezierCurveTo(53, 6, 58, 10, 58, 25)
                p.lineTo(58, 39)
                p.bezierCurveTo(58, 53, 53, 58, 40, 58)
                p.quadraticCurveTo(37, 58, 36, 55)
                p.quadraticCurveTo(33, 46, 34, 36)
                p.lineTo(27, 36)
                p.quadraticCurveTo(24, 36, 25, 33)
                p.quadraticCurveTo(27, 19, 33, 8)
                p.quadraticCurveTo(34, 6, 36, 6)
                p.closePath()
                const profile = gradient("#4cdcff", dark ? "#004ccc" : "#0070f5", 6, 58)
                profile.addColorStop(0.48, "#00baff")
                p.fillStyle = profile
                p.shadowColor = "#66326cac"
                p.shadowBlur = Math.round(2.8 * rasterScale)
                p.shadowOffsetY = 1.6 * rasterScale
                p.fill()
                p.restore()
                // Keep the reflected light inside the profile so the nose
                // retains a crisp silhouette against the porcelain.
                p.save()
                p.clip()
                const profileReflection = p.createLinearGradient(28, 14, 57, 29)
                profileReflection.addColorStop(0, "#59ffffff")
                profileReflection.addColorStop(0.28, "#00ffffff")
                profileReflection.addColorStop(0.82, "#000041bc")
                profileReflection.addColorStop(1, "#490041bc")
                p.fillStyle = profileReflection
                p.fillRect(24, 6, 35, 53)
                const profileLip = gradient("#f5ffffff", "#9b82e5ff", 6, 58)
                profileLip.addColorStop(0.48, "#40ffffff")
                profileLip.addColorStop(0.64, "#a3eaffff")
                profileLip.addColorStop(0.78, "#28003da8")
                p.strokeStyle = profileLip
                p.lineWidth = 2.4
                p.stroke()
                p.restore()
                line(18, 19, 18, 25, dark ? "#f4fbff" : "#14243a", 3.4)
                line(45, 19, 45, 25, "#07244a", 3.4)
                p.beginPath()
                p.moveTo(13, 40)
                p.bezierCurveTo(22, 50, 40, 50, 50, 40)
                p.strokeStyle = dark ? "#ffffff" : "#0a213d"
                p.lineWidth = 3
                p.stroke()
                break
            case "Notes":
                tile("#ffffff","#e6e7e9", "#414655","#11151e")
                p.save()
                outline()
                p.clip()
                // Offset sheets share the tile contour, including its curved corners.
                for (const y of [-2,-4]) {
                    p.save()
                    p.translate(0,y)
                    outline()
                    p.fillStyle = dark ? gradient("#353b47","#11141c") : gradient("#ffffff","#fafafa")
                    p.fill()
                    p.strokeStyle = dark ? "#646972" : "#acafb6"
                    p.lineWidth = 1
                    p.stroke()
                    p.restore()
                }
                const binding = gradient("#fff18a","#ffae00",2,21)
                binding.addColorStop(0.55,"#ffd127")
                rect(2,2,60,19,0,binding)
                rect(2,21,60,5,0,dark ? gradient("#090c12","#242933",21,26) : gradient("#c4bca8","#ffffff",21,26))
                const paperPixels = Math.max(1, artwork.physicalSize)
                const stitches = paperPixels < 34 ? 7 : 12
                const step = 60 / stitches
                for (let i = 0; i < stitches; ++i) {
                    const x = 2 + (i + 0.3) * step
                    line(x,16,x+0.4*step,16,"#a6bd7100",1.6)
                    line(x,17,x+0.4*step,17,"#fff9dc",1.3)
                }
                // Keep the fine rules off pixel boundaries on small tiles.
                const unit = 64 / paperPixels
                const ruleWidth = paperPixels < 40 && Screen.devicePixelRatio > 1 ? 0.95 : 0.7
                // Canvas is centered on an integer logical coordinate even for odd sizes.
                const middle = Math.floor(8 / unit) + 0.5
                const spacing = Math.round(9.5 / unit)
                for (let i = -1; i <= 1; ++i) {
                    const row = paperPixels < 40 ? 32 + (middle + i * spacing) * unit : 39 + 10*i
                    line(3, row, 61, row, dark ? "#666e7c" : "#b4b9c1", Math.max(1, ruleWidth * unit))
                }
                p.restore()
                break
            case "Terminal": {
                tile("#dfe7ef", "#697589", "#485268", "#101421")
                outline()
                const metal = p.createLinearGradient(2, 20, 62, 44)
                metal.addColorStop(0, "#68ffffff")
                metal.addColorStop(0.22, "#560c1c34")
                metal.addColorStop(0.6, "#70ffffff")
                metal.addColorStop(1, "#34102540")
                p.fillStyle = metal
                p.fill()
                // Recess the display inside a narrow brushed-metal bezel.
                p.save()
                p.translate(32,32)
                p.scale(0.895, 0.895)
                p.translate(-32,-32)
                outline()
                const screen = gradient("#242936", "#05060a")
                screen.addColorStop(0.52,"#17181e")
                p.fillStyle = screen
                p.fill()
                p.lineWidth = 1.3
                p.strokeStyle = gradient("#101523", "#adb7c6")
                p.stroke()
                p.clip()
                // Feather the skylight across the glass and catch cooler
                // light along the lower curve of the recessed screen.
                const sky = p.createLinearGradient(23, 4, 33, 32)
                sky.addColorStop(0, "#55e0eeff")
                sky.addColorStop(0.60, "#2cbad7ff")
                sky.addColorStop(0.76, "#1d9abaff")
                sky.addColorStop(1, "#009abaff")
                p.fillStyle = sky
                p.fillRect(0, 0, 64, 64)
                const bounce = p.createRadialGradient(44, 70, 0, 44, 70, 32)
                bounce.addColorStop(0, "#bf739aff")
                bounce.addColorStop(0.56, "#423660c3")
                bounce.addColorStop(1, "#003660c3")
                p.fillStyle = bounce
                p.fillRect(0, 0, 64, 64)
                p.restore()
                p.beginPath()
                p.moveTo(16, 19)
                p.lineTo(27, 29)
                p.lineTo(16, 39)
                p.strokeStyle = "#ffffff"
                p.lineWidth = 4
                p.stroke()
                if (!artwork.compactTerminal) line(32, 40, 47, 40, "#f2f6ff", 3.6)
                break
            }
            case "Settings":
                tile("#f2f5f9","#929aa8", "#343b49","#11131c")
                dot(32,33,26,dark ? "#708fa2ba" : "#aaffffff")
                dot(32,32,26,gradient("#434855","#e7eef8",6,58))
                dot(32,32,24.5,gradient("#eaf2ff","#737d8b",8,56))
                dot(32,32,23.5,gradient("#141823","#474e59",8,56))
                // Machine the rim and teeth as one silhouette. A single gradient
                // keeps the reflection in screen space across the entire wheel.
                function wheel(offset, finish, edge) {
                    p.beginPath()
                    // Keep the tooth pitch near five pixels on small and fitted strips.
                    const teeth = artwork.gearTeeth
                    for (let tooth = 0; tooth < teeth; ++tooth) {
                        for (const [angle, radius] of [[-9,18],[-5,18.3],[-3.5,22],
                                                       [3.5,22],[5,18.3]]) {
                            const a = (tooth + angle / 18) * 2 * Math.PI / teeth
                            const x = 32 + radius * Math.sin(a)
                            const y = 32 - radius * Math.cos(a) + offset
                            if (tooth === 0 && angle === -9) p.moveTo(x,y)
                            else p.lineTo(x,y)
                        }
                    }
                    p.closePath()
                    p.fillStyle = finish
                    p.fill()
                    p.strokeStyle = edge
                    p.lineWidth = 0.8
                    p.stroke()
                }
                const steel = gradient("#f7fbff","#a2adbd",10,54)
                steel.addColorStop(0.35,"#c5d0df")
                steel.addColorStop(0.53,"#f5f9ff")
                steel.addColorStop(0.76,"#8995a6")
                wheel(1.25,"#151b27","#151b27")
                wheel(0,steel,gradient("#ffffff","#cbd4e1",10,54))
                // A narrow turned edge catches light opposite the recessed well.
                dot(32,32,15.8,gradient("#616b7c","#ffffff",16,48))
                dot(32,32,14.8,gradient("#090d17","#414955",17,47))
                p.save()
                p.translate(32,32)
                p.rotate(Math.PI/3)
                for (let i = 0; i < 3; ++i) {
                    line(0.7,5,0.7,14,"#99040913",6.4)
                    const spoke = p.createLinearGradient(-2.6,0,2.6,0)
                    spoke.addColorStop(0,"#788393")
                    spoke.addColorStop(0.23,"#ffffff")
                    spoke.addColorStop(0.65,"#d6dfec")
                    spoke.addColorStop(1,"#8794a6")
                    line(0,5,0,16,spoke,5.2)
                    p.rotate(Math.PI*2/3)
                }
                p.restore()
                dot(32,33,10,"#96070d19")
                dot(32,32,9.8,gradient("#ffffff","#697586",22,42))
                dot(32,32,8.6,steel)
                dot(32,32,6.8,gradient("#495261","#ffffff",25,39))
                dot(32,32,5.7,gradient("#0a0f19","#485361",26,38))
                if (artwork.physicalSize >= 40) {
                    dot(32,32,3.9,gradient("#909bab","#303a49",28,36))
                    dot(32,32,3,gradient("#3b4453","#111724",29,35))
                }
                break
            case "trash":
            case "full":
                // Draw the contents behind a tapered mesh, leaving the rim in front.
                const filled = glyph === "full"
                function silver(left, right) {
                    const g = p.createLinearGradient(left, 0, right, 0)
                    for (const [t, c] of [[0,"#8695a8"],[0.12,"#edf5ff"],[0.3,"#ffffff"],
                                           [0.63,"#b4c2d1"],[0.86,"#f4f9ff"],[1,"#8290a1"]])
                        g.addColorStop(t, c)
                    return g
                }
                function oval(cx, cy, rx, ry, fill) {
                    p.beginPath()
                    p.ellipse(cx-rx, cy-ry, rx*2, ry*2)
                    p.fillStyle = fill
                    p.fill()
                }
                const lip = silver(8,56)
                oval(32, 59, 19, 3, "#59061931")
                oval(32, 56, 18, 4.5, silver(14,50))
                oval(32, 11, 24, 7.5, lip)
                oval(32, 10, 24, 7, "#f7fbff")
                const inner = gradient("#334354","#cedae5",4,16)
                inner.addColorStop(0.35,"#697c90")
                oval(32, 10, 21.5, 5.5, inner)
                p.save()
                p.beginPath()
                p.moveTo(9, 12)
                p.bezierCurveTo(11, 18, 53, 18, 55, 12)
                p.lineTo(50, 56)
                p.bezierCurveTo(49, 61, 15, 61, 14, 56)
                p.closePath()
                p.clip()
                p.fillStyle = gradient("#987f95ac", "#acc7d4e0", 14, 59)
                p.fillRect(8, 12, 48, 48)
                // The empty basket shows its recessed floor through the front mesh.
                // Keep it behind the scraps when the basket fills.
                oval(32,54,17.5,5,gradient("#a0f3faff","#77547490",49,59))
                oval(32,54.5,16,4,gradient("#bb465f77","#85e9f6ff",50,58))
                if (filled) {
                    // Overlapping scraps stay legible through the wire at rest.
                    for (const [x,y,angle,light,shade] of [
                        [25,51,-0.24,"#ffffff","#a1b0c4"],
                        [42,46,0.58,"#eaf7ff","#7d9cbe"],
                        [21,36,0.42,"#ffdf86","#db8435"],
                        [35,30,-0.44,"#ffffff","#8aa3bc"],
                        [44,20,0.65,"#6bb9ff","#3464ba"],
                        [20,17,-0.48,"#ffffff","#95adca"]]) {
                        p.save()
                        p.translate(x,y)
                        p.rotate(angle)
                        rect(-13,-10,26,20,2,gradient(light,shade,-10,10),"#66526988",0.9)
                        line(-10,-8,9,-8,"#99ffffff",1)
                        p.restore()
                    }
                }
                // Cast the curved lip onto the contents, leaving the wire lit.
                for (let dy = 1; dy <= 6; ++dy) {
                    p.beginPath()
                    p.moveTo(9,11 + dy)
                    p.bezierCurveTo(9,20 + dy,55,20 + dy,55,11 + dy)
                    p.strokeStyle = Qt.rgba(0.07,0.17,0.27,(7 - dy) * 0.12)
                    p.lineWidth = 1.1
                    p.stroke()
                }
                // Project crossed wires onto the front half of the tapered
                // basket. The weave tightens at the sides and near the foot.
                for (const direction of [-1, 1]) {
                    p.beginPath()
                    for (let strand = -8; strand <= 8; ++strand) {
                        let started = false
                        for (let step = 0; step <= 16; ++step) {
                            const t = step / 16
                            const angle = strand * 0.3 + direction * (t - 0.5) * 1.7
                            if (Math.abs(angle) > Math.PI / 2) continue
                            const x = 32 + (23 - 5*t) * Math.sin(angle)
                            const y = 12 + 44*t + (5 - 1.5*t) * Math.cos(angle)
                            if (started) p.lineTo(x, y)
                            else p.moveTo(x, y)
                            started = true
                        }
                    }
                    p.strokeStyle = direction > 0 ? "#87ffffff" : "#65ffffff"
                    p.lineWidth = 1
                    p.stroke()
                }
                const glaze = p.createLinearGradient(9,0,55,0)
                for (const [t,c] of [[0,"#ce587086"],[0.09,"#85cbdcee"],[0.19,"#99ffffff"],
                                    [0.38,"#22ffffff"],[0.66,"#30384f67"],[0.85,"#67f4fbff"],
                                    [1,"#ac435d76"]])
                    glaze.addColorStop(t,c)
                p.fillStyle = glaze
                p.fillRect(8,12,48,48)
                line(10,14,15,56,"#ccf6fcff",1.6)
                line(54,14,49,56,"#baffffff",1.6)
                line(16,18,20,54,"#69ffffff",2.1)
                p.restore()
                if (filled) {
                    // Keep protruding pages behind the curved front edge.
                    p.save()
                    p.beginPath()
                    p.moveTo(9,11)
                    p.bezierCurveTo(9,20,55,20,55,11)
                    p.lineTo(55,-6)
                    p.lineTo(9,-6)
                    p.closePath()
                    p.clip()
                    for (const [x,y,angle,note] of [[22,12,-0.45,false],[42,12,0.48,true],[31,9,0.17,false]]) {
                        p.save()
                        p.translate(x,y)
                        p.rotate(angle)
                        rect(-8,-10,16,16,1,gradient(note ? "#fff3a2" : "#ffffff",
                            note ? "#f4ae34" : "#becfe3",-10,6),"#839bb2",0.8)
                        if (!note) {
                            line(-5,-5,4,-5,"#7494bb",1.3)
                            line(-5,-2,1,-2,"#7494bb",1.3)
                            p.beginPath()
                            p.moveTo(3,-10)
                            p.lineTo(3,-5)
                            p.lineTo(8,-5)
                            p.closePath()
                            p.fillStyle = "#a5bdd4"
                            p.fill()
                        }
                        p.restore()
                    }
                    p.restore()
                }
                p.beginPath()
                p.moveTo(9,11)
                p.bezierCurveTo(9,20,55,20,55,11)
                p.strokeStyle = lip
                p.lineWidth = 4
                p.stroke()
                p.beginPath()
                p.moveTo(9,10)
                p.bezierCurveTo(9,18,55,18,55,10)
                p.strokeStyle = "#fcfdff"
                p.lineWidth = 1.5
                p.stroke()
                p.beginPath()
                p.moveTo(15,55)
                p.bezierCurveTo(17,59,47,59,49,55)
                p.strokeStyle = "#e9f1fc"
                p.lineWidth = 2
                p.stroke()
                break
            }
            if (glyph !== "trash" && glyph !== "full") {
                outline()
                // Keep the bevel inside the silhouette, including full-bleed artwork.
                p.save()
                p.clip()
                const bevel = gradient("#52ffffff", "#40022152")
                bevel.addColorStop(0.36, "#00ffffff")
                bevel.addColorStop(0.72, "#05022152")
                p.strokeStyle = bevel
                p.lineWidth = 5
                p.stroke()
                p.restore()
                // A cool reflected edge separates dark tiles from the Dock.
                // Keep the rim inside the outline so it never widens the tile.
                p.save()
                p.clip()
                const rim = gradient("#f0ffffff", "#cce3f6ff")
                rim.addColorStop(0.12, "#72ffffff")
                rim.addColorStop(0.42, "#26ffffff")
                rim.addColorStop(0.75, "#32daf0ff")
                rim.addColorStop(0.94, "#88d4eaff")
                p.strokeStyle = rim
                p.lineWidth = 2.6
                p.stroke()
                p.restore()
                // Catch the light near opposite corners without a uniform border.
                const glint = p.createLinearGradient(9, 6, 55, 58)
                glint.addColorStop(0, "#eeffffff")
                glint.addColorStop(0.23, "#00ffffff")
                glint.addColorStop(0.78, "#00ffffff")
                glint.addColorStop(1, "#e6ffffff")
                p.strokeStyle = glint
                p.lineWidth = 1.2
                p.stroke()
            }
        }
    }
    // A baked cursor would straddle rows when the fitted strip rescales the screen.
    Rectangle {
        visible: artwork.compactTerminal
        readonly property real dpr: Screen.devicePixelRatio
        transformOrigin: Item.TopLeft
        scale: 1 / dpr
        height: Math.round(2 * dpr)
        width: Math.round(parent.width * dpr * 15 / 64) + height
        x: (parent.width - height / dpr) / 2
        y: Math.round(parent.height * dpr * 40 / 64 - height / 2) / dpr
        radius: height / 2
        color: "#f2f6ff"
    }
}
