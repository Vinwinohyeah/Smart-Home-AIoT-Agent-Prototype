import Foundation
import CoreGraphics
import ImageIO

let directory = CommandLine.arguments[1]
for (name, size) in [("icon_16x16",16),("icon_16x16@2x",32),("icon_32x32",32),("icon_32x32@2x",64),("icon_128x128",128),("icon_128x128@2x",256),("icon_256x256",256),("icon_256x256@2x",512),("icon_512x512",512),("icon_512x512@2x",1024)] {
    let space = CGColorSpaceCreateDeviceRGB()
    let c = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: size*4, space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    c.scaleBy(x: CGFloat(size)/1024, y: CGFloat(size)/1024)
    c.setFillColor(CGColor(srgbRed: 0.21, green: 0.36, blue: 0.29, alpha: 1))
    c.addPath(CGPath(roundedRect: CGRect(x: 40,y: 40,width: 944,height: 944),cornerWidth: 215,cornerHeight: 215,transform: nil))
    c.fillPath()
    let cream = CGColor(srgbRed: 0.96, green: 0.87, blue: 0.65, alpha: 1)
    c.setFillColor(cream)
    c.fillEllipse(in: CGRect(x: 367,y: 425,width: 290,height: 290))
    c.setStrokeColor(cream)
    c.setLineWidth(35)
    c.setLineCap(.round)
    for ray in 0..<8 {
        let a = CGFloat(ray)*CGFloat.pi/4
        c.move(to: CGPoint(x: 512+220*cos(a), y: 570+220*sin(a)))
        c.addLine(to: CGPoint(x: 512+285*cos(a), y: 570+285*sin(a)))
        c.strokePath()
    }
    c.move(to: CGPoint(x: 310,y: 235));c.addLine(to: CGPoint(x: 714,y: 235));c.strokePath()
    let image = c.makeImage()!
    let url = URL(fileURLWithPath: directory).appendingPathComponent(name + ".png")
    let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil)!
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { fatalError("Unable to create icon") }
}
