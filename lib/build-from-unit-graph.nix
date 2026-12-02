# Build a Rust workspace from unit2nix's pre-resolved JSON.
#
# All dependency resolution, feature expansion, and platform filtering is done
# by Cargo via `--unit-graph`. This file does zero resolution — it wires
# pre-resolved data to buildRustCrate.
#
# Usage:
#   let
#     ws = import ./build-from-unit-graph.nix {
#       inherit pkgs src;
#       resolvedJson = ./build-plan.json;
#     };
#   in ws.workspaceMembers.my-crate.build

{
  pkgs,
  lib ? pkgs.lib,
  # Workspace source root
  src,
  # Path to the pre-resolved JSON file (from unit2nix) — required unless resolvedData is provided
  resolvedJson ? null,
  # Pre-resolved attrset (from plugin or other source) — alternative to resolvedJson
  resolvedData ? null,
  # Optional: buildRustCrate override
  buildRustCrateForPkgs ? pkgs: pkgs.buildRustCrate,
  # Optional: full override of the crate overrides base layer.
  # When provided, replaces BOTH pkgs.defaultCrateOverrides AND unit2nix built-ins.
  # For most users, use extraCrateOverrides instead.
  defaultCrateOverrides ? null,
  # Optional: additional crate overrides merged ON TOP of the default stack
  # (pkgs.defaultCrateOverrides + unit2nix built-ins). Use this for project-specific
  # -sys crate overrides without repeating well-known boilerplate.
  extraCrateOverrides ? { },
  # Skip the Cargo.lock and local manifest staleness checks (default: false).
  skipStalenessCheck ? false,
  # Skip the cross-compilation target check (default: false).
  # Set to true when intentionally cross-compiling with a custom
  # buildRustCrateForPkgs that handles the host/target split.
  skipTargetCheck ? false,
  # Extra arguments passed to clippy-driver (e.g. ["-D" "warnings"]).
  # Used by the .clippy output — has no effect on normal builds.
  clippyArgs ? [ ],
  # Optional: custom Rust toolchain containing rustc + clippy-driver.
  # When set, the .clippy output uses this instead of pkgs.clippy + pkgs.rustc.
  # Required when buildRustCrateForPkgs uses a custom toolchain (e.g. from
  # rust-overlay) since the sysroot and clippy-driver must match the compiler.
  rustToolchain ? null,
  # Optional: path to Rust stdlib source for `-Z build-std` crates.
  # Required when the build plan contains stdlib crates (core, alloc, etc.).
  # Typically: "${rustToolchain}/lib/rustlib/src/rust"
  rustSrcPath ? null,
  # Optional: filter which workspace members are exposed.
  # When set, only listed member names appear in workspaceMembers,
  # allWorkspaceMembers, test, and clippy outputs.
  # All crates remain in the build plan (Nix laziness means unused ones are never built).
  members ? null,
  # Optional: provide sources for out-of-tree path dependencies.
  #
  # Maps absolute filesystem paths (as they appear in build-plan.json) to Nix
  # store paths. Use this for path deps that live outside the workspace and
  # weren't auto-resolved to git sources by the CLI.
  #
  # Example:
  #   externalSources."/home/user/sibling-repo/crates/foo" = sibling-repo + "/crates/foo";
  #
  # Flake inputs are the typical source:
  #   inputs.sibling-repo = { url = "github:user/sibling-repo"; flake = false; };
  #   externalSources."/home/user/sibling-repo/crates/foo" =
  #     "${sibling-repo}/crates/foo";
  externalSources ? { },
  # Optional extra filter for local crate sources.
  # Receives the same (path: type:) args as cleanSourceWith.filter.
  localSourceFilter ? null,
}:

