#!/usr/bin/env python3
"""Publish and measure signed shared-dynamic and IFD artifacts from a prepared store."""

import argparse
from contextlib import contextmanager
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from run import COLD, LOCAL, clone, identity, inventory, read_json, save, uri


COUNTS = (1, 2, 4, 8)
BATCH_APPS = ("sample", "ripgrep", "fd", "bat")
BATCH_BINS = ("sample-bin", "rg", "fd", "bat")
NO_IFD = ["--option", "allow-import-from-derivation", "false"]
STORE = "/nix/store/"


class TrialError(Exception):
    pass


def require(ok, message):
    if not ok:
        raise TrialError(message)


def one(items):
    require(len(items) == 1, f"expected one output, got {items!r}")
    return items[0]


def private(root):
    return ["--store", uri(root), "--eval-store", uri(root)]


def command(evidence, name, argv, *, stdin=None):
    """Keep actual exit status, elapsed time and logs even on command failure."""
    print(f"{evidence.name}: {name}", flush=True)
    stdout, stderr = (evidence / f"{name}.{stream}" for stream in ("stdout", "stderr"))
    with stdout.open("w") as out, stderr.open("w") as log:
        source = stdin.open() if stdin is not None else None
        start = time.monotonic()
        try:
            result = subprocess.run(argv, stdin=source, stdout=out, stderr=log, text=True, check=False)
        finally:
            if source is not None:
                source.close()
        seconds = time.monotonic() - start
    record = {"command": argv, "seconds": seconds, "status": result.returncode}
    save(evidence / f"{name}.json", record)
    return stdout.read_text().strip(), record


def checked(evidence, name, argv, **kwargs):
    text, record = command(evidence, name, argv, **kwargs)
    require(record["status"] == 0, f"{name} failed; see {evidence / (name + '.stderr')}")
    return text, record["seconds"]


def clone_seed(seed, root):
    start = time.monotonic()
    if seed.stat().st_dev == root.parent.stat().st_dev:
        clone(seed, root)
    else:
        # WORK can be on a different filesystem than the prepared store.
        for subdir in ("nix/var", "nix/store"):
            shutil.copytree(seed / subdir, root / subdir, symlinks=True)
    return time.monotonic() - start


def remove_store(root):
    # Store directories are read-only. Never chmod the hard-linked files.
    if root.exists():
        for parent, _, _ in os.walk(root, followlinks=False):
            os.chmod(parent, os.stat(parent).st_mode | 0o700)
        shutil.rmtree(root)


@contextmanager
def serve(cache):
    """Use a fresh cache URL on every job (including Nix's persistent narinfo cache)."""
    requests = []
    lock = threading.Lock()
    prefix = "/" + uuid4().hex

    class Handler(SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def translate_path(self, path):
            if not path.startswith(prefix + "/"):
                return str(cache / ".not-found")
            return super().translate_path(path[len(prefix):])

        def log_message(self, *_args):
            pass

        def send_response(self, code, message=None):
            self.status = code
            super().send_response(code, message)

        def send_error(self, code, message=None, explain=None):
            self.send_response(code, message)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def copyfile(self, source, output):
            while data := source.read(128 * 1024):
                output.write(data)
                self.body_bytes += len(data)

        def record_request(self, method):
            self.status = None
            self.body_bytes = 0
            try:
                method()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            finally:
                path = urlsplit(self.path).path.removeprefix(prefix).lstrip("/")
                with lock:
                    requests.append({"method": self.command, "path": path,
                                     "status": self.status, "bodyBytes": self.body_bytes})

        def do_GET(self):
            self.record_request(super().do_GET)

        def do_HEAD(self):
            self.record_request(super().do_HEAD)

    with ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **k: Handler(*a, directory=str(cache), **k)) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{prefix}", requests
        finally:
            server.shutdown()
            thread.join()


def http_metrics(requests):
    nars = {}
    for item in requests:
        if item["method"] == "GET" and item["status"] == 200 and item["path"].startswith("nar/"):
            path = item["path"]
            nars[path] = max(item["bodyBytes"], nars.get(path, 0))
    return {"requests": len(requests), "bodyBytes": sum(r["bodyBytes"] for r in requests),
            "uniqueNars": len(nars), "uniqueNarBytes": sum(nars.values())}


