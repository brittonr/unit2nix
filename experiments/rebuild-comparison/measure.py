#!/usr/bin/env python3
"""Measure no-op and one-line rebuilds from prepared private Nix stores."""

import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from statistics import median
import subprocess
import tempfile
import time
from urllib.parse import quote


ROUTES = ("unit", "crate", "cargo", "dynamic")
BINARIES = ("sample-bin", "rg")
STORE = "/nix/store/"
STORE_NAME = re.compile(r"[0-9abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]+")
BUILD_TEXT = re.compile(r"^building '(/nix/store/[^']+\.drv)'")
RIPGREP_NAME = re.compile(r"(?:^|[-_])ripgrep(?:$|[-_.])")
NIX = ["nix", "--extra-experimental-features",
       "nix-command flakes ca-derivations dynamic-derivations recursive-nix"]
ISOLATION = ["--option", "substitute", "false", "--option", "substituters", "",
             "--option", "builders", "", "--option", "allow-import-from-derivation", "false",
             "--option", "secret-key-files", "", "--option", "auto-optimise-store", "false",
             "--option", "post-build-hook", ""]
ENV = dict(os.environ, LC_ALL="C")


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def store_path(text):
    path = text.strip()
    if not path.startswith(STORE) or not STORE_NAME.fullmatch(path[len(STORE):]):
        raise ValueError(f"expected one /nix/store output path, got {path!r}")
    return path


def store_uri(root):
    return "local?root=" + quote(str(root), safe="/")


def clone_store(warm, trial):
    def ignore_store_metadata(directory, names):
        if directory == str(warm / "nix/store"):
            return [name for name in names if not STORE_NAME.fullmatch(name)]
        return []

    (trial / "nix").mkdir()
    # The seed must be quiescent. Link only store objects, not .links, locks,
    # or the SQLite DB and CA realization metadata under nix/var.
    shutil.copytree(warm / "nix/store", trial / "nix/store", symlinks=True,
                    copy_function=os.link, ignore=ignore_store_metadata)
    subprocess.run(["cp", "-a", "--reflink=auto", "--", str(warm / "nix/var"),
                    str(trial / "nix/var")], check=True)


def private_file(root, output, binary):
    """Walk links component by component, remapping logical store paths."""
    physical = root / "nix/store"
    pending = deque((store_path(output)[len(STORE):], "bin", binary))
    resolved = []
    links = 0
    while pending:
        part = pending.popleft()
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved:
                raise ValueError(f"link escapes private store: {output}/bin/{binary}")
            resolved.pop()
            continue
        candidate = physical.joinpath(*resolved, part)
        mode = candidate.lstat().st_mode
        if stat.S_ISLNK(mode):
            links += 1
            if links > 40:
                raise ValueError(f"too many links resolving {output}/bin/{binary}")
            target = os.readlink(candidate)
            if target.startswith("/"):
                if not target.startswith(STORE):
                    raise ValueError(f"link points outside /nix/store: {candidate} -> {target}")
                target = target[len(STORE):]
                resolved.clear()
            pending.extendleft(reversed(target.split("/")))
        else:
            if pending and not stat.S_ISDIR(mode):
                raise ValueError(f"not a directory: {candidate}")
            resolved.append(part)
    path = physical.joinpath(*resolved)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"not a regular file: {path}")
    return path


def inspect_output(root, output):
    info = subprocess.check_output(NIX + ["path-info", "--store", store_uri(root), "--json",
                                          "--recursive", output], env=ENV, text=True)
    paths = json.loads(info)
    hashes = {path: obj["narHash"] for path, obj in paths.items() if obj}
    if output not in hashes or len(hashes) != len(paths) or not all(hashes.values()):
        raise ValueError(f"incomplete NAR hashes for {output}")
    binaries = {name: private_file(root, output, name) for name in BINARIES}
    return {"outputPath": output, "narHashes": hashes,
            "executableSha256": {name: hashlib.sha256(path.read_bytes()).hexdigest()
                                 for name, path in binaries.items()}}


def timed_build(command, trial):
    with (trial / "output.paths").open("wb") as out, (trial / "events.jsonl").open("w", encoding="utf-8") as log:
        start = time.monotonic()
        with subprocess.Popen(command, stdout=out, stderr=subprocess.PIPE, env=ENV) as proc:
            for raw in proc.stderr:
                seconds = time.monotonic() - start
                line = raw.decode("utf-8", errors="surrogateescape").rstrip("\n")
                log.write(json.dumps({"seconds": seconds, "line": line}) + "\n")
            status = proc.wait()
            total = time.monotonic() - start
    return status, total


