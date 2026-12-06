#!/usr/bin/env python3
"""Refresh paired copies of a retained worker using an archive or signed Nix imports."""
import argparse
from pathlib import Path
import subprocess
import tempfile
import time
from zipfile import BadZipFile
from uuid import uuid4

from cache import (
    COLD, TrialError, checked, clone_seed, fetch_graph, http_metrics, inventory,
    prefetch, publish, read_json, realize_job, remove_store, require, response_delay, save, serve,
    stage, uri, verify_derivations, verify_producer, verify_publication,
)
from cache_bundle import fetch_bundle, pack_bundle, seed_key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--previous", required=True, type=Path, help="old cache run retaining graphSeed")
    parser.add_argument("--prepared", required=True, type=Path, help="prepared changed revision")
    parser.add_argument("--publication", required=True, type=Path, help="signed cache run for changed revision")
    parser.add_argument("--blocks", type=int, default=5)
    parser.add_argument("--bundle", action="store_true", help="test first-use and reused metadata bundles")
    parser.add_argument("--delay-ms", type=int, action="append", help="per-origin-response delay; repeat for paired profiles")
    args = parser.parse_args()
    if args.blocks < 1:
        parser.error("--blocks must be positive")
    delays = args.delay_ms or [0]
    if min(delays) < 0 or len(set(delays)) != len(delays):
        parser.error("delay values must be unique and nonnegative")
    work = args.work.resolve()
    old = read_json(args.previous / "result.json")
    old_cfg = read_json(args.previous / "prepared.json")
    previous = Path(old["graphSeed"])
    base = args.prepared.resolve() / "base"
    require(not work.is_relative_to(previous) and not work.is_relative_to(base), "WORK must be outside both stores")
    cfg = read_json(args.prepared / "config.json")
    require(all(cfg[k] == old_cfg[k] for k in ("workload", "apps", "binaries")), "workspace selection changed")
    initial = set(inventory(base))
    before = set(inventory(previous))
    pubkey, dynamic = verify_publication(args.publication.resolve(), cfg, initial)
    graph = dynamic["graph"]
    old_graph = old["publishers"]["dynamic"]["graph"]
    require(old_graph["producerOutput"] != graph["producerOutput"], "expected a changed producer")
    verify_derivations(previous, old_graph)
    reused = old_graph["generatedDrvSha256"].keys() & graph["generatedDrvSha256"].keys()
    require(all(old_graph["generatedDrvSha256"][p] == graph["generatedDrvSha256"][p] for p in reused),
            "same-path derivations changed")
    missing = sorted(initial - before)
    work.mkdir(parents=True)
    roots = work / "new-base.paths"
    roots.write_text("".join(p + "\n" for p in missing))
    result = {"oldProducer": old_graph["producerOutput"], "newProducer": graph["producerOutput"],
              "reusedDerivations": sorted(reused), "blocks": [],
              "accounting": "Loopback HTTP body bytes. Refresh charges input import, signed graph fetch, and "
                            "archive pack/transfer/install where applicable; publication, cloning and verification excluded."}
    if missing:
        with tempfile.TemporaryDirectory(prefix="unit2nix-refresh-key-") as tmp:
            key = Path(tmp) / "secret"
            key.write_bytes(subprocess.check_output([
                "nix", "key", "generate-secret", "--key-name", "unit2nix-refresh-" + uuid4().hex,
            ]))
            input_pubkey = subprocess.check_output(["nix", "key", "convert-secret-to-public"],
                                                   input=key.read_bytes()).decode().strip()
            result["inputPublication"] = publish(work, "cache-inputs", base, key, missing)
        (work / "inputs.pub").write_text(input_pubkey + "\n")

    input_cache = work / "cache-inputs"

    def import_inputs(evidence, worker, endpoint):
        if not missing:
            return {"seconds": 0, "bodyBytes": 0, "requests": 0}
        with serve(endpoint) as (url, requests):
            _, seconds = checked(evidence, "import-inputs", [
                "nix", "copy", *COLD, "--from", url, "--to", uri(worker),
                "--option", "require-sigs", "true", "--option", "trusted-public-keys", input_pubkey,
                "--stdin",
            ], stdin=roots)
        save(evidence / "input-requests.json", requests)
        require(initial <= set(inventory(worker)), "signed input copy did not populate revised inputs")
        return {"seconds": seconds, **http_metrics(requests)}

    old_producer, new_producer = old_graph["producerOutput"], graph["producerOutput"]

    def prepare_bundle(depot):
        start = time.monotonic()
        trace = next(path for path, output in dynamic["full"]["signedTraces"].items() if output == new_producer)
        sources = [("graph", Path(dynamic["full"]["path"]), [new_producer, *graph["planOutputs"]],
                    before | initial, [trace])]
        if missing:
            sources.append(("inputs", input_cache, missing, before, []))
        members, packed = pack_bundle(depot, sources)
        packed["seedKey"] = seed_key(before, old_producer, new_producer)
        packed["seconds"] = time.monotonic() - start
        return depot, members, packed

    def direct(evidence, worker, arm):
        def realize(record, logs, inputs, publication):
            record["inputs"] = import_inputs(logs, worker, inputs)
            fetch_graph(logs, worker, cfg, publication, pubkey, before | initial, record)

        def action(record):
            record["baseCloneSeconds"] = clone_seed(previous, worker)
            if arm != "signed-import":
                start = time.monotonic()
                trial = evidence / "bundle-attempt"
                trial.mkdir()
                try:
                    if arm == "bundle-reuse" and reused_bundle is None:
                        raise TrialError(result["bundleUnavailable"])
                    depot, members, packed = (prepare_bundle(evidence / "bundle-depot")
                                              if arm == "bundle-first" else reused_bundle)
                    admission = time.monotonic()
                    require(seed_key(inventory(worker), old_producer, new_producer) == packed["seedKey"],
                            "bundle seed inventory does not match")
                    record["admissionSeconds"] = time.monotonic() - admission
                    record["bundle"] = fetch_bundle(depot, trial, members, packed)
                    record["packSeconds"] = packed["seconds"] if arm == "bundle-first" else 0
                    publication = {**dynamic, "full": {**dynamic["full"], "path": str(trial / "graph")}}
                    token = response_delay.set(0)
                    try:
                        realize(record, trial, trial / "inputs", publication)
                    finally:
                        response_delay.reset(token)
                    return
                except (BadZipFile, TrialError, OSError, subprocess.SubprocessError) as exc:
                    record["fallback"] = {"reason": str(exc), "attemptSeconds": time.monotonic() - start}
                    verify_producer(trial, worker, old_graph["traceDrvOutputs"][1], old_producer)
                    # A failed substitution can register harmless extra objects.
                    # Retry from the original inventory, not from partial state.
                    if set(inventory(worker)) != before:
                        remove_store(worker)
                        record["fallback"]["resetSeconds"] = clone_seed(previous, worker)
                    record["fallback"]["attemptSeconds"] = time.monotonic() - start
            realize(record, evidence, input_cache, dynamic)
        return stage(evidence, action)

    arms = ("archive", "signed-import", "bundle-first", "bundle-reuse") if args.bundle else ("archive", "signed-import")
    if args.bundle:
        try:
            reused_bundle = prepare_bundle(work / "bundle-depot")
        except (TrialError, OSError) as exc:
            reused_bundle = None
            result["bundleUnavailable"] = str(exc)
        else:
            _, members, packed = reused_bundle
            result["bundle"] = {**packed, "manifest": members}
    result["delayMs"] = delays
    for index in range(args.blocks * len(delays)):
        block, offset = divmod(index, len(delays))
        delay = delays[offset if block % 2 == 0 else len(delays) - offset - 1]
        directory = work / f"block-{block + 1:02d}-delay-{delay}"
        directory.mkdir()
        rotation = (block + offset) % len(arms)
        order = arms[rotation:] + arms[:rotation]
        row = {"block": block + 1, "delayMs": delay, "order": order, "arms": {}}
        inventories = {}
        for arm in order:
            worker = directory / (arm + "-store")
            evidence = directory / arm
            try:
                token = response_delay.set(delay / 1000)
                try:
                    prep = (prefetch(evidence, worker, base, cfg, dynamic, pubkey, initial, previous=previous)
                            if arm == "archive" else direct(evidence, worker, arm))
                finally:
                    response_delay.reset(token)
                row["arms"][arm] = {"refresh": prep}
                if not prep["passed"]:
                    continue
                inventories[arm] = set(inventory(worker))
                fetch = prep["fetch"]
                inputs = prep.get("inputs", {})
                dist = prep.get("distribution", {})
                entry = row["arms"][arm]
                entry["refreshSeconds"] = (fetch["seconds"] + prep.get("newBaseSeconds", 0)
                                           + inputs.get("seconds", 0) + dist.get("seconds", 0))
                entry["refreshBytes"] = fetch["bodyBytes"] + inputs.get("bodyBytes", 0) + dist.get("bytes", 0)
                entry["refreshRequests"] = fetch["requests"] + inputs.get("requests", 0) + dist.get("requests", 0)
                if "fallback" in prep:
                    entry["refreshSeconds"] += prep["fallback"]["attemptSeconds"]
                elif "bundle" in prep:
                    transfer = prep["bundle"]
                    entry["refreshSeconds"] += transfer["seconds"] + prep["packSeconds"] + prep["admissionSeconds"]
                    entry["localRequests"] = entry["refreshRequests"]
                    entry["refreshBytes"] = transfer["bodyBytes"]
                    entry["refreshRequests"] = transfer["requests"]

                def deliver(record):
                    verify_derivations(worker, old_graph)
                    verification = directory / f"verify-{arm}"
                    verification.mkdir()
                    verify_producer(verification, worker, graph["traceDrvOutputs"][1], graph["producerOutput"])
                    realize_job(directory / f"deliver-{arm}", worker, dynamic["full"], pubkey,
                                cfg["nixArgs"], ["shared"], dynamic["reference"], cfg["binaries"],
                                record, verify_graph=graph)

                entry["delivery"] = stage(directory / f"deliver-{arm}", deliver)
                if entry["delivery"]["passed"]:
                    entry["runnableSeconds"] = entry["refreshSeconds"] + entry["delivery"]["realize"]["seconds"]
            finally:
                remove_store(worker)
        row["passed"] = (len(inventories) == len(arms) and all(inv == inventories[arms[0]] for inv in inventories.values())
                         and all(row["arms"][a].get("delivery", {}).get("passed") for a in arms))
        result["blocks"].append(row)
        save(work / "result.json", result)
    return not all(b["passed"] for b in result["blocks"])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except TrialError as exc:
        raise SystemExit(str(exc)) from exc
