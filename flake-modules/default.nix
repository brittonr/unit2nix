# Flake-parts module for unit2nix.
#
# Usage in consumer's flake.nix:
#
#   {
#     inputs = {
#       nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
#       flake-parts.url = "github:hercules-ci/flake-parts";
#       unit2nix.url = "github:brittonr/unit2nix";
#     };
#
#     outputs = inputs@{ flake-parts, ... }:
#       flake-parts.lib.mkFlake { inherit inputs; } {
#         imports = [ inputs.unit2nix.flakeModules.default ];
#         systems = [ "x86_64-linux" "aarch64-linux" ];
#
#         unit2nix = {
#           enable = true;
#           src = ./.;
#           resolvedJson = ./build-plan.json;
#           defaultPackage = "my-bin";
#         };
#       };
#   }

# This file is called with { unit2nixFlake } from flake.nix, returning a
# flake-parts module. The closure captures the unit2nix flake source so the
# module can apply the overlay and reference the CLI without the consumer
# needing to wire anything manually.

{ unit2nixFlake }:

{ lib, config, self, ... }:

let
  cfg = config.unit2nix;

  overlay = import ../nix/overlay.nix { self = unit2nixFlake; };

  # Flake evaluation sees a store snapshot, but update-plan must write into
  # the invoking checkout. Only plans inside the consumer flake have a local
  # destination we can infer.
  checkoutPrefix = "${self.outPath}/";
  updatePlanPath =
    if cfg.resolvedJson != null && lib.hasPrefix checkoutPrefix (toString cfg.resolvedJson) then
      "./${builtins.unsafeDiscardStringContext (lib.removePrefix checkoutPrefix (toString cfg.resolvedJson))}"
    else
      null;
