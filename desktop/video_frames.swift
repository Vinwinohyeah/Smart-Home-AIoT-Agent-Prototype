import Foundation
import AVFoundation
import AppKit

func fail(_ message: String) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: ["error": message])
    print(String(data: data, encoding: .utf8)!)
    exit(1)
}
guard CommandLine.arguments.count == 3 else { fail("视频参数无效") }
let asset = AVURLAsset(url: URL(fileURLWithPath: CommandLine.arguments[1]))
let duration = CMTimeGetSeconds(asset.duration)
guard duration.isFinite, duration > 0, duration <= 30 else { fail("视频必须大于0秒且不超过30秒") }
guard !asset.tracks(withMediaType: .video).isEmpty else { fail("文件没有可用视频画面") }
let generator = AVAssetImageGenerator(asset: asset)
generator.appliesPreferredTrackTransform = true
generator.maximumSize = NSSize(width: 1200, height: 1200)
generator.requestedTimeToleranceBefore = .zero
generator.requestedTimeToleranceAfter = .zero
let count = min(24, max(2, Int(ceil(duration / 1.25)) + 1))
var frames = [[String: Any]]()
for i in 0..<count {
    let seconds = min(0.1, duration / 4) + max(0, duration - min(0.2, duration / 2)) * Double(i) / Double(count - 1)
    var actual = CMTime.zero
    do {
        let image = try generator.copyCGImage(at: CMTime(seconds: seconds, preferredTimescale: 600), actualTime: &actual)
        let bitmap = NSBitmapImageRep(cgImage: image)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { fail("无法转换视频画面") }
        let file = "frame-\(i+1).png"
        try png.write(to: URL(fileURLWithPath: CommandLine.arguments[2]).appendingPathComponent(file))
        let actualSeconds = CMTimeGetSeconds(actual)
        frames.append(["file": file, "seconds": actualSeconds.isFinite ? min(duration, max(0, actualSeconds)) : seconds])
    } catch { fail("视频无法解码，请改用标准 MP4 或 MOV 文件") }
}
let data = try! JSONSerialization.data(withJSONObject: ["duration": duration, "frames": frames])
print(String(data: data, encoding: .utf8)!)
