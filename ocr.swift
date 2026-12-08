// Fast local OCR using Apple's Vision framework.
// Usage: ocr <image-path>   → prints recognized text lines in reading order.
import Foundation
import Vision
import AppKit

guard CommandLine.arguments.count > 1,
      let img = NSImage(contentsOfFile: CommandLine.arguments[1]),
      let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    FileHandle.standardError.write("usage: ocr <image>\n".data(using: .utf8)!)
    exit(1)
}

let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.usesLanguageCorrection = true
if #available(macOS 13.0, *) { req.automaticallyDetectsLanguage = true }

do { try VNImageRequestHandler(cgImage: cg).perform([req]) }
catch { FileHandle.standardError.write("ocr failed: \(error)\n".data(using: .utf8)!); exit(2) }

struct Line { let text: String; let x: CGFloat; let y: CGFloat; let h: CGFloat }
var lines: [Line] = (req.results ?? []).compactMap { o in
    guard let t = o.topCandidates(1).first?.string else { return nil }
    let b = o.boundingBox  // normalized, origin bottom-left
    return Line(text: t, x: b.minX, y: 1 - b.maxY, h: b.height)
}
// Reading order: top-to-bottom; items on the same visual row are joined left-to-right.
lines.sort { $0.y < $1.y }
var rows: [[Line]] = []
for l in lines {
    if let last = rows.last?.first, abs(l.y - last.y) < min(l.h, last.h) * 0.5 { rows[rows.count - 1].append(l) }
    else { rows.append([l]) }
}
let out = rows.map { $0.sorted { $0.x < $1.x }.map(\.text).joined(separator: "   ") }
print(out.joined(separator: "\n"))
