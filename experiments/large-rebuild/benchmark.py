#!/usr/bin/env python3
"""Compare four Rust build routes on cold and independent warm Bat revisions."""

import argparse
import difflib
import json
import os
from pathlib import Path
import platform
import re
import runpy
import shutil
from statistics import median
import subprocess
import sys
import time
import tomllib
from types import SimpleNamespace

from comparator_plans import prepare as prepare_plans
from trial_inputs import boundary, name

HERE = Path(__file__).resolve().parent
lifecycle = SimpleNamespace(**runpy.run_path(str(HERE.parent / "lifecycle/run.py")))
measure = SimpleNamespace(**runpy.run_path(str(HERE.parent / "rebuild-comparison/measure.py")))
ROUTES = ("unit", "crane", "crate", "cargo")
GENERATORS = ("crate", "cargo")
MODES = ("cold", "source-edit", "dependency-update")
TRIAL_MODES = ("cold", "cold-existing-plan", *MODES[1:])
BAT_REV = "908b1f22d1a45f93ac5400b3017df11e459d3013"
BAT_NAR = "sha256-B22j2UvDj1d6Jdst/PtMAu2Z9ISz+JNiphQyjZNzX+Y="
BAT_VERSION = "0.26.1"
CRANE = "github:ipetkov/crane/8525580bc0316c39dbfa18bd09a1331e98c9e463"
DEP, OLD, NEW = "semver", "1.0.25", "1.0.26"
EDIT_FILE = "src/bin/bat/clap_app.rs"
EDIT_OLD = "A cat(1) clone with syntax highlighting and Git integration."
EDIT_MARKER = "Rebuild probe."
SOURCE_NAME = "large-rebuild-bat-source"
OFFLINE = ["--offline", *lifecycle.COLD, "--option", "sandbox", "true",
           "--option", "auto-optimise-store", "false", "--option", "eval-cache", "false"]
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
COMPILING = re.compile(r"^\s*Compiling\s+(\S+)\s+v(\S+)")
ERRORS = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)


def command_output(directory, label, cmd, **kwargs):
    lifecycle.save(directory / f"{label}.command.json", cmd)
    with (directory / f"{label}.log").open("wb") as log:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=log, check=False, **kwargs)
    (directory / f"{label}.stdout").write_bytes(result.stdout)
    if result.returncode:
        raise RuntimeError(f"{label} exited {result.returncode}; see {log.name}")
    return result.stdout.decode("utf-8")


def offline_store(root):
    return ["--store", measure.store_uri(root), *OFFLINE]


def stage_args(checkout):
    return ["--mode", "nar", "--name", SOURCE_NAME, str(checkout)]


def nix_args(config, source, jobs, route, *, generated=None, plan_file=None):
    comparator = route in GENERATORS
    args = ["--impure", "-f", config["comparatorAdapter" if comparator else "adapter"],
            "--argstr", "snapshot", config["snapshot"], "--argstr", "source", source]
    if comparator:
        return args + ["--argstr", "cargo2nixSrc", config["cargo2nixSource"],
                       "--argstr", "generated", str(generated)]
    args += ["--argstr", "craneSrc", config["craneSource"], "--arg", "compileJobs", str(jobs)]
    return args + (["--argstr", "planFile", str(plan_file)] if plan_file else [])


def ifd(enabled):
    return lifecycle.ifd_flag("ifd" if enabled else "crane")


def file_diff(before, after, filename):
    return "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                        f"a/{filename}", f"b/{filename}"))


