"""Build a local macOS app using the already installed Apple toolchain."""
import plistlib
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "desktop"
BUILD = ROOT / "runtime/desktop-build"
APP = HERE / "晴间.app"


def main():
    for path in (BUILD / "modules", BUILD / "Qingjian.iconset", APP / "Contents/MacOS", APP / "Contents/Resources"):
        path.mkdir(parents=True, exist_ok=True)
    common = ["/usr/bin/xcrun", "swiftc", "-swift-version", "5", "-module-cache-path", str(BUILD / "modules")]
    subprocess.run(common + [str(HERE / "address_lookup.swift"), "-o", str(ROOT / "runtime/address-lookup")], check=True)
    subprocess.run(common + [str(HERE / "video_frames.swift"), "-o", str(ROOT / "runtime/video-frames")], check=True)
    if "--finish" not in sys.argv:
        subprocess.run(common + [str(HERE / "main.swift"), "-o", str(APP / "Contents/MacOS/Qingjian")], check=True)
        subprocess.run(common + [str(HERE / "icon.swift"), "-o", str(BUILD / "make-icon")], check=True)
        subprocess.run([str(BUILD / "make-icon"), str(BUILD / "Qingjian.iconset")], check=True)
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", str(BUILD / "Qingjian.iconset"), "-o", str(APP / "Contents/Resources/Qingjian.icns")], check=True)
    if not (APP / "Contents/MacOS/Qingjian").is_file() or not (APP / "Contents/Resources/Qingjian.icns").is_file():
        raise SystemExit("请先完成编译和图标生成")
    info = {"CFBundleName": "晴间", "CFBundleDisplayName": "晴间", "CFBundleIdentifier": "local.qingjian.laundry",
            "CFBundleExecutable": "Qingjian", "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "2.4",
            "CFBundleVersion": "4", "CFBundleIconFile": "Qingjian", "NSHighResolutionCapable": True,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True}, "QingjianProjectRoot": str(ROOT)}
    with (APP / "Contents/Info.plist").open("wb") as f:
        plistlib.dump(info, f)
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(APP)], check=True)
    print(APP)


if __name__ == "__main__":
    main()
