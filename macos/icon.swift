// Draws the Cortex app icon (1024 px PNG): a small glowing graph on the app's own night colour.
// Usage: swift icon.swift out.png
import AppKit

let S = 1024.0
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(S), pixelsHigh: Int(S), bitsPerSample: 8, samplesPerPixel: 4,
                           hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let g = NSGraphicsContext.current!.cgContext
func rgb(_ r: Double, _ g: Double, _ b: Double, _ a: Double = 1) -> CGColor { CGColor(red: r / 255, green: g / 255, blue: b / 255, alpha: a) }

// macOS icon shape: an 824 px rounded square centred on the 1024 canvas
let tile = CGRect(x: 100, y: 100, width: 824, height: 824)
g.addPath(CGPath(roundedRect: tile, cornerWidth: 185, cornerHeight: 185, transform: nil)); g.clip()
let space = CGColorSpaceCreateDeviceRGB()
g.drawLinearGradient(CGGradient(colorsSpace: space, colors: [rgb(10, 24, 44), rgb(3, 6, 12)] as CFArray, locations: [0, 1])!,
                     start: CGPoint(x: 512, y: 924), end: CGPoint(x: 512, y: 100), options: [])
g.drawRadialGradient(CGGradient(colorsSpace: space, colors: [rgb(34, 211, 238, 0.22), rgb(34, 211, 238, 0)] as CFArray, locations: [0, 1])!,
                     startCenter: CGPoint(x: 512, y: 520), startRadius: 0, endCenter: CGPoint(x: 512, y: 520), endRadius: 420, options: [])

// nodes: x, y, radius, kind (0 note, 1 hub, 2 person)
let nodes: [(Double, Double, Double, Int)] = [
    (512, 520, 46, 1), (330, 650, 26, 0), (700, 690, 30, 0), (760, 470, 24, 0), (640, 300, 28, 0),
    (380, 330, 30, 2), (250, 470, 20, 0), (540, 760, 20, 0), (800, 300, 16, 0), (430, 190, 16, 0),
]
let edges = [(0, 1), (0, 2), (0, 3), (0, 4), (0, 5), (1, 6), (1, 7), (2, 7), (2, 3), (3, 8), (4, 8), (4, 9), (5, 9), (5, 6), (1, 5)]
g.setLineCap(.round)
for (a, b) in edges {
    g.setStrokeColor(rgb(60, 190, 225, a == 0 ? 0.6 : 0.34)); g.setLineWidth(a == 0 ? 7 : 5)
    g.move(to: CGPoint(x: nodes[a].0, y: nodes[a].1)); g.addLine(to: CGPoint(x: nodes[b].0, y: nodes[b].1)); g.strokePath()
}
for (x, y, r, kind) in nodes {
    let core = kind == 2 ? rgb(245, 165, 36) : kind == 1 ? rgb(225, 245, 255) : rgb(34, 211, 238)
    let halo = kind == 2 ? rgb(245, 165, 36, 0.45) : rgb(34, 211, 238, kind == 1 ? 0.6 : 0.42)
    let clear = kind == 2 ? rgb(245, 165, 36, 0) : rgb(34, 211, 238, 0)
    g.drawRadialGradient(CGGradient(colorsSpace: space, colors: [halo, clear] as CFArray, locations: [0, 1])!,
                         startCenter: CGPoint(x: x, y: y), startRadius: r * 0.6, endCenter: CGPoint(x: x, y: y), endRadius: r * 3.1, options: [])
    g.setFillColor(core); g.fillEllipse(in: CGRect(x: x - r, y: y - r, width: r * 2, height: r * 2))
}
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