def lock_delta(prep, before, after):
    (prep / "Cargo.lock.diff").write_text(file_diff(before, after, "Cargo.lock"))
    old_lock, new_lock = tomllib.loads(before), tomllib.loads(after)
    old_pkgs, new_pkgs = old_lock.pop("package"), new_lock.pop("package")
    registry = "registry+https://github.com/rust-lang/crates.io-index"
    old_dep = [p for p in old_pkgs if p["name"] == DEP]
    new_dep = [p for p in new_pkgs if p["name"] == DEP]
    if (len(old_dep) != 1 or len(new_dep) != 1 or old_dep[0]["version"] != OLD
            or new_dep[0]["version"] != NEW or old_dep[0].get("source") != registry
            or new_dep[0].get("source") != registry or not new_dep[0].get("checksum")
            or old_dep[0]["checksum"] == new_dep[0]["checksum"]):
        raise ValueError(f"expected a single crates.io {DEP} {OLD} -> {NEW} update")
    if old_lock != new_lock or [p for p in old_pkgs if p["name"] != DEP] != [p for p in new_pkgs if p["name"] != DEP]:
        raise ValueError("cargo update changed more than the pinned dependency; see Cargo.lock.diff")
    return {"before": old_dep[0], "after": new_dep[0]}


def checkouts(prep, args, snapshot):
    if args.prepared_sources:
        pin = measure.store_path(lifecycle.read_json(args.prepared_sources)["bat"])
    else:
        pin, _ = lifecycle.logged(prep, "fetch-bat", "build", *lifecycle.LOCAL,
                                   *lifecycle.build_flags(args), "--impure", "-f",
                                   f"{snapshot}/experiments/dynamic-fanout/default.nix",
                                   "--argstr", "workload", "bat", "sources.bat")
        pin = measure.store_path(pin)
    nar = json.loads(lifecycle.nix("path-info", "--json", pin))[pin]["narHash"]
    if nar != BAT_NAR:
        raise ValueError(f"Bat source {pin}: expected {BAT_NAR}, got {nar}")
    manifest = tomllib.loads((Path(pin) / "Cargo.toml").read_text())["package"]
    if (manifest["name"], manifest["version"]) != ("bat", BAT_VERSION):
        raise ValueError(f"incorrect pinned source: {manifest['name']} {manifest['version']}")

    paths = {}
    for mode in MODES:
        path = paths[mode] = prep / mode
        shutil.copytree(pin, path, symlinks=True)
        for directory, _, _ in os.walk(path):
            Path(directory).chmod(0o755)
    code = paths["source-edit"] / EDIT_FILE
    before = code.read_text()
    if before.count(EDIT_OLD) != 1:
        raise ValueError(f"missing or ambiguous source edit target: {EDIT_FILE}")
    after = before.replace(EDIT_OLD, f"{EDIT_OLD} {EDIT_MARKER}")
    code.chmod(0o644)
    code.write_text(after)
    (prep / "source.diff").write_text(file_diff(before, after, EDIT_FILE))

    dep_src = paths["dependency-update"]
    lock = dep_src / "Cargo.lock"
    lock.chmod(0o644)
    before = lock.read_text()
    cargo_env = {**measure.ENV, "CARGO_HOME": str(prep / "cargo-home"), "CARGO_NET_OFFLINE": "false"}
    command_output(prep, "cargo-version", [args.cargo, "--version"], env=cargo_env)
    command_output(prep, "cargo-update", [args.cargo, "update", "--package", f"{DEP}@{OLD}",
                                          "--precise", NEW], cwd=dep_src, env=cargo_env)
    return pin, paths, lock_delta(prep, before, lock.read_text())


def behavior(evidence, root, output, mode):
    exe = lifecycle.resolve(root, f"{output}/bin/bat")
    env = {"PATH": os.defpath, "LC_ALL": "C", "TERM": "dumb", "HOME": str(evidence), "COLUMNS": "100"}
    text = "bat rebuild probe\nplain second line\n"
    version = command_output(evidence, "bat-version", [str(exe), "--no-config", "--version"], env=env).strip()
    help_text = command_output(evidence, "bat-help", [str(exe), "--no-config", "--help"], env=env)
    plain = command_output(evidence, "bat-stdin", [str(exe), "--no-config", "--plain", "--color=never",
                           "--decorations=never", "--paging=never", "-"],
                           env=env, input=text.encode())
    if version != f"bat {BAT_VERSION}" or plain != text or (EDIT_MARKER in help_text) != (mode == "source-edit"):
        raise ValueError("Bat version, stdin behavior, or help marker disagrees with the expected revision")
    return {"version": version, "help": help_text, "plain": plain}


