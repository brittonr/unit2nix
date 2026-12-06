#!/usr/bin/env python3
"""Run the paired opt-in Cargo projection experiment; print JSON evidence.

From the checkout: python3 -B experiments/plan-input-reuse/probe.py
Requires Python 3.11+, a local Linux x86_64 Nix 2.36 store, sandboxing, IFD,
and access to the checkout's locked flake inputs and toolchain. No external
Cargo dependencies. This checks derivation reuse and behavior, not timing
or cache miss rates. Run with a quiescent checkout and no concurrent store
GC. Sources and edits are temporary.

Manual opt-in: pass --argstr inputs "$(python3 -B project.py PATH)" to
nix build --impure -f default.nix projected.workspace.workspaceMembers.app-a.build
(with nix-command and flakes enabled). Rerun the prepass after every edit.
"""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from project import MEMBERS, NIX, NIX_FEATURES, select

HERE = Path(__file__).resolve().parent
ARMS = ("baseline", "projected")
OPTIONS = ["--option", "sandbox", "true", "--option", "allow-import-from-derivation", "true"]
CASES = {
    # Cases are each compared to the same unedited workspace; feature edits
    # change only planner flags, not any input filesystem bytes.
    "source": ("app-a/src/main.rs", "a/base", "a/edit"),
    "manifest": ("app-a/Cargo.toml", "Planner fixture A", "Planner fixture edit"),
    "target": ("app-a/src/bin/bonus.rs", None, 'fn main() { println!("bonus"); }\n'),
    "config": (".cargo/config.toml", "jobs = 1", "jobs = 2"),
    "lock": ("Cargo.lock", "version = 4", "# probe lock edit\nversion = 4"),
    "feature": None,
    "fallback": (".cargo/config.toml", "jobs = 1", 'jobs = 1\n\n[term]\ncolor = "never"'),
}
CRATE_CHANGES = {"source", "manifest", "target", "feature"}


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def apply_edit(root, edit):
    path, old, new = edit
    path = root / path
    if old is None:
        path.parent.mkdir(parents=True)
        check(not path.exists(), f"expected new path: {path}")
        path.write_text(new, encoding="utf-8")
    else:
        original = path.read_text(encoding="utf-8")
        check(original.count(old) == 1, f"ambiguous edit in {path}: {old!r}")
        path.write_text(original.replace(old, new, 1), encoding="utf-8")


def instantiate(inputs, feature):
    attrs = {
        arm: [f"{arm}.plan", *(f"{arm}.workspace.workspaceMembers.{name}.build" for name in MEMBERS)]
        for arm in ARMS
    }
    output = capture(
        "nix-instantiate", "--extra-experimental-features", NIX_FEATURES, *OPTIONS,
        str(HERE / "default.nix"), "--argstr", "inputs", json.dumps(inputs),
        *(["--argstr", "features", feature] if feature else []),
        *(arg for arm in ARMS for attr in attrs[arm] for arg in ("-A", attr)),
    ).splitlines()
    paths = [line.split("!", 1)[0] for line in output]
    keys = ("plan", *MEMBERS)
    check(len(paths) == len(keys) * len(ARMS) and all(Path(p).is_file() and p.endswith(".drv") for p in paths),
          f"expected one local .drv per attribute, got {output!r}")
    return {arm: dict(zip(keys, paths[i * len(keys):(i + 1) * len(keys)], strict=True))
            for i, arm in enumerate(ARMS)}


def read_plan(path):
    plan = json.loads(path.read_bytes())
    # CLI incremental hint, not a replay input (includes the build cwd).
    plan.pop("inputsHash", None)
    return plan


