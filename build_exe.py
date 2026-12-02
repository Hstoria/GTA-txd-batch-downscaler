import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

APP_NAME = "TXD Batch Resizer"
SCRIPT_NAMES = ("txd_resizer.py", "resizer.py")
EXCLUDES = ("matplotlib", "scipy", "pandas", "IPython", "pytest", "PyQt5", "PyQt6", "PySide2", "PySide6",
            "wx", "notebook", "sympy", "numba")


def find_script(root, given):
    if given:
        path = Path(given)
        if not path.is_file():
            sys.exit(f"Script not found: {path}")
        return path.resolve()
    for name in SCRIPT_NAMES:
        if (root / name).is_file():
            return root / name
    sys.exit("Could not find txd_resizer.py or resizer.py next to build_exe.py. Use --script PATH.")


def write_icon(script, target):
    spec = importlib.util.spec_from_file_location("app_module", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.make_icon(256).save(target, format="ICO", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])


def has_pyinstaller():
    return subprocess.run([sys.executable, "-m", "PyInstaller", "--version"], capture_output=True).returncode == 0


def build_command(script, icon, onedir, console, root):
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--name", APP_NAME,
           "--onedir" if onedir else "--onefile", "--console" if console else "--windowed",
           "--icon", str(icon), "--distpath", str(root / "dist"), "--workpath", str(root / "build"),
           "--specpath", str(root / "build")]
    for module in EXCLUDES:
        cmd += ["--exclude-module", module]
    return cmd + [str(script)]


def main():
    ap = argparse.ArgumentParser(description=f"Build {APP_NAME} as a standalone Windows executable.")
    ap.add_argument("--script", help="path to the tool script (default: txd_resizer.py or resizer.py next to this file)")
    ap.add_argument("--onedir", action="store_true", help="build a folder instead of a single .exe (starts faster)")
    ap.add_argument("--console", action="store_true", help="keep a console window (useful for debugging)")
    ap.add_argument("--dry-run", action="store_true", help="prepare the icon and show the build command only")
    a = ap.parse_args()

    root = Path(__file__).resolve().parent
    script = find_script(root, a.script)
    icon = root / "icon.ico"
    write_icon(script, icon)
    print(f"Script : {script}")
    print(f"Icon   : {icon}")

    cmd = build_command(script, icon, a.onedir, a.console, root)
    if a.dry_run:
        print("Command:", " ".join(f'"{c}"' if " " in c else c for c in cmd))
        return 0
    if not has_pyinstaller():
        print("PyInstaller is not installed. Installing it now...")
        if subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller"]).returncode:
            sys.exit("Could not install PyInstaller. Run: pip install pyinstaller")
    print("Building. This takes a minute or two...")
    if subprocess.run(cmd, cwd=root).returncode:
        sys.exit("Build failed. If PyInstaller does not support your Python version yet, "
                 "create the environment with Python 3.12 or 3.13 and run this again.")
    out = root / "dist" / (APP_NAME if a.onedir else f"{APP_NAME}.exe")
    print(f"\nDone: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
