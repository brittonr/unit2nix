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
ARMS = ("control", "batched", "sharded")


def prepare(work, args):
    revision, snapshot = L.frozen(work, None)
    planners = {"control": snapshot}
    for arm in ARMS[1:]:
        candidate = work / f"planner-{arm}"
        shutil.copytree(work / "source-tree", candidate, symlinks=True)
        for filename in ("batched-vendor.patch", "sharded-vendor.patch")[:ARMS.index(arm)]:
            patch = bench.HERE / filename
            shutil.copyfile(patch, work / filename)
            subprocess.run(["git", "apply", "--recount", str(patch)], cwd=candidate, check=True)
        planners[arm] = L.nix("store", "add", "--mode", "nar", "--name", f"planner-{arm}", str(candidate))
    adapter = work / "cold-vendor.nix"
    shutil.copyfile(bench.HERE / adapter.name, adapter)
    bat, checkouts, delta = bench.checkouts(work, args, snapshot)
    base = ["--impure", "-f", str(adapter), "--argstr", "snapshot", snapshot]
    configs = {arm: [*base, "--argstr", "planner", planner] for arm, planner in planners.items()}
    L.save(work / "pins.json", {"revision": revision, "planners": planners, "bat": bat,
                                "batNarHash": bench.BAT_NAR, "dependencyChange": delta, "arguments": configs})
    refs = {mode: preflight(work / f"preflight-{mode}", args, checkout, configs, mode)
            for mode, checkout in checkouts.items()}
    base_frontier = set(refs["cold"]["control"]["frontier"])
    additions = {mode: set(arms["control"]["frontier"]) - base_frontier for mode, arms in refs.items()}
    if additions["source-edit"] or {name(p) for p in additions["dependency-update"]} != {f"{bench.DEP}-{bench.NEW}.tar.gz"}:
        raise ValueError(f"unexpected edit frontier: {additions}")
    flake = json.loads(L.logged(work, "flake-inputs", "flake", "archive", "--json", f"path:{snapshot}")[0])
    seed = work / "seed-store"
    bench.copy_inputs(work, seed, set(L.flake_paths(flake)) | set(planners.values()) | base_frontier)
    inventory = bench.inventory(seed)
    forbidden = set().union(*(r["blocked"] for arms in refs.values() for r in arms.values()))
    if leak := inventory & forbidden:
        raise ValueError(f"seed contains measured outputs: {sorted(leak)}")
    (work / "seed.paths").write_text("\n".join(sorted(inventory)) + "\n")
    return checkouts, configs, refs, seed, additions, forbidden


def preflight(work, args, checkout, configs, mode):
    work.mkdir()
    staged = M.store_path(L.logged(work, "stage", "store", "add", *bench.stage_args(checkout))[0])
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
        extracts = {"/nix/store/" + key: sum(name(dep).endswith(".tar.gz") for dep in drv["inputs"]["drvs"])
                    for key, drv in graph.items() if "/nix/store/" + key in measured and "/nix/store/" + key not in crates}
        refs[arm] = {"roots": roots, "staged": staged, "plan": plan,
                     "planSha256": sha256(Path(plan).read_bytes()).hexdigest(),
                     "identity": L.identity(Path("/"), exe, ("bat",)), "behavior": bench.behavior(dest, Path("/"), exe, mode),
                     "frontier": sorted(paths), "blocked": sorted(blocked | {plan, exe}),
                     "scheduled": sorted(measured), "crates": sorted(crates), "extracts": extracts}
        L.save(dest / "reference.json", refs[arm])
    for arm in ARMS[1:]:
        for key in ("planSha256", "identity", "behavior", "crates", "frontier"):
            if refs["control"][key] != refs[arm][key]:
                raise ValueError(f"{arm} and control differ in {key} for {mode}; see preflight")
    return refs


