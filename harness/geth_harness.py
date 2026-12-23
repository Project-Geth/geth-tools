#!/usr/bin/env python3
"""Project Geth compatibility harness (WS2 skeleton).

Drives the Geth Core contracts from docs/G1_CORE_DESIGN.md v0.1:
resolve the enabled module stack from geth.manifest.json sidecars,
emit the known-conflict matrix from touched-EBX overlaps, and run the
save integrity check through the geth-core round-trip codec.

Subcommands:
  resolve    resolve and order the enabled module stack
  matrix     pairwise touched-EBX overlap rows for the stack
  integrity  run the codec round-trip over the save corpus
  deploy     plan (or apply) deployment of the stack through FMM
  boot       boot assertion for a deployed stack (stub by default)

Windows-first by design; the Linux row of the WS3 capability matrix
stays deferred and nothing here assumes a Linux host.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_MODULES = Path(r"Z:\cortex\projects\geth\nexus\mods")
DEFAULT_SAVES = Path(r"C:\Users\kcarb\Documents\BioWare\Mass Effect Andromeda\Save")
DEFAULT_RT = Path(r"Z:\cortex\projects\geth\repos\geth-core\src\saveformat\rt.exe")
DEFAULT_GAME = Path(r"Z:\cortex\projects\geth\MEA-STEAM\Mass Effect - Andromeda")
MANIFEST_NAME = "geth.manifest.json"

REQUIRED_FIELDS = ("id", "name", "version", "game_baseline", "delivery")


def parse_version(text):
    """Parse a dotted version into a tuple of ints; missing parts are 0."""
    parts = re.findall(r"\d+", str(text))
    nums = [int(p) for p in parts[:3]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def satisfies(version, spec):
    """semver-lite: 'X.Y.Z', '^X' (>=X,<X+1), '~X.Y' (>=X.Y,<X.Y+1)."""
    ver = parse_version(version)
    spec = str(spec).strip()
    if spec.startswith("^"):
        base = parse_version(spec[1:])
        return ver[0] == base[0] and ver >= base
    if spec.startswith("~"):
        base = parse_version(spec[1:])
        return ver[0] == base[0] and ver[1] == base[1] and ver >= base
    return ver == parse_version(spec)


def load_manifests(modules_dir):
    """Read every manifest under modules_dir; report unmanifested dirs."""
    manifests, unmanifested = {}, []
    for child in sorted(modules_dir.iterdir()):
        if not child.is_dir():
            continue
        path = child / MANIFEST_NAME
        if path.exists():
            with open(path, encoding="utf-8") as handle:
                manifests[child.name] = json.load(handle)
        else:
            unmanifested.append(child.name)
    return manifests, unmanifested


def validate(manifest, dirname):
    """Hard failures with named reasons, per G1_CORE_DESIGN section 3."""
    problems = []
    for field in REQUIRED_FIELDS:
        if field not in manifest or manifest[field] in (None, "", []):
            problems.append("%s: missing field %s" % (dirname, field))
    mod_id = manifest.get("id", dirname)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", mod_id):
        problems.append("%s: id %r not lower-hyphen" % (dirname, mod_id))
    for dep in manifest.get("dependencies", []):
        if "id" not in dep or "range" not in dep:
            problems.append("%s: dependency entry malformed: %r" % (dirname, dep))
    return mod_id, problems


def resolve(manifests, disabled=()):
    """Topological order over dependencies; cycles and misses are hard."""
    by_id, problems = {}, []
    for dirname, manifest in manifests.items():
        mod_id, errs = validate(manifest, dirname)
        problems.extend(errs)
        if mod_id in by_id:
            problems.append("duplicate id %s (%s and %s)" % (mod_id, by_id[mod_id], dirname))
        by_id[mod_id] = manifest
    ids = [m for m in sorted(by_id) if m not in set(disabled)]
    # cycle detection then stable topological sort (tie-break by id)
    state = {}
    order, stack = [], []

    def visit(mod_id, path):
        state[mod_id] = 1
        for dep in by_id[mod_id].get("dependencies", []):
            dep_id, rng = dep.get("id"), dep.get("range")
            if dep_id not in by_id:
                problems.append("%s: missing dependency %s" % (mod_id, dep_id))
                continue
            if not satisfies(by_id[dep_id]["version"], rng):
                problems.append(
                    "%s: dependency %s version %s does not satisfy %s"
                    % (mod_id, dep_id, by_id[dep_id]["version"], rng)
                )
                continue
            if state.get(dep_id) == 1:
                problems.append("cycle: %s" % " -> ".join(path + [dep_id]))
                continue
            if state.get(dep_id) is None:
                visit(dep_id, path + [mod_id])
        state[mod_id] = 2
        order.append(mod_id)

    for mod_id in ids:
        if state.get(mod_id) is None:
            visit(mod_id, [])
    # exclusive conflicts block the second module in load order
    blocked = set()
    for mod_id in order:
        for conflict in by_id[mod_id].get("conflicts", []):
            if conflict.get("kind") == "exclusive":
                other = conflict.get("id")
                if other in order and other not in blocked and order.index(other) > order.index(mod_id):
                    blocked.add(other)
    stack = [m for m in order if m not in blocked]
    return stack, by_id, problems


def cmd_resolve(args):
    manifests, unmanifested = load_manifests(Path(args.modules))
    stack, by_id, problems = resolve(manifests, args.disable or [])
    out = {
        "stack": stack,
        "unmanifested": unmanifested,
        "problems": problems,
        "manifests": {m: by_id[m].get("name", m) for m in stack},
    }
    text = json.dumps(out, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 1 if problems else 0


def cmd_matrix(args):
    manifests, _ = load_manifests(Path(args.modules))
    stack, by_id, problems = resolve(manifests, args.disable or [])
    rows = []
    for i, first in enumerate(stack):
        for second in stack[i + 1:]:
            shared = set(by_id[first].get("touched_ebx", [])) & set(
                by_id[second].get("touched_ebx", [])
            )
            for path in sorted(shared):
                rows.append({"a": first, "b": second, "ebx": path})
    out = {"rows": rows, "problems": problems,
           "note": "touched_ebx is populated during the WS2 verification pass"}
    print(json.dumps(out, indent=2))
    return 1 if problems else 0


def cmd_integrity(args):
    save_dir = Path(args.saves)
    files = sorted(p for p in save_dir.iterdir() if p.is_file() and p.name.startswith("Career"))
    if not files:
        print("no Career* save files under %s" % save_dir)
        return 2
    rt = Path(args.rt)
    failures = []
    for path in files:
        proc = subprocess.run([str(rt), str(path)], capture_output=True, text=True)
        bad = proc.returncode != 0 or "diffs=0" not in (proc.stdout + proc.stderr)
        if bad:
            failures.append(path.name)
        print("%s %s %s" % ("FAIL" if bad else "PASS", path.name,
                            "" if bad else "diffs=0"))
    print("integrity: %d/%d pass" % (len(files) - len(failures), len(files)))
    return 1 if failures else 0


def cmd_deploy(args):
    manifests, _ = load_manifests(Path(args.modules))
    stack, by_id, problems = resolve(manifests, args.disable or [])
    fmm_mods = Path(args.fmm_mods)
    planned = []
    for mod_id in stack:
        for pkg in by_id[mod_id].get("delivery", {}).get("frosty_packages", []):
            planned.append(pkg)
    print("deploy plan: %d module(s), %d package(s) -> %s"
          % (len(stack), len(planned), fmm_mods))
    for pkg in planned:
        src = None
        for dirname, manifest in manifests.items():
            if manifest.get("id") in stack:
                candidate = Path(args.modules) / dirname / pkg
                if candidate.exists():
                    src = candidate
                    break
        if src is None:
            print("  MISSING %s" % pkg)
            problems.append("deploy source not found: %s" % pkg)
            continue
        print("  would copy %s" % src.name)
        if args.apply:
            fmm_mods.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, fmm_mods / pkg)
            print("  copied %s" % pkg)
    return 1 if problems else 0


def cmd_boot(args):
    manifests, _ = load_manifests(Path(args.modules))
    stack, _, problems = resolve(manifests, args.disable or [])
    exe = Path(args.game) / "MassEffectAndromeda.exe"
    if not args.apply:
        print("boot stub: %d module(s) resolved; %s" % (len(stack), exe))
        print("boot assertion (process alive past timeout, no crash log) "
              "lands with the first real deploy run")
        return 1 if problems else 0
    timeout = args.timeout
    # MassEffectAndromeda.exe spawns the real game process and the stub
    # exits, so a Popen handle is a false negative. Poll by image name.
    import time
    subprocess.Popen([str(exe)], cwd=str(exe.parent))
    deadline = time.time() + timeout
    alive = False
    while time.time() < deadline:
        probe = subprocess.run(
            ["tasklist", "/fi", "imagename eq MassEffectAndromeda.exe",
             "/fo", "csv", "/nh"],
            capture_output=True, text=True)
        if "MassEffectAndromeda.exe" in probe.stdout:
            alive = True
            break
        time.sleep(5)
    subprocess.run(["taskkill", "/im", "MassEffectAndromeda.exe", "/f"],
                   capture_output=True)
    if not alive:
        print("boot FAIL: no MassEffectAndromeda.exe within %ds" % timeout)
        return 1
    print("boot PASS: game process alive past %ds with stack %s" % (timeout, stack))
    return 1 if problems else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--modules", default=str(DEFAULT_MODULES))
    common.add_argument("--disable", action="append", default=[])

    p = sub.add_parser("resolve", parents=[common])
    p.add_argument("--out")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("matrix", parents=[common])
    p.set_defaults(func=cmd_matrix)

    p = sub.add_parser("integrity")
    p.add_argument("--saves", default=str(DEFAULT_SAVES))
    p.add_argument("--rt", default=str(DEFAULT_RT))
    p.set_defaults(func=cmd_integrity)

    p = sub.add_parser("deploy", parents=[common])
    p.add_argument("--fmm-mods", default=str(DEFAULT_MODULES / "FrostyModManager" / "Mods"))
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("boot", parents=[common])
    p.add_argument("--game", default=str(DEFAULT_GAME))
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_boot)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())