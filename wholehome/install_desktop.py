"""Replace only the known desktop app, retaining a complete local backup."""
import plistlib
import shutil
from datetime import datetime
from pathlib import Path

root = Path(__file__).resolve().parent.parent
source = root / "wholehome/晴间.app"
destination = Path.home() / "Applications/晴间.app"
shortcut = Path.home() / "Desktop/晴间.app"
identity = "local.qingjian.laundry"
for app in (source, destination):
    if not app.is_dir() or plistlib.loads((app / "Contents/Info.plist").read_bytes()).get("CFBundleIdentifier") != identity:
        raise SystemExit("应用身份不匹配，未替换：" + str(app))
if not shortcut.is_symlink() or shortcut.resolve() != destination:
    raise SystemExit("桌面入口与已知应用不匹配，未替换")
backup = root / "runtime/desktop-backups" / ("晴间_替换前_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".app")
shutil.copytree(destination, backup)
shutil.copytree(source, destination, dirs_exist_ok=True)
print("已替换：" + str(destination))
print("桌面入口保留：" + str(shortcut))
print("原应用备份：" + str(backup))
