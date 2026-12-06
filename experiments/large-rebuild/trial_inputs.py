"""Inspect preflight graphs and keep built Bat artifacts out of trial seeds."""

import json
from collections import defaultdict
from pathlib import Path

STORE = "/nix/store/"
VENDOR_AGGREGATES = {"cargo-vendor", "cargo-vendor-config", "vendor-cargo-deps", "vendor-registry"}


def name(path):
    return Path(path).name.partition("-")[2].removesuffix(".drv")


def absolute(path):
    return STORE + path.removeprefix(STORE)


def outputs(drv):
    return {absolute(out["path"]) for out in drv["outputs"].values() if out.get("path")}

def compiled(path):
    label = name(path)
    return label.startswith(("rust_", "crate-")) and not label.endswith((".crate", ".tar.gz"))



def boundary(graph, roots, locked, staged):
    """Stop at bootstrap outputs or fixed source archives, not vendor assembly.

    Input source paths created by evaluation (such as cleanSourceWith results)
    are not copied: evaluation in the measured store creates them again.
    """
    locked_names = {f"{pkg['name']}-{pkg['version']}" for pkg in locked if pkg.get("source")}
    app_drvs = {Path(path).name for path in roots.values()}
    # Crane synthesizes its dependency-only source as a runCommand. Find it
    # through the actual `src` input instead of depending on its display name.
    if "craneDeps" in roots:
        deps = graph[Path(roots["craneDeps"]).name]
        env = deps.get("env", {})
        dummy = env.get("src") or json.loads(env.get("__json", "{}")).get("src")
        dummy_drvs = {key for key in deps["inputs"]["drvs"] if dummy in outputs(graph[key])}
        if len(dummy_drvs) != 1:
            raise ValueError("could not identify Crane's dummy source derivation")
        app_drvs.update(dummy_drvs)

    built, crates = set(), set()
    frontier = defaultdict(set)
    pending = list(app_drvs)
    while pending:
        key = pending.pop()
        if key in built:
            continue
        built.add(key)
        if compiled(key):
            crates.add(absolute(key))
        for dep, need in graph[key]["inputs"]["drvs"].items():
            label = name(dep)
            if (dep in app_drvs or compiled(dep) or label in VENDOR_AGGREGATES
                    or label.startswith("cargo-vendor-shard-") or label in locked_names
                    or label.removeprefix("cargo-package-") in locked_names):
                pending.append(dep)
            else:
                frontier[dep].update(need["outputs"])

    paths, deferred = set(), []
    for dep, needed in sorted(frontier.items()):
        if dep in built:
            raise ValueError(f"measured derivation in seed frontier: {dep}")
        for output in sorted(needed):
            path = graph[dep]["outputs"][output].get("path")
            if path:
                paths.add(absolute(path))
            else:
                deferred.append(f"{absolute(dep)}^{output}")

    # A source archive is reusable before the timed build, but an assembled
    # vendor tree, a dummy Bat checkout, the plan, and compiled outputs are not.
    blocked = {staged, *(p for key in built for p in outputs(graph[key]))}
    if blocked & paths:
        raise ValueError(f"measured output found in seed frontier: {sorted(blocked & paths)}")
    return paths, deferred, blocked, {absolute(key) for key in built}, crates
