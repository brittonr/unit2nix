{
  description = "unit2nix — per-crate Nix build plans from Cargo's unit graph";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    rust-overlay = {
      url = "github:oxalica/rust-overlay/e65c31bc66b9194a9fc5b5a9f97ac049523f9438";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      ...
    }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;

      perSystem = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          unit2nixPkgs = (self.overlays.default pkgs pkgs).unit2nix;

          inherit (unit2nixPkgs)
            buildFromUnitGraph
            buildFromUnitGraphAuto
            nightlyToolchain
            ;

          # Plugin-based builder (requires plugin loaded).
          buildFromUnitGraphPlugin = args: import ./lib/plugin.nix ({ inherit pkgs; } // args);

          unit2nix = unit2nixPkgs.cli;

          unit2nixPlugin = pkgs.callPackage ./nix/plugin.nix {
            inherit nightlyToolchain;
            nixComponents = pkgs.nixVersions.nixComponents_2_34;
          } // { nix = pkgs.nixVersions.nix_2_34; };

          # Vendor crate sources from a single Cargo.lock.
          # Returns { vendoredSources, cargoConfig, gitCheckouts }.
          vendorCargoDeps =
            {
              pkgs ? nixpkgs.legacyPackages.${system},
              cargoLock,
              gitObjectHashesJson ? null,
            }:
            import ./lib/vendor.nix {
              inherit pkgs cargoLock gitObjectHashesJson;
            };

          # Vendor crate sources from multiple Cargo.lock files.
          # Merges all lock files and produces a single vendor directory.
          # Returns { vendoredSources, cargoConfig, gitCheckouts }.
          vendorMultipleCargoDeps =
            {
              pkgs ? nixpkgs.legacyPackages.${system},
              cargoLocks,
              gitObjectHashesJson ? null,
            }:
            let
              lib = pkgs.lib;

              # Parse all lock files
              allLocked = map (lock: lib.importTOML lock) cargoLocks;

              # Merge all packages, deduplicating by (name, version, source)
              allPackages = builtins.concatLists (map (l: l.package or [ ]) allLocked);
              withSource = builtins.filter (p: p ? source) allPackages;
              byId = builtins.listToAttrs (
                map (p: {
                  name = "${p.name} ${p.version} (${p.source})";
                  value = p;
                }) withSource
              );

              # Write a minimal merged TOML lock file for vendor.nix.
              mergedLockToml = pkgs.writeText "merged-Cargo.lock" (
                "# Merged lock file\nversion = 3\n\n"
                + lib.concatMapStrings (
                  p:
                  "[[package]]\n"
                  + "name = ${builtins.toJSON p.name}\n"
                  + "version = ${builtins.toJSON p.version}\n"
                  + lib.optionalString (p ? source) "source = ${builtins.toJSON p.source}\n"
                  + lib.optionalString (p ? checksum) "checksum = ${builtins.toJSON p.checksum}\n"
                  + "\n"
                ) (builtins.attrValues byId)
              );
            in
            import ./lib/vendor.nix {
              inherit pkgs gitObjectHashesJson;
              cargoLock = mergedLockToml;
            };

          crateOverridesLib = import ./lib/crate-overrides.nix { inherit pkgs; };

          sampleWorkspace = buildFromUnitGraph {
            inherit pkgs;
            src = ./sample_workspace;
            resolvedJson = ./sample_workspace/build-plan.json;
          };
        in
        {
          lib = {
            inherit
              buildFromUnitGraph
              buildFromUnitGraphAuto
              buildFromUnitGraphPlugin
              vendorCargoDeps
              vendorMultipleCargoDeps
              ;
            crateOverrides = crateOverridesLib.overrides;
            isKnownNoOverride = crateOverridesLib.isKnownNoOverride;
          };

          packages = {
            default = unit2nix;
            inherit unit2nix unit2nixPlugin;
            # Reuse the exact planner toolchain for Cargo differential checks.
            inherit nightlyToolchain;
            sample = sampleWorkspace.allWorkspaceMembers;
            sample-bin = sampleWorkspace.workspaceMembers."sample-bin".build;
          };

          checks = import ./nix/checks.nix {
            inherit
              pkgs
              self
              system
              buildFromUnitGraph
              buildFromUnitGraphAuto
              unit2nix
              sampleWorkspace
              ;
          };

          devShells.default = import ./nix/devshell.nix { inherit pkgs nightlyToolchain; };
        }
      );

      pick = attr: nixpkgs.lib.mapAttrs (_: v: v.${attr}) perSystem;
    in
    {
      templates.default = {
        description = "Rust project with unit2nix per-crate Nix builds";
        path = ./templates/default;
      };

      overlays.default = import ./nix/overlay.nix { inherit self; };

      flakeModules.default = import ./flake-modules/default.nix { unit2nixFlake = self; };

      lib = pick "lib";
      packages = pick "packages";
      checks = pick "checks";
      devShells = pick "devShells";
    };
}
