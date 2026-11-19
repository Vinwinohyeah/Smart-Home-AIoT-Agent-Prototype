"""Build the replacement desktop shell, preserving the existing app identity/icon."""
import plistlib
import shutil
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parent.parent
build = root / "runtime/wholehome-desktop-build"
app = root / "wholehome/晴间.app"
build.mkdir(parents=True, exist_ok=True)
for folder in (app / "Contents/MacOS", app / "Contents/Resources"):
    folder.mkdir(parents=True, exist_ok=True)
source = (root / "desktop/main.swift").read_text()
source = source.replace("8765", "8877").replace("desktop/launcher.py", "wholehome/desktop_launcher.py")
source = source.replace("晴间 · 私人洗晒管家", "小方 · 全屋智能管家").replace("晴间 2.3", "小方全屋模拟 1.0")
source = source.replace("本地私人洗晒管家。", "本地全屋AIoT模拟管家，中文唤醒名：小方。")
source = source.replace("此版本没有后台提醒或真实设备控制。", "模拟温湿度、通风和分区灯光；未接入真实设备。")
source = source.replace("正在启动晴间", "正在启动小方全屋模拟").replace("正在连接晴间", "正在连接小方全屋模拟")
(build / "main.swift").write_text(source)
subprocess.run(["/usr/bin/swiftc", "-swift-version", "5", "-module-cache-path", str(build / "modules"),
                str(build / "main.swift"), "-o", str(app / "Contents/MacOS/Qingjian")], check=True)
shutil.copy2(root / "desktop/assets/Qingjian.icns", app / "Contents/Resources/Qingjian.icns")
info = {"CFBundleName": "晴间", "CFBundleDisplayName": "晴间 · 小方全屋模拟", "CFBundleIdentifier": "local.qingjian.laundry",
        "CFBundleExecutable": "Qingjian", "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "3.0",
        "CFBundleVersion": "5", "CFBundleIconFile": "Qingjian", "NSHighResolutionCapable": True,
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True}, "QingjianProjectRoot": str(root)}
(app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True)
print(app)
