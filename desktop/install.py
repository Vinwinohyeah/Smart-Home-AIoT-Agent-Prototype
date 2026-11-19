"""Install this reviewed local build; do not overwrite unrelated apps or desktop files."""
import plistlib
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]
source = ROOT / "desktop/晴间.app"
destination = Path.home() / "Applications/晴间.app"
shortcut = Path.home() / "Desktop/晴间.app"

if not (source / "Contents/MacOS/Qingjian").exists():
    raise SystemExit("请先构建应用")
if destination.exists():
    with (destination / "Contents/Info.plist").open("rb") as f:
        if plistlib.load(f).get("CFBundleIdentifier") != "local.qingjian.laundry":
            raise SystemExit("目标位置有另一个同名应用，未覆盖")
if shortcut.exists() or shortcut.is_symlink():
    if not shortcut.is_symlink() or shortcut.resolve() != destination:
        raise SystemExit("桌面已有同名文件，未覆盖")
destination.parent.mkdir(exist_ok=True)
shutil.copytree(source, destination, dirs_exist_ok=True)
if not shortcut.is_symlink():
    shortcut.symlink_to(destination, target_is_directory=True)
print("已安装：" + str(destination))
print("桌面入口：" + str(shortcut))
