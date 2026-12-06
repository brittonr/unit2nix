#!/usr/bin/env python3
"""Compare cold Bat IFD job limits on the same physical-core affinity mask."""
import argparse
import json
import os
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import benchmark as bench
import cold_vendor as vendor

L = bench.lifecycle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path, help="successful bat-vendor-shards matrix directory")
    parser.add_argument("work", type=Path, help="new evidence directory outside the repository")
    parser.add_argument("--blocks", type=int, default=4)
    args = parser.parse_args()
    work = args.work.resolve()
    if args.blocks < 1 or work.is_relative_to(L.ROOT):
        parser.error("require positive blocks and evidence outside the repository")
    prior = args.reference.resolve()
    if not L.read_json(prior / "results.json")["passed"]:
        parser.error("reference run did not pass")
    prep = prior / "preparation"
    pin = L.read_json(prep / "pins.json")
    ref = L.read_json(prep / "preflight-cold/control/reference.json")
    # Use the previous A/B's exact frozen source, plan, crate derivations,
    # and common archive/bootstrap boundary, not its realized outputs.
    flags = pin["arguments"]["control"]
    snapshot = pin["planners"]["control"]
    work.mkdir()
    seed = work / "seed-store"
    report = {"passed": False, "reference": str(prior), "blocks": [], "coresPerJob": 2,
              "affinity": sorted(os.sched_getaffinity(0)), "nix": L.nix("--version")}
    try:
        nix_args = ["--offline", "flake", "archive", "--json", f"path:{snapshot}"]
        pins = set(L.flake_paths(json.loads(L.logged(work, "flake-inputs", *nix_args)[0])))
        bench.copy_inputs(work, seed, pins | set(ref["frontier"]))
        forbidden = set(ref["blocked"])
        for i in range(args.blocks):
            block = work / f"block-{i + 1:02}"
            block.mkdir()
            row = {"loadBefore": os.getloadavg(), "budgets": {}}
            report["blocks"].append(row)
            for jobs in ((8, 16) if i % 2 == 0 else (16, 8)):
                dest = block / f"jobs-{jobs}"
                try:
                    result = vendor.trial(dest, SimpleNamespace(jobs=jobs, cores=2), prep / "cold", flags,
                                          ref, seed, "cold", set(), forbidden, None)
                    result["firstCrateToRunnableSeconds"] = result["seconds"] - result["firstCrateSeconds"]
                    row["budgets"][str(jobs)] = result
                    L.save(work / "results.json", report)
                finally:
                    bench.remove_store(dest / "store")
        report["summary"] = {}
        for key in ("seconds", "firstCrateSeconds", "firstCrateToRunnableSeconds"):
            a, b = ([row["budgets"][jobs][key] for row in report["blocks"]] for jobs in ("8", "16"))
            deltas = [x - y for x, y in zip(a, b)]
            report["summary"][key] = {"jobs8Median": median(a), "jobs16Median": median(b),
                                      "medianSaving": median(deltas), "savings": deltas}
        report["passed"] = True
    finally:
        L.save(work / "results.json", report)
        bench.remove_store(seed)


if __name__ == "__main__":
    main()