def cache_only(evidence, root, cache, pubkey, flags, targets, allow_ifd=False):
    with serve(cache) as (url, requests):
        text, record = command(evidence, "realize", [
            "nix", "build", *private(root), *flags, *LOCAL, "--max-jobs", "0",
            "--option", "allow-import-from-derivation", str(allow_ifd).lower(),
            "--option", "substitute", "true", "--option", "substituters", url,
            "--option", "trusted-public-keys", pubkey, "--option", "require-sigs", "true",
            "--option", "secret-key-files", "", "--no-link", "--print-out-paths",
            "--log-format", "internal-json", *targets,
        ])
    save(evidence / "requests.json", requests)
    record.update(http_metrics(requests))
    record["outputs"] = text.splitlines()
    with (evidence / "realize.stderr").open() as log:
        events = (json.loads(line[5:]) for line in log if line.startswith("@nix "))
        record["buildStarts"] = [e["text"] for e in events
                                 if e.get("action") == "start" and e.get("text", "").startswith("building ")]
    save(evidence / "realize.json", record)
    return record


def archive_size(cache):
    sizes = {"narFiles": 0, "narinfoFiles": 0, "traceFiles": 0, "otherFiles": 0,
             "narBytes": 0, "narinfoBytes": 0, "traceBytes": 0, "otherBytes": 0}
    for path in cache.rglob("*"):
        if not path.is_file():
            continue
        part = path.relative_to(cache).parts[0]
        kind = ("nar" if part == "nar" else "trace" if part == "build-trace-v2"
                else "narinfo" if path.suffix == ".narinfo" else "other")
        sizes[kind + "Files"] += 1
        sizes[kind + "Bytes"] += path.stat().st_size
    return {**sizes, "bytes": sum(sizes[k + "Bytes"] for k in ("nar", "narinfo", "trace", "other"))}


def publish(evidence, name, root, key, targets):
    cache = evidence / name
    url = cache.as_uri() + "?compression=xz&secret-key=" + quote(str(key))
    _, seconds = checked(evidence, name, [
        "nix", "copy", "--from", uri(root), "--to", url, "--eval-store", uri(root),
        *COLD, *NO_IFD, "--max-jobs", "0", *targets,
    ])
    key_name = key.read_text().partition(":")[0]
    narinfos = list(cache.glob("*.narinfo"))
    require(narinfos and all(f"\nSig: {key_name}:" in p.read_text() for p in narinfos),
            f"missing ephemeral NAR signatures in {cache}")
    return {"path": str(cache), "seconds": seconds, "roots": targets, **archive_size(cache)}


def build(evidence, name, root, key, args, target_args, ifd=False, jobs=None):
    return checked(evidence, name, [
        "nix", "build", *private(root), *target_args, *COLD,
        "--option", "secret-key-files", str(key), "--option", "allow-import-from-derivation", str(ifd).lower(),
        "--max-jobs", str(args.jobs if jobs is None else jobs), "--cores", str(args.cores),
        "--no-link", "--print-out-paths", "--log-format", "internal-json",
    ])


