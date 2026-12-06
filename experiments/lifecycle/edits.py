#!/usr/bin/env python3
"""Measure four independent edits against warm private stores (x86_64 Linux, Nix 2.36)."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
from statistics import median
import subprocess
import sys
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FIXTURE = HERE / "edit-fixture"
COMPARISON = HERE.parent / "rebuild-comparison"
measure = SimpleNamespace(**runpy.run_path(str(COMPARISON / "measure.py")))

NIX = ["nix", "--extra-experimental-features", "nix-command flakes"]
LOCAL = ["--option", "builders", "", "--option", "allow-import-from-derivation", "false"]
CARGO2NIX = "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657"
ROUTES = {"unit": "static unit2nix", "crate": "crate2nix", "cargo": "cargo2nix"}
A, B, SHARED, LEAF = "edit-app-a", "edit-app-b", "edit-shared", "edit-leaf"
BINARIES = (A, B)
PACKAGES = (*BINARIES, SHARED, LEAF)
EDITS = {
    "noop": None,
    "binary": (f"{A}/src/main.rs", '"a/base ', '"a/edit '),
    "shared": (f"{SHARED}/src/lib.rs", '"shared/base"', '"shared/edit"'),
    "feature": (f"{A}/Cargo.toml", '["edit-leaf/alpha"]', '["edit-leaf/gamma"]'),
}
EXPECTED = {"noop": [], "binary": [A], "shared": [A, B, SHARED], "feature": [A, LEAF]}
CRATE_DRV = re.compile(r"(?:rust_|crate-)(edit-[a-z-]+)-0\.1\.0\.drv")
STORE = "/nix/store/"


def capture(command, stem, **kwargs):
    """Capture an untimed preparation step (or time a generator explicitly)."""
    measure.write_json(stem.with_suffix(".command.json"), command)
    stdout = stem.with_suffix(".stdout")
    stderr = stem.with_suffix(".stderr")
    with stdout.open("wb") as out, stderr.open("wb") as err:
        start = time.monotonic()
        code = subprocess.run(command, stdout=out, stderr=err, **kwargs).returncode
        seconds = time.monotonic() - start
    if code:
        raise ValueError(f"{command[0]} exited {code}; see {stderr}")
    return stdout.read_text(encoding="utf-8").strip(), seconds


def frozen_checkout(work):
    revision = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()
    source = work / "checkout"
    source.mkdir()
    with subprocess.Popen(["git", "-C", str(REPO), "archive", revision], stdout=subprocess.PIPE) as git:
        with git.stdout:
            subprocess.run(["tar", "-xf", "-", "-C", str(source)], stdin=git.stdout, check=True)
        if git.wait():
            raise ValueError("git archive failed")
    snapshot, _ = capture(NIX + ["store", "add", "--mode", "nar", "--name", "source", str(source)], work / "snapshot")
    return {"revision": revision, "snapshot": measure.store_path(snapshot)}


def make_sources(work):
    sources = {}
    for mode, edit in EDITS.items():
        source = work / "sources" / mode / "source"
        source.mkdir(parents=True)
        for name in ("Cargo.toml", "Cargo.lock"):
            shutil.copyfile(FIXTURE / name, source / name)
        for package in PACKAGES:
            (source / package / "src").mkdir(parents=True)
            shutil.copyfile(FIXTURE / package / "Cargo.toml", source / package / "Cargo.toml")
            filename = "main.rs" if package in BINARIES else "lib.rs"
            shutil.copyfile(FIXTURE / package / "src" / filename, source / package / "src" / filename)
        if edit:
            path, old, new = edit
            target = source / path
            original = target.read_bytes()
            if original.count(old.encode()) != 1:
                raise ValueError(f"expected exactly one edit marker in {path}")
            target.write_bytes(original.replace(old.encode(), new.encode()))
        sources[mode] = source
    return sources


def expected_stdout(mode):
    shared = "edit" if mode == "shared" else "base"
    app = "edit" if mode == "binary" else "base"
    leaf = "gamma" if mode == "feature" else "alpha"
    return {A: f"a/{app} shared/{shared} {leaf}\n", B: f"b/base shared/{shared} beta\n"}


def check_plan(path, member, mode):
    """Check the resolved closure and exact feature sets, not just a text diff."""
    plan = json.loads(path.read_text())
    crates = plan["crates"]
    by_name = {crate["crateName"]: crate for crate in crates.values()}
    root = plan["workspaceMembers"][member]
    if len(crates) != 3 or set(by_name) != {member, LEAF, SHARED} or plan["roots"] != [root]:
        raise ValueError(f"unexpected roots or crate closure in {path}")
    leaf = "beta" if member == B else "gamma" if mode == "feature" else "alpha"
    expected = {member: ["default"], LEAF: [leaf], SHARED: []}
    actual = {name: sorted(crate["features"]) for name, crate in by_name.items()}
    if actual != expected:
        raise ValueError(f"unexpected Cargo features in {path}: {actual} != {expected}")
    dependencies = {name: sorted(crates[dep["packageId"]]["crateName"] for dep in crate["dependencies"])
                    for name, crate in by_name.items()}
    if dependencies != {member: sorted([LEAF, SHARED]), LEAF: [], SHARED: []}:
        raise ValueError(f"unexpected dependencies in {path}: {dependencies}")
    return actual


def nix_args(expression, pins, source, **inputs):
    values = {**pins, "source": str(source), **inputs}
    return ["--impure", "-f", str(expression),
            *(arg for name, value in values.items() for arg in ("--argstr", name, str(value)))]


def generation(work, prep, variables, sources, crate_sources, reference, report, routes, limits):
    build = NIX + ["build", "--no-link", "--print-out-paths", *LOCAL, *limits]
    # Bootstrap tools off the generation clock. Only the planner's own Nix
    # invocation (evaluation + realization) is timed and its cache hits recorded.
    result, _ = capture(build + variables["noop"] + ["unit2nix"], prep / "unit2nix-tool", env=measure.ENV)
    report["tools"]["unit2nix"] = measure.store_path(result)
    if "crate" in routes:
        result, _ = capture(build + variables["noop"] + ["crate2nix"], prep / "crate2nix-tool", env=measure.ENV)
        crate2nix = measure.store_path(result) + "/bin/crate2nix"
        report["tools"]["crate2nix"] = crate2nix
    if "cargo" in routes:
        result, _ = capture(build + [f"path:{report['tools']['cargo2nixSource']}#cargo2nix"], prep / "cargo2nix-tool", env=measure.ENV)
        cargo2nix = measure.store_path(result) + "/bin/cargo2nix"
        report["tools"]["cargo2nix"] = cargo2nix
    if "crate" in routes or "cargo" in routes:
        result, _ = capture(build + variables["noop"] + ["toolchain"], prep / "generator-toolchain", env=measure.ENV)
        report["tools"]["compiler"] = measure.store_path(result)
        generators_env = {**measure.ENV, "PATH": result + "/bin:" + os.environ["PATH"],
                          "CARGO_HOME": str(work / "generator-home"), "CARGO_NET_OFFLINE": "true"}

    for mode in EDITS:
        result, _ = capture(build + variables[mode] + ["reference"], prep / f"native-{mode}", env=measure.ENV)
        output = Path(measure.store_path(result))
        reference[mode] = {name: (output / f"{name}.stdout").read_text() for name in BINARIES}
        if reference[mode] != expected_stdout(mode):
            raise ValueError(f"native Cargo output differs from the fixture oracle for {mode}: {reference[mode]}")

    for mode in ("noop", "feature"):
        artifacts = work / "generated" / mode
        artifacts.mkdir(parents=True)
        report["generation"][mode] = gen = {"unit": {}}
        for member in BINARIES:
            evidence = prep / f"generate-unit-{mode}-{member}"
            evidence.mkdir()
            command = build + ["--log-format", "internal-json"] + variables[mode] + [f"plans.{member}"]
            measure.write_json(evidence / "command.json", command)
            status, seconds = measure.timed_build(command, evidence)
            entry = {"seconds": seconds, "status": status, "buildStarts": list(measure.build_starts(evidence))}
            gen["unit"][member] = entry
            if status:
                raise ValueError(f"unit2nix planner exited {status}; see {evidence / 'events.jsonl'}")
            path = measure.store_path((evidence / "output.paths").read_text())
            destination = artifacts / f"{member}.json"
            shutil.copyfile(path, destination)
            entry.update({"outputPath": path, "features": check_plan(destination, member, mode)})

        if "crate" in routes:
            _, seconds = capture([crate2nix, "generate", "-o", "Crate2nix.nix"], prep / f"generate-crate-{mode}",
                                 cwd=crate_sources[mode], env=generators_env)
            gen["crate"] = {"seconds": seconds}
        if "cargo" in routes:
            _, seconds = capture([cargo2nix, "--locked"], prep / f"generate-cargo-{mode}",
                                 cwd=sources[mode], env=generators_env)
            gen["cargo"] = {"seconds": seconds}
            shutil.move(sources[mode] / "Cargo.nix", artifacts / "Cargo.nix")
        for source in (sources[mode], crate_sources.get(mode, sources[mode])):
            if (source / "Cargo.lock").read_bytes() != (FIXTURE / "Cargo.lock").read_bytes():
                raise ValueError(f"a generator rewrote {source / 'Cargo.lock'}")

    if "crate" in routes:
        for mode in ("binary", "shared"):
            shutil.copyfile(crate_sources["noop"] / "Crate2nix.nix", crate_sources[mode] / "Crate2nix.nix")


def fixture_name(drv):
    match = CRATE_DRV.fullmatch(drv.partition("-")[2])
    return match[1] if match and match[1] in PACKAGES else None


def graph_inputs(work, prep, routes, build_args, pins, limits, report):
    """Realize/copy non-experiment inputs, but never host-built fixture outputs."""
    boundary = set()
    seed_paths = set(pins.values()) - {""}
    graphs = report["graphs"]
    for route in routes:
        graphs[route] = {}
        for mode in EDITS:
            label = f"graph-{route}-{mode}"
            text, _ = capture(NIX + ["derivation", "show", "--recursive", *LOCAL,
                                     *build_args[mode], f"builds.{route}"], prep / label, env=measure.ENV)
            derivations = json.loads(text)["derivations"]
            aggregate = f"edit-aggregate-{route}.drv"
            measured = {key: fixture_name(key) or "aggregate" for key in derivations
                        if fixture_name(key) or key.partition("-")[2] == aggregate}
            counts = Counter(measured.values())
            if set(counts) != {*PACKAGES, "aggregate"} or counts["aggregate"] != 1:
                raise ValueError(f"{label}: incomplete fixture graph: {counts}")
            if route == "unit" and counts != Counter([*PACKAGES, LEAF, "aggregate"]):
                raise ValueError(f"{label}: expected one shared build and two leaf configurations: {counts}")
            graphs[route][mode] = {STORE + key: name for key, name in measured.items()}
            if route == "unit" and mode != "noop":
                delta = measured_delta(graphs[route][mode], graphs[route]["noop"])
                if sorted(name for name in delta.values() if name != "aggregate") != sorted(EXPECTED[mode]):
                    raise ValueError(f"{label}: incorrect static graph delta: {delta}")
            for key in measured:
                inputs = derivations[key]["inputs"]
                seed_paths.update(STORE + src for src in inputs["srcs"])
                boundary.update(STORE + dep + "^" + ",".join(sorted(required["outputs"]))
                                for dep, required in inputs["drvs"].items() if dep not in measured)
    if boundary:
        result, _ = capture(NIX + ["build", "--no-link", "--print-out-paths", *LOCAL, *limits, *sorted(boundary)],
                            prep / "realize-inputs", env=measure.ENV)
        seed_paths.update(map(measure.store_path, result.splitlines()))
    seed = work / "seed"
    paths = sorted(seed_paths)
    (work / "seed.paths").write_text("\n".join(paths) + "\n")
    capture(NIX + ["copy", "--to", measure.store_uri(seed), *paths], prep / "seed-copy", env=measure.ENV)
    inventory, _ = capture(NIX + ["path-info", "--all", "--store", measure.store_uri(seed)], prep / "seed-inventory", env=measure.ENV)
    for path in inventory.splitlines():
        name = Path(path).name
        if not name.endswith(".drv") and (fixture_name(name + ".drv") or "-edit-aggregate-" in name):
            raise ValueError(f"seed contains a measured output: {path}")
    return seed


def measured_delta(graph, warm):
    return {drv: name for drv, name in graph.items() if drv not in warm}


def measure_build(root, route, build_args, limits, expected, reference, result):
    uri = measure.store_uri(root)
    command = NIX + ["build", "--store", uri, "--eval-store", uri,
                     "--no-link", "--print-out-paths", "--log-format", "internal-json",
                     *measure.ISOLATION, *limits, *build_args, f"builds.{route}"]
    measure.write_json(root / "command.json", command)
    result["status"], result["seconds"] = measure.timed_build(command, root)
    result["buildStarts"] = starts = list(measure.build_starts(root))
    result["expectedDrvStarts"] = dict(sorted(expected.items()))
    actual = Counter(entry["drvPath"] for entry in starts)
    result["crateBuilds"] = [name for entry in starts if (name := fixture_name(Path(entry["drvPath"]).name))]
    if actual != Counter(expected.keys()):
        missing = sorted((Counter(expected.keys()) - actual).elements())
        extra = sorted((actual - Counter(expected.keys())).elements())
        result["errors"].append(f"build starts differ; missing={missing}, unexpected={extra}")
    if result["status"]:
        result["errors"].append(f"nix build exited {result['status']}; see {root / 'events.jsonl'}")
        return
    path = measure.store_path((root / "output.paths").read_text())
    result["outputPath"] = path
    outputs = result["binaries"] = {}
    for name in BINARIES:
        executable = measure.private_file(root, path, name)
        stdout = subprocess.run([str(executable)], check=True, capture_output=True, env=measure.ENV).stdout
        (root / f"{name}.stdout").write_bytes(stdout)
        outputs[name] = {"sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                         "stdout": stdout.decode("utf-8")}
        if outputs[name]["stdout"] != reference[name]:
            result["errors"].append(f"{name} stdout does not match native Cargo: {stdout!r}")


def check_hashes(mode, result, warm):
    unchanged = result["unchangedHashes"] = {}
    for name in BINARIES:
        equal = result["binaries"][name]["sha256"] == warm["binaries"][name]["sha256"]
        unchanged[name] = equal
        # All routes must reuse bytes of a binary whose derivation did not run.
        # Static unit2nix also has an exact, independent change oracle.
        if name not in result["crateBuilds"] and not equal:
            result["errors"].append(f"unrebuilt {name} changed SHA-256")
        if result["route"] == "unit" and equal == (name in EXPECTED[mode]):
            result["errors"].append(f"{name} SHA-256 did not change exactly when expected")
    if mode == "noop" and result["outputPath"] != warm["outputPath"]:
        result["errors"].append("no-op changed the aggregate output path")


def run(work, args, report, routes):
    prep = work / "preparation"
    prep.mkdir()
    report.update(frozen_checkout(work))
    snapshot = report["snapshot"]
    archive, _ = capture(NIX + ["flake", "archive", "--json", f"path:{snapshot}"], prep / "snapshot-inputs", env=measure.ENV)
    nixpkgs = measure.store_path(json.loads(archive)["inputs"]["nixpkgs"]["path"])
    pins = {"snapshot": snapshot, "nixpkgs": nixpkgs}
    report["nixpkgs"] = nixpkgs
    if "cargo" in routes:
        archive, _ = capture(NIX + ["flake", "archive", "--json", CARGO2NIX], prep / "cargo2nix-inputs", env=measure.ENV)
        pins["cargo2nix"] = report["tools"]["cargo2nixSource"] = measure.store_path(json.loads(archive)["path"])
        report["tools"]["cargo2nixPin"] = CARGO2NIX
    expression = work / "build.nix"
    shutil.copyfile(FIXTURE / "build.nix", expression)
    sources = make_sources(work)
    # Only crate2nix needs its generated expression adjacent to the manifests.
    # Keep it out of the other routes' source inputs.
    crate_sources = {}
    if "crate" in routes:
        for mode, source in sources.items():
            target = work / "crate-sources" / mode / "source"
            shutil.copytree(source, target)
            crate_sources[mode] = target
    limits = ["--max-jobs", str(args.jobs), "--cores", str(args.cores)]
    variables = {mode: nix_args(expression, pins, source) for mode, source in sources.items()}
    print("Preparing native Cargo references and static plans", flush=True)
    generation(work, prep, variables, sources, crate_sources, report["nativeCargo"], report, routes, limits)
    build_args = {}
    for mode, source in sources.items():
        plan = "feature" if mode == "feature" else "noop"
        artifacts = work / "generated" / plan
        build_args[mode] = nix_args(expression, pins, source, unitPlans=artifacts,
                                   crateSource=crate_sources.get(mode, ""), cargoPlan=artifacts / "Cargo.nix")
    print("Preparing private store inputs", flush=True)
    seed = graph_inputs(work, prep, routes, build_args, pins, limits, report)
    graphs, warm = report["graphs"], report["warm"]
    for route in routes:
        root = work / f"warm-{route}"
        root.mkdir()
        measure.clone_store(seed, root)
        entry = warm[route] = {"route": route, "errors": []}
        measure_build(root, route, build_args["noop"], limits, graphs[route]["noop"], report["nativeCargo"]["noop"], entry)
        if entry["errors"]:
            raise ValueError(f"{ROUTES[route]} warm-up failed: {'; '.join(entry['errors'])}")

    # Rotate the full matrix, keeping all timings serial and every trial a
    # fresh clone of the same route-specific baseline, never a prior edit.
    matrix = [(route, mode) for mode in EDITS for route in routes]
    for block in range(args.blocks):
        offset = block % len(matrix)
        for route, mode in matrix[offset:] + matrix[:offset]:
            label = f"block-{block + 1:02d}-{route}-{mode}"
            root = work / label
            root.mkdir()
            entry = {"route": route, "edit": mode, "block": block + 1, "directory": label, "errors": []}
            report["trials"].append(entry)
            try:
                measure.clone_store(work / f"warm-{route}", root)
                expected = measured_delta(graphs[route][mode], graphs[route]["noop"])
                measure_build(root, route, build_args[mode], limits, expected, report["nativeCargo"][mode], entry)
                if "binaries" in entry and len(entry["binaries"]) == len(BINARIES):
                    check_hashes(mode, entry, warm[route])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                entry["errors"].append(str(exc))
            measure.write_json(root / "result.json", entry)
            status = "FAIL" if entry["errors"] else "ok"
            print(f"{label}: {status}; crates: {', '.join(entry.get('crateBuilds', [])) or '(none)'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, metavar="WORK", help="new evidence directory outside the checkout")
    parser.add_argument("--blocks", type=int, default=3, help="repetitions of the complete edit matrix")
    parser.add_argument("--jobs", type=int, default=8, help="maximum parallel Nix builds")
    parser.add_argument("--cores", type=int, default=2, help="Nix cores per build")
    parser.add_argument("--unit-only", action="store_true", help="skip both comparison routes explicitly")
    args = parser.parse_args()
    if min(args.blocks, args.jobs, args.cores) < 1:
        parser.error("--blocks, --jobs and --cores must be positive")
    work = args.work.resolve()
    if work.exists() or work.is_relative_to(REPO):
        parser.error("WORK must be a new path outside the checkout")
    try:
        version = subprocess.check_output(NIX + ["--version"], text=True).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    if version != "nix (Nix) 2.36.0" or sys.platform != "linux" or os.uname().machine != "x86_64":
        parser.error("requires Nix 2.36.0 on x86_64 Linux")
    work.mkdir(parents=True, exist_ok=False)
    routes = ("unit",) if args.unit_only else tuple(ROUTES)
    report = {"nix": version, "blocks": args.blocks, "jobs": args.jobs, "cores": args.cores,
              "coverage": {name: route in routes for route, name in ROUTES.items()},
              "timing": "build includes Nix evaluation and local realization; excludes generation, seed/clone, and output checks",
              "planInputs": {mode: "feature" if mode == "feature" else "noop" for mode in EDITS},
              "edits": EDITS, "expectedStaticCrates": EXPECTED, "tools": {}, "nativeCargo": {},
              "generation": {}, "graphs": {}, "warm": {}, "trials": [], "errors": []}
    print(f"Evidence: {work}; coverage: {', '.join(ROUTES[route] for route in routes)}", flush=True)
    try:
        run(work, args, report, routes)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        report["errors"].append(str(exc))
        print(f"Preparation failed: {exc}", file=sys.stderr)
    report["passed"] = not (report["errors"] or any(trial["errors"] for trial in report["trials"]))
    measure.write_json(work / "results.json", report)
    for mode, values in report["generation"].items():
        for route, stats in values.items():
            if route == "unit":
                for member, entry in stats.items():
                    fresh = sum(item["kind"] == "planner" for item in entry["buildStarts"])
                    print(f"generation {route}/{mode}/{member}: {entry['seconds']:.3f}s ({fresh} planner starts)")
            else:
                print(f"generation {route}/{mode}: {stats['seconds']:.3f}s")
    for route in routes:
        for mode in EDITS:
            seconds = [entry["seconds"] for entry in report["trials"]
                       if entry["route"] == route and entry["edit"] == mode and not entry["errors"]]
            if seconds:
                print(f"build {route}/{mode}: median {median(seconds):.3f}s ({len(seconds)}/{args.blocks} passed)")
    print(f"{'PASS' if report['passed'] else 'FAIL'}: {work / 'results.json'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
