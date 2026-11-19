"""Build the local macOS speech helper; no downloads, cloud keys or paid APIs."""
import plistlib
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parent
bundle = root.parent / "runtime/小方语音.app"
macos = bundle / "Contents/MacOS"
macos.mkdir(parents=True, exist_ok=True)
info = {"CFBundleExecutable": "小方Voice", "CFBundleIdentifier": "local.qingjian.xiaofang.voice",
        "CFBundleName": "小方语音", "CFBundleDisplayName": "小方语音", "CFBundlePackageType": "APPL",
        "CFBundleVersion": "130", "CFBundleShortVersionString": "1.3.0", "NSMicrophoneUsageDescription": "声纹录入仅在用户点击后采集15至30秒本机音频；录完关闭麦克风。只有明确开始语音指令后才监听“小方”，不保存原始音频。",
        "NSSpeechRecognitionUsageDescription": "将中文语音转成指令，仅唤醒 小方 后才调用智能体。",
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True}}
(bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
subprocess.run(["/usr/bin/swiftc", "-module-cache-path", "/tmp/xiaofang-swift-cache", str(root / "VoiceListener.swift"),
                "-o", str(macos / "小方Voice"), "-framework", "AppKit", "-framework", "AVFoundation", "-framework", "Speech"], check=True)
subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)], check=True)
print(bundle)