def graph_roots(evidence, root, key, args, cfg):
    flags, apps = cfg["nixArgs"], cfg["apps"]
    graph, _ = build(evidence, "lookup-graph", root, key, args, [*flags, "sharedProducer"], jobs=0)
    plans, _ = build(evidence, "lookup-plans", root, key, args,
                     [*flags, *("plans." + app for app in apps)], jobs=0)
    graph = one(graph.splitlines())
    plans = sorted(set(plans.splitlines()))
    require(len(plans) == len(apps), "expected one distinct plan per workspace")
    roots = [graph]
    for appl in ("sharedProducer", "shared"):
        drv, _ = checked(evidence, f"lookup-{appl}-drv", [
            "nix", "eval", *private(root), *flags, *COLD, *NO_IFD,
            "--raw", f"{appl}.drvPath",
        ])
        roots.append(drv)
    app_specs = {}
    graph_data, _ = checked(evidence, "graph-derivations", [
        "nix", "derivation", "show", *private(root), *COLD, *NO_IFD, "--recursive", graph,
    ])
    drvs = json.loads(graph_data)["derivations"]
    app_drvs = drvs[Path(graph).name]["inputs"]["drvs"]
    for app in apps:
        app_drv = one([p for p in app_drvs if p.split("-", 1)[1] == f"fanout-{app}.drv"])
        inputs = drvs[app_drv]["inputs"]["drvs"]
        crate = one([p for p, data in inputs.items()
                     if "out" in data["outputs"] and p.split("-", 1)[1].startswith("rust_")])
        crate_out, _ = build(evidence, "lookup-crate-" + app, root, key, args,
                             [STORE + crate + "^out"], jobs=0)
        app_specs[app] = {"appDrv": STORE + app_drv, "crateDrv": STORE + crate,
                          "crateOut": one(crate_out.splitlines())}
    generated = sorted([graph, *(p["appDrv"] for p in app_specs.values()),
                        *(STORE + p for p in drvs if p.split("-", 1)[1].startswith("rust_"))])
    return {"producerOutput": graph, "planOutputs": plans,
            "traceDrvOutputs": [p + "^out" for p in [*roots, *(p["appDrv"] for p in app_specs.values())]],
            "topLevelApps": app_specs, "generatedDerivations": generated,
            "generatedDrvSha256": {p: sha256(root / p.lstrip("/")) for p in generated}}


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def assert_publication(cache, graph, reference, key_name):
    served = {}
    for path in cache.glob("build-trace-v2/*/out.doi"):
        entry = read_json(path)
        require(any(s["keyName"] == key_name for s in entry["signatures"]), f"unsigned build trace: {path}")
        served[str(path.relative_to(cache))] = STORE + entry["outPath"]
    expected = {graph["producerOutput"], reference["path"]}
    # In the shared route, both the intermediate batch and each app have their own CA trace.
    expected.update(p for p in reference["nars"] if Path(p).name.split("-", 1)[1].startswith("fanout-"))
    require(set(served.values()) == expected, "publication did not contain exactly the expected trace outputs")
    for path in [*expected, *graph["planOutputs"], *graph["generatedDerivations"],
                 *(app["crateOut"] for app in graph["topLevelApps"].values())]:
        narinfo = cache / (Path(path).name.split("-", 1)[0] + ".narinfo")
        require(f"\nSig: {key_name}:" in narinfo.read_text(), f"narinfo not signed with the ephemeral key: {path}")
    return served


EQUAL_LAYOUT = r'''
{ snapshot, sharedName, finalName, appPaths }:
let
  pkgs = (builtins.getFlake ("path:" + snapshot)).inputs.nixpkgs.legacyPackages.x86_64-linux;
  apps = map builtins.storePath (builtins.fromJSON appPaths);
  batch = pkgs.runCommand sharedName {
    __contentAddressed = true;
    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
  } (''
    mkdir -p "$out/bin"
  '' + pkgs.lib.concatMapStringsSep "\n" (app: ''ln -s ${app}/bin/* "$out/bin/"'') apps);
in pkgs.runCommand finalName {} ''ln -s ${batch} "$out"''
'''


def equal_layout(evidence, root, key, args, cfg, native, dynamic, graph):
    # Repackage the IFD publisher's already-built apps; don't import history from the dynamic store.
    apps = [str((root / native["path"].lstrip("/") / "bin" / name).readlink()).partition("/bin/")[0]
            for name in cfg["binaries"]]
    require(len(set(apps)) == len(apps) and all(p.startswith(STORE) for p in apps),
            "native IFD did not expose the expected independent app outputs")
    name = Path(graph["producerOutput"]).name.split("-", 1)[1].removesuffix(".drv")
    out, seconds = build(evidence, "build-equal-layout", root, key, args, [
        "--impure", "--expr", EQUAL_LAYOUT, "--argstr", "snapshot", cfg["snapshot"],
        "--argstr", "sharedName", name, "--argstr", "finalName", name + "-result",
        "--argstr", "appPaths", json.dumps(apps),
    ])
    result = identity(root, one(out.splitlines()), cfg["binaries"])
    require(result["binaries"] == dynamic["binaries"]
            and result["nars"][result["path"]] == dynamic["nars"][dynamic["path"]]
            and {p: h for p, h in result["nars"].items() if p != result["path"]}
            == {p: h for p, h in dynamic["nars"].items() if p != dynamic["path"]},
            "IFD equal-layout wrapper or runtime closure differs from shared dynamic")
    return result, seconds