def preflight(prep, args, config, paths, plans):
    refs = {}
    for mode, checkout in paths.items():
        dest = prep / f"preflight-{mode}"
        dest.mkdir()
        staged, _ = lifecycle.logged(dest, "stage", "store", "add", *stage_args(checkout))
        staged = measure.store_path(staged)
        lock = tomllib.loads((checkout / "Cargo.lock").read_text())["package"]
        info = refs[mode] = {"stagedSource": staged, "routes": {}}
        for route in ROUTES:
            evidence = dest / route
            evidence.mkdir()
            flags = nix_args(config, staged, args.jobs, route, generated=plans[mode].get(route))
            settings = [*lifecycle.LOCAL, *ifd(route == "unit"), *lifecycle.build_flags(args)]
            output, seconds = lifecycle.logged(evidence, "build", "build", *settings, *flags, route)
            output = measure.store_path(output)
            ref = info["routes"][route] = {"seconds": seconds, "identity": lifecycle.identity(Path("/"), output, ("bat",)),
                                           "behavior": behavior(evidence, Path("/"), output, mode)}
            attrs = (route, *{"unit": ("plan",), "crane": ("craneDeps",)}.get(route, ()))
            roots = ref["derivations"] = {a: measure.store_path(lifecycle.logged(
                evidence, f"eval-{a}", "eval", *ifd(route == "unit"), *flags, "--raw", f"{a}.drvPath")[0]) for a in attrs}
            graph_text, _ = lifecycle.logged(evidence, "graph", "derivation", "show", "--recursive",
                                             *ifd(route == "unit"), *flags, *attrs)
            graph = json.loads(graph_text)["derivations"]
            lifecycle.save(evidence / "graph.json", graph)
            paths_needed, deferred, blocked, measured, crates = boundary(graph, roots, lock, staged)
            if deferred:
                resolved, _ = lifecycle.logged(evidence, "resolve-boundary", "build", *OFFLINE, "--max-jobs", "0",
                                               "--no-link", "--print-out-paths", *deferred)
                paths_needed.update(map(measure.store_path, resolved.splitlines()))
            ref.update(frontier=sorted(paths_needed), blocked=sorted(blocked | {output}), scheduledDrvs=sorted(measured),
                       crateDrvs=sorted(crates), lockedPackages=len(lock))
            if mode == "cold" and route == "unit":
                plan, _ = lifecycle.logged(evidence, "build-plan", "build", *settings, *flags, "plan")
                shutil.copyfile(measure.store_path(plan), prep / "unit-plan.json")
        if any(r["behavior"] != info["routes"]["unit"]["behavior"] for r in info["routes"].values()):
            raise ValueError(f"cross-route Bat behavior differs for {mode}; see {dest}")
        lifecycle.save(dest / "reference.json", info)

    base, src, dep = (refs[m] for m in MODES)
    dep_layers = [r["routes"]["crane"]["derivations"]["craneDeps"] for r in (base, src, dep)]
    if dep_layers[0] != dep_layers[1]:
        raise ValueError("source-only edit changed Crane's dependency derivation")
    if dep_layers[0] == dep_layers[2]:
        raise ValueError("dependency update did not invalidate Crane's dependency derivation")
    if base["routes"]["unit"]["behavior"] != dep["routes"]["unit"]["behavior"]:
        raise ValueError("dependency-only update unexpectedly changed the behavior probes")
    for route in ROUTES:
        orig = base["routes"][route]["identity"]
        modified = src["routes"][route]["identity"]
        if orig["path"] == modified["path"] or orig["binaries"] == modified["binaries"]:
            raise ValueError(f"{route} source edit did not change both output path and binary")
        if orig["path"] == dep["routes"][route]["identity"]["path"]:
            raise ValueError(f"{route} dependency update did not change the output path")
    return refs


