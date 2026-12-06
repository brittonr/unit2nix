#!/usr/bin/env python3
"""Compare cold IFD with per-crate and batched registry unpacking."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import subprocess
import time
import tomllib

import benchmark as bench
from trial_inputs import boundary, name

L, M = bench.lifecycle, bench.measure
ARMS = ("control", "batched")


def prepare(work, args):
    revision, snapshot = L.frozen(work, None)
    candidate = work / "candidate"
    shutil.copytree(work / "source-tree", candidate, symlinks=True)
    patch = bench.HERE / "batched-vendor.patch"
    shutil.copyfile(patch, work / patch.name)
    subprocess.run(["git", "apply", "--recount", str(patch)], cwd=candidate, check=True)
    # Only the planner's vendor implementation differs. Both arms evaluate
    # the frozen compiler, nixpkgs and build-from-unit-graph from the same pin.
    candidate_pin = L.nix("store", "add", "--mode", "nar", "--name", "candidate", str(candidate))
    adapter = work / "cold-vendor.nix"
    shutil.copyfile(bench.HERE / adapter.name, adapter)
    bat = M.store_path(L.read_json(args.prepared_sources)["bat"])
    nar = json.loads(L.nix("path-info", "--json", bat))[bat]["narHash"]
    if nar != bench.BAT_NAR:
        raise ValueError(f"wrong Bat source NAR: {nar}")
    checkout = work / "checkout"
    shutil.copytree(bat, checkout, symlinks=True)
    staged = M.store_path(L.logged(work, "stage", "store", "add", *bench.stage_args(checkout))[0])
    base = ["--impure", "-f", str(adapter), "--argstr", "snapshot", snapshot]
    configs = {arm: [*base, "--argstr", "planner", planner] for arm, planner in
               zip(ARMS, [snapshot, candidate_pin])}
    L.save(work / "pins.json", {"revision": revision, "snapshot": snapshot, "candidate": candidate_pin,
                             "bat": bat, "batNarHash": nar, "staged": staged, "arguments": configs})
    lock = tomllib.loads((checkout / "Cargo.lock").read_text())["package"]
    refs = {}
    for arm, config in configs.items():
        dest = work / arm
        dest.mkdir()
        flags = [*config, "--argstr", "source", staged, *bench.ifd(True)]
        out, _ = L.logged(dest, "build", "build", *L.LOCAL, *L.build_flags(args), *flags, "plan", "unit")
        roots = {a: M.store_path(L.logged(dest, f"eval-{a}", "eval", *flags, "--raw", f"{a}.drvPath")[0])
                 for a in ("plan", "unit")}
        graph = json.loads(L.logged(dest, "graph", "derivation", "show", "--recursive", *flags,
                                   "plan", "unit")[0])["derivations"]
        L.save(dest / "graph.json", graph)
        paths, deferred, blocked, measured, crates = boundary(graph, roots, lock, staged)
        if deferred:
            raw, _ = L.logged(dest, "resolve-boundary", "build", *bench.OFFLINE, "--max-jobs", "0",
                              "--no-link", "--print-out-paths", *deferred)
            paths.update(map(M.store_path, raw.splitlines()))
        plan, exe = sorted(out.splitlines(), key=lambda p: not name(p).endswith("build-plan"))
        plan = M.store_path(plan)
        exe = M.store_path(exe)
        (dest / "plan.json").write_bytes(Path(plan).read_bytes())
        refs[arm] = {"roots": roots, "plan": plan, "planSha256": sha256(Path(plan).read_bytes()).hexdigest(),
                     "identity": L.identity(Path("/"), exe, ("bat",)), "behavior": bench.behavior(dest, Path("/"), exe, "cold"),
                     "frontier": sorted(paths), "blocked": sorted(blocked | {plan, exe}),
                     "scheduled": sorted(measured), "crates": sorted(crates)}
        L.save(dest / "reference.json", refs[arm])
    for key in ("planSha256", "identity", "behavior", "crates", "frontier"):
        if refs["control"][key] != refs["batched"][key]:
            raise ValueError(f"candidate and control differ in {key}; see preflight references")
    flake = json.loads(L.logged(work, "flake-inputs", "flake", "archive", "--json", f"path:{snapshot}")[0])
    seed = work / "seed-store"
    bench.copy_inputs(work, seed, set(L.flake_paths(flake)) | {candidate_pin, *refs["control"]["frontier"]})
    inventory = bench.inventory(seed)
    forbidden = set().union(*(r["blocked"] for r in refs.values()))
    if leak := inventory & forbidden:
        raise ValueError(f"seed contains measured outputs: {sorted(leak)}")
    (work / "seed.paths").write_text("\n".join(sorted(inventory)) + "\n")
    return checkout, staged, configs, refs, seed


def trial(evidence, args, checkout, staged, flags, ref, seed):
    evidence.mkdir()
    root = evidence / "store"
    root.mkdir()
    try:
        M.clone_store(seed, root)
        start = time.monotonic()
        actual = M.store_path(bench.command_output(evidence, "stage", M.NIX + [
            "store", "add", *bench.offline_store(root), *bench.stage_args(checkout)], env=M.ENV))
        staging = time.monotonic() - start
        if actual != staged:
            raise ValueError("staged source mismatch")
        cmd = M.NIX + ["build", *bench.offline_store(root), *bench.ifd(True), "-L",
                       *L.build_flags(args), "--log-format", "internal-json", *flags, "--argstr", "source", actual, "unit"]
        L.save(evidence / "build.command.json", cmd)
        offset = time.monotonic() - start
        status, elapsed = M.timed_build(cmd, evidence)
        if status:
            raise RuntimeError(f"Nix build exited {status}; see {evidence / 'events.jsonl'}")
        out = M.store_path((evidence / "output.paths").read_text())
        plan_hash = sha256(L.resolve(root, ref["plan"]).read_bytes()).hexdigest()
        if plan_hash != ref["planSha256"] or L.identity(root, out, ("bat",)) != ref["identity"]:
            raise ValueError("plan or runnable identity mismatch")
        if bench.behavior(evidence, root, out, "cold") != ref["behavior"]:
            raise ValueError("Bat behavior mismatch")
        starts = list(M.build_starts(evidence))
        paths = {e["drvPath"] for e in starts}
        if paths - set(ref["scheduled"]) or not {ref["roots"]["plan"], *ref["crates"]} <= paths:
            raise ValueError("unexpected cold build scope")
        plan = next(e for e in starts if e["drvPath"] == ref["roots"]["plan"])
        crate = next(e for e in starts if e["drvPath"] in ref["crates"])
        result = {"seconds": offset + elapsed, "stagingSeconds": staging,
                  "planStartSeconds": offset + plan["seconds"], "firstCrateSeconds": offset + crate["seconds"],
                  "startsBeforePlanner": starts.index(plan), "buildLogOffsetSeconds": offset, "buildStarts": starts}
        L.save(evidence / "result.json", result)
        print(f"{evidence.parent.name}/{evidence.name}: {result['seconds']:.3f}s, first crate {result['firstCrateSeconds']:.3f}s", flush=True)
        return result
    finally:
        bench.remove_store(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--prepared-sources", type=Path, required=True)
    parser.add_argument("--blocks", type=int, default=5)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--cores", type=int, default=2)
    args = parser.parse_args()
    if min(args.blocks, args.jobs, args.cores) < 1 or args.work.resolve().is_relative_to(L.ROOT):
        parser.error("require positive budgets and an evidence directory outside the repository")
    work = args.work.resolve()
    work.mkdir()
    prep = work / "preparation"
    prep.mkdir()
    report = {"passed": False, "blocks": [], "jobs": args.jobs, "cores": args.cores,
              "host": platform.uname()._asdict(), "nix": L.nix("--version"), "affinity": sorted(os.sched_getaffinity(0))}
    try:
        checkout, staged, flags, refs, seed = prepare(prep, args)
        for i in range(args.blocks):
            dest = work / f"block-{i + 1:02}"
            dest.mkdir()
            record = {"loadAverageBefore": os.getloadavg(), "arms": {}}
            report["blocks"].append(record)
            for arm in ARMS if i % 2 == 0 else ARMS[::-1]:
                record["arms"][arm] = trial(dest / arm, args, checkout, staged, flags[arm], refs[arm], seed)
                L.save(work / "results.json", report)
        report["summary"] = {}
        for key in ("seconds", "planStartSeconds", "firstCrateSeconds", "startsBeforePlanner"):
            control = [r["arms"]["control"][key] for r in report["blocks"]]
            batched = [r["arms"]["batched"][key] for r in report["blocks"]]
            deltas = [a - b for a, b in zip(control, batched)]
            report["summary"][key] = {"controlMedian": median(control), "batchedMedian": median(batched),
                                      "medianSaving": median(deltas), "savings": deltas}
        report["passed"] = True
    finally:
        L.save(work / "results.json", report)
        bench.remove_store(prep / "seed-store")


if __name__ == "__main__":
    main()
