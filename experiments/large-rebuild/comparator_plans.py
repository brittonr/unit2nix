"""Prepare the two external Bat planners without putting plans into the Nix seed."""

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib


CARGO2NIX = "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657"
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
NIX = ("nix", "--extra-experimental-features", "nix-command flakes")
LOCAL = ("--option", "builders", "", "--option", "post-build-hook", "")
PLAN_FILES = {"crate": "Crate2nix.nix", "cargo": "Cargo.nix"}
GENERATED_MODES = ("cold", "dependency-update")


def _save(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def _run(stem, command, *, cwd, env=None):
    _save(stem.parent / f"{stem.name}.command.json", command)
    log_path = stem.parent / f"{stem.name}.log"
    with log_path.open("wb") as log:
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=log)
    result_path = stem.parent / f"{stem.name}.stdout"
    result_path.write_bytes(result.stdout)
    if result.returncode:
        raise RuntimeError(f"{stem.name} exited {result.returncode}; see {log_path} and {result_path}")
    return result.stdout.decode("utf-8").strip()


def _store_path(raw):
    path = Path(raw)
    if path.parent != Path("/nix/store") or not path.exists():
        raise ValueError(f"expected one realized host Nix store path, got {raw!r}")
    return str(path)


def _archive_paths(archive):
    yield _store_path(archive["path"])
    for child in archive.get("inputs", {}).values():
        yield from _archive_paths(child)


def _lock_bytes(checkout):
    lock = checkout / "Cargo.lock"
    if not stat.S_ISREG(lock.lstat().st_mode):
        raise ValueError(f"not a regular lockfile: {lock}")
    return lock.read_bytes()