let
  # Accept either a file path (resolvedJson) or an already-parsed attrset (resolvedData)
  resolved =
    if resolvedData != null then
      resolvedData
    else if resolvedJson != null then
      builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.readFile resolvedJson))
    else
      throw "build-from-unit-graph.nix: either resolvedJson or resolvedData must be provided";

  planVersion = resolved.version or null;
  _schemaCheck =
    if builtins.isInt planVersion && (planVersion == 1 || planVersion == 2) then true
    else throw "unit2nix: unsupported build plan schema version ${builtins.toJSON planVersion}; expected 1 or 2. Regenerate with a compatible unit2nix.";

  resolvedWorkspaceMembers = resolved.workspaceMembers or { };
  workspaceMemberIds = lib.genAttrs (builtins.attrValues resolvedWorkspaceMembers) (_: true);
  crateInfos = resolved.crates;
  crateNameByPackageId = lib.mapAttrs (_: info: info.crateName) crateInfos;
  crateVersionByPackageId = lib.mapAttrs (_: info: info.version) crateInfos;
  crateExternNameByPackageId = lib.mapAttrs (
    _: crateName: builtins.replaceStrings [ "-" ] [ "_" ] crateName
  ) crateNameByPackageId;
  crateProcMacroByPackageId = lib.mapAttrs (_: info: info.procMacro or false) crateInfos;

  # Staleness check: verify build-plan.json matches the current Cargo.lock.
  # Skipped when: check is disabled, hash is absent (old unit2nix), or Cargo.lock missing.
  cargoLockPath = src + "/Cargo.lock";
  hasCargoLockHash = (resolved.cargoLockHash or null) != null;
  cargoLockExists = builtins.pathExists cargoLockPath;
  shouldCheck = !skipStalenessCheck && hasCargoLockHash && cargoLockExists;
  currentHash = if shouldCheck then builtins.hashFile "sha256" cargoLockPath else "";
  _stalenessCheck =
    if shouldCheck && currentHash != resolved.cargoLockHash then
      builtins.throw ''
        unit2nix: build-plan.json is out of date!

        The Cargo.lock has changed since build-plan.json was generated.
        Regenerate it with:

          unit2nix

        Or equivalently:

          cargo unit2nix

        Set skipStalenessCheck = true to bypass this check.

        Expected: ${resolved.cargoLockHash}
        Got:      ${currentHash}
      ''
    else
      true;

  # Legacy plans need not contain the manifest table. When a table exists,
  # a missing file is stale too (it was present when generating the plan).
  _manifestCheck =
    skipStalenessCheck || builtins.all (
      relative:
      let
        path = src + "/${relative}";
        expected = resolved.manifestHashes.${relative};
      in
      if builtins.any (part: part == "" || part == "." || part == "..") (lib.splitString "/" relative) then
        throw "unit2nix: invalid workspace-relative manifest path ${relative} in build plan."
      else if !builtins.pathExists path then
        throw "unit2nix: build-plan.json is out of date: missing manifest ${relative}. Regenerate it with unit2nix."
      else if builtins.hashFile "sha256" path != expected then
        throw "unit2nix: build-plan.json is out of date: manifest ${relative} has changed. Regenerate it with unit2nix."
      else true
    ) (builtins.attrNames (resolved.manifestHashes or { }));

  # Cross-compilation target check: warn when the build plan's target triple
  # doesn't match the pkgs host platform. This catches silent mismatches where
  # e.g. an x86_64 plan is used with aarch64 pkgs (or vice versa).
  planTarget = resolved.target or null;
  hostConfig = pkgs.stdenv.hostPlatform.config;
  _targetCheck =
    if skipTargetCheck then
      true
    else if planTarget != null && planTarget != hostConfig then
      builtins.trace (
        "unit2nix: WARNING — build plan target '${planTarget}' differs from "
        + "pkgs host platform '${hostConfig}'. "
        + "For cross-compilation, use: pkgs.pkgsCross.<platform> or matching --target."
        + " Set skipTargetCheck = true to suppress this warning."
      ) true
    else
      true;

  # Workspace member filtering: validate and filter when `members` is set.
  allWorkspaceMemberNames = builtins.attrNames resolvedWorkspaceMembers;
  _membersValidation =
    if members != null then
      let
        invalid = builtins.filter (m: !builtins.hasAttr m resolvedWorkspaceMembers) members;
      in
      if invalid != [ ] then
        builtins.throw (
          "unit2nix: unknown workspace member(s): ${builtins.concatStringsSep ", " invalid}. "
          + "Valid members: ${builtins.concatStringsSep ", " allWorkspaceMemberNames}"
        )
      else
        true
    else
      true;

  filteredWorkspaceMembers =
    assert _membersValidation;
    if members != null then
      lib.genAttrs members (name: resolvedWorkspaceMembers.${name})
    else
      resolvedWorkspaceMembers;

  fetchSource = import ./fetch-source.nix {
    inherit
      pkgs
      src
      rustSrcPath
      externalSources
      localSourceFilter
      ;
  };

  crateSources = lib.mapAttrs (_: fetchSource) crateInfos;

  # Stdlib crate detection for build-std support.
  # When a build plan contains stdlib crates (core, alloc, compiler_builtins),
  # they must be built for the TARGET but NOT for the HOST. The host rustc
  # already provides these via its sysroot — passing them as --extern causes
  # "duplicate lang item" errors.
  stdlibPackageIds = lib.filterAttrs (_pid: info: (info.source.type or null) == "stdlib") crateInfos;
  isStdlibCrate = packageId: stdlibPackageIds ? ${packageId};
  hasStdlibCrates = stdlibPackageIds != { };

  # Built-in crate overrides from unit2nix (ring, tikv-jemalloc-sys, etc.)
  crateOverridesLib = import ./crate-overrides.nix { inherit pkgs; };

  # Three-layer override merge:
  #   1. pkgs.defaultCrateOverrides (nixpkgs community overrides)
  #   2. unit2nix built-in overrides (crate-overrides.nix)
  #   3. user extraCrateOverrides (project-specific)
  #
  # When defaultCrateOverrides is explicitly passed, it replaces layers 1+2.
  mergedOverrides =
    if defaultCrateOverrides != null then
      # User took full control — use their base, merge extra on top
      defaultCrateOverrides // extraCrateOverrides
    else
      # Default: nixpkgs → unit2nix built-ins → user extras
      pkgs.defaultCrateOverrides // crateOverridesLib.overrides // extraCrateOverrides;

  crateBuilder = cratePkgs:
    (buildRustCrateForPkgs cratePkgs).override { defaultCrateOverrides = mergedOverrides; };

  productionCrateInfos = lib.filterAttrs (_: info: !(info.testOnly or false)) crateInfos;
  buildableFor = isHost: infos:
    if isHost && hasStdlibCrates then lib.filterAttrs (pid: _: !isStdlibCrate pid) infos
    else infos;

  # Build the recursive crate set for a given pkgs instance.
  #
  # isHost: when true, this is the host (build-platform) crate set used for
  # build scripts and proc-macros. Stdlib crates are excluded — the host
  # rustc provides core/alloc via its sysroot.
  mkBuiltByPackageIdByPkgs =
    {
      isHost ? false,
      isTest ? false,
    }:
    cratePkgs:
    let
      buildRustCrate = crateBuilder cratePkgs;
      buildableCrates = buildableFor isHost (if isTest then crateInfos else productionCrateInfos);

      self = {
        # Each crate keyed by its full package ID
        crates = lib.mapAttrs (
          packageId: _: buildCrate { inherit isHost isTest; } self buildRustCrate packageId { }
        ) buildableCrates;

        # For proc-macro / build-dep host platform builds
        build = mkBuiltByPackageIdByPkgs { inherit isTest; isHost = true; } cratePkgs.buildPackages;
      };
    in
    self;

  # Build a single crate derivation.
  #
  # When `includeDevDeps` is true, devDependencies are appended to the
  # dependency list. This is used by the test build path for workspace members.
  #
  # The `hostCtx` parameter carries build-context flags (isHost) from
  # mkBuiltByPackageIdByPkgs. On the host path, stdlib crate deps are
  # filtered out — the host rustc provides core/alloc via its sysroot.
  buildCrate =
    hostCtx: self: buildRustCrate: packageId:
    {
      includeDevDeps ? false,
    }:
    let
      isHost = hostCtx.isHost or false;
      crateInfo = crateInfos.${packageId};
      isTest = hostCtx.isTest or false;
      contextInfo = if isTest then crateInfo.test or crateInfo else crateInfo;
      config = if isHost then contextInfo.host or contextInfo else contextInfo;

      # Resolve a normal dependency to its derivation.
      # Proc-macro deps must be built for the build platform (they run at compile time).
      depDrv =
        dep:
        if (dep.host or false) || crateProcMacroByPackageId.${dep.packageId} then
          self.build.crates.${dep.packageId}
        else
          self.crates.${dep.packageId};

      # Build dependencies always run on the build platform (they're compiled
      # into the build script which executes at build time, not on the target).
      buildDepDrv = dep: self.build.crates.${dep.packageId};

      normalDeps =
        if isHost && hasStdlibCrates then
          builtins.filter (dep: !isStdlibCrate dep.packageId) (config.dependencies or [ ])
        else
          config.dependencies or [ ];
      devDeps =
        if includeDevDeps then
          if isHost && hasStdlibCrates then
            builtins.filter (dep: !isStdlibCrate dep.packageId) (crateInfo.devDependencies or [ ])
          else
            crateInfo.devDependencies or [ ]
        else
          [ ];

      dependencies = map depDrv (normalDeps ++ devDeps);
      configuredBuildDeps = config.buildDependencies or [ ];
      buildDependencies = map buildDepDrv configuredBuildDeps;

      # Compute crate renames: when externCrateName differs from the dep's crateName
      allDeps = normalDeps ++ devDeps ++ configuredBuildDeps;
      renamedDeps = builtins.filter (
        dep: dep.externCrateName != crateExternNameByPackageId.${dep.packageId}
      ) allDeps;

      crateRenames =
        let
          grouped = lib.groupBy (dep: crateNameByPackageId.${dep.packageId}) renamedDeps;
          versionAndRename = dep: {
            rename = dep.externCrateName;
            version = crateVersionByPackageId.${dep.packageId};
          };
        in
        lib.mapAttrs (_name: builtins.map versionAndRename) grouped;

      crateSrc = crateSources.${packageId};

      # Pass a field through to buildRustCrate only when it's non-null.
      optionalField =
        field:
        lib.optionalAttrs ((crateInfo.${field} or null) != null) {
          ${field} = crateInfo.${field};
        };

      # v1 supported a host feature override but not host-specific edges.
      features =
        if isHost && planVersion == 1 then crateInfo.hostFeatures or crateInfo.features or [ ]
        else config.features or [ ];

      # Warn about -sys crates with `links` that have no override configured.
      linksValue = crateInfo.links or null;
      hasLinks = linksValue != null;
      hasOverride = mergedOverrides ? ${crateInfo.crateName};
      isKnownNoOverride = hasLinks && crateOverridesLib.isKnownNoOverride crateInfo.crateName linksValue;
      _linksWarning =
        if hasLinks && !hasOverride && !isKnownNoOverride then
          builtins.trace (
            "unit2nix: WARNING — crate '${crateInfo.crateName}' has links=\"${linksValue}\""
            + " but no override found. It may need native libraries.\n"
            + "  Add to your flake.nix:\n"
            + "    extraCrateOverrides = {\n"
            + "      ${crateInfo.crateName} = attrs: {\n"
            + "        nativeBuildInputs = [ pkgs.pkg-config ];\n"
            + "        buildInputs = [ pkgs.<library> ];\n"
            + "      };\n"
            + "    };\n"
            + "  See docs/sys-crate-overrides.md for details."
          ) true
        else
          true;
    in
    assert _linksWarning;
    buildRustCrate (
      {
        crateName = crateInfo.crateName;
        version = crateInfo.version;
        edition = crateInfo.edition or "2021";
        src = crateSrc;
        inherit
          dependencies
          buildDependencies
          crateRenames
          features
          ;
        procMacro = crateInfo.procMacro or false;
        crateBin = config.crateBin or [ ];
      }
      # When test targets have requiredFeatures, inject a preBuild hook
      # that removes test files whose features aren't satisfied. This runs
      # before buildRustCrate's blind `find tests/ -name '*.rs'` scan.
      // (
        let
          crateTests = crateInfo.crateTests or [ ];
          testsWithReqFeatures = builtins.filter (t: (t.requiredFeatures or [ ]) != [ ]) crateTests;
          excludeSnippets = map (
            t:
            let
              haveAll = builtins.all (feature: lib.elem feature features) t.requiredFeatures;
              path = lib.escapeShellArg t.path;
              message = lib.escapeShellArg "Excluding test ${t.name}: missing required features ${builtins.toJSON t.requiredFeatures}";
            in
            lib.optionalString (!haveAll) ''
              if [ -f ${path} ]; then
                printf '%s\n' ${message}
                rm -f -- ${path}
              fi
            ''
          ) testsWithReqFeatures;
          snippet = lib.concatStrings excludeSnippets;
        in
        lib.optionalAttrs (snippet != "") {
          preBuild = snippet;
        }
      ) // {
        authors = crateInfo.authors or [ ];

        # Cargo env vars that buildRustCrate doesn't set.
        # These are needed by crates that use env!() or std::env::var() in
        # build scripts or source (e.g., rmcp uses CARGO_CRATE_NAME,
        # nushell's build.rs reads CARGO_CFG_FEATURE).
        CARGO_CRATE_NAME = builtins.replaceStrings [ "-" ] [ "_" ] crateInfo.crateName;
        CARGO_CFG_FEATURE = builtins.concatStringsSep "," features;

        # Cargo sets CARGO_ENCODED_RUSTFLAGS to the encoded rustflags (empty by
        # default). Crates like rav1e and av-scenechange unwrap() on this var.
        CARGO_ENCODED_RUSTFLAGS = "";

        # Cargo sets CARGO_CFG_TARGET_FEATURE to comma-separated CPU features
        # (e.g. "fxsr,sse,sse2" on x86_64). Empty is safe — crates that read
        # this typically gate optional SIMD paths behind specific features.
        CARGO_CFG_TARGET_FEATURE = "";
      }
      // optionalField "sha256"
      // lib.optionalAttrs ((config.build or null) != null) { inherit (config) build; }
      // optionalField "libPath"
      // optionalField "libName"
      // optionalField "links"
      // lib.optionalAttrs ((crateInfo.libCrateTypes or [ ]) != [ ]) {
        type = crateInfo.libCrateTypes;
      }
      # Package metadata for CARGO_PKG_* env vars in build scripts
      // optionalField "description"
      // optionalField "homepage"
      // optionalField "license"
      // optionalField "repository"
    );

  builtCrates = mkBuiltByPackageIdByPkgs { } pkgs;

  # Resolve every test dependency through the test graph but never attach
  # a member's dev edges to its dependency variant: A(dev) -> B -> A(normal)
  # is valid Cargo and must not form a derivation cycle.
  testCrates = mkBuiltByPackageIdByPkgs { isTest = true; } pkgs;

  publicUsesHost = packageId: planVersion == 2 && crateProcMacroByPackageId.${packageId};
  publicBuild = graph: packageId:
    (if publicUsesHost packageId then graph.build else graph).crates.${packageId};

  testBuildForPackageId = packageId:
    let
      isHost = publicUsesHost packageId;
      cratePkgs = if isHost then pkgs.buildPackages else pkgs;
      dependencyGraph = if isHost then testCrates.build else testCrates;
    in
    buildCrate { inherit isHost; isTest = true; } dependencyGraph (crateBuilder cratePkgs)
      packageId { includeDevDeps = true; };

  # --- Clippy support ---
  #
  # clippy-driver is a drop-in replacement for rustc — same CLI flags, same
  # output artifacts, but also runs lint passes. We build a wrapper package
  # that exposes bin/rustc → clippy-driver so buildRustCrate (which invokes
  # `noisily rustc …`) runs clippy instead.
  #
  # Dependencies are built with the real rustc (and cached); only workspace
  # members use the clippy wrapper. All workspace members consistently use
  # clippy-driver so inter-member rlib metadata matches.

  clippyRustcWrapper =
    let
      # When a custom toolchain is provided (e.g. rust-overlay nightly),
      # use it for both clippy-driver and the sysroot. The toolchain must
      # include the clippy component.
      clippyDrv = if rustToolchain != null then rustToolchain else pkgs.clippy;
      rustcDrv = if rustToolchain != null then rustToolchain else pkgs.rustc;
      extraArgs = lib.concatMapStringsSep " " lib.escapeShellArg clippyArgs;
    in
    pkgs.runCommand "clippy-as-rustc" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
      mkdir -p $out/bin $out/lib
      # Symlink the compiler's libs (sysroot) so clippy-driver finds them
      ln -s ${rustcDrv}/lib/* $out/lib/

      # Wrap clippy-driver as "rustc" so buildRustCrate runs clippy
      makeWrapper ${clippyDrv}/bin/clippy-driver $out/bin/rustc \
        ${lib.optionalString (clippyArgs != [ ]) ''--add-flags "${extraArgs}"''}
    '';

  # Build workspace members under clippy, reusing normal dependency builds.
  # Non-workspace crates resolve to the exact same Nix store paths — no
  # redundant compilation.
  mkClippyBuiltByPkgs =
    {
      isHost ? false,
    }:
    cratePkgs:
    let
      normalBuilt = mkBuiltByPackageIdByPkgs { inherit isHost; } cratePkgs;

      normalBuildRustCrate = crateBuilder cratePkgs;

      # Clippy buildRustCrate: use clippy-driver as the compiler
      clippyBuildRustCrate = args: (normalBuildRustCrate args).override { rust = clippyRustcWrapper; };

      buildableCrates = buildableFor isHost productionCrateInfos;

      self = {
        crates = lib.mapAttrs (
          packageId: _:
          if builtins.hasAttr packageId workspaceMemberIds then
            buildCrate { inherit isHost; } self clippyBuildRustCrate packageId { }
          else
            normalBuilt.crates.${packageId}
        ) buildableCrates;
        # Build-platform crates use clippy for workspace members too,
        # so build scripts see the same rlib metadata as the lib phase.
        build = mkClippyBuiltByPkgs { isHost = true; } cratePkgs.buildPackages;
      };
    in
    self;

  clippyCrates = mkClippyBuiltByPkgs { } pkgs;

in
assert _schemaCheck;
assert _stalenessCheck;
assert _manifestCheck;
assert _targetCheck;
{
  # Workspace members keyed by crate name → { packageId, build }.
  # Uses the explicit workspaceMembers map from the JSON (set by cargo metadata),
  # not a heuristic based on source type.
  # When `members` is set, only expose selected members.
  # Internal crate graph (builtCrates, clippyCrates) still contains all crates —
  # filtering only affects what's exposed in the output attrset.
  workspaceMembers = lib.mapAttrs (_name: packageId: {
    inherit packageId;
    build = publicBuild builtCrates packageId;
  }) filteredWorkspaceMembers;

  # Convenience accessor for single-crate projects. For multi-root workspaces
  # (e.g., `--package a --package b`), only the first root is exposed here.
  # Use `workspaceMembers` to access all members by name.
  rootCrate =
    let
      roots = resolved.roots or [ ];
      rootId = if roots != [ ] then builtins.head roots else null;
    in
    if rootId != null then
      {
        packageId = rootId;
        build = publicBuild builtCrates rootId;
      }
    else
      null;

  allWorkspaceMembers = pkgs.symlinkJoin {
    name = "all-workspace-members";
    paths = lib.mapAttrsToList (
      _name: publicBuild builtCrates
    ) filteredWorkspaceMembers;
  };

  # Tests use Cargo's test configuration throughout their dependency closure.
  test = {
    workspaceMembers = lib.mapAttrs (_name: packageId: {
      inherit packageId;
      build = testBuildForPackageId packageId;
    }) filteredWorkspaceMembers;

    allWorkspaceMembers = pkgs.symlinkJoin {
      name = "all-workspace-members-test";
      paths = lib.mapAttrsToList (
        _name: packageId: testBuildForPackageId packageId
      ) filteredWorkspaceMembers;
    };

    # Run test binaries for workspace members.
    # test.check.<name> intentionally uses the same per-member graph as
    # test.workspaceMembers.<name>.build, then recompiles that one crate with
    # `--test` enabled to run its #[test] binaries.
    check = lib.mapAttrs (
      _name: packageId:
      let
        testBinDrv = (testBuildForPackageId packageId).override { buildTests = true; };
        crateName = crateInfos.${packageId}.crateName;
        crateSrc = crateSources.${packageId};
      in
      pkgs.runCommand "test-${crateName}" { } ''
        export CARGO_MANIFEST_DIR=${lib.escapeShellArg "${crateSrc}"}
        cd -- "$CARGO_MANIFEST_DIR"
        ran_test=0
        for t in "${testBinDrv}"/tests/*; do
          if [ -f "$t" ] && [ -x "$t" ]; then
            printf 'Running test: %s\n' "$(basename -- "$t")"
            "$t" || exit $?
            ran_test=1
          fi
        done
        if [ "$ran_test" = 0 ]; then
          echo 'unit2nix: no executable test binaries found; generate the plan with --include-dev and enable the required test features.' >&2
          exit 1
        fi
        touch "$out"
      ''
    ) filteredWorkspaceMembers;
  };

  # Clippy: workspace members checked with clippy-driver, dependencies
  # compiled normally (cached). Build any member to get clippy diagnostics;
  # the build fails if clippy reports errors.
  clippy = {
    workspaceMembers = lib.mapAttrs (_name: packageId: {
      inherit packageId;
      build = publicBuild clippyCrates packageId;
    }) filteredWorkspaceMembers;

    allWorkspaceMembers = pkgs.symlinkJoin {
      name = "all-workspace-members-clippy";
      paths = lib.mapAttrsToList (
        _name: publicBuild clippyCrates
      ) filteredWorkspaceMembers;
    };
  };

  inherit resolved;
  inherit builtCrates;
}
