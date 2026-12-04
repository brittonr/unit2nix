#!/usr/bin/env python3
"""Snapshot the fixture and emit JSON inputs for default.nix (Python 3.11+).

This is an opt-in prepass, not a general Cargo input scanner. Only a small
exact workspace/manifest/config grammar is admitted. In that grammar the
sandboxed auto.nix planner has no way to treat Rust files as anything other
than source: Cargo metadata and --unit-graph don't compile or run them. Keep
all names, directories, NAR executable bits, and non-Rust bytes. Thus implicit
target discovery sees the same tree, but edits to Rust bodies don't rekey the
planner. Anything unrecognized selects the original full-source planner.

The admitted fixture has three fixed direct members and sibling-only path
dependencies. It permits empty feature definitions, implicit src targets,
and an optional .cargo/config.toml containing only [build].jobs. Explicit
targets, build scripts, path-valued config, and any extra files fall back.

Use with the adjacent Nix expression (Linux sandbox, pinned Cargo, no custom
planner options other than features). Run again after each edit. The input
checkout should be quiescent while Nix snapshots it; proof and projection
both read that immutable snapshot, not the working copy.
"""

import argparse
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib

MEMBERS = ("app-a", "app-b", "shared")
DEPENDENCIES = {"app-a": ["shared"], "app-b": ["shared"], "shared": []}
NIX_FEATURES = "nix-command flakes"
NIX = ["nix", "--extra-experimental-features", NIX_FEATURES]
STEM = r"[a-zA-Z0-9_-]+"


class Unsupported(ValueError):
    """No claim that planner inputs are complete for this snapshot."""


def require(condition, reason):
    if not condition:
        raise Unsupported(reason)


def tree(root):
    """Check the entire filesystem shape before ever opening a TOML input."""
    for entry in sorted(root.iterdir()):
        yield from checked_entry(entry, Path(entry.name))


def checked_entry(path, relative):
    parts = relative.parts
    mode = path.lstat().st_mode
    is_dir = stat.S_ISDIR(mode)
    require(is_dir or stat.S_ISREG(mode), f"not a regular file or directory: {relative}")
    if is_dir:
        allowed = (
            len(parts) == 1 and parts[0] in (*MEMBERS, ".cargo")
            or len(parts) >= 2 and parts[0] in MEMBERS and parts[1] == "src"
            and all(re.fullmatch(STEM, part) for part in parts[2:])
        )
    else:
        allowed = (
            relative.as_posix() in {"Cargo.toml", "Cargo.lock", ".cargo/config.toml"}
            or len(parts) == 2 and parts[0] in MEMBERS and parts[1] == "Cargo.toml"
            or len(parts) >= 3 and parts[0] in MEMBERS and parts[1] == "src"
            and re.fullmatch(STEM + r"\.rs", parts[-1]) is not None
        )
    require(allowed, f"path outside fixture grammar: {relative}")
    yield relative, mode
    if is_dir:
        for child in sorted(path.iterdir()):
            yield from checked_entry(child, relative / child.name)


def load_toml(root, relative):
    try:
        return tomllib.loads((root / relative).read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise Unsupported(f"cannot parse {relative}: {error}") from error


def validate(root, entries):
    expected_workspace = {"workspace": {"members": list(MEMBERS), "resolver": "2"}}
    require(load_toml(root, "Cargo.toml") == expected_workspace, "unsupported workspace manifest")
    for name, deps in DEPENDENCIES.items():
        rel = f"{name}/Cargo.toml"
        manifest = load_toml(root, rel)
        package = manifest.get("package")
        require(isinstance(package, dict), f"missing package table in {rel}")
        identity = {"version": "0.1.0", "edition": "2021", "name": name}
        description = package.get("description", "")
        require(isinstance(description, str) and re.fullmatch(r"[a-zA-Z0-9 ._-]*", description),
                f"unsupported package description in {rel}")
        require({key: value for key, value in package.items() if key != "description"} == identity,
                f"unsupported package keys or identity in {rel}")
        require(manifest.keys() <= {"package", "features", "dependencies"},
                f"unsupported manifest keys in {rel}")
        require(manifest.get("dependencies", {}) == {dep: {"path": "../" + dep} for dep in deps},
                f"unsupported dependencies in {rel}")
        features = manifest.get("features", {})
        require(isinstance(features, dict) and all(
            re.fullmatch(STEM, key) and value == [] for key, value in features.items()
        ), f"unsupported features in {rel}")
        target = Path(name) / "src" / ("lib.rs" if name == "shared" else "main.rs")
        require(target in entries, f"missing implicit target {target}")

    lock = load_toml(root, "Cargo.lock")
    packages = [
        {"name": name, "version": "0.1.0", **({"dependencies": deps} if deps else {})}
        for name, deps in DEPENDENCIES.items()
    ]
    require(lock == {"version": 4, "package": packages}, "unsupported lockfile")

    config_rel = Path(".cargo/config.toml")
    if config_rel in entries:
        config = load_toml(root, config_rel)
        build = config.get("build")
        require(config.keys() == {"build"} and isinstance(build, dict)
                and build.keys() == {"jobs"} and type(build["jobs"]) is int and build["jobs"] > 0,
                "only positive [build].jobs is supported in .cargo/config.toml")


def add_to_store(path, name):
    return subprocess.check_output(
        [*NIX, "store", "add-path", "--name", name, str(path)], text=True
    ).strip()


def select(source):
    source = add_to_store(source.resolve(strict=True), "plan-input-reuse-source")
    root = Path(source)
    try:
        require(root.is_dir(), "source snapshot is not a directory")
        entries = dict(tree(root))
        validate(root, entries)
    except (Unsupported, OSError, RecursionError) as error:
        return {"source": source, "plannerSource": source, "fallback": str(error)}

    with tempfile.TemporaryDirectory(prefix="plan-input-reuse-") as tmp:
        projection = Path(tmp)
        for relative, mode in entries.items():
            dest = projection / relative
            if stat.S_ISDIR(mode):
                dest.mkdir()
            else:
                if relative.suffix == ".rs":
                    dest.touch()
                else:
                    shutil.copyfile(root / relative, dest)
                dest.chmod(0o755 if mode & stat.S_IXUSR else 0o644)
        planner = add_to_store(projection, "plan-input-reuse-planner")
    return {"source": source, "plannerSource": planner, "fallback": None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="clean copy of the local fixture workspace")
    args = parser.parse_args()
    print(json.dumps(select(args.source)))


if __name__ == "__main__":
    main()