def copy_inputs(directory, root, paths):
    if paths:
        (directory / "copied-inputs.paths").write_text("\n".join(sorted(paths)) + "\n")
        lifecycle.logged(directory, "copy-inputs", "copy", "--to", measure.store_uri(root),
                         "--option", "require-sigs", "false", "--option", "auto-optimise-store", "false", *sorted(paths))


def inventory(root):
    return set(lifecycle.nix("path-info", "--store", measure.store_uri(root), "--all").splitlines())


def remove_store(root):
    # The store paths can be read-only. Never chmod files hardlinked to a seed.
    for directory, _, _ in os.walk(root):
        Path(directory).chmod(0o700)
    if root.exists():
        shutil.rmtree(root)


def cargo_compiles(evidence, build_offset):
    owners = {}
    with (evidence / "events.jsonl").open() as log:
        for record in map(json.loads, log):
            line = record["line"]
            if not line.startswith("@nix "):
                continue
            event = json.loads(line[5:])
            fields = event.get("fields", [])
            if event.get("action") == "start" and event.get("type") == 105:
                owners[event["id"]] = fields[0]
            if event.get("action") != "result" or event.get("type") != 101 or not fields:
                continue
            match = COMPILING.match(ANSI.sub("", fields[0]))
            if match:
                yield {"crate": match[1], "version": match[2], "drvPath": owners.get(event["id"]),
                       "seconds": build_offset + record["seconds"]}


def check_activity(evidence, mode, route, ref, base, result):
    cold = mode in TRIAL_MODES[:2]
    roots = ref["derivations"]
    offset = result["buildLogOffsetSeconds"]
    starts = result["buildStarts"] = list(measure.build_starts(evidence))
    for event in starts:
        event["seconds"] += offset
    built = {event["drvPath"] for event in starts}
    if unexpected := built - set(ref["scheduledDrvs"]):
        raise ValueError(f"builds escaped the prepared graph boundary: {sorted(unexpected)}")
    if roots[route] not in built:
        raise ValueError(f"did not build the expected {route} output")

    if route != "crane":
        if route == "unit" and (roots["plan"] in built) != (mode != "cold-existing-plan"):
            raise ValueError("unit2nix IFD activity disagrees with the selected plan mode")
        crate_drvs = set(ref["crateDrvs"])
        crate_events = [event for event in starts if event["drvPath"] in crate_drvs]
        rebuilt = built & crate_drvs
        if not crate_events or (cold and not crate_drvs <= built):
            raise ValueError(f"{route} did not build all expected cold crates or had no crate activity")
        if not cold and rebuilt & set(base["crateDrvs"]):
            raise ValueError(f"{route} rebuilt an unchanged crate derivation")
        if mode == "source-edit" and route == "unit" and rebuilt != {roots["unit"]}:
            raise ValueError(f"{route} rebuilt more than Bat for a source-only edit: {sorted(rebuilt)}")
        if mode == "dependency-update" and not any(name(p).endswith(f"{DEP}-{NEW}") for p in rebuilt):
            raise ValueError(f"{route} did not compile updated {DEP} {NEW}")
        result["crateBuilds"] = sorted(rebuilt)
        result["firstCrateSeconds"] = crate_events[0]["seconds"]
    else:
        if (roots["craneDeps"] in built) != (mode != "source-edit"):
            raise ValueError("Crane dependency-layer activity disagrees with the revision")
        compiles = result["cargoCompiles"] = list(cargo_compiles(evidence, offset))
        app = [c for c in compiles if c["drvPath"] == roots["crane"]]
        deps = [c for c in compiles if c["drvPath"] == roots["craneDeps"]]
        if not any(c["crate"] == "bat" and c["version"] == BAT_VERSION for c in app):
            raise ValueError("Crane final build log has no Cargo Bat compilation")
        if mode == "source-edit" and (deps or any(c["crate"] != "bat" for c in app)):
            raise ValueError("warm Crane source edit recompiled dependencies")
        version = NEW if mode == "dependency-update" else OLD
        if mode != "source-edit" and not any(c["crate"] == DEP and c["version"] == version for c in deps):
            raise ValueError(f"Crane dependency layer did not compile {DEP} {version}")
        result["firstCrateSeconds"] = min(c["seconds"] for c in [*deps, *app])