def build_starts(trial):
    with (trial / "events.jsonl").open(encoding="utf-8") as log:
        for record in map(json.loads, log):
            line = record["line"]
            if not line.startswith("@nix "):
                continue
            event = json.loads(line[5:])
            if event.get("action") != "start":
                continue
            # 105 is Nix's actBuild, not actBuildWaiting or a text log message.
            text = event.get("text", "")
            match = BUILD_TEXT.match(text)
            if event.get("type") != 105 and match is None:
                continue
            fields = event.get("fields", [])
            drv = store_path(fields[0] if fields else match[1] if match else "")
            if not drv.endswith(".drv"):
                raise ValueError(f"build start did not identify a .drv: {event!r}")
            name = drv[len(STORE) + 33:-4]
            if name.startswith(("rust_", "crate-")):
                kind = "crate"
            elif name == "unit2nix-build-plan":
                kind = "planner"
            elif name.endswith(".drv"):
                # Text-addressed producers here have a derivation as output.
                kind = "producer"
            else:
                kind = "other"
            yield {"seconds": record["seconds"], "drvPath": drv, "name": name, "kind": kind}


def verify_greeting(trial, output):
    # Use the real executable in the private store; its ELF loader and toolchain
    # dependencies must also exist at their normal paths on the measurement host.
    sample = private_file(trial, output, "sample-bin")
    with (trial / "sample.stdout").open("wb") as out, (trial / "sample.stderr").open("wb") as err:
        proc = subprocess.run([sample], stdout=out, stderr=err, env=ENV, timeout=30)
    if proc.returncode:
        raise ValueError(f"sample-bin exited {proc.returncode}; see sample.stderr")
    lines = (trial / "sample.stdout").read_text(encoding="utf-8").splitlines()
    greeting = json.loads(lines[0]) if lines else None
    if not isinstance(greeting, dict) or greeting.get("message") != "Howdy, unit2nix!":
        raise ValueError("sample-bin did not print the expected 'Howdy, unit2nix!' greeting; see sample.stdout")


def run_trial(work, trial, result, config, args, warm_paths, warm_outputs):
    route, mode = result["route"], result["mode"]
    errors = result["errors"]
    clone_store(work / f"warm-{route}", trial)
    uri = store_uri(trial)
    warm_path = warm_paths[route]
    if route not in warm_outputs:
        # Inspect each warm baseline from a clone, never open the seed DB.
        warm_outputs[route] = inspect_output(trial, warm_path)
    warm = warm_outputs[route]

    command = NIX + ["build", "--store", uri, "--eval-store", uri, "--impure",
                     "--max-jobs", str(args.jobs), "--cores", str(args.cores),
                     "--no-link", "--print-out-paths", "--log-format", "internal-json"] + ISOLATION + config["args"]
    if mode == "edit":
        copy = NIX + ["copy", "--to", uri, config["editedSrc"]] + ISOLATION
        with (trial / "copy.log").open("wb") as log:
            if subprocess.run(copy, stdout=log, stderr=subprocess.STDOUT, env=ENV).returncode:
                raise ValueError("could not import editedSrc; see copy.log")
        command += ["--arg", "edited", "true"]
    command.append(route)
    write_json(trial / "command.json", command)
    result["status"], result["totalSeconds"] = timed_build(command, trial)
    starts = result["buildStarts"] = list(build_starts(trial))
    result["crateBuilds"] = [e["drvPath"] for e in starts if e["kind"] == "crate"]
    result["plannerProducerBuilds"] = [e["drvPath"] for e in starts if e["kind"] in ("planner", "producer")]
    result["firstCrateSeconds"] = next((e["seconds"] for e in starts if e["kind"] == "crate"), None)
    if mode == "noop" and starts:
        errors.append("no-op started builds")
    if any(RIPGREP_NAME.search(e["name"]) for e in starts):
        errors.append("ripgrep was rebuilt")
    if route == "crane" and mode == "edit":
        sample_builds = [e["name"] for e in starts if e["name"].startswith("rebuild-crane-sample-")]
        if sample_builds != ["rebuild-crane-sample-0"]:
            errors.append(f"Crane source edit must rebuild only the final sample package: {sample_builds}")
    if result["status"]:
        errors.append(f"nix build exited {result['status']}; see events.jsonl")
        return

    output = store_path((trial / "output.paths").read_text(encoding="utf-8"))
    actual = result["output"] = inspect_output(trial, output)
    if actual["executableSha256"]["rg"] != warm["executableSha256"]["rg"]:
        errors.append("ripgrep executable SHA-256 changed")
    if mode == "noop":
        for key in warm:
            if actual[key] != warm[key]:
                errors.append(f"no-op changed {key}")
    else:
        if output == warm_path:
            errors.append("edited aggregate output path did not change")
        if actual["executableSha256"]["sample-bin"] == warm["executableSha256"]["sample-bin"]:
            errors.append("edited sample executable did not change")
        verify_greeting(trial, output)


