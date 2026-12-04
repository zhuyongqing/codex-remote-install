#!/usr/bin/env swift

import AppKit
import CoreImage
import Darwin
import Foundation

func localIPv4() -> String? {
    var address: String?
    var ifaddr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return nil }
    defer { freeifaddrs(ifaddr) }

    for pointer in sequence(first: first, next: { $0.pointee.ifa_next }) {
        let interface = pointer.pointee
        guard let addr = interface.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) else {
            continue
        }
        let name = String(cString: interface.ifa_name)
        guard name == "en0" || name == "en1" else { continue }

        var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
        let result = getnameinfo(
            addr,
            socklen_t(addr.pointee.sa_len),
            &host,
            socklen_t(host.count),
            nil,
            0,
            NI_NUMERICHOST
        )
        if result == 0 {
            address = String(cString: host)
        }
    }
    return address
}

func argument(_ name: String) -> String? {
    guard let index = CommandLine.arguments.firstIndex(of: name),
          index + 1 < CommandLine.arguments.count else { return nil }
    return CommandLine.arguments[index + 1]
}

let host = localIPv4() ?? "127.0.0.1"
let port = argument("--port") ?? "8787"
let rawURL = argument("--url") ?? "http://\(host):\(port)"
let defaultName = ProcessInfo.processInfo.hostName
    .replacingOccurrences(of: ".local", with: "")
let machineName = argument("--name") ?? defaultName

guard var baseComponents = URLComponents(string: rawURL) else {
    fputs("Invalid --url: \(rawURL)\n", stderr)
    exit(1)
}
if baseComponents.scheme == nil {
    baseComponents.scheme = "http"
}
guard let baseURL = baseComponents.string else {
    fputs("Invalid --url: \(rawURL)\n", stderr)
    exit(1)
}

var pairing = URLComponents()
pairing.scheme = "codexremote"
pairing.host = "pair"
pairing.queryItems = [
    URLQueryItem(name: "url", value: baseURL),
    URLQueryItem(name: "name", value: machineName)
]

guard let payload = pairing.string else {
    fputs("Failed to build pairing payload\n", stderr)
    exit(1)
}

guard let filter = CIFilter(name: "CIQRCodeGenerator") else {
    fputs("CIQRCodeGenerator is unavailable\n", stderr)
    exit(1)
}
filter.setValue(Data(payload.utf8), forKey: "inputMessage")
filter.setValue("M", forKey: "inputCorrectionLevel")

guard let output = filter.outputImage else {
    fputs("Failed to generate QR image\n", stderr)
    exit(1)
}

let scale: CGFloat = 8
let margin: CGFloat = 56
let scaled = output.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
let context = CIContext(options: nil)
guard let cgImage = context.createCGImage(scaled, from: scaled.extent) else {
    fputs("Failed to render QR bitmap\n", stderr)
    exit(1)
}

let side = cgImage.width * Int(scale)
let canvasRect = CGRect(
    x: 0,
    y: 0,
    width: CGFloat(side) + margin * 2,
    height: CGFloat(side) + margin * 2
)

let colorspace = CGColorSpaceCreateDeviceRGB()
guard let canvasContext = CGContext(
    data: nil,
    width: Int(canvasRect.width),
    height: Int(canvasRect.height),
    bitsPerComponent: 8,
    bytesPerRow: 0,
    space: colorspace,
    bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue
) else {
    fputs("Failed to create canvas\n", stderr)
    exit(1)
}

canvasContext.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
canvasContext.fill(canvasRect)
canvasContext.interpolationQuality = CGInterpolationQuality.none
canvasContext.draw(
    cgImage,
    in: CGRect(
        x: margin,
        y: margin,
        width: CGFloat(side),
        height: CGFloat(side)
    )
)

guard let canvas = canvasContext.makeImage() else {
    fputs("Failed to make canvas image\n", stderr)
    exit(1)
}

let bitmap = NSBitmapImageRep(
    cgImage: canvas
)
guard let png = bitmap.representation(using: NSBitmapImageRep.FileType.png, properties: [:]) else {
    fputs("Failed to encode PNG\n", stderr)
    exit(1)
}

let directory = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let outputURL = directory.appendingPathComponent("pair-qr.png")
do {
    try png.write(to: outputURL)
} catch {
    fputs("Failed to write \(outputURL.path): \(error)\n", stderr)
    exit(1)
}

print("")
print("Codex Remote · 配对二维码")
print("────────────────────────────────────────")
print("电脑:   \(machineName)")
print("地址:   \(baseURL)")
print("二维码: \(outputURL.path)")
print("")
print("使用前确认:")
print("  1. bridge.py 以 --host 0.0.0.0 --port \(port) 运行")
print("  2. 手机和 Mac 在同一 Wi-Fi，或都接入同一个 Tailscale 网络")
print("  3. App → 添加电脑 → 扫描 pair-qr.png")
print("")
print("无法扫码时，在 App 里选择“手动输入局域网地址”，填入上面地址。")

if !CommandLine.arguments.contains("--no-open") {
    NSWorkspace.shared.open(outputURL)
}
