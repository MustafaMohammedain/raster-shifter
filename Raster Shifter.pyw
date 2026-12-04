"""Double-click to open Raster Shifter."""

import os
import re
import subprocess
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _is_windowless():
    return sys.executable.lower().endswith("pythonw.exe") or sys.stderr is None


def _show_error(title, message):
    if sys.stderr is not None:
        sys.stderr.write(f"{title}\n\n{message}\n")
    if sys.platform == "win32" and _is_windowless():
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
        except Exception:
            pass


def _find_working_python():
    """Find another installed Python via Windows `py` launcher that has rasterio & numpy."""
    if sys.platform != "win32":
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.check_output(
            ["py", "-0p"], text=True, stderr=subprocess.DEVNULL, creationflags=flags
        )
    except Exception:
        return None

    cur_dir = os.path.normcase(os.path.dirname(os.path.abspath(sys.executable)))
    seen = {cur_dir}
    for line in out.splitlines():
        m = re.search(r"([A-Za-z]:\\.+?python\.exe)\s*$", line, re.IGNORECASE)
        if not m:
            continue
        cand = os.path.abspath(m.group(1).strip())
        cand_dir = os.path.normcase(os.path.dirname(cand))
        if cand_dir in seen or not os.path.isfile(cand):
            continue
        seen.add(cand_dir)
        try:
            r = subprocess.run(
                [cand, "-c", "import numpy, rasterio"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=10,
            )
            if r.returncode == 0:
                if _is_windowless():
                    pyw = os.path.join(os.path.dirname(cand), "pythonw.exe")
                    if os.path.isfile(pyw):
                        return pyw
                return cand
        except Exception:
            continue
    return None


def _launch():
    try:
        import numpy  # noqa: F401
        import rasterio  # noqa: F401
    except ModuleNotFoundError as exc:
        if not os.environ.get("RASTERSHIFT_RELAUNCHED"):
            alt = _find_working_python()
            if alt:
                env = {**os.environ, "RASTERSHIFT_RELAUNCHED": "1"}
                cmd = [alt, os.path.abspath(__file__), *sys.argv[1:]]
                if _is_windowless():
                    subprocess.Popen(cmd, env=env)
                    return
                raise SystemExit(subprocess.call(cmd, env=env))
        _show_error(
            "Raster Shifter - Missing dependency",
            f"Could not start Raster Shifter ({exc}).\n\n"
            f"Python: {sys.executable}\n\n"
            "Install dependencies with:\n"
            "    pip install rasterio pyproj",
        )
        raise SystemExit(1)

    from rastershift.app import main  # noqa: E402

    main()


if __name__ == "__main__":
    try:
        _launch()
    except SystemExit:
        raise
    except Exception:
        _show_error("Raster Shifter - Startup error", traceback.format_exc())
        raise SystemExit(1)