def publishers(work, base, cfg, args, key, key_name, evidence):
    for route, target in (("dynamic", "shared"), ("ifd", "ifd")):
        root = work / ("publisher-" + route)
        item = evidence[route] = {"cloneSeconds": clone_seed(base, root)}
        save(work / "publishers.json", evidence)
        out, seconds = build(work, f"build-{route}", root, key, args,
                             [*cfg["nixArgs"], target], ifd=route == "ifd")
        item["buildSeconds"] = seconds
        item["reference"] = identity(root, one(out.splitlines()), cfg["binaries"])
        pinned = cfg.get("references", {}).get(target)
        if pinned is not None:
            require(item["reference"] == pinned, f"{route} publisher does not match prepared reference")
        if route == "dynamic":
            graph = item["graph"] = graph_roots(work, root, key, args, cfg)
            targets = [out, *graph["traceDrvOutputs"], *graph["planOutputs"],
                       *(a["crateOut"] for a in graph["topLevelApps"].values())]
            item["full"] = publish(work, "cache-dynamic-full", root, key, targets)
            item["full"]["signedTraces"] = assert_publication(Path(item["full"]["path"]), graph,
                                                                item["reference"], key_name)
            item["runtime"] = publish(work, "cache-dynamic-runtime", root, key, [out])
        else:
            dynamic = evidence["dynamic"]
            require(item["reference"]["binaries"] == dynamic["reference"]["binaries"],
                    "native IFD and shared dynamic executable bytes differ")
            item["runtime"] = publish(work, "cache-ifd-runtime", root, key, [out])
            if args.layout == "equal":
                ref, seconds = equal_layout(work, root, key, args, cfg, item["reference"],
                                            dynamic["reference"], dynamic["graph"])
                item["equal"] = {"reference": ref, "buildSeconds": seconds,
                                 "runtime": publish(work, "cache-ifd-equal-runtime", root, key, [ref["path"]])}
        save(work / "publishers.json", evidence)


def forbidden_paths(dynamic):
    final_outputs = {p for p in dynamic["reference"]["nars"]
                     if Path(p).name.split("-", 1)[1].startswith("fanout-")}
    return final_outputs | {a["crateOut"] for a in dynamic["graph"]["topLevelApps"].values()}


def distribution(evidence, base, seed, worker, added, expected_inventory):
    depot = evidence / "distribution"
    depot.mkdir()
    archive = depot / "seed-delta.tar.gz"
    paths = evidence / "archive.paths"
    # Copy the closed store's registration database (including producer realizations).
    # Only paths added by the prefetch travel; validated base objects are already on the worker.
    paths.write_text("\n".join(["nix/var/nix/db", *(p.lstrip("/") for p in sorted(added))]) + "\n")
    _, pack_seconds = checked(evidence, "pack", ["tar", "-C", str(seed), "-czf", str(archive), "-T", str(paths)])
    clone_seconds = clone_seed(base, worker)
    opener = build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory(dir=evidence) as receive_dir:
        received = Path(receive_dir) / archive.name
        with serve(depot) as (url, requests):
            start = time.monotonic()
            with opener.open(f"{url}/{archive.name}", timeout=60) as src, received.open("wb") as dst:
                shutil.copyfileobj(src, dst, 128 * 1024)
            transfer_seconds = time.monotonic() - start
        save(evidence / "distribution-requests.json", requests)
        require(received.stat().st_size == archive.stat().st_size, "incomplete seed archive transfer")
        start = time.monotonic()
        shutil.rmtree(worker / "nix/var/nix/db")
        _, extract_seconds = checked(evidence, "unpack", ["tar", "-C", str(worker), "-xzf", str(received)])
        install_seconds = time.monotonic() - start
    require(set(inventory(worker)) == expected_inventory, "distributed seed registered a different inventory")
    return {"packSeconds": pack_seconds, "transferSeconds": transfer_seconds, "unpackSeconds": extract_seconds,
            "installSeconds": install_seconds, "seconds": pack_seconds + transfer_seconds + install_seconds,
            "baseCloneSeconds": clone_seconds, "bytes": archive.stat().st_size, "paths": len(added)}


