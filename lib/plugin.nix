# Build a Rust workspace using the unit2nix Nix plugin.
#
# Trust: use only for trusted workspaces, flakes, and Cargo configuration.
# The native builtin runs Cargo during evaluation with the evaluator's
# privileges, outside the Nix build sandbox. Cargo can execute programs
# selected by its configuration. See ../docs/plugin-trust.md.
#
# Requires: nix --option plugin-files /path/to/libunit2nix_plugin.so
#
# Usage:
#   let
#     ws = import ./plugin.nix {
#       inherit pkgs;
#       src = ./.;  # workspace root with Cargo.toml + Cargo.lock
#     };
#   in ws.allWorkspaceMembers

{
  pkgs,
  lib ? pkgs.lib,
  src,
  buildRustCrateForPkgs ? pkgs: pkgs.buildRustCrate,
  rustToolchain ? null,
  defaultCrateOverrides ? null,
  extraCrateOverrides ? {},
  clippyArgs ? [],
  members ? null,
  externalSources ? { },
  localSourceFilter ? null,
  # Plugin-specific options
  target ? null,
  includeDev ? false,
  workspace ? false,
  features ? null,
  allFeatures ? false,
  noDefaultFeatures ? false,
  bin ? null,
  package ? null,
}:

let
  # Call the native builtin to resolve the workspace
  resolved = builtins.resolveUnitGraph ({
    manifestPath = "${src}/Cargo.toml";
  } // lib.optionalAttrs (target != null) {
    inherit target;
  } // lib.optionalAttrs includeDev {
    inherit includeDev;
  } // lib.optionalAttrs workspace {
    inherit workspace;
  } // lib.optionalAttrs (features != null) {
    inherit features;
  } // lib.optionalAttrs allFeatures {
    inherit allFeatures;
  } // lib.optionalAttrs noDefaultFeatures {
    inherit noDefaultFeatures;
  } // lib.optionalAttrs (bin != null) {
    inherit bin;
  } // lib.optionalAttrs (package != null) {
    inherit package;
  } // lib.optionalAttrs (members != null) {
    members = builtins.concatStringsSep "," members;
  });

in import ./build-from-unit-graph.nix {
  inherit
    pkgs
    lib
    src
    buildRustCrateForPkgs
    rustToolchain
    defaultCrateOverrides
    extraCrateOverrides
    clippyArgs
    members
    externalSources
    localSourceFilter
    ;
  # Pass the resolved attrset directly — no JSON file needed
  resolvedData = resolved;
  # Skip staleness check — the plugin resolves live from Cargo.toml
  skipStalenessCheck = true;
}
