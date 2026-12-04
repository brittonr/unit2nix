#!/usr/bin/env python3
"""Prepare and measure pinned cold Rust builds in independent Nix stores."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
from statistics import median
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORKLOADS = ("sample", "ripgrep", "ripgrep-pcre2", "fd", "bat", "nushell", "batch-1", "batch-2", "batch-4")
ROUTES = ("static", "ifd", "dynamic", "shared", "brp", "crate", "cargo")
EXPERIMENT_ROUTES = ("shared-lean",)
LOCAL = ["--option", "builders", "", "--option", "post-build-hook", ""]
COLD = LOCAL + ["--option", "substitute", "false", "--option", "substituters", "", "--option", "secret-key-files", ""]


def target_for(route):
    return "shared" if route in ("prefetched", "shared-lean") else route


def read_json(path):
    return json.loads(path.read_text())


def save(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def nix(*args):
    return subprocess.check_output(["nix", *args], text=True).strip()


def uri(root):
    return "local?root=" + str(root)


def clone(seed, root):
    shutil.copytree(seed / "nix/var", root / "nix/var", symlinks=True)
    shutil.copytree(seed / "nix/store", root / "nix/store", symlinks=True, copy_function=os.link)


def inventory(root):
    return sorted(nix("path-info", "--store", uri(root), "--all").splitlines())


def resolve(root, path):
    node = root
    for part in Path(path).parts[1:]:
        node /= part
        for _ in range(32):
            if not node.is_symlink():
                break
            link = node.readlink()
            node = root / str(link)[1:] if link.is_absolute() else node.parent / link
        else:
            raise ValueError(f"too many links: {path}")
    return node


def binary_hashes(store_root, out, names):
    return {name: hashlib.sha256(resolve(store_root, f"{out}/bin/{name}").read_bytes()).hexdigest()
            for name in names}


def identity(store_root, out, names):
    store_args = [] if store_root == Path("/") else ["--store", uri(store_root)]
    info = json.loads(nix("path-info", *store_args, "--recursive", "--json", out))
    return {"path": out, "binaries": binary_hashes(store_root, out, names),
            "nars": {path: value["narHash"] for path, value in info.items()}}


def logged(work, label, *args):
    print(label, flush=True)
    start = time.monotonic()
    with (work / f"{label}.log").open("w") as log:
        try:
            text = subprocess.check_output(["nix", *args], stderr=log, text=True).strip()
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"{label} failed; see {log.name}") from exc
    return text, time.monotonic() - start


def frozen(w, patch):
    # Freeze tracked source plus this benchmark directory's working files. The
    # overlay lets maintainers smoke-test a patch before committing it.
    src = w / "source-tree"
    src.mkdir()
    revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    with subprocess.Popen(["git", "-C", str(ROOT), "archive", revision], stdout=subprocess.PIPE) as proc:
        subprocess.run(["tar", "-xf", "-", "-C", str(src)], stdin=proc.stdout, check=True)
        proc.stdout.close()
        if proc.wait():
            raise RuntimeError("git archive failed")
    for directory in (HERE, HERE.parent / "dynamic-fanout"):
        shutil.copytree(directory, src / "experiments" / directory.name, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"), symlinks=True)
    if patch is not None:
        subprocess.run(["git", "apply", "--", str(patch.resolve())], cwd=src, check=True)
        shutil.copyfile(patch, w / "source.patch")
    return revision, nix("store", "add", "--mode", "nar", "--name", "source", str(src))


def flake_paths(data):
    yield data["path"]
    for value in data.get("inputs", {}).values():
        yield from flake_paths(value)


def kind(path):
    name = Path(path).name.partition("-")[2].removesuffix(".drv")
    if name == "unit2nix-build-plan":
        return "plan"
    if name.startswith("fanout-") and name.endswith(".drv"):
        return "producer"
    if name.startswith(("fanout-", "lifecycle-brp-")) or name in ("lifecycle-crate2nix", "lifecycle-cargo2nix"):
        return "aggregate"
    if name.startswith(("rust_", "crate-")) and not name.endswith((".crate", ".tar.gz")):
        return "crate"
    return None


def frontier(graph, pins, targets, explicit_outputs):
    # Stop at the first non-measured dependency. Do not pre-realize crate,
    # aggregate, or producer outputs, even when another route built them.
    paths, deferred = set(pins), set()
    for key, drv in graph.items():
        if key not in targets and kind(key) is None:
            continue
        inputs = drv["inputs"]
        paths.update("/nix/store/" + item for item in inputs["srcs"])
        for dep, requirement in inputs["drvs"].items():
            if dep in targets or kind(dep) is not None:
                continue
            for name in requirement["outputs"]:
                path = graph[dep]["outputs"][name].get("path")
                if path:
                    paths.add("/nix/store/" + path)
                else:
                    deferred.add(f"/nix/store/{dep}^{name}")
    if deferred:
        paths.update(nix("build", *COLD, "--max-jobs", "0", "--no-link", "--print-out-paths", *sorted(deferred)).splitlines())
    leaks = paths & explicit_outputs
    if leaks:
        raise ValueError(f"seed contains measured target outputs: {sorted(leaks)}")
    return sorted(paths)


def build_flags(options):
    return ["--max-jobs", str(options.jobs), "--cores", str(options.cores), "--no-link", "--print-out-paths"]


def ifd_flag(route):
    return ["--option", "allow-import-from-derivation", "true" if route == "ifd" else "false"]


def verify_behavior(root, out, names, workload):
    for name in names:
        exe = str(resolve(root, f"{out}/bin/{name}"))
        if name == "sample-bin":
            text = subprocess.check_output([exe], text=True)
            if '"message":"Hello, unit2nix!"' not in text:
                raise ValueError(f"unexpected sample output: {text}")
        elif name == "rg":
            version = subprocess.check_output([exe, "--version"], text=True)
            if "ripgrep 15.1.0" not in version or ("features:+pcre2" in version) != (workload == "ripgrep-pcre2"):
                raise ValueError(f"unexpected ripgrep feature/version report: {version}")
            text = subprocess.check_output([exe, "--no-config", "-n", "^rust"], input="no\nrust-lang\n", text=True)
            if text != "2:rust-lang\n":
                raise ValueError(f"unexpected search output: {text}")
        else:
            version = subprocess.check_output([exe, "--version"], text=True).strip()
            if not version:
                raise ValueError(f"empty version for {name}")


def prepare(args):
    work = args.work.resolve()
    if work.is_relative_to(ROOT):
        raise ValueError("evidence directory must be outside the checkout")
    work.mkdir(parents=True)
    prior = read_json(args.edit_from / "config.json") if args.edit_from else None
    if prior:
        if not args.sample_source or args.source_patch or prior["workload"] != args.workload:
            raise ValueError("edit preparation needs the same workload, --sample-source, and no snapshot patch")
        revision, snapshot = prior["revision"], prior["snapshot"]
    else:
        revision, snapshot = frozen(work, args.source_patch)
    manifest = work / "sources.json"
    expression = snapshot + "/experiments/dynamic-fanout/default.nix"
    flags = ["--impure", "-f", expression, "--argstr", "workload", args.workload]
    names = json.loads(nix("eval", *flags, "--json", "binaries"))
    if isinstance(names, dict):
        names = list(names.values())
    apps = json.loads(nix("eval", *flags, "--json", "--apply", "builtins.attrNames", "sources"))
    sources = {}
    if args.sample_source:
        if "sample" not in apps or any(r in ("crate", "cargo") for r in (args.routes or ROUTES)):
            raise ValueError("--sample-source requires a workload with sample and no comparator route")
        sources["sample"] = nix("store", "add", "--mode", "nar", "--name", "sample-source",
                                str(args.sample_source.resolve()))
    if prior:
        previous_sources = read_json(Path(prior["sourceManifest"]))
        if sources["sample"] == previous_sources.get("sample"):
            raise ValueError("sample source is unchanged")
    for app in apps:
        if app != "sample":
            if prior:
                sources[app] = previous_sources[app]
            else:
                sources[app], _ = logged(work, "source-" + app, "build", *LOCAL, *flags,
                                         *build_flags(args), "sources." + app)
    save(manifest, sources)
    flags += ["--argstr", "sourceManifest", str(manifest)]
    selected = args.routes or ROUTES
    if "shared-lean" in selected and "shared" not in selected:
        raise ValueError("shared-lean preflight requires the shared control")
    comparisons = [r for r in selected if r in ("crate", "cargo")]
    route_flags = {r: flags for r in selected}
    if "shared-lean" in selected:
        route_flags["shared-lean"] = [*flags, "--argstr", "producerMode", "lean"]
    preparation = {}
    pins = {snapshot, *sources.values()}
    coverage = {}
    if comparisons:
        from comparators import prepare_comparators
        generated, extra, preparation, failures = prepare_comparators(
            work, snapshot, sources, apps, comparisons, build_flags(args))
        route_flags.update(generated)
        coverage.update(failures)
        pins.update(extra)
    references = {}
    for route in selected:
        if route in coverage:
            continue
        try:
            out, seconds = logged(work, "preflight-" + route, "build", *LOCAL, *ifd_flag(route),
                                  *route_flags[route], *build_flags(args), target_for(route))
            verify_behavior(Path("/"), out, names, args.workload)
            references[route] = identity(Path("/"), out, names)
            coverage[route] = {"status": "ready", "untimedPreflightSeconds": seconds}
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            coverage[route] = {"status": "preflight-failed", "error": str(exc)}
    if "shared-lean" in selected:
        a, b = references.get("shared"), references.get("shared-lean")
        def payload(ref):
            return ref["binaries"], ref["nars"][ref["path"]], {
                path: h for path, h in ref["nars"].items() if path != ref["path"]
            }
        # The outer I/A wrapper includes the producer identity. Everything it wraps is exact.
        if a is None or b is None or payload(a) != payload(b):
            save(work / "producer-preflight.json", {"coverage": coverage, "references": references})
            raise ValueError("producer preflight failed or wrapper/runtime payload differs")
    config = {"snapshot": snapshot, "revision": revision, "sourceManifest": str(manifest),
              "count": len(apps), "workload": args.workload, "nixArgs": flags, "apps": apps,
              "binaries": names, "routes": list(references), "routeArgs": route_flags, "coverage": coverage,
              "references": references, "preparation": preparation, "host": platform.uname()._asdict(),
              "cpuAffinity": sorted(os.sched_getaffinity(0)), "nixVersion": nix("--version")}
    if prior:
        config["editFrom"] = str(args.edit_from.resolve())
    save(work / "config.json", config)
    if not references:
        raise RuntimeError("no route passed preflight")
    graph = {}
    targets = set()
    emitted = {}
    emitted_roots = {}
    for route in references:
        if route in ("dynamic", "shared", "shared-lean"):
            producers = ["sharedProducer"] if target_for(route) == "shared" else ["producers." + app for app in apps]
            route_args = route_flags[route]
            for producer in producers:
                child, _ = logged(work, f"preflight-{route}-{producer}", "build", *LOCAL, *route_args,
                                  *build_flags(args), producer)
                child_graph = json.loads(nix("derivation", "show", "--recursive", child))["derivations"]
                graph.update(child_graph)
                if "shared-lean" in references and target_for(route) == "shared":
                    emitted_roots[route] = Path(child).name
                    emitted[route] = {p: hashlib.sha256(Path("/nix/store", p).read_bytes()).hexdigest()
                                      for p in child_graph if kind(p) in ("crate", "aggregate")}
            graph.update(json.loads(nix("derivation", "show", "--recursive", *route_args, *producers))["derivations"])
        else:
            route_args = route_flags[route]
            root = nix("eval", *ifd_flag(route), *route_args, "--raw", route + ".drvPath").removeprefix("/nix/store/")
            targets.add(root)
            graph.update(json.loads(nix("derivation", "show", "--recursive", *ifd_flag(route),
                                        *route_args, route))["derivations"])
    if "shared-lean" in emitted:
        save(work / "producer-drvs.json", emitted)
        def emitted_payload(route):
            files = emitted[route].copy()
            return files.pop(emitted_roots[route]), files
        if emitted_payload("shared") != emitted_payload("shared-lean"):
            raise ValueError("shared producer variants emitted different aggregate, app or crate derivations")
        config["producerDerivations"] = emitted
        save(work / "config.json", config)
    if "ifd" in references:
        graph.update(json.loads(nix("derivation", "show", "--recursive", *flags,
                                    *("plans." + app for app in apps)))["derivations"])
    pins.update(flake_paths(json.loads(nix("flake", "archive", "--json", "path:" + snapshot))))
    paths = frontier(graph, pins, targets, {ref["path"] for ref in references.values()})
    (work / "seed.paths").write_text("\n".join(paths) + "\n")
    logged(work, "seed-copy", "copy", "--to", uri(work / "base"), *paths)
    inventory_paths = inventory(work / "base")
    unexpected = [p for p in inventory_paths if not p.endswith(".drv") and (kind(p) or p in {ref["path"] for ref in references.values()})]
    if unexpected:
        raise ValueError(f"seed contains measured artifacts: {unexpected}")
    (work / "base.paths").write_text("\n".join(inventory_paths) + "\n")


def trial(root, evidence, config, route, args):
    ref_route = "shared" if route == "prefetched" else route
    installable = target_for(route)
    command = ["nix", "build", "--store", uri(root), *COLD, *ifd_flag(installable), *build_flags(args),
               "--log-format", "internal-json", *config["routeArgs"][ref_route], installable]
    save(evidence / "command.json", command)
    active = {}
    builds = []
    start = time.monotonic()
    with (evidence / "output").open("w") as out, (evidence / "events.jsonl").open("w") as log:
        with subprocess.Popen(command, text=True, stdout=out, stderr=subprocess.PIPE) as proc:
            for line in proc.stderr:
                elapsed = time.monotonic() - start
                log.write(json.dumps({"seconds": elapsed, "line": line.rstrip()}) + "\n")
                if not line.startswith("@nix "):
                    continue
                event = json.loads(line[5:])
                if event.get("action") == "start" and event.get("type") == 105:
                    drv = event["fields"][0]
                    record = {"drv": drv, "kind": kind(drv), "startSeconds": elapsed}
                    active[event["id"]] = record
                    builds.append(record)
                elif event.get("action") == "stop" and event.get("id") in active:
                    active.pop(event["id"])["stopSeconds"] = elapsed
            _, status, usage = os.wait4(proc.pid, 0)
            code = proc.returncode = os.waitstatus_to_exitcode(status)
    total = time.monotonic() - start
    result = {"route": route, "status": code, "seconds": total, "builds": builds,
              "firstCrateSeconds": next((b["startSeconds"] for b in builds if b["kind"] == "crate"), None),
              "maxRssKiB": usage.ru_maxrss}
    if not code:
        try:
            path = (evidence / "output").read_text().strip()
            result["identity"] = identity(root, path, config["binaries"])
            if result["identity"] != config["references"][ref_route]:
                result["error"] = "output path, binary, or runtime NAR differs from preflight"
            else:
                verify_behavior(root, path, config["binaries"], config["workload"])
                measured = config.get("producerDerivations", {}).get(ref_route, {})
                for name, sha in measured.items():
                    if hashlib.sha256((root / "nix/store" / name).read_bytes()).hexdigest() != sha:
                        raise ValueError(f"emitted derivation changed: {name}")
                for build in builds:
                    drv = build["drv"]
                    if build["kind"] == "crate" and (root / drv.removeprefix("/")).read_bytes() != Path(drv).read_bytes():
                        raise ValueError(f"crate derivation changed: {drv}")
                if route == "prefetched" and any(b["kind"] in ("plan", "producer") for b in builds):
                    raise ValueError("prefetched graph was regenerated")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc)
    save(evidence / "result.json", result)
    print(f"{evidence.name}: {total:.3f}s ({code=})", flush=True)
    return result


def cold(args):
    work = args.work.resolve()
    config = read_json(work / "config.json")
    seed = work / "base"
    expected = (work / "base.paths").read_text().splitlines()
    dest = args.results.resolve() if args.results else work
    if args.results:
        dest.mkdir(parents=True)
    routes = args.routes or config["routes"]
    if not set(routes) <= set(config["routes"]):
        raise ValueError("requested route did not pass preflight; inspect config.json coverage")
    if config.get("editFrom"):
        if args.graph_seed or set(routes) != {"shared", "shared-lean"}:
            raise ValueError("source-edit benchmark requires both producer routes and no graph seed")
        old_work = Path(config["editFrom"])
        old = read_json(old_work / "config.json")
        warm = dest / "warmup"
        warm.mkdir()
        warm_store = warm / "store"
        clone(seed, warm_store)
        with (old_work / "base.paths").open() as paths:
            subprocess.run(["nix", "copy", "--from", uri(old_work / "base"),
                            "--to", uri(warm_store), "--option", "require-sigs", "false", "--stdin"],
                           stdin=paths, check=True)
        for route in routes:
            evidence = warm / route
            evidence.mkdir()
            result = trial(warm_store, evidence, old, route, args)
            if result["status"] or "error" in result:
                raise ValueError(f"failed to warm {route}; see {evidence}")
        seed, expected = warm_store, inventory(warm_store)
    seeds = {route: (seed, expected) for route in routes}
    if args.graph_seed:
        if "shared" not in config["routes"]:
            raise ValueError("prefetched compilation requires a prepared shared route")
        graph_seed = args.graph_seed.resolve()
        graph_paths = inventory(graph_seed)
        if not set(expected) <= set(graph_paths) or any(
            not p.endswith(".drv") and kind(p) in ("crate", "aggregate") for p in graph_paths
        ):
            raise ValueError("graph seed must contain the base inventory and no built crates or aggregates")
        routes = [*routes, "prefetched"]
        seeds["prefetched"] = (graph_seed, graph_paths)
    report = {"workload": config["workload"], "blocks": [], "coverage": config["coverage"],
              "jobs": args.jobs, "cores": args.cores, "orderSeed": args.order_seed}
    report["trialKind"] = "warm-source-edit" if config.get("editFrom") else "cold"
    order = list(routes)
    random.Random(args.order_seed).shuffle(order)
    for block in range(args.blocks):
        offset = block % len(routes)
        row = {"block": block + 1, "trials": []}
        report["blocks"].append(row)
        for route in order[offset:] + order[:offset]:
            evidence = dest / f"block-{block + 1:02d}-{route}"
            evidence.mkdir()
            root = evidence / "store"
            trial_seed, trial_inventory = seeds[route]
            clone(trial_seed, root)
            if inventory(root) != trial_inventory:
                raise ValueError(f"seed inventory mismatch: {root}")
            result = trial(root, evidence, config, route, args)
            if config.get("editFrom") and not result["status"] and "error" not in result:
                rebuilt = [b["drv"] for b in result["builds"] if b["kind"] == "crate"]
                if not rebuilt or any("-rust_sample-" not in p for p in rebuilt):
                    result["error"] = f"expected only sample crates to rebuild: {rebuilt}"
                    save(evidence / "result.json", result)
            row["trials"].append(result)
            save(dest / "cold-results.json", report)
            if not args.keep_stores:
                # Local store directories may be 0555; never chmod shared
                # files, which are hardlinked to the base. Only directories.
                for directory, _, _ in os.walk(root):
                    os.chmod(directory, 0o700)
                shutil.rmtree(root)
        good = {t["route"]: t["seconds"] for t in row["trials"] if not t["status"] and "error" not in t}
        baseline = next((r for r in ("static", "ifd", *routes) if r in good), None)
        if baseline is not None:
            row["baseline"] = baseline
            row["deltaSeconds"] = {r: seconds - good[baseline] for r, seconds in good.items()}
        save(dest / "cold-results.json", report)
    print("route\tmedian seconds\tpassing trials")
    for route in routes:
        times = [t["seconds"] for b in report["blocks"] for t in b["trials"]
                 if t["route"] == route and not t["status"] and "error" not in t]
        print(f"{route}\t{median(times):.3f}\t{len(times)}" if times else f"{route}\t—\t0")
    return any(t["status"] or "error" in t for b in report["blocks"] for t in b["trials"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, execute in (("prepare", prepare), ("cold", cold)):
        p = commands.add_parser(name)
        p.set_defaults(execute=execute)
        p.add_argument("work", type=Path)
        p.add_argument("--routes", nargs="+", choices=(*ROUTES, *EXPERIMENT_ROUTES))
        p.add_argument("--jobs", type=int, default=8)
        p.add_argument("--cores", type=int, default=2)
        if name == "prepare":
            p.add_argument("--workload", choices=WORKLOADS, default="batch-2")
            p.add_argument("--source-patch", type=Path, help="apply a patch only to the frozen checkout")
            p.add_argument("--sample-source", type=Path, help="archive a separate sample source tree")
            p.add_argument("--edit-from", type=Path, help="reuse an earlier preparation's evaluator and warm its outputs")
        else:
            p.add_argument("--blocks", type=int, default=5)
            p.add_argument("--order-seed", type=int, default=0)
            p.add_argument("--keep-stores", action="store_true")
            p.add_argument("--graph-seed", type=Path, help="signed graph-only private store from cache.py")
            p.add_argument("--results", type=Path, help="new evidence directory for this cold run")
    args = parser.parse_args()
    if min(args.jobs, args.cores, getattr(args, "blocks", 1)) < 1 or len(set(args.routes or ())) != len(args.routes or ()):
        parser.error("use positive counts and unique routes")
    if sys.platform != "linux" or platform.machine() != "x86_64" or nix("--version") != "nix (Nix) 2.36.0":
        parser.error("requires Nix 2.36.0 on x86_64 Linux")
    return args.execute(args)


if __name__ == "__main__":
    raise SystemExit(main())