def verify(case, source, warm):
    inputs = select(source)
    check((inputs["fallback"] is not None) == (case == "fallback"), f"{case}: wrong selection: {inputs}")
    feature = "app-a/shout" if case == "feature" else None
    paths = instantiate(inputs, feature)
    drv_bytes = {arm: {key: Path(path).read_bytes() for key, path in paths[arm].items()} for arm in ARMS}
    for name in MEMBERS:
        check(drv_bytes["baseline"][name] == drv_bytes["projected"][name],
              f"{case}: replay changed {name} .drv bytes vs baseline")
    fell_back = drv_bytes["baseline"]["plan"] == drv_bytes["projected"]["plan"]
    check(fell_back == (case == "fallback"), f"{case}: disputed full-source planner fallback")

    if warm is not None:
        for arm in ARMS:
            plan_changed = drv_bytes[arm]["plan"] != warm[arm]["plan"]
            check(plan_changed == (arm == "baseline" or case != "source"),
                  f"{case}: unexpected {arm} planner identity")
            changed = {name for name in MEMBERS if drv_bytes[arm][name] != warm[arm][name]}
            expected = {"app-a"} if case in CRATE_CHANGES else set()
            check(changed == expected, f"{case}: {arm} changed {sorted(changed)}, expected {sorted(expected)}")

    # Instantiate already realises plans for IFD; this also builds all crate
    # outputs. Same derivations are deliberately shared by both routes.
    unique = sorted({drv for arm in ARMS for drv in paths[arm].values()})
    subprocess.run([*NIX, "build", *OPTIONS, "--no-link", *(f"{drv}^out" for drv in unique)], check=True)
    outputs = {drv: Path(capture("nix-store", "--query", "--binding", "out", drv)) for drv in unique}
    plans = {arm: read_plan(outputs[paths[arm]["plan"]]) for arm in ARMS}
    check(plans["baseline"] == plans["projected"], f"{case}: replay plan differs from baseline")
    plan = plans["projected"]
    check(set(plan["workspaceMembers"]) == set(MEMBERS), f"{case}: wrong workspace member set")
    app = plan["crates"][plan["workspaceMembers"]["app-a"]]
    bins = {item["name"]: item["path"] for item in app["crateBin"]}
    expected_bins = {"app-a": "src/main.rs"}
    if case == "target":
        expected_bins["bonus"] = "src/bin/bonus.rs"
    check(bins == expected_bins, f"{case}: incorrect target discovery: {bins}")
    check(app["features"] == (["shout"] if feature else []), f"{case}: incorrect resolved features")
    description = "Planner fixture edit" if case == "manifest" else "Planner fixture A"
    check(app["description"] == description, f"{case}: incorrect manifest metadata")
    lock_hash = hashlib.sha256((source / "Cargo.lock").read_bytes()).hexdigest()
    check(plan["cargoLockHash"] == lock_hash, f"{case}: incorrect lock hash")

    version = "edit" if case == "source" else "base"
    label = "SHOUT" if feature else "quiet"
    expected = {"app-a": f"a/{version} shared/base {label}\n", "app-b": "b/base shared/base\n"}
    if case == "target":
        expected["bonus"] = "bonus\n"
    stdout = {}
    for arm in ARMS:
        actual = {}
        for binary in expected:
            owner = "app-a" if binary == "bonus" else binary
            executable = outputs[paths[arm][owner]] / "bin" / binary
            actual[binary] = subprocess.check_output([str(executable)], text=True)
        check(actual == expected, f"{case}: {arm} produced {actual!r}, expected {expected!r}")
        stdout[arm] = actual

    digests = {arm: {key: hashlib.sha256(content).hexdigest() for key, content in arm_bytes.items()}
               for arm, arm_bytes in drv_bytes.items()}
    return drv_bytes, {**inputs, "features": feature, "drvPaths": paths, "drvSha256": digests, "stdout": stdout}


def check_admission(root):
    """Exercise proof failures without asking Cargo to build invalid sources."""
    rejected = {}
    for case, mutate in {
        "symlink": lambda src: (src / "app-a/src/alias.rs").symlink_to("main.rs"),
        "nested-manifest": lambda src: (src / "app-a/src/Cargo.toml").touch(),
        "out-of-tree-dependency": lambda src: apply_edit(src, ("app-a/Cargo.toml", "../shared", "../../shared")),
        "custom-target": lambda src: apply_edit(src, (".cargo/config.toml", "jobs = 1", 'target = "spec.json"')),
        "invalid-toml": lambda src: apply_edit(src, (".cargo/config.toml", "jobs = 1", "[unclosed")),
    }.items():
        source = root / case
        shutil.copytree(HERE / "fixture", source)
        mutate(source)
        inputs = select(source)
        check(inputs["source"] == inputs["plannerSource"] and inputs["fallback"], f"unexpected admission: {case}")
        rejected[case] = inputs["fallback"]
    return rejected


def main():
    report = {}
    with tempfile.TemporaryDirectory(prefix="plan-input-reuse-probe-") as tmp:
        work = Path(tmp)
        warm = None
        for case, edit in {"warm": None, **CASES}.items():
            source = work / case
            shutil.copytree(HERE / "fixture", source)
            if edit:
                apply_edit(source, edit)
            drv_bytes, report[case] = verify(case, source, warm)
            if warm is None:
                warm = drv_bytes
        rejected = check_admission(work)
    print(json.dumps({"passed": True, "cases": report, "rejected": rejected}, indent=2))


if __name__ == "__main__":
    main()