def trial(evidence, mode, route, args, config, checkout, seed, refs, additions, forbidden, planner):
    evidence.mkdir()
    root = evidence / "store"
    root.mkdir()
    result = {"route": route, "mode": mode, "passed": False}
    revision = "cold" if mode == "cold-existing-plan" else mode
    ref = refs[revision]["routes"][route]
    replay = mode == "cold-existing-plan"
    try:
        measure.clone_store(seed, root)
        copy_inputs(evidence, root, additions)
        seeded = inventory(root)
        (evidence / "before.paths").write_text("\n".join(sorted(seeded)) + "\n")
        if leak := seeded & forbidden:
            raise ValueError(f"measured or staged output already present: {sorted(leak)}")
        source_args = stage_args(checkout)
        # Time from local immutable checkout import until the build returns a
        # runnable output. The seed clone/import and verification are untimed.
        start = time.monotonic()
        source = measure.store_path(command_output(evidence, "stage", measure.NIX + [
            "store", "add", *offline_store(root), *source_args], env=measure.ENV))
        result["stagingSeconds"] = time.monotonic() - start
        if source != refs[revision]["stagedSource"]:
            raise ValueError("staged source differs from preflight")
        result["source"] = source
        generated = None
        result["externalPlanningSeconds"] = 0
        if route in GENERATORS:
            expected_plan = planner.plans[revision][route]
            if mode in ("cold", "dependency-update"):
                plan_start = time.monotonic()
                generated = planner.generate(route, checkout, evidence / "generated-plan")
                result["externalPlanningSeconds"] = time.monotonic() - plan_start
                actual = {p.name: p.read_bytes() for p in generated.iterdir()}
                expected = {p.name: p.read_bytes() for p in expected_plan.iterdir()}
                if actual != expected:
                    raise ValueError(f"{route} regenerated plan differs from preflight")
            else:
                generated = expected_plan
        flags = nix_args(config, source, args.jobs, route, generated=generated,
                         plan_file=config["existingUnitPlan"] if replay and route == "unit" else None)
        cmd = measure.NIX + ["build", *offline_store(root), *ifd(route == "unit" and not replay), "-L",
                             *lifecycle.build_flags(args), "--log-format", "internal-json", *flags, route]
        lifecycle.save(evidence / "build.command.json", cmd)
        build_offset = time.monotonic() - start
        status, elapsed = measure.timed_build(cmd, evidence)
        result.update(status=status, buildSeconds=elapsed, seconds=build_offset + elapsed,
                      buildLogOffsetSeconds=build_offset)
        if status:
            raise RuntimeError(f"Nix build exited {status}; see events.jsonl")
        out = measure.store_path((evidence / "output.paths").read_text())
        result["identity"] = lifecycle.identity(root, out, ("bat",))
        if result["identity"] != ref["identity"]:
            raise ValueError("output store path, binary SHA-256, or runtime NAR hashes differ from preflight")
        result["behavior"] = behavior(evidence, root, out, revision)
        if result["behavior"] != ref["behavior"]:
            raise ValueError("runtime behavior differs from preflight")
        check_activity(evidence, mode, route, ref, refs["cold"]["routes"][route], result)
        result["passed"] = True
    except ERRORS as exc:
        result["error"] = str(exc)
    finally:
        lifecycle.save(evidence / "result.json", result)
        print(f"{evidence.name}: {result.get('seconds', 0):.3f}s ({'pass' if result['passed'] else result.get('error', 'interrupted')})",
              flush=True)
    return result