def trial(evidence, args, checkout, flags, ref, seed, mode, adds, denied, base):
    evidence.mkdir()
    root = evidence / "store"
    root.mkdir()
    try:
        M.clone_store(seed, root)
        bench.copy_inputs(evidence, root, adds)
        if leak := bench.inventory(root) & denied:
            raise ValueError(f"trial seed already contains outputs: {sorted(leak)}")
        start = time.monotonic()
        actual = M.store_path(bench.command_output(evidence, "stage", M.NIX + [
            "store", "add", *bench.offline_store(root), *bench.stage_args(checkout)], env=M.ENV))
        staging = time.monotonic() - start
        if actual != ref["staged"]:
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
        if bench.behavior(evidence, root, out, mode) != ref["behavior"]:
            raise ValueError("Bat behavior mismatch")
        starts = list(M.build_starts(evidence))
        paths = {e["drvPath"] for e in starts}
        expected = set(ref["scheduled"]) - set(base["scheduled"] if base else ())
        if paths != expected:
            raise ValueError(f"unexpected build scope: extra {sorted(paths - expected)}; missing {sorted(expected - paths)}")
        plan = next(e for e in starts if e["drvPath"] == ref["roots"]["plan"])
        crate = next(e for e in starts if e["drvPath"] in ref["crates"])
        result = {"seconds": offset + elapsed, "stagingSeconds": staging,
                  "planStartSeconds": offset + plan["seconds"], "firstCrateSeconds": offset + crate["seconds"],
                  "startsBeforePlanner": starts.index(plan), "archivesExtracted": sum(ref["extracts"].get(p, 0) for p in paths),
                  "cratesBuilt": sorted(paths & set(ref["crates"])), "buildLogOffsetSeconds": offset, "buildStarts": starts}
        L.save(evidence / "result.json", result)
        print(f"{evidence.parent.name}/{evidence.name}: {result['seconds']:.3f}s, first crate {result['firstCrateSeconds']:.3f}s", flush=True)
        return result
    finally:
        if mode != "cold":
            bench.remove_store(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--prepared-sources", type=Path, required=True)
    parser.add_argument("--cargo", default="cargo", help="Cargo for the untimed lock update")
    parser.add_argument("--blocks", type=int, default=3)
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
        checkouts, flags, refs, seed, additions, forbidden = prepare(prep, args)
        for i in range(args.blocks):
            dest = work / f"block-{i + 1:02}"
            dest.mkdir()
            record = {"loadAverageBefore": os.getloadavg(), "modes": {}}
            report["blocks"].append(record)
            cold = dest / "cold"
            try:
                for j, mode in enumerate(bench.MODES):
                    mode_dir = dest / mode
                    mode_dir.mkdir()
                    results = record["modes"][mode] = {}
                    shift = (i + j) % len(ARMS)
                    for arm in ARMS[shift:] + ARMS[:shift]:
                        base = refs["cold"][arm] if mode != "cold" else None
                        denied = forbidden - set(base["blocked"] if base else ())
                        results[arm] = trial(mode_dir / arm, args, checkouts[mode], flags[arm], refs[mode][arm],
                                             cold / arm / "store" if base else seed, mode, additions[mode], denied, base)
                        L.save(work / "results.json", report)
            finally:
                for arm in ARMS:
                    bench.remove_store(cold / arm / "store")
        report["summary"] = {}
        for mode in bench.MODES:
            summary = report["summary"][mode] = {}
            for key in ("seconds", "planStartSeconds", "firstCrateSeconds", "startsBeforePlanner", "archivesExtracted"):
                values = {arm: [r["modes"][mode][arm][key] for r in report["blocks"]] for arm in ARMS}
                savings = {arm: [a - b for a, b in zip(values["control"], values[arm])] for arm in ARMS[1:]}
                summary[key] = {"medians": {arm: median(v) for arm, v in values.items()},
                                "medianSavings": {arm: median(v) for arm, v in savings.items()}, "savings": savings}
        report["passed"] = True
    finally:
        L.save(work / "results.json", report)
        bench.remove_store(prep / "seed-store")


if __name__ == "__main__":
    main()
