"""Build and validate dist/raster_shifter.zip from qgis_plugin/raster_shifter.

Usage:
    python tools/build_qgis_plugin.py             # build ZIP and show publishing pre-flight checks
    python tools/build_qgis_plugin.py --strict    # fail if placeholder URLs/emails remain (use before upload)
    python tools/build_qgis_plugin.py --install   # also install into detected QGIS profile(s)
"""

import argparse
import configparser
import os
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_SRC = os.path.join(ROOT, "qgis_plugin", "raster_shifter")
DIST_DIR = os.path.join(ROOT, "dist")
ZIP_PATH = os.path.join(DIST_DIR, "raster_shifter.zip")

MAX_ZIP_BYTES = 25 * 1024 * 1024  # Official QGIS Plugins Repository limit (25 MB)
DISALLOWED_BINARY_EXT = (".dll", ".so", ".dylib", ".exe", ".pyd", ".pyc", ".pyo")

REQUIRED_META = (
    "name",
    "qgisMinimumVersion",
    "qgisMaximumVersion",
    "description",
    "version",
    "author",
    "email",
    "about",
    "icon",
    "homepage",
    "repository",
    "tracker",
    "license",
)


def validate_plugin(src_dir, strict=False):
    """Validate plugin structure & QGIS Plugins Repository publishing rules.

    Returns (version, warnings). Raises ValueError / FileNotFoundError on hard errors
    (or on placeholder metadata when strict=True).
    """
    meta_path = os.path.join(src_dir, "metadata.txt")
    if not os.path.isfile(meta_path):
        raise FileNotFoundError(f"Missing metadata.txt in {src_dir}")
    cp = configparser.ConfigParser()
    cp.read(meta_path, encoding="utf-8")
    if "general" not in cp:
        raise ValueError("metadata.txt missing [general] section")
    g = cp["general"]

    for key in REQUIRED_META:
        if not g.get(key, "").strip():
            raise ValueError(f"metadata.txt missing required field: {key}")

    icon_path = os.path.join(src_dir, g["icon"])
    if not os.path.isfile(icon_path):
        raise FileNotFoundError(f"Missing icon referenced in metadata.txt: {icon_path}")

    readme_path = os.path.join(src_dir, "README.md")
    if not os.path.isfile(readme_path):
        raise FileNotFoundError(f"Missing README.md in {src_dir} (recommended for QGIS repository)")

    license_path = os.path.join(src_dir, "LICENSE")
    if not os.path.isfile(license_path):
        raise FileNotFoundError(f"Missing LICENSE in {src_dir}")
    with open(license_path, encoding="utf-8") as f:
        lic_text = f.read()
    if len(lic_text) < 1000 or "GNU GENERAL PUBLIC LICENSE" not in lic_text.upper():
        raise ValueError("LICENSE does not appear to contain the full GNU GPL license text.")

    # Check for disallowed binaries inside source folder
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".pytest_cache")]
        for fn in filenames:
            low = fn.lower()
            if low.endswith((".pyc", ".pyo")):
                continue
            if low.endswith(DISALLOWED_BINARY_EXT):
                raise ValueError(f"Disallowed binary file inside plugin package: {os.path.join(dirpath, fn)}")

    warnings = []
    for key in ("email", "homepage", "repository", "tracker"):
        val = g.get(key, "")
        if "example.com" in val.lower() or "<" in val or ">" in val:
            warnings.append(f"metadata.txt '{key}' still uses a placeholder value: {val}")

    if strict and warnings:
        raise ValueError(
            "Strict publish check failed:\n  - " + "\n  - ".join(warnings)
        )

    return g["version"], warnings


def build_zip(src_dir=PLUGIN_SRC, zip_path=ZIP_PATH, strict=False):
    version, warnings = validate_plugin(src_dir, strict=strict)
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    parent = os.path.dirname(src_dir)
    top_name = os.path.basename(src_dir)
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(src_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", ".pytest_cache"))
            for fn in sorted(filenames):
                if fn.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(dirpath, fn)
                arc = os.path.relpath(full, parent).replace("\\", "/")
                if not arc.startswith(top_name + "/"):
                    raise ValueError(f"Archive entry outside top-level folder '{top_name}/': {arc}")
                zf.write(full, arc)
                count += 1

    zip_size = os.path.getsize(zip_path)
    if zip_size > MAX_ZIP_BYTES:
        raise ValueError(f"ZIP exceeds QGIS 25 MB limit ({zip_size / (1024 * 1024):.2f} MB)")

    return version, count, zip_path, zip_size, warnings


def find_qgis_plugins_dirs():
    """Return existing QGIS user profile plugin directories on this platform."""
    candidates = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            for ver in ("QGIS4", "QGIS3"):
                p = os.path.join(appdata, "QGIS", ver, "profiles", "default", "python", "plugins")
                if os.path.isdir(os.path.dirname(p)):
                    candidates.append(p)
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/QGIS")
        for ver in ("QGIS4", "QGIS3"):
            p = os.path.join(base, ver, "profiles", "default", "python", "plugins")
            if os.path.isdir(os.path.dirname(p)):
                candidates.append(p)
    else:
        base = os.path.expanduser("~/.local/share/QGIS")
        for ver in ("QGIS4", "QGIS3"):
            p = os.path.join(base, ver, "profiles", "default", "python", "plugins")
            if os.path.isdir(os.path.dirname(p)):
                candidates.append(p)
    return candidates


def install_to_profile(src_dir, plugins_dir):
    os.makedirs(plugins_dir, exist_ok=True)
    dst = os.path.join(plugins_dir, "raster_shifter")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(
        src_dir,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
    )
    return dst


def main():
    ap = argparse.ArgumentParser(description="Build and validate the Raster Shifter QGIS plugin ZIP.")
    ap.add_argument("--install", action="store_true", help="Copy plugin into detected QGIS profile(s).")
    ap.add_argument("--target", help="Explicit QGIS plugins directory to install into.")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="Fail if metadata.txt still contains placeholder URLs or emails (recommended before QGIS upload).",
    )
    args = ap.parse_args()

    version, count, zip_path, zip_size, warnings = build_zip(strict=args.strict)
    print(f"Built {zip_path} (v{version}, {count} files, {zip_size / 1024:.1f} KB)")
    if warnings:
        print("\nPre-publish warnings (update before uploading to plugins.qgis.org):")
        for w in warnings:
            print(f"  [!] {w}")

    if args.target:
        dst = install_to_profile(PLUGIN_SRC, args.target)
        print(f"Installed to {dst}")
    elif args.install:
        dirs = find_qgis_plugins_dirs()
        if not dirs:
            print("No QGIS profile directories detected; install from dist/raster_shifter.zip via Plugin Manager.")
            return 1
        for d in dirs:
            dst = install_to_profile(PLUGIN_SRC, d)
            print(f"Installed to {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
