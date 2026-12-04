"""Command line: python -m rastershift FILES --dx 1.5 --dy -0.2 [--unit m] [--dz 0.3]"""

import argparse
import glob
import os
import sys

from . import __version__
from .engine import ShiftRequest, plan_shift, run_batch, DEFAULT_SUFFIX
from .inspect import SUPPORTED_EXT
from .units import UNITS


def expand(items):
    out = []
    for it in items:
        if os.path.isdir(it):
            for f in sorted(os.listdir(it)):
                if f.lower().endswith(SUPPORTED_EXT):
                    out.append(os.path.join(it, f))
        elif any(c in it for c in "*?["):
            out.extend(sorted(glob.glob(it)))
        else:
            out.append(it)
    return out


def build_parser():
    ap = argparse.ArgumentParser(prog="rastershift",
                                 description="Shift rasters in X/Y (lossless for GeoTIFF) and/or add a constant Z.")
    ap.add_argument("inputs", nargs="+", help="Raster files, folders or wildcards")
    ap.add_argument("--dx", type=float, default=0.0, help="East shift (negative = west)")
    ap.add_argument("--dy", type=float, default=0.0, help="North shift (negative = south)")
    ap.add_argument("--unit", default="m", choices=list(UNITS), help="Unit of --dx/--dy (default m)")
    ap.add_argument("--dz", type=float, default=0.0,
                    help="Constant added to every valid pixel value, in the raster's own value units")
    ap.add_argument("--out-dir", help="Output folder (default: next to each input)")
    ap.add_argument("--suffix", default=DEFAULT_SUFFIX, help=f"Output name suffix (default {DEFAULT_SUFFIX})")
    ap.add_argument("--overwrite", action="store_true", help="Replace existing outputs")
    ap.add_argument("--dry-run", action="store_true", help="Show the plan, write nothing")
    ap.add_argument("--no-log", action="store_true", help="Do not write the JSON run log")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def _fmt(v):
    return f"{v:.10g}"


def main(argv=None):
    a = build_parser().parse_args(argv)
    req = ShiftRequest(a.dx, a.dy, a.unit, a.dz)
    try:
        req.validate()
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    paths = expand(a.inputs)
    if not paths:
        print("error: no input files found", file=sys.stderr)
        return 2
    if a.out_dir:
        os.makedirs(a.out_dir, exist_ok=True)

    if a.dry_run:
        bad = 0
        for path in paths:
            try:
                p = plan_shift(path, req, a.out_dir, a.suffix, a.overwrite)
            except Exception as e:
                print(f"\n{path}\n  ERROR {e}")
                bad += 1
                continue
            i = p["input"]
            print(f"\n{i['name']}  [{i['crs_name']}, {i['unit_name']}]  -> {os.path.basename(p['output'])}")
            print(f"  method   {p['method']}")
            print(f"  shift    dX={_fmt(p['dx_crs'])} dY={_fmt(p['dy_crs'])} (CRS units)  dZ={_fmt(p['dz'])}")
            print(f"  origin   {_fmt(i['corners'][0][0])}, {_fmt(i['corners'][0][1])}"
                  f"  ->  {_fmt(p['new_corners'][0][0])}, {_fmt(p['new_corners'][0][1])}")
            for w in p["warnings"]:
                print(f"  WARN     {w}")
            for e in p["errors"]:
                print(f"  ERROR    {e}")
                bad += 1
        return 1 if bad else 0

    def prog(i, n, f, msg):
        sys.stdout.write(f"\r[{i + 1}/{n}] {int(f * 100):3d}%  {msg[:70]:<70}")
        sys.stdout.flush()

    results, log = run_batch(paths, req, a.out_dir, a.suffix, a.overwrite, prog, not a.no_log)
    print()
    failed = 0
    for r in results:
        name = os.path.basename(r["input"])
        if r["status"] == "done":
            print(f"OK    {name} -> {os.path.basename(r['output'])} ({r['method']})")
            for w in r.get("warnings", []):
                print(f"      warn: {w}")
            for k in ("promoted", "nodata_collisions"):
                if r.get(k):
                    print(f"      note: {r[k]}")
        else:
            failed += 1
            print(f"{r['status'].upper():5} {name}: {'; '.join(r.get('errors', []))}")
    if log:
        print(f"Log: {log}")
    return 1 if failed else 0
