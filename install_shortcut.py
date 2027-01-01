# install_shortcut.py
"""
install_shortcut.py

Run once to place a Desktop shortcut that launches inaudible_batch.py
with pythonw (no console window) on Windows.
"""

import os
import sys
import subprocess
import tempfile

try:
    import winreg  # Windows only
except ImportError:  # pragma: no cover
    winreg = None

SHORTCUT_NAME = "M4B to MP3 Batch Converter.lnk"


def _escape_vbs_string(value):
    """Escape a value for use inside a double-quoted VBS string."""
    if "\r" in value or "\n" in value:
        raise ValueError("VBS string values cannot contain carriage returns or newlines")
    return value.replace('"', '""')


def _get_desktop() -> str:
    """Return the current user's Desktop path via the registry."""
    if winreg is None:
        return os.path.join(os.path.expanduser("~"), "Desktop")
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
        )
        desktop, _ = winreg.QueryValueEx(key, "Desktop")
        winreg.CloseKey(key)
        return desktop
    except Exception:
        return os.path.join(os.path.expanduser("~"), "Desktop")


def _find_pythonw() -> str:
    """Return path to pythonw.exe next to the current Python interpreter."""
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.isfile(pythonw):
        return pythonw
    return sys.executable  # fallback: use python.exe (shows a console)


def create_shortcut():
    script_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "inaudible_batch.py")
    )

    if not os.path.isfile(script_path):
        print(f"ERROR: Cannot find script at {script_path}")
        sys.exit(1)
    core_path = os.path.join(os.path.dirname(script_path), "m4b_core.py")
    if not os.path.isfile(core_path):
        print(f"ERROR: m4b_core.py must be in the same folder: {core_path}")
        sys.exit(1)

    desktop = _get_desktop()
    shortcut_path = os.path.join(desktop, SHORTCUT_NAME)
    pythonw = _find_pythonw()
    work_dir = os.path.dirname(script_path)

    # Use Windows Script Host via a temporary .vbs to create the .lnk
    vbs_lines = [
        'Set oWS = WScript.CreateObject("WScript.Shell")',
        'Set oLink = oWS.CreateShortcut("' + _escape_vbs_string(shortcut_path) + '")',
        'oLink.TargetPath = "' + _escape_vbs_string(pythonw) + '"',
        'oLink.Arguments = "' + _escape_vbs_string('"%s"' % script_path) + '"',
        'oLink.WorkingDirectory = "' + _escape_vbs_string(work_dir) + '"',
        'oLink.Description = "M4B to MP3 Batch Converter"',
        'oLink.Save',
    ]

    vbs = "\n".join(vbs_lines) + "\n"

    fd, vbs_path = tempfile.mkstemp(suffix=".vbs")
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-16")
        except Exception:
            # os.fdopen did not take ownership of fd; close it before re-raising.
            os.close(fd)
            raise
        with fh:
            fh.write(vbs)

        cscript = os.path.join(
            os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cscript.exe"
        )
        try:
            result = subprocess.run(
                [cscript, "//Nologo", vbs_path],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                cwd=tempfile.gettempdir(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"ERROR: Could not run cscript: {exc}")
            sys.exit(1)

        if result.returncode != 0:
            print(f"Failed to create shortcut.\n{result.stderr}")
            sys.exit(1)

        if not os.path.isfile(shortcut_path):
            print(f"ERROR: Shortcut was not created at {shortcut_path}")
            sys.exit(1)

        print(f"Shortcut created:\n {shortcut_path}")
    finally:
        try:
            os.remove(vbs_path)
        except OSError:
            pass


if __name__ == "__main__":
    create_shortcut()