def stage(evidence, action):
    evidence.mkdir()
    result = {}
    try:
        action(result)
        result["passed"] = True
    except (TrialError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result.update({"passed": False, "error": str(exc)})
    save(evidence / "result.json", result)
    return result


def prefetch(evidence, worker, base, cfg, dynamic, pubkey, initial, previous=None):
    fetched = evidence / "fetched"

    def action(result):
        baseline = previous if previous is not None else base
        before = set(inventory(previous)) if previous is not None else initial
        result["baseCloneSeconds"] = clone_seed(baseline, fetched)
        if previous is not None and initial - before:
            roots = evidence / "new-base.paths"
            roots.write_text("\n".join(sorted(initial - before)) + "\n")
            _, result["newBaseSeconds"] = checked(evidence, "import-new-base", [
                "nix", "copy", "--option", "require-sigs", "false", "--from", uri(base),
                "--to", uri(fetched), "--stdin",
            ], stdin=roots)
        result["fetch"] = cache_only(evidence, fetched, Path(dynamic["full"]["path"]), pubkey,
                                    cfg["nixArgs"], ["sharedProducer"])
        expected = dynamic["graph"]
        require(result["fetch"]["status"] == 0 and result["fetch"]["outputs"] == [expected["producerOutput"]],
                "signed producer prefetch did not return the reference graph")
        require(not result["fetch"]["buildStarts"], "prefetch unexpectedly started a local build")
        require({p: sha256(fetched / p.lstrip("/")) for p in expected["generatedDerivations"]}
                == expected["generatedDrvSha256"], "prefetched generated derivations differ from the publisher")
        after = set(inventory(fetched))
        added = after - before
        (evidence / "added.paths").write_text("\n".join(sorted(added)) + "\n")
        require(before | initial | set(expected["planOutputs"]) <= after,
                "prefetch removed seed objects or failed to seed every plan")
        require(not (after & forbidden_paths(dynamic))
                and not any(Path(p).name.split("-", 1)[1].startswith("rust_") and not p.endswith(".drv")
                            for p in after), "prefetched seed contains compiled outputs")
        result["distribution"] = distribution(evidence, baseline, fetched, worker, added, after)
        result["store"] = str(worker)

    try:
        return stage(evidence, action)
    finally:
        remove_store(fetched)


def consumer(evidence, seed, cache, pubkey, flags, targets, reference, binaries, *, allow_ifd=False,
             verify_graph=None, expect_rejection=False):
    root = evidence / "store"

    def action(result):
        result["cloneSeconds"] = clone_seed(seed, root)
        realized = result["realize"] = cache_only(evidence, root, Path(cache["path"]), pubkey, flags, targets, allow_ifd)
        require(not realized["buildStarts"], "cache-only consumer unexpectedly started a local build")
        if expect_rejection:
            require(realized["status"] != 0, "consumer unexpectedly succeeded without the trusted key")
            return
        require(realized["status"] == 0, "cache-only realization failed; see realize.stderr")
        actual = identity(root, one(realized["outputs"]), binaries)
        result["identity"] = actual
        require(actual == reference, "final path, reference runtime NAR hashes, or binary SHA-256s differ")
        if verify_graph is not None:
            require({p: sha256(root / p.lstrip("/")) for p in verify_graph["generatedDerivations"]}
                    == verify_graph["generatedDrvSha256"], "consumer generated derivations differ from publisher")

    try:
        return stage(evidence, action)
    finally:
        remove_store(root)


def prefix(jobs, count, prep=None):
    chosen = jobs[:count]
    result = {"attempted": len(chosen), "passed": sum(j.get("passed", False) for j in chosen)}
    if result["passed"] != count or (prep is not None and not prep["passed"]):
        return result
    measures = [j["realize"] for j in chosen]
    result.update({k: sum(j[k] for j in measures) for k in ("seconds", "requests", "bodyBytes", "uniqueNarBytes")})
    if prep is not None:
        result["totalSeconds"] = result["seconds"] + prep["fetch"]["seconds"] + prep["distribution"]["seconds"]
        result["totalBytes"] = result["bodyBytes"] + prep["fetch"]["bodyBytes"] + prep["distribution"]["bytes"]
    else:
        result.update({"totalSeconds": result["seconds"], "totalBytes": result["bodyBytes"]})
    return result


def run_blocks(work, base, cfg, args, dynamic, static, pubkey, initial, summary):
    flags, names = cfg["nixArgs"], cfg["binaries"]
    for number in range(1, args.blocks + 1):
        block = work / f"block-{number:02d}"
        block.mkdir()
        prep_dir = block / "prefetch"
        retained = "graphSeed" not in summary
        worker = work / "graph-seed" if retained else prep_dir / "worker"
        prep = prefetch(prep_dir, worker, base, cfg, dynamic, pubkey, initial)
        if prep["passed"] and retained:
            summary["graphSeed"] = str(worker)
            save(work / "result.json", summary)
        jobs = {name: [] for name in ("on-demand", "graph-seeded", "static-runtime")}
        order = []
        try:
            for index in range(1, args.worker_jobs + 1):
                arms = list(jobs)
                # Rotate and reverse order across consecutive jobs and blocks.
                offset = (index + number - 2) % len(arms)
                arms = arms[offset:] + arms[:offset]
                if (index + number) % 2:
                    arms.reverse()
                for arm in arms:
                    if arm == "graph-seeded" and not prep["passed"]:
                        continue
                    order.append({"job": index, "arm": arm})
                    dest = block / f"job-{index:02d}-{arm}"
                    if arm == "static-runtime":
                        result = consumer(dest, base, static["runtime"], pubkey, [],
                                          [static["reference"]["path"]], static["reference"], names)
                    else:
                        result = consumer(dest, worker if arm == "graph-seeded" else base, dynamic["full"],
                                          pubkey, flags, ["shared"], dynamic["reference"], names,
                                          verify_graph=dynamic["graph"])
                    jobs[arm].append(result)
        finally:
            if not retained or not prep["passed"]:
                remove_store(worker)
        record = {"block": number, "preparation": prep, "order": order, "jobs": jobs,
                  "prefixes": {n: {arm: prefix(values, n, prep if arm == "graph-seeded" else None)
                                    for arm, values in jobs.items()} for n in COUNTS if n <= args.worker_jobs}}
        summary["blocks"].append(record)
        save(work / "result.json", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path, help="new evidence directory")
    parser.add_argument("--prepared", required=True, type=Path, help="directory containing config.json and base/")
    parser.add_argument("--count", type=int, choices=(1, 2, 4), default=4)
    parser.add_argument("--blocks", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--cores", type=int, default=2)
    parser.add_argument("--worker-jobs", type=int, choices=COUNTS, default=8,
                        help="maximum number of jobs per worker arm")
    parser.add_argument("--layout", choices=("native", "equal"), default="native",
                        help="equal adds the shared two-level symlink wrapper to the IFD package")
    parser.add_argument("--refresh-from", type=Path, metavar="OLD_CACHE",
                        help="also refresh the retained graph-only worker from an earlier cache run")
    args = parser.parse_args()
    work, prepared = args.work.resolve(), args.prepared.resolve()
    base = prepared / "base"
    if min(args.blocks, args.jobs, args.cores) < 1 or work.is_relative_to(base):
        parser.error("counts must be positive and WORK must not be inside the base store")
    cfg = read_json(prepared / "config.json")
    if cfg["count"] != args.count:
        parser.error("--count differs from prepared/config.json")
    cfg.setdefault("apps", BATCH_APPS[:args.count])
    cfg.setdefault("binaries", BATCH_BINS[:args.count])
    if len(cfg["apps"]) != args.count or len(cfg["binaries"]) != args.count:
        parser.error("prepared apps and binaries must match --count")
    work.mkdir(parents=True, exist_ok=False)
    save(work / "prepared.json", cfg)
    shutil.copyfile(cfg["sourceManifest"], work / "sources.json")
    initial = set(inventory(base))
    (work / "base.paths").write_text("\n".join(sorted(initial)) + "\n")
    summary = {"schemaVersion": 1, "layout": args.layout, "count": args.count, "jobs": args.jobs,
               "cores": args.cores, "requestedBlocks": args.blocks, "publishers": {}, "controls": {}, "blocks": [],
               "endpoints": "local HTTP/1.1, fresh cache URL each time; HTTP bytes exclude headers",
               "comparison": "shared dynamic by installable vs IFD runtime by known output path; "
                             "native wrappers differ; equal mode checks root NAR and all runtime references",
               "accounting": f"Each block measures {args.worker_jobs} independent stores per arm; totals are job prefixes. "
                             "Job timers exclude store cloning and verification. Graph-seeded totals charge "
                             "one signed graph fetch and one incremental archive pack, loopback transfer, and install; "
                             "no remote network, publisher builds or publication in job totals."}
    try:
        # The key itself never sits under the evidence directory or in a command line.
        key_name = "unit2nix-lifecycle-" + uuid4().hex
        with tempfile.TemporaryDirectory(prefix="unit2nix-cache-key-") as tmp:
            key = Path(tmp) / "secret"
            with key.open("wb") as f:
                subprocess.run(["nix", "key", "generate-secret", "--key-name", key_name], stdout=f, check=True)
            with key.open("rb") as f:
                pubkey = subprocess.check_output(["nix", "key", "convert-secret-to-public"], stdin=f, text=True).strip()
            (work / "cache.pub").write_text(pubkey + "\n")
            publishers(work, base, cfg, args, key, key_name, summary["publishers"])
        dynamic, ifd = summary["publishers"]["dynamic"], summary["publishers"]["ifd"]
        graph = dynamic["graph"]
        forbidden = forbidden_paths(dynamic) | {ifd["reference"]["path"], graph["producerOutput"], *graph["planOutputs"]}
        require(not initial & forbidden, "the prepared base already contains measured outputs, the producer, or plans")
        cfg_flags, names = cfg["nixArgs"], cfg["binaries"]
        static = ifd["equal"] if args.layout == "equal" else ifd
        for label, cache, key_, flags, target, ref, ifd_allowed, reject in (
            ("dynamic-known-path", dynamic["runtime"], pubkey, [], dynamic["reference"]["path"], dynamic, False, False),
            ("dynamic-runtime-installable", dynamic["runtime"], pubkey, cfg_flags, "shared", dynamic, False, False),
            ("dynamic-untrusted", dynamic["full"], "", cfg_flags, "shared", dynamic, False, True),
            ("ifd-native-installable", ifd["runtime"], pubkey, cfg_flags, "ifd", ifd, True, False),
        ):
            summary["controls"][label] = consumer(work / label, base, cache, key_, flags, [target],
                                                  ref["reference"], names, allow_ifd=ifd_allowed,
                                                  expect_rejection=reject)
        save(work / "result.json", summary)
        if args.refresh_from:
            old_cache = args.refresh_from.resolve()
            old = read_json(old_cache / "result.json")
            old_cfg = read_json(old_cache / "prepared.json")
            old_graph = old["publishers"]["dynamic"]["graph"]
            require(old_cfg["apps"] == cfg["apps"] and old_cfg["binaries"] == cfg["binaries"],
                    "refresh requires the same workspace and binary selection")
            require(old_graph["producerOutput"] != graph["producerOutput"],
                    "refresh requires a changed producer output")
            before, after = old_graph["generatedDrvSha256"], graph["generatedDrvSha256"]
            reused = before.keys() & after.keys()
            require(all(before[p] == after[p] for p in reused), "unchanged derivation bytes differ")
            refreshed = work / "refreshed-seed"
            refresh = summary["refresh"] = prefetch(work / "refresh", refreshed, base, cfg, dynamic,
                                                     pubkey, initial, Path(old["graphSeed"]))
            refresh["oldProducer"] = old_graph["producerOutput"]
            refresh["newProducer"] = graph["producerOutput"]
            refresh["reusedDerivations"] = sorted(reused)
            if refresh["passed"]:
                refresh["delivery"] = consumer(work / "refreshed-installable", refreshed, dynamic["full"],
                                                pubkey, cfg_flags, ["shared"], dynamic["reference"], names,
                                                verify_graph=graph)
                refresh["passed"] = refresh["delivery"]["passed"]
            if not refresh["passed"]:
                remove_store(refreshed)
        run_blocks(work, base, cfg, args, dynamic, static, pubkey, initial, summary)
        passed = (summary["controls"]["dynamic-known-path"]["passed"] and summary["controls"]["dynamic-untrusted"]["passed"]
                  and all(b["prefixes"][args.worker_jobs][arm]["passed"] == args.worker_jobs for b in summary["blocks"]
                          for arm in ("on-demand", "graph-seeded", "static-runtime")))
        passed = passed and summary.get("refresh", {}).get("passed", True)
        summary["coverage"] = "complete" if passed else "partial"
    except (TrialError, OSError, ValueError, subprocess.SubprocessError) as exc:
        summary.update({"coverage": "failed", "error": str(exc)})
        passed = False
        print(f"cache benchmark: {exc}", file=sys.stderr)
    finally:
        save(work / "result.json", summary)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