@dataclass
class ComparatorPlans:
    pins: frozenset[str]
    cargo2nix_src: str
    _commands: dict[str, tuple[str, ...]]
    _offline_env: dict[str, str]
    plans: dict[str, dict[str, Path]] = field(default_factory=dict)

    def generate(self, route, checkout, destination):
        """Generate one offline plan and publish only its Nix file at destination."""
        command = self._commands[route]
        filename = PLAN_FILES[route]
        checkout, destination = Path(checkout).resolve(), Path(destination).absolute()
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        if destination.parent.resolve().is_relative_to(checkout):
            raise ValueError(f"plan destination must not be inside the checkout: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        expected_lock = _lock_bytes(checkout)
        with tempfile.TemporaryDirectory(prefix=".comparator-", dir=destination.parent) as tmp:
            scratch = Path(tmp) / "checkout"
            shutil.copytree(checkout, scratch, symlinks=True)
            for directory, _, _ in os.walk(scratch):
                path = Path(directory)
                path.chmod(path.stat().st_mode | stat.S_IWUSR)
            if os.path.lexists(scratch / filename):
                raise ValueError(f"{checkout} already has {filename}; expected a pristine checkout")
            # Bat uses crates.io with lockfile checksums, not crate2nix source
            # overrides or hash sidecars that could trigger a separate fetch.
            if route == "crate" and any(os.path.lexists(scratch / name) for name in (
                "crate2nix.json", "crate-hashes.json", "registry-hashes.json",
            )):
                raise ValueError(f"unexpected crate2nix configuration or hash sidecar in {checkout}")
            try:
                _run(destination, command, cwd=scratch, env=self._offline_env)
            finally:
                if _lock_bytes(scratch) != expected_lock or _lock_bytes(checkout) != expected_lock:
                    raise ValueError(f"{route} changed Cargo.lock while generating for {checkout}")
            output = scratch / filename
            if not stat.S_ISREG(output.lstat().st_mode) or not output.stat().st_size:
                raise ValueError(f"{route} did not generate a nonempty regular {filename}")
            plan = output.read_bytes()
            if any(os.fsencode(path) in plan for path in (scratch.resolve(), checkout)):
                raise ValueError(f"{route} generated a nonportable plan for {checkout}")
            destination.mkdir()
            (destination / filename).write_bytes(plan)
        _save(destination.parent / f"{destination.name}.plan.json", {
            "route": route, "filename": filename, "offline": True,
            "lockSha256": hashlib.sha256(expected_lock).hexdigest(),
            "planSha256": hashlib.sha256(plan).hexdigest(),
        })
        return destination


def prepare(prep, snapshot, flags, checkouts):
    """Realize pinned host tools, prime offline metadata and make reference plans."""
    work = Path(prep).resolve() / "comparator-plans"
    work.mkdir()
    snapshot = _store_path(str(snapshot))
    sources = {mode: Path(checkouts[mode]).resolve() for mode in (*GENERATED_MODES, "source-edit")}
    cold, edited = sources["cold"], sources["source-edit"]
    if (_lock_bytes(cold) != _lock_bytes(edited)
            or (cold / "Cargo.toml").read_bytes() != (edited / "Cargo.toml").read_bytes()):
        raise ValueError("source edit changed Cargo metadata inputs; cannot reuse cold comparator plans")

    lock_hashes = {}
    for mode in GENERATED_MODES:
        lock = _lock_bytes(sources[mode])
        for package in tomllib.loads(lock.decode("utf-8"))["package"]:
            if "source" in package and (package["source"] != CRATES_IO or not re.fullmatch(
                r"[0-9a-f]{64}", package.get("checksum", ""),
            )):
                raise ValueError(f"{mode}: unsupported source or missing checksum for {package['name']}")
        lock_hashes[mode] = hashlib.sha256(lock).hexdigest()

    archive = json.loads(_run(work / "cargo2nix-inputs", [
        *NIX, "flake", "archive", "--json", "--no-write-lock-file", CARGO2NIX,
    ], cwd=work))
    cargo2nix_src = _store_path(archive["path"])
    pins = frozenset(_archive_paths(archive))
    # Use the benchmark's own pinned Cargo/rustc, including for the rustc
    # probes performed by cargo2nix's embedded resolver. Its Nix wrapper
    # prepends an older Rust toolchain, so PATH alone is not sufficient.
    pkgs = f'(builtins.getFlake {json.dumps("path:" + snapshot)}).inputs.nixpkgs.legacyPackages.x86_64-linux'
    build = [*NIX, "build", *LOCAL, *flags, "--no-link", "--print-out-paths", "--no-write-lock-file"]
    toolchain = _store_path(_run(work / "toolchain", [
        *build, "--impure", "--expr",
        f'let p = {pkgs}; in p.symlinkJoin {{ name = "lifecycle-comparator-toolchain"; paths = [ p.cargo p.rustc ]; }}',
    ], cwd=work))
    crate2nix = _store_path(_run(work / "crate2nix", [
        *build, "--impure", "--expr", pkgs + ".crate2nix",
    ], cwd=work))
    cargo2nix = _store_path(_run(work / "cargo2nix", [
        *build, f"{CARGO2NIX}#packages.x86_64-linux.cargo2nix",
    ], cwd=work))
    executables = {
        "cargo": f"{toolchain}/bin/cargo", "rustc": f"{toolchain}/bin/rustc",
        "crate2nix": f"{crate2nix}/bin/crate2nix", "cargo2nix": f"{cargo2nix}/bin/cargo2nix",
    }
    home, cargo_home, guards = (work / name for name in ("home", "cargo-home", "no-prefetch"))
    for directory in (home, cargo_home, guards):
        directory.mkdir()
    # CARGO_NET_OFFLINE covers both Cargo implementations. Fail closed if
    # crate2nix would fall back to a non-Cargo network fetch for a missing hash.
    for name in ("nix-prefetch-url", "nix-prefetch-git"):
        guard = guards / name
        guard.write_text('#!/bin/sh\necho "unexpected offline generator fetch: $0" >&2\nexit 1\n')
        guard.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key in (
        "SSL_CERT_FILE", "SSL_CERT_DIR", "NIX_SSL_CERT_FILE", "CURL_CA_BUNDLE",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    )}
    env.update(LC_ALL="C", HOME=str(home), PATH=f"{guards}:{toolchain}/bin", CARGO_HOME=str(cargo_home),
               CARGO=executables["cargo"], RUSTC=executables["rustc"],
               CARGO_REGISTRIES_CRATES_IO_PROTOCOL="sparse", CARGO_CACHE_AUTO_CLEAN_FREQUENCY="never",
               CARGO_NET_OFFLINE="true")
    versions = {}
    for name, executable in executables.items():
        version = _run(work / f"{name}-version", [executable, "--version"], cwd=work, env=env)
        versions[name] = {"executable": executable, "resolved": str(Path(executable).resolve()), "version": version}
    frozen_inputs = json.loads((Path(snapshot) / "flake.lock").read_text())["nodes"]
    _save(work / "pins.json", {
        "snapshot": snapshot, "nixpkgs": frozen_inputs["nixpkgs"]["locked"], "cargo2nix": CARGO2NIX,
        "cargo2nixSource": cargo2nix_src, "flakeInputs": sorted(pins), "tools": versions,
        "cargoHome": str(cargo_home), "lockSha256": lock_hashes,
    })

    # Do not host-filter the fetch: crate2nix uses all-feature metadata, and
    # cargo2nix loads even the packages for other platforms into its resolver.
    for mode in GENERATED_MODES:
        checkout = sources[mode]
        before = _lock_bytes(checkout)
        try:
            _run(work / f"fetch-{mode}", [executables["cargo"], "fetch", "--locked"],
                 cwd=checkout, env={**env, "CARGO_NET_OFFLINE": "false"})
        finally:
            if _lock_bytes(checkout) != before:
                raise ValueError(f"cargo fetch changed {mode}/Cargo.lock")

    prepared = ComparatorPlans(pins, cargo2nix_src, {
        "crate": (executables["crate2nix"], "generate", "-o", PLAN_FILES["crate"]),
        "cargo": (executables["cargo2nix"], "--locked"),
    }, env)
    # The offline reference runs exercise both exact generator executables
    # before timing, validating that priming suffices for both lockfiles.
    for mode in GENERATED_MODES:
        prepared.plans[mode] = {
            route: prepared.generate(route, sources[mode], work / mode / route) for route in PLAN_FILES
        }
    prepared.plans["source-edit"] = dict(prepared.plans["cold"])
    return prepared
