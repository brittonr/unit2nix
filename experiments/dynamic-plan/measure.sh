#!/usr/bin/env bash
# Run from a clean checkout; pass a retained evidence directory outside it.
set -euo pipefail
root=$(git -C "$(dirname -- "$0")" rev-parse --show-toplevel)
rev=${REVISION:-$(git -C "$root" rev-parse HEAD)}
mkdir -p -- "$1"
evidence=$(realpath -- "$1")
store=${STORE:-daemon}
common=(--store "$store" --impure --option builders '' --max-jobs 4 --cores 4)
archive=$(nix flake archive --json "git+file://$root?rev=$rev")
printf '%s\n' "$archive" > "$evidence/inputs.json"
printf '%s\n' "$rev" > "$evidence/revision"
source=$(jq -r .path <<< "$archive")
expr="$source/experiments/dynamic-plan/default.nix"
state=${STATE:-warm}
routes=${ROUTES:-ifd dynamic}
case "$state" in
  warm|cold|plan-warm) ;;
  *) echo "Invalid state: $state" >&2; exit 2 ;;
esac
if [[ $state != warm && ( $store != local\?root=* || ${SAMPLES:-1} != 1 || ( $routes != ifd && $routes != dynamic ) ) ]]; then
  echo 'Cold and plan-warm trials need a fresh private STORE, one route, and SAMPLES=1.' >&2
  exit 2
fi
if [[ $store != daemon ]]; then
  common+=(--option substituters '' --option secret-key-files '')
fi
printf 'state,route,sample,stage,seconds\n' > "$evidence/timings.csv"
measure() {
  local stage=$1; shift
  local target="$evidence/$route.$sample.$stage"
  local TIMEFORMAT=%3R
  { time "$@" > "$target.out" 2> "$target.log"; } 2> "$target.time"
  printf '%s,%s,%s,%s,%s\n' "$state" "$route" "$sample" "$stage" "$(cat "$target.time")" >> "$evidence/timings.csv"
}
for route in $routes; do
  if [[ $state == warm ]]; then
    nix build "${common[@]}" --no-link -f "$expr" "$route"
  fi
done
for ((sample=1; sample<=${SAMPLES:-1}; sample++)); do
  for route in $routes; do
    options=()
    [[ $route != dynamic ]] || options=(--option allow-import-from-derivation false)
    if [[ $state == warm ]]; then
      measure eval nix eval "${common[@]}" "${options[@]}" --raw -f "$expr" "$route.drvPath"
    fi
    measure total nix build "${common[@]}" "${options[@]}" --no-link --print-out-paths -f "$expr" "$route"
  done
done