def run(work, args, report):
    prep = work / "preparation"
    prep.mkdir()
    revision, snapshot = lifecycle.frozen(prep, None)
    adapter = prep / "default.nix"
    shutil.copyfile(HERE / "default.nix", adapter)
    comparator = prep / "comparators.nix"
    shutil.copyfile(HERE / comparator.name, comparator)
    crane_text, _ = lifecycle.logged(prep, "prefetch-crane", "flake", "prefetch", "--json", CRANE)
    crane = measure.store_path(json.loads(crane_text)["storePath"])
    pin, checkouts_by_mode, delta = checkouts(prep, args, snapshot)
    planner = prepare_plans(prep, snapshot, lifecycle.build_flags(args), checkouts_by_mode)
    config = {"checkoutRevision": revision, "snapshot": snapshot, "adapter": str(adapter), "cranePin": CRANE,
              "comparatorAdapter": str(comparator), "cargo2nixSource": planner.cargo2nix_src,
              "existingUnitPlan": str(prep / "unit-plan.json"),
              "craneSource": crane, "batRevision": BAT_REV, "batVersion": BAT_VERSION, "batNarHash": BAT_NAR,
              "batSource": pin, "dependencyChange": delta}
    report["config"] = config
    refs = preflight(prep, args, config, checkouts_by_mode, planner.plans)
    report["references"] = refs

    text, _ = lifecycle.logged(prep, "flake-inputs", "flake", "archive", "--json", f"path:{snapshot}")
    pins = {*lifecycle.flake_paths(json.loads(text)), snapshot, crane, *planner.pins}
    base_frontier = set().union(*(r["frontier"] for r in refs["cold"]["routes"].values()))
    additions = {(m, r): set(refs[m]["routes"][r]["frontier"]) - base_frontier for m in MODES for r in ROUTES}
    for route in ROUTES:
        if additions["source-edit", route]:
            raise ValueError(f"{route} source edit required new bootstrap inputs: {sorted(additions['source-edit', route])}")
        extra = additions["dependency-update", route]
        if not extra or any(f"{DEP}-{NEW}" not in name(p) for p in extra):
            raise ValueError(f"{route} dependency update added unexpected inputs: {sorted(extra)}")

    seed = prep / "seed-store"
    copy_inputs(prep, seed, base_frontier | pins)
    cold_inventory = inventory(seed)
    (prep / "seed.paths").write_text("\n".join(sorted(cold_inventory)) + "\n")
    forbidden = set().union(*(r["blocked"] for ref in refs.values() for r in ref["routes"].values()))
    if leak := cold_inventory & forbidden:
        raise ValueError(f"cold seed contains preflight artifacts: {sorted(leak)}")
    lifecycle.save(work / "results.json", report)

    for block in range(1, args.blocks + 1):
        dest = work / f"block-{block:02d}"
        dest.mkdir()
        row = {"block": block, "trials": [], "competitorMinusUnitSeconds": {}}
        report["blocks"].append(row)
        warmed = {}
        try:
            for count, mode in enumerate(TRIAL_MODES):
                cold = mode in TRIAL_MODES[:2]
                revision = "cold" if mode == "cold-existing-plan" else mode
                shift = (block - 1 + count) % len(ROUTES)
                order = ROUTES[shift:] + ROUTES[:shift]
                passed = {}
                for route in order:
                    evidence = dest / f"{mode}-{route}"
                    root = evidence / "store"
                    if mode == "cold":
                        warmed[route] = root
                    try:
                        # The two edits are independent clones of the same
                        # successful base trial, never warmed from each other.
                        denied = forbidden if cold else forbidden - set(refs["cold"]["routes"][route]["blocked"])
                        if not cold and route not in warmed:
                            continue
                        record = trial(evidence, mode, route, args, config, checkouts_by_mode[revision],
                                       seed if cold else warmed[route], refs, additions[revision, route], denied, planner)
                        row["trials"].append(record)
                        lifecycle.save(work / "results.json", report)
                        if record["passed"]:
                            passed[route] = record["seconds"]
                        elif mode == "cold":
                            remove_store(warmed.pop(route))
                    finally:
                        if mode != "cold":
                            remove_store(root)
                row["competitorMinusUnitSeconds"][mode] = {
                    r: passed[r] - passed["unit"] for r in ROUTES[1:] if r in passed and "unit" in passed
                }
                lifecycle.save(work / "results.json", report)
        finally:
            for root in warmed.values():
                remove_store(root)
    report["summary"] = {}
    for mode in TRIAL_MODES:
        samples = {r: [t for b in report["blocks"] for t in b["trials"]
                       if t["mode"] == mode and t["route"] == r and t["passed"]] for r in ROUTES}
        pairs = {r: [d[r] for b in report["blocks"] if r in (d := b["competitorMinusUnitSeconds"][mode])]
                 for r in ROUTES[1:]}
        report["summary"][mode] = {
            "paired": {r: {"n": len(d), "medianSeconds": median(d) if d else None, "seconds": d}
                       for r, d in pairs.items()},
            "routes": {r: ({"n": len(ts), "medianSeconds": median(t["seconds"] for t in ts),
                            "medianExternalPlanningSeconds": median(t["externalPlanningSeconds"] for t in ts),
                            "medianFirstCrateSeconds": median(t["firstCrateSeconds"] for t in ts)} if ts else {"n": 0})
                       for r, ts in samples.items()},
        }
    report["passed"] = all(s["n"] == args.blocks for mode in report["summary"].values() for s in mode["routes"].values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, help="new evidence directory outside this repository")
    parser.add_argument("--blocks", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--cores", type=int, default=2)
    parser.add_argument("--prepared-sources", type=Path, help="optional fanout sources.json with its pinned Bat path in the host store")
    parser.add_argument("--cargo", default="cargo", help="Cargo executable for the untimed precise lock update")
    args = parser.parse_args()
    if min(args.blocks, args.jobs, args.cores) < 1:
        parser.error("blocks, jobs and cores must be positive")
    nix_version = lifecycle.nix("--version")
    if sys.platform != "linux" or platform.machine() != "x86_64" or nix_version != "nix (Nix) 2.36.0":
        parser.error("requires Nix 2.36.0 on x86_64 Linux")
    work = args.work.resolve()
    if work.exists() or work.is_relative_to(lifecycle.ROOT):
        parser.error("work must be a new directory outside the repository")
    work.mkdir(parents=True)
    report = {"passed": False, "requestedBlocks": args.blocks, "blocks": [], "jobs": args.jobs, "cores": args.cores,
              "nixVersion": nix_version, "host": platform.uname()._asdict(), "cpuAffinity": sorted(os.sched_getaffinity(0)),
              "timing": {"total": "local pinned checkout store import through successful Nix output; includes plan generation when needed, evaluation and builds",
                         "excluded": ["network acquisition", "shared tool bootstrap", "preflight", "edit and lock preparation",
                                      "seed cloning and source frontier import", "identity and behavior verification"],
                         "firstCrate": {"unit/crate/cargo": "first crate derivation actBuild start (including Bat)",
                                        "crane": "first Cargo Compiling line in either Crane build"}}}
    try:
        run(work, args, report)
    except ERRORS as exc:
        report["error"] = str(exc)
        print(report["error"], file=sys.stderr, flush=True)
    finally:
        lifecycle.save(work / "results.json", report)
        remove_store(work / "preparation/seed-store")
    print(work / "results.json", flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
