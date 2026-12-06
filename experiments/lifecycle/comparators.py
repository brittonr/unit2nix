"""Generate comparator plans without changing the pinned lockfile."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from run import LOCAL, flake_paths, kind, logged, nix, save

CARGO2NIX = "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657"
MEMBERS = {"sample": "sample-bin", "ripgrep": "ripgrep", "ripgrep-pcre2": "ripgrep",
           "fd": "fd-find", "bat": "bat", "nushell": "nu"}
BINARIES = {"sample": "sample-bin", "ripgrep": "rg", "ripgrep-pcre2": "rg", "fd": "fd", "bat": "bat", "nushell": "nu"}


def prepare_comparators(work, snapshot, sources, apps, routes, flags):
    pins, timings, coverage, route_flags = set(), {}, {}, {}
    pkgs = f'(builtins.getFlake "path:{snapshot}").inputs.nixpkgs.legacyPackages.x86_64-linux'
    toolchain, _ = logged(work, "compiler-preflight", "build", *LOCAL, *flags, "--impure", "--expr",
                          f'let p = {pkgs}; in p.symlinkJoin {{ name = "lifecycle-generator-toolchain"; paths = [ p.cargo p.rustc ]; }}')
    env = {**os.environ, "PATH": toolchain + "/bin:" + os.environ["PATH"], "CARGO_HOME": str(work / "cargo-home")}
    for route in routes:
        try:
            is_crate = route == "crate"
            generator_args = ["--impure", "--expr", pkgs + ".crate2nix"] if is_crate else [CARGO2NIX]
            executable, _ = logged(work, route + "-generator", "build", *LOCAL, *flags, *generator_args)
            if not is_crate:
                pins.update(flake_paths(json.loads(nix("flake", "archive", "--json", CARGO2NIX))))
            spec = []
            for name in apps:
                source = Path(snapshot) / "sample_workspace" if name == "sample" else Path(sources[name])
                target = work / f"generated-{route}-{name}"
                shutil.copytree(source, target, symlinks=True)
                target.chmod(target.stat().st_mode | 0o200)
                lock = target / "Cargo.lock"
                expected = lock.read_bytes()
                lock.chmod(lock.stat().st_mode | 0o200)
                command = [executable + "/bin/crate2nix", "generate", "-o", "Crate2nix.nix"] if is_crate else [executable + "/bin/cargo2nix", "--locked"]
                start = time.monotonic()
                with (work / f"generate-{route}-{name}.log").open("w") as log:
                    subprocess.run(command, cwd=target, env=env, stdout=log, stderr=log, check=True)
                timings[f"{route}:{name}"] = time.monotonic() - start
                if lock.read_bytes() != expected:
                    raise ValueError(f"{route} changed {name}/Cargo.lock")
                spec.append({"source": str(source), "generated": str(target), "member": MEMBERS[name],
                             "bin": BINARIES[name], "features": ["pcre2"] if name == "ripgrep-pcre2" else []})
            manifest = work / (route + "-plans.json")
            save(manifest, spec)
            route_flags[route] = ["--impure", "-f", snapshot + "/experiments/lifecycle/comparators.nix",
                                  "--argstr", "snapshot", snapshot, "--argstr", "manifest", str(manifest)]
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            coverage[route] = {"status": "plan-generation-failed", "error": str(exc)}
    return route_flags, pins, timings, coverage