def summary(report):
    lines = ["Two-workspace rebuild comparison", "",
             f"{report['jobs']} jobs, {report['cores']} cores per job. Timings exclude setup and verification.", ""]
    for result in report["trials"]:
        seconds = result.get("totalSeconds")
        elapsed = "not timed" if seconds is None else f"{seconds:.3f} s"
        first = result.get("firstCrateSeconds")
        first_crate = "" if first is None else f"; first crate at {first:.3f} s"
        lines += [f"{result['trial']}: {elapsed}{first_crate}; {'FAIL' if result['errors'] else 'ok'}"]
        for title, kinds in (("Crates", ("crate",)), ("Planners/producers", ("planner", "producer"))):
            names = [e["name"] for e in result.get("buildStarts", []) if e["kind"] in kinds]
            lines.append(f"  {title}: {', '.join(names) or 'none'}")
        lines.extend(f"  Error: {error}" for error in result["errors"])
    lines += ["", "Successful trial medians (seconds):"]
    for route in report["config"].get("routes", ROUTES):
        modes = []
        for mode in ("noop", "edit"):
            values = [r["totalSeconds"] for r in report["trials"]
                      if r["mode"] == mode and r["route"] == route and not r["errors"]]
            modes.append(f"{mode} {median(values):.3f} (n={len(values)})" if values else f"{mode} n/a")
        lines.append(f"  {route}: {', '.join(modes)}")
    lines.extend(f"Error: {error}" for error in report["errors"])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, metavar="WORK")
    parser.add_argument("--noop-runs", type=int, default=3)
    parser.add_argument("--edit-runs", type=int, default=2)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--cores", type=int, default=2)
    args = parser.parse_args()
    if min(args.noop_runs, args.edit_runs) < 0 or args.noop_runs + args.edit_runs == 0:
        parser.error("run counts must be nonnegative, with at least one trial per route")
    if min(args.jobs, args.cores) < 1:
        parser.error("--jobs and --cores must be positive")
    work = args.work.resolve()
    try:
        config = json.loads((work / "config.json").read_text(encoding="utf-8"))
        routes = tuple(config.get("routes", ROUTES))
        if not routes or len(set(routes)) != len(routes) or not set(routes) <= {*ROUTES, "crane"}:
            raise ValueError("config.json lists invalid routes")
        store_path(config["editedSrc"])
        if not isinstance(config["args"], list) or not all(isinstance(arg, str) for arg in config["args"]):
            raise ValueError("config.json args must be an array of strings")
        warm_paths = {route: store_path((work / f"warm-{route}.out").read_text(encoding="utf-8"))
                      for route in routes}
        for route in routes:
            for name in ("store", "var"):
                directory = work / f"warm-{route}" / "nix" / name
                if not directory.is_dir() or directory.resolve() != directory:
                    raise ValueError(f"expected a private store directory: {directory}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))

    evidence = Path(tempfile.mkdtemp(dir=work, prefix="measure-"))
    print(f"Measurement evidence: {evidence}", flush=True)
    warm_outputs, edited_outputs = {}, {}
    report = {"config": config, "jobs": args.jobs, "cores": args.cores, "warmOutputs": warm_outputs,
              "trials": [], "errors": []}
    round_index = 0
    for mode, count in (("noop", args.noop_runs), ("edit", args.edit_runs)):
        for replicate in range(1, count + 1):
            offset = round_index % len(routes)
            round_index += 1
            for route in routes[offset:] + routes[:offset]:
                identifier = f"{mode}-{replicate:02d}-{route}"
                trial = evidence / identifier
                trial.mkdir()
                result = {"trial": identifier, "route": route, "mode": mode,
                          "replicate": replicate, "errors": []}
                report["trials"].append(result)
                try:
                    run_trial(work, trial, result, config, args, warm_paths, warm_outputs)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    result["errors"].append(str(exc))
                if mode == "edit" and not result["errors"]:
                    actual = result["output"]
                    reference = edited_outputs.setdefault(route, actual)
                    for key in reference:
                        if actual[key] != reference[key]:
                            result["errors"].append(f"edited replicates disagree on {key}")
                write_json(trial / "result.json", result)
                print(f"{identifier}: {'FAIL' if result['errors'] else 'ok'}", flush=True)
    # Compare bytes (not store paths) between the static and dynamic adapters.
    for mode, outputs in (("warm", warm_outputs), ("edited", edited_outputs)):
        if all(route in outputs for route in ("unit", "dynamic")):
            for binary in BINARIES:
                if outputs["unit"]["executableSha256"][binary] != outputs["dynamic"]["executableSha256"][binary]:
                    report["errors"].append(f"{mode} static/dynamic unit2nix disagree on {binary} SHA-256")
    report["passed"] = not (report["errors"] or any(r["errors"] for r in report["trials"]))
    write_json(evidence / "results.json", report)
    readable = summary(report)
    (evidence / "summary.txt").write_text(readable, encoding="utf-8")
    print(readable, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
