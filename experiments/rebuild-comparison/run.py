#!/usr/bin/env python3
"""Prepare the two-workspace rebuild comparison, then run isolated trials."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


HARNESS = Path(__file__).resolve().parent
REPO = HARNESS.parents[1]
ROUTES = ("unit", "crate", "cargo", "dynamic")
CARGO2NIX = "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657"
CRANE = "github:ipetkov/crane/8525580bc0316c39dbfa18bd09a1331e98c9e463"
LOCAL = ["--option", "builders", "", "--option", "allow-import-from-derivation", "false"]
OFFLINE = LOCAL + ["--option", "substituters", "", "--option", "secret-key-files", ""]
EDIT = Path("sample-lib/src/lib.rs")


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def logged(command, log, **kwargs):
    print(f"Preparing {log.stem}", flush=True)
    with log.open("w") as handle:
        try:
            return subprocess.check_output(command, text=True, stderr=handle, **kwargs).strip()
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"{command[0]} failed; see {log}") from exc


def store(root):
    return "local?root=" + str(root)


def store_add(path, name):
    return output("nix", "store", "add", "--mode", "nar", "--name", name, str(path))


def frozen_checkout(work):
    # Git archive excludes worktree metadata, ignored files, and local build outputs.
    revision = output("git", "-C", str(REPO), "rev-parse", "HEAD")
    source = work / "checkout"
    source.mkdir()
    with subprocess.Popen(["git", "-C", str(REPO), "archive", revision], stdout=subprocess.PIPE) as git:
        with git.stdout:
            subprocess.run(["tar", "-xf", "-", "-C", str(source)], stdin=git.stdout, check=True)
        if git.wait():
            raise RuntimeError("git archive failed")
    return revision, store_add(source, "source")


def edit_sample(path):
    target = path / EDIT
    old = b'format!("Hello, {name}!")'
    data = target.read_bytes()
    if data.count(old) != 1:
        raise RuntimeError(f"edit anchor changed in {target}")
    target.chmod(target.stat().st_mode | 0o200)
    target.write_bytes(data.replace(old, b'format!("Howdy, {name}!")'))


def generate(work, name, source, cargo2nix, crate2nix, env):
    target = work / name
    shutil.copytree(source, target, symlinks=True)
    target.chmod(target.stat().st_mode | 0o200)
    lock = target / "Cargo.lock"
    lock.chmod(lock.stat().st_mode | 0o200)
    start = time.monotonic()
    logged([crate2nix, "generate", "-o", "Crate2nix.nix"], work / f"{name}-crate2nix.log", cwd=target, env=env)
    crate_seconds = time.monotonic() - start
    if lock.read_bytes() != (source / "Cargo.lock").read_bytes():
        raise RuntimeError(f"crate2nix changed {name}/Cargo.lock")
    start = time.monotonic()
    logged([cargo2nix, "--locked"], work / f"{name}-cargo2nix.log", cwd=target, env=env)
    cargo_seconds = time.monotonic() - start
    if lock.read_bytes() != (source / "Cargo.lock").read_bytes():
        raise RuntimeError(f"cargo2nix changed {name}/Cargo.lock")
    return target, {"crate2nix": crate_seconds, "cargo2nix": cargo_seconds}


def flake_paths(archive):
    yield archive["path"]
    for value in archive.get("inputs", {}).values():
        yield from flake_paths(value)


def measured(name):
    name = name.removesuffix(".drv")
    return name.startswith(("rust_", "rebuild-", "batch-compare-", "fanout-")) or (
        name.startswith("crate-") and not name.endswith((".tar.gz", ".crate"))
    ) or name == "unit2nix-build-plan"


def seed_paths(graphs, pins):
    # Use only realized inputs at the boundary of the measured graphs, not their
    # outputs. Host preflight realizes this boundary before a private build.
    seed = set(pins)
    deferred = set()
    for key, drv in graphs.items():
        if not measured(key.partition("-")[2]):
            continue
        inputs = drv["inputs"]
        seed.update("/nix/store/" + path for path in inputs["srcs"])
        for dependency, required in inputs["drvs"].items():
            if measured(dependency.partition("-")[2]):
                continue
            for output_name in required["outputs"]:
                path = graphs[dependency]["outputs"][output_name].get("path")
                if path is None:
                    deferred.add(f"/nix/store/{dependency}^{output_name}")
                else:
                    seed.add("/nix/store/" + path)
    if deferred:
        seed.update(output("nix", "build", *OFFLINE, "--max-jobs", "0", "--no-link",
                           "--print-out-paths", *sorted(deferred)).splitlines())
    return sorted(seed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, help="new evidence directory outside the checkout")
    parser.add_argument("--noop-runs", type=int, default=3)
    parser.add_argument("--edit-runs", type=int, default=2)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--cores", type=int, default=2)
    parser.add_argument("--with-crane", action="store_true", help="include the pinned Crane dependency-layer route")
    args = parser.parse_args()
    routes = (*ROUTES, "crane") if args.with_crane else ROUTES
    work = args.work.resolve()
    if work.is_relative_to(REPO) or min(args.noop_runs, args.edit_runs, args.jobs, args.cores) < 1:
        parser.error("use an evidence directory outside the checkout and positive counts")
    version = output("nix", "--version")
    if version != "nix (Nix) 2.36.0" or os.uname().machine != "x86_64" or sys.platform != "linux":
        parser.error("requires Nix 2.36.0 on x86_64 Linux")
    work.mkdir(parents=True, exist_ok=False)
    revision, snapshot = frozen_checkout(work)
    common = ["--impure", "--no-link", "--print-out-paths", "--max-jobs", str(args.jobs), "--cores", str(args.cores)]
    fanout = ["-f", snapshot + "/experiments/dynamic-fanout/default.nix", "--arg", "count", "2"]
    ripgrep = logged(["nix", "build", *common, *LOCAL, *fanout, "sources.ripgrep"], work / "ripgrep-source.log")
    manifest = work / "sources.json"
    manifest.write_text(json.dumps({"ripgrep": ripgrep}) + "\n")
    ripgrep_plan_output = logged(["nix", "build", *common, *LOCAL, *fanout, "--arg", "sourceManifest", str(manifest), "plans.ripgrep"], work / "ripgrep-plan.log")
    ripgrep_plan = work / "ripgrep-plan.json"
    shutil.copyfile(ripgrep_plan_output, ripgrep_plan)
    pkgs = f'(builtins.getFlake "path:{snapshot}").inputs.nixpkgs.legacyPackages.x86_64-linux'
    crate2nix = logged(["nix", "build", *common, *LOCAL, "--expr", f"({pkgs}).crate2nix"], work / "crate2nix.log") + "/bin/crate2nix"
    cargo2nix = logged(["nix", "build", *common, *LOCAL, CARGO2NIX], work / "cargo2nix.log") + "/bin/cargo2nix"
    toolchain = logged(["nix", "build", *common, *LOCAL, "--expr", f'let p = {pkgs}; in p.symlinkJoin {{ name = "rebuild-generator-toolchain"; paths = [ p.cargo p.rustc ]; }}'], work / "generator-toolchain.log")
    env = {**os.environ, "PATH": toolchain + "/bin:" + os.environ["PATH"], "CARGO_HOME": str(work / "cargo-home")}
    sample = Path(snapshot) / "sample_workspace"
    sample_plans, sample_gen = generate(work, "sample", sample, cargo2nix, crate2nix, env)
    rg_plans, rg_gen = generate(work, "ripgrep", Path(ripgrep), cargo2nix, crate2nix, env)
    edited_plans = work / "edited-sample"
    shutil.copytree(sample_plans, edited_plans, symlinks=True)
    edit_sample(edited_plans)
    edited_tree = work / "edited-source"
    shutil.copytree(sample, edited_tree, symlinks=True)
    edit_sample(edited_tree)
    edited_src = store_add(edited_tree, "sample_workspace")

    harness = store_add(HARNESS, "rebuild-comparison")
    nix_args = ["--impure", "-f", harness + "/default.nix"]
    for name, value in (("snapshot", snapshot), ("editedSrc", edited_src)):
        nix_args.extend(["--argstr", name, value])
    for name, path in (("sourceManifest", manifest), ("samplePlans", sample_plans),
                       ("editedSamplePlans", edited_plans), ("ripgrepPlans", rg_plans),
                       ("ripgrepPlan", ripgrep_plan)):
        nix_args.extend(["--arg", name, "(/. + " + json.dumps(str(path)) + ")"])
    crane = None
    if args.with_crane:
        crane = json.loads(output("nix", "flake", "prefetch", "--json", CRANE))["storePath"]
        nix_args.extend(["--argstr", "craneSrc", crane])
    config = {"args": nix_args, "editedSrc": edited_src, "revision": revision, "snapshot": snapshot,
              "ripgrep": ripgrep, "nix": version, "cargo2nix": CARGO2NIX,
              "generator_seconds": {"sample": sample_gen, "ripgrep": rg_gen}}
    config["routes"] = routes
    if crane:
        config["crane"] = CRANE
    (work / "config.json").write_text(json.dumps(config, indent=2) + "\n")

    for route in routes:
        logged(["nix", "build", *nix_args, *common, *LOCAL, route], work / f"preflight-{route}.log")
    child = logged(["nix", "build", *nix_args, *common, *LOCAL, "producer"], work / "preflight-producer.log")
    graph = json.loads(output("nix", "derivation", "show", "--recursive", *nix_args,
                              *(r for r in routes if r != "dynamic"), "producer"))["derivations"]
    graph.update(json.loads(output("nix", "derivation", "show", "--recursive", child))["derivations"])
    pins = {snapshot, harness, ripgrep}
    if crane:
        pins.add(crane)
    for flake in ("path:" + snapshot, CARGO2NIX):
        pins.update(flake_paths(json.loads(output("nix", "flake", "archive", "--json", flake))))
    paths = seed_paths(graph, pins)
    (work / "seed.paths").write_text("\n".join(paths) + "\n")
    seed = work / "base"
    # Crane vendoring also produces local unsigned inputs. Do not relax trust for timed builds.
    logged(["nix", "copy", "--from", "daemon", "--to", store(seed), "--no-check-sigs", *paths], work / "seed.log")
    for route in routes:
        root = work / f"warm-{route}"
        shutil.copytree(seed / "nix/var", root / "nix/var", symlinks=True)
        shutil.copytree(seed / "nix/store", root / "nix/store", symlinks=True, copy_function=os.link)
        result = logged(["nix", "build", "--store", store(root), *nix_args, *common, *OFFLINE, route], work / f"warm-{route}.log")
        (work / f"warm-{route}.out").write_text(result + "\n")
    subprocess.run([sys.executable, str(HARNESS / "measure.py"), str(work),
                    "--noop-runs", str(args.noop_runs), "--edit-runs", str(args.edit_runs),
                    "--jobs", str(args.jobs), "--cores", str(args.cores)], check=True)


if __name__ == "__main__":
    main()
