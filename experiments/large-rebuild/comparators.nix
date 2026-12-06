# Build Bat from one generated plan and a separately staged checkout.
{ snapshot, source, generated, cargo2nixSrc }:
let
  system = "x86_64-linux";
  frozen = builtins.getFlake ("path:" + snapshot);
  pkgs = frozen.inputs.nixpkgs.legacyPackages.${system};
  planDir = /. + generated;
  src = builtins.storePath source;

  cratePlan = import (planDir + /Crate2nix.nix) {
    inherit pkgs;
    rootFeatures = [ "default" ];
    release = true;
    defaultCrateOverrides = pkgs.defaultCrateOverrides // {
      # The generated root src points at the plan directory; use all of the
      # staged source, including embedded assets and build-script templates.
      bat = _: { inherit src; };
      onig_sys = _: {
        nativeBuildInputs = [ pkgs.pkg-config ];
        buildInputs = [ pkgs.oniguruma ];
        RUSTONIG_SYSTEM_LIBONIG = "1";
      };
    };
  };

  # Preparation archives the pinned cargo2nix flake and its inputs.
  cargo2nix = builtins.getFlake ("path:" + cargo2nixSrc);
  cargoPkgs = import frozen.inputs.nixpkgs {
    inherit system;
    overlays = [ cargo2nix.overlays.default ];
  };
  rustToolchain = pkgs.symlinkJoin {
    name = "lifecycle-rust-${pkgs.rustc.version}";
    version = pkgs.rustc.version;
    paths = [ pkgs.rustc pkgs.cargo ];
  };
  cargoPlan = cargoPkgs.rustBuilder.makePackageSet {
    inherit rustToolchain;
    packageFun = import (planDir + /Cargo.nix);
    # The generated lock check appends a path literal to workspaceSrc.
    workspaceSrc = /. + source;
    rootFeatures = [ "bat/default" ];
    # Keep cargo2nix's generated Cargo profile rather than equating it with
    # buildRustCrate's direct rustc flags or the normalized Crane profile.
    release = true;
    packageOverrides = p:
      let
        inherit (p.rustBuilder.rustLib) makeOverride;
        systemLibs = name: libs: env: makeOverride {
          inherit name;
          overrideAttrs = old: env // {
            nativeBuildInputs = old.nativeBuildInputs ++ [ p.pkg-config ];
            propagatedBuildInputs = old.propagatedBuildInputs ++ libs;
          };
        };
      in p.rustBuilder.overrides.all ++ [
        (makeOverride {
          name = "bat";
          # Reuse the exact store path rather than re-importing the Nix path.
          overrideArgs = old: {
            inherit src;
            meta = (old.meta or { }) // { mainProgram = "bat"; };
          };
        })
        (systemLibs "libgit2-sys" [ p.libgit2 p.openssl p.zlib ] { LIBGIT2_SYS_USE_PKG_CONFIG = "1"; })
        (systemLibs "libz-sys" [ p.zlib ] { })
        (systemLibs "onig_sys" [ p.oniguruma ] { RUSTONIG_SYSTEM_LIBONIG = "1"; })
      ];
  };
in
{
  crate = cratePlan.workspaceMembers.bat.build;
  cargo = (cargoPlan.workspace.bat { }).bin;
}
