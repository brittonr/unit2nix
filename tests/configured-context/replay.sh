#!/usr/bin/env bash
# Usage: tests/configured-context/replay.sh {native|same-triple|cross} [evidence-dir]
set -euo pipefail

here=$(cd -- "$(dirname -- "$0")" && pwd)
mode=${1:?pass native, same-triple, or cross}
case "$mode" in
  native|same-triple|cross) ;;
  *) echo "Unknown mode: $mode" >&2; exit 2 ;;
esac
if [[ $# -ge 2 ]]; then
  mkdir -p -- "$2"
  evidence=$(cd -- "$2" && pwd)
else
  evidence=$(mktemp -d)
fi
printf 'Evidence: %s\n' "$evidence"
if [[ $mode == cross && $(uname -sm) != 'Linux x86_64' ]]; then
  echo 'UNSUPPORTED: this replay crosses from x86_64-linux to aarch64-linux.' | tee "$evidence/outcome"
  exit 77
fi
printf 'INCOMPLETE: %s\n' "$mode" > "$evidence/outcome"
nix_args=(--argstr mode "$mode")
if ! tools=$(nix build --impure --no-link --print-out-paths -f "$here/replay.nix" "${nix_args[@]}" tools 2>"$evidence/tools.log"); then
  cat "$evidence/tools.log" >&2
  echo 'FAILED: could not realize the pinned fixture toolchain; no comparison ran.' | tee "$evidence/outcome"
  exit 1
fi
export CARGO="$tools/bin/cargo" RUSTC="$tools/bin/rustc"
export PATH="$tools/bin:$PATH"
export CARGO_HOME="$evidence/cargo-home" CARGO_NET_OFFLINE=true
export RUST_TEST_NOCAPTURE=1
"$CARGO" -Vv > "$evidence/cargo-version.txt"
"$RUSTC" -Vv > "$evidence/rustc-version.txt"
cp "$here/../../flake.lock" "$evidence/flake.lock"
triple=$(awk '/^host: / {print $2}' "$evidence/rustc-version.txt")
host_key=${triple^^}
host_key=${host_key//-/_}
export "CARGO_TARGET_${host_key}_LINKER=$tools/bin/cc"
unset RUSTFLAGS CARGO_BUILD_RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
target_prefix=
args=()
if [[ $mode != native ]]; then
  if [[ $mode == cross ]]; then triple=aarch64-unknown-linux-gnu; fi
  args=(--target "$triple")
  target_prefix="$triple/"
  key=${triple^^}
  key=${key//-/_}
  export "CARGO_TARGET_${key}_LINKER=$tools/bin/fixture-linker"
  export "CARGO_TARGET_${key}_RUNNER=$tools/bin/execute-fixture"
fi

cd "$here/workspace"
for member in fixture-build fixture-macro; do
  out="$evidence/$member"
  mkdir -p "$out"
  CARGO_TARGET_DIR=$(mktemp -d "$out/cargo-target.XXXXXX")
  export CARGO_TARGET_DIR
  "$CARGO" metadata --format-version=1 --locked > "$out/metadata.json"
  "$CARGO" build --locked -p "$member" "${args[@]}" --unit-graph -Z unstable-options > "$out/build.unit-graph.json"
  "$CARGO" test --locked -p "$member" "${args[@]}" --no-run --unit-graph -Z unstable-options > "$out/test.unit-graph.json"
  "$CARGO" build --locked -p "$member" "${args[@]}" -vv > "$out/cargo-build.log" 2>&1
  binary="$CARGO_TARGET_DIR/${target_prefix}debug/$member"
  "$tools/bin/execute-fixture" "$binary" | tee "$out/cargo-build.out"
  "$CARGO" test --locked -p "$member" "${args[@]}" -vv > "$out/cargo-test.log" 2>&1
  grep -F 'observation: host=host-optional runtime=dev dev-driver=dev' "$out/cargo-test.log" > "$out/cargo-test.out"

  "$tools/bin/unit2nix" --package "$member" "${args[@]}" --no-check -o "$out/build-only.json"
  "$tools/bin/unit2nix" --package "$member" "${args[@]}" --include-dev --no-check -o "$out/build-plan.json"
  "$tools/bin/jq" -e '
    .version == 2 and (has("workspaceRoot") | not) and
    ([.crates[] | select(.crateName == "configured-helper")][0] |
     .features == [] and .dependencies == [] and
     .host.features == ["host"] and (.host.dependencies | map(.externCrateName)) == ["host_only"] and
     .test.features == ["dev"] and .test.host.features == ["host"])
  ' "$out/build-plan.json" >/dev/null

  nix_member=("${nix_args[@]}" --argstr member "$member")
  nix_dev=("${nix_member[@]}" --argstr plan "$out/build-plan.json")
  nix_plain=("${nix_member[@]}" --argstr plan "$out/build-only.json")
  nix_build() {
    nix build --impure --no-link --print-out-paths -L -f "$here/replay.nix" "${nix_dev[@]}" "$1" 2>"$out/nix-$1.log"
  }
  nix-instantiate "$here/replay.nix" "${nix_plain[@]}" -A build > "$out/nix-plain.drv"
  nix-instantiate "$here/replay.nix" "${nix_dev[@]}" -A build > "$out/nix-build.drv"
  diff -u "$out/nix-plain.drv" "$out/nix-build.drv"
  bin=$(nix_build build)
  "$tools/bin/execute-fixture" "$bin/bin/$member" | tee "$out/nix-build.out"
  grep -Fx 'host=host-optional runtime=runtime' "$out/cargo-build.out"
  diff -u "$out/cargo-build.out" "$out/nix-build.out"

  bin=$(nix_build testBuild)
  "$tools/bin/execute-fixture" "$bin/bin/$member" | tee "$out/nix-test.out"
  grep -Fx 'host=host-optional runtime=dev' "$out/nix-test.out"
  nix_build check > "$out/nix-check.path"

  # A valid but semantically collapsed plan must build and give a wrong answer.
  bin=$(nix_build control)
  "$tools/bin/execute-fixture" "$bin/bin/$member" | tee "$out/nix-collapsed.out"
  grep -Fx 'host=host-optional runtime=host-optional' "$out/nix-collapsed.out"
  if cmp -s "$out/cargo-build.out" "$out/nix-collapsed.out"; then
    echo 'Collapsed-context control was not detected.' >&2
    exit 1
  fi

  # Archive the complete realized derivation inputs and dependencies, plus
  # compiler/build logs (including reused builds when their logs are present).
  for kind in build testBuild control; do
    drv=$(nix-instantiate "$here/replay.nix" "${nix_dev[@]}" -A "$kind")
    nix derivation show --recursive "$drv" > "$out/nix-$kind.derivations.json"
    "$tools/bin/jq" -r '(.derivations // .) | keys[] | select(test("-(fixture-(build|macro)|configured-helper|host-only|dev-driver|observe-macro)-0\\.1\\.0.*\\.drv$")) | if startswith("/") then . else "/nix/store/" + . end' \
      "$out/nix-$kind.derivations.json" | sort -u | while IFS= read -r dep; do
        nix-store --read-log "$dep" > "$out/$(basename "$dep").log" 2>&1 || \
          printf '\nNo local build log for %s (e.g. a remote cache hit).\n' "$dep" >> "$out/$(basename "$dep").log"
      done
  done
done
printf 'EXECUTED: %s; Cargo and Nix agree, collapsed control disagrees.\n' "$mode" | tee "$evidence/outcome"