in
{
  options.unit2nix = {
    enable = lib.mkEnableOption "unit2nix Rust build integration";

    src = lib.mkOption {
      type = lib.types.path;
      description = "Workspace source root.";
    };

    resolvedJson = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Path to the build plan. When null, uses auto mode (IFD). A path inside the consumer flake enables update-plan.";
    };

    workspaceDir = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Subdirectory within src for projects with external path deps.";
    };

    defaultPackage = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Workspace member name for packages.default. When null, uses allWorkspaceMembers.";
    };

    members = lib.mkOption {
      type = lib.types.nullOr (lib.types.listOf lib.types.str);
      default = null;
      description = "Workspace member filter. When null, all members are included.";
    };

    extraCrateOverrides = lib.mkOption {
      type = lib.types.attrs;
      default = { };
      description = "Project-specific -sys crate overrides merged on top of defaults.";
    };

    checks = {
      clippy = lib.mkEnableOption "clippy check" // {
        default = true;
      };
      tests = lib.mkEnableOption "test check" // {
        default = true;
      };
      overrides = lib.mkEnableOption "override coverage check" // {
        default = false;
      };
    };

    devShell = {
      enable = lib.mkEnableOption "dev shell with unit2nix + cargo + rustc" // {
        default = true;
      };
      extraPackages = lib.mkOption {
        type = lib.types.listOf lib.types.package;
        default = [ ];
        description = "Extra packages to include in the dev shell.";
      };
    };

    rustToolchain = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = "Custom nightly Rust toolchain for plan generation and the dev shell. Auto mode also passes it to Clippy.";
    };
  };

  config = lib.mkIf cfg.enable {
    perSystem =
      { pkgs, ... }:
      let
        # Apply the overlay to get pkgs.unit2nix
        unit2nixPkgs = (overlay pkgs pkgs).unit2nix;
        shellToolchain = if cfg.rustToolchain != null then cfg.rustToolchain else unit2nixPkgs.nightlyToolchain;

        # Build the workspace — manual mode or auto mode
        ws =
          if cfg.resolvedJson != null then
            unit2nixPkgs.buildFromUnitGraph (
              {
                src = cfg.src;
                resolvedJson = cfg.resolvedJson;
                extraCrateOverrides = cfg.extraCrateOverrides;
              }
              // lib.optionalAttrs (cfg.members != null) { members = cfg.members; }
            )
          else
            unit2nixPkgs.buildFromUnitGraphAuto (
              {
                src = cfg.src;
                extraCrateOverrides = cfg.extraCrateOverrides;
              }
              // lib.optionalAttrs (cfg.workspaceDir != null) { workspaceDir = cfg.workspaceDir; }
              // lib.optionalAttrs (cfg.members != null) { members = cfg.members; }
              // lib.optionalAttrs (cfg.rustToolchain != null) { rustToolchain = cfg.rustToolchain; }
            );

        # All workspace member names from the build result
        memberNames = builtins.attrNames ws.workspaceMembers;
      in
      {
        # packages.default — specific member or all
        packages =
          {
            default =
              if cfg.defaultPackage != null then
                ws.workspaceMembers.${cfg.defaultPackage}.build
              else
                ws.allWorkspaceMembers;
          }
          # packages.<name> — one per workspace member
          // lib.listToAttrs (
            map (name: {
              inherit name;
              value = ws.workspaceMembers.${name}.build;
            }) memberNames
          );

        checks =
          { }
          // lib.optionalAttrs cfg.checks.clippy {
            unit2nix-clippy = ws.clippy.allWorkspaceMembers;
          }
          // lib.optionalAttrs cfg.checks.tests {
            unit2nix-tests = pkgs.runCommand "unit2nix-tests" { } (
              lib.concatMapStrings (
                name:
                let
                  testCheck = ws.test.check.${name};
                in
                ''
                  echo "Running tests for ${name}..."
                  # test.check derivations are already built — just depend on them
                ''
              ) memberNames
              + ''
                ${lib.concatMapStrings (name: "ln -s ${ws.test.check.${name}} /dev/null 2>/dev/null || true\n") memberNames}
                touch $out
              ''
            );
          }
          // lib.optionalAttrs (cfg.checks.overrides && cfg.resolvedJson != null) {
            unit2nix-overrides = pkgs.runCommand "check-overrides" {
              nativeBuildInputs = [
                unit2nixPkgs.cli
                pkgs.jq
              ];
            } ''
              unit2nix --check-overrides --json -o ${cfg.resolvedJson} > report.json
              missing=$(jq -r '.missing' report.json)
              if [ "$missing" -gt 0 ]; then
                echo "Missing overrides detected:"
                jq -r '.crates[] | select(.status == "unknown") | "  \(.name) (links=\(.links))"' report.json
                exit 1
              fi
              cp report.json $out
            '';
          };

        devShells = lib.optionalAttrs cfg.devShell.enable {
          default = pkgs.mkShell {
            nativeBuildInputs = [
              unit2nixPkgs.cli
              shellToolchain
              pkgs.rust-analyzer
            ] ++ cfg.devShell.extraPackages;
            env = {
              CARGO = "${shellToolchain}/bin/cargo";
              RUSTC = "${shellToolchain}/bin/rustc";
            };
          };
        };

        apps = lib.optionalAttrs (updatePlanPath != null) {
          update-plan = {
            type = "app";
            program = toString (
              pkgs.writeShellScript "update-plan" ''
                ${lib.optionalString (cfg.rustToolchain != null) ''
                  export CARGO=${shellToolchain}/bin/cargo
                  export RUSTC=${shellToolchain}/bin/rustc
                ''}
                # Force a fresh resolve, but don't pass the flag twice if supplied by the caller.
                force=(--force)
                for arg in "$@"; do
                  if [[ "$arg" == --force ]]; then
                    force=()
                    break
                  fi
                done
                exec ${unit2nixPkgs.cli}/bin/unit2nix "''${force[@]}" --output ${lib.escapeShellArg updatePlanPath} "$@"
              ''
            );
          };
        };
      };
  };
}
