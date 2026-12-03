#!/usr/bin/env bash
set -euo pipefail

expr=$(dirname -- "${BASH_SOURCE[0]}")/cache-control.nix
work=$(mktemp -d /tmp/unit2nix-cache-control.XXXXXX)
cache="file://$work/cache"
transfer_store="local?root=$work/transfer-store"
build_store="local?root=$work/build-store"
printf 'Cache and private stores: %s\n' "$work"

nix_cmd=(nix --extra-experimental-features 'nix-command flakes')
build_args=(--impure --no-link --print-out-paths -f "$expr")

# Prepare in the regular store; export only the realized runtime closure.
bash_path=$("${nix_cmd[@]}" build "${build_args[@]}" 'shell^out')
installable=("${build_args[@]}" --argstr bashPath "$bash_path" control)
out=$("${nix_cmd[@]}" build "${installable[@]}")
"${nix_cmd[@]}" copy --to "$cache" "$out"

# Trust the scratch cache only for these commands. Both private stores start
# with only the builder closure, so the direct copy cannot warm the build probe.
private_args=(--max-jobs 0 --option builders '' --option require-sigs false)
for store in "$transfer_store" "$build_store"; do
  "${nix_cmd[@]}" copy "${private_args[@]}" --to "$store" "$bash_path"
done

printf '\nKnown-output transfer: %s\n' "$out"
"${nix_cmd[@]}" copy "${private_args[@]}" --from "$cache" --to "$transfer_store" "$out"
"${nix_cmd[@]}" path-info --store "$transfer_store" --recursive "$out"

printf '\nBuild by installable: %s\n' control
realized=$("${nix_cmd[@]}" build "${private_args[@]}" --store "$build_store" --eval-store "$build_store" \
  --option substitute true --option substituters "$cache" \
  --option allow-import-from-derivation false "${installable[@]}")
if [[ $realized != "$out" ]]; then
  printf 'Expected output %s, got %s\n' "$out" "$realized" >&2
  exit 1
fi
"${nix_cmd[@]}" path-info --store "$build_store" --recursive "$realized"
