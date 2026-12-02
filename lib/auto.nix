# Auto-build: generate build-plan.json via IFD and build with buildFromUnitGraph.
#
# Vendors crate sources from Cargo.lock, runs unit2nix in a sandboxed
# derivation, and imports the result at eval time (IFD). No manual
# regeneration step needed.
#
# Requires: IFD enabled (default in Nix; disabled on Hydra).
#
# Usage:
#   let
#     ws = import ./auto.nix {
#       inherit pkgs;
#       unit2nix = <unit2nix package>;
#       src = ./.;
#     };
#   in ws.workspaceMembers.my-crate.build

args@{
  pkgs,
  lib ? pkgs.lib,
  # The unit2nix Nix package with its default Cargo and rustc.
  unit2nix,
  # Workspace source root
  src,
  # Optional: subdirectory within src containing Cargo.toml.
  # Use when src is a parent directory containing multiple repos
  # (e.g., for workspaces with `path = "../sibling"` dependencies).
  workspaceDir ? null,
  # Optional: buildRustCrate override (forwarded to buildFromUnitGraph)
  buildRustCrateForPkgs ? pkgs: pkgs.buildRustCrate,
  # Optional: full override of the crate overrides base layer (forwarded to buildFromUnitGraph).
  # When provided, replaces both pkgs.defaultCrateOverrides and unit2nix built-ins.
  defaultCrateOverrides ? null,
  # Optional: additional crate overrides on top of defaults (forwarded to buildFromUnitGraph)
  extraCrateOverrides ? {},
  # Optional: extra arguments passed to clippy-driver (e.g. ["-D" "warnings"])
  clippyArgs ? [],
  # Optional: filter which workspace members are exposed (forwarded to buildFromUnitGraph)
  members ? null,
  # Optional: Rust toolchain (e.g. nightly from rust-overlay) for plan generation
  # and clippy. This overrides the generator's bundled Cargo and rustc.
  rustToolchain ? null,
  # Pass --workspace to cargo for per-crate test support.
  # When true, ALL workspace members are resolved (including dev-deps),
  # enabling test.check.<member> for every crate in the workspace.
  workspace ? false,
  # Optional: build a specific package (passed as -p to unit2nix)
  package ? null,
  # Optional: features to enable (comma-separated string, passed as --features)
  features ? null,
  # Optional: enable all features
  allFeatures ? false,
  # Optional: disable default features
  noDefaultFeatures ? false,
  # Optional: include dev-dependencies in the resolve
  includeDev ? false,
  # Optional: build a specific binary target (passed as --bin to unit2nix).
  # More restrictive than 'package': only captures deps for one binary,
  # avoiding resolution of optional path deps used by other targets.
  bin ? null,
  # Don't pass --locked to cargo. Needed when external optional deps have
  # been stripped from the manifest but their transitive deps remain in
  # Cargo.lock.
  noLocked ? false,
  # Build standard library from source (e.g. "core,alloc" for no_std targets).
  # Passes --build-std to unit2nix, which passes -Z build-std to cargo.
  buildStd ? null,
  # Features for -Z build-std-features (e.g. "compiler-builtins-mem").
  buildStdFeatures ? null,
  # Path to Rust stdlib source for build-std crates.
  # Required when buildStd is set. Typically "${rustToolchain}/lib/rustlib/src/rust".
  rustSrcPath ? null,
  # Sources for out-of-tree path dependencies (sibling repos, monorepo crates).
  #
  # Maps **relative paths** (as they appear in Cargo.toml) to Nix store paths.
  # The planner links them into its source copy and rewrites reported local
  # source paths to their store paths for fetch-source.nix.
  #
  # Example (workspace has `rat-tui = { path = "../sibling/crates/rat-tui" }`):
  #   externalSources = { "../sibling" = sibling-flake-input; };
  externalSources ? {},
  # Optional extra filter for local crate sources forwarded to buildFromUnitGraph.
  localSourceFilter ? null,
  # Experimental: expose only allWorkspaceMembers, with no plan IFD.
  dynamic ? false,
  # Internal planner-only entry for consumers that do not use IFD.
  planOnly ? false,
}:

let
  # The actual workspace root (for Cargo.toml, Cargo.lock, etc.)
  workspaceSrc = if workspaceDir != null then src + "/${workspaceDir}" else src;

  cargoLockPath = workspaceSrc + "/Cargo.lock";

  manifestRelPath =
    if workspaceDir != null
    then "${workspaceDir}/Cargo.toml"
    else "Cargo.toml";

  vendor = import ./vendor.nix {
    inherit pkgs lib;
    cargoLock = cargoLockPath;
    gitObjectHashesJson =
      if builtins.pathExists (workspaceSrc + "/git-object-hashes.json")
      then workspaceSrc + "/git-object-hashes.json"
      else null;
  };

  # Copy the canonical, revision-scoped Git object databases to writable bare
  # repos. Hash the tuple, not a sanitized URL (which isn't unique).
  initGitReposScript = lib.concatMapStrings (repo:
    let key = builtins.hashString "sha256" (builtins.toJSON [ repo.url repo.rev ]);
    in ''
      _repo_dir="$UNIT2NIX_GIT_ROOT/repos/${key}"
      cp -r -- "${repo.src}/.git" "$_repo_dir"
      chmod -R u+w "$_repo_dir"
      rm -rf "$_repo_dir/hooks"
      printf '%s\t%s\t%s\n' ${lib.escapeShellArg repo.url} ${lib.escapeShellArg repo.rev} ${key} \
        >> "$UNIT2NIX_GIT_ROOT/repo-map"
    ''
  ) vendor.gitCheckouts;

  # Cargo's CLI Git backend fetches into its own bare repository. Serve
  # locked commits locally while preserving Cargo's destination refspec.
  fakeGit = pkgs.writeShellScript "git" ''
    set -eu
    real_git="${pkgs.git}/bin/git"
    case "''${1:-}" in
      fetch|clone) ;;
      *) exec "$real_git" "$@" ;;
    esac

    args=("$@")
    for ((i = 1; i < ''${#args[@]}; i++)); do
      case "''${args[i]}" in
        --config|--upload-pack|--depth|--shallow-since|-o|-t|-j) ((i += 1)) ;;
        --) ((i += 1)); break ;;
        -*) ;;
        *) break ;;
      esac
    done
    url="''${args[i]:-}"
    refspecs=("''${args[@]:i+1}")
    revs=()
    paths=()
    while IFS=$'\t' read -r map_url map_rev key; do
      if [ "$map_url" = "$url" ]; then
        revs+=("$map_rev")
        paths+=("$UNIT2NIX_GIT_ROOT/repos/$key")
      fi
    done < "$UNIT2NIX_GIT_ROOT/repo-map"
    count="''${#paths[@]}"
    if [ "$count" -eq 0 ]; then
      exec "$real_git" "$@"
    fi

    if [ "$1" = clone ] && [ "$count" -eq 1 ] && [ "''${#refspecs[@]}" -eq 1 ]; then
      dest="''${refspecs[0]}"
      "$real_git" init --bare -- "$dest"
      exec "$real_git" -C "$dest" fetch --update-shallow -- "''${paths[0]}" "+''${revs[0]}:refs/heads/_cargo_head"
    fi

    if [ "$1" = fetch ]; then
      if [ "''${#refspecs[@]}" -eq 1 ]; then
        source_ref="''${refspecs[0]#+}"
        source_ref="''${source_ref%%:*}"
        if [[ "$source_ref" =~ ^([[:xdigit:]]{40}|[[:xdigit:]]{64})$ ]]; then
          for ((j = 0; j < count; j++)); do
            if [ "''${revs[j]}" = "$source_ref" ]; then
              args[i]="''${paths[j]}"
              exec "$real_git" fetch --update-shallow "''${args[@]:1}"
            fi
          done
          printf 'unit2nix: Git revision %s is not in the vendored sources for %s\n' "$source_ref" "$url" >&2
          exit 1
        fi
      fi

      if [ "$count" -eq 1 ]; then
        args[i]="''${paths[0]}"
        exec "$real_git" fetch --update-shallow "''${args[@]:1}"
      fi

      # Without its direct-SHA fast path, Cargo requests all branches and
      # HEAD even for a locked dependency. Supply all locked objects under
      # distinct refs so Cargo can resolve its SHA; don't invent a HEAD.
      if [ "''${#refspecs[@]}" -eq 2 ] &&
        [ "''${refspecs[0]}" = '+refs/heads/*:refs/remotes/origin/*' ] &&
        [ "''${refspecs[1]}" = '+HEAD:refs/remotes/origin/HEAD' ]; then
        for ((j = 0; j < count; j++)); do
          rev="''${revs[j]}"
          "$real_git" fetch --update-shallow "''${args[@]:1:i-1}" "''${paths[j]}" "+$rev:refs/commit/$rev"
        done
        exit 0
      fi
    fi

    printf 'unit2nix: cannot select one of %s vendored Git revisions for %s (%s)\n' "$count" "$url" "$1" >&2
    exit 1
  '';

  # Generate build-plan.json in a sandboxed derivation.
  # Cargo uses vendored sources (no network access needed).
  hasGitDeps = vendor.gitCheckouts != [];

  generatedPlan = pkgs.runCommand "unit2nix-build-plan" {
    nativeBuildInputs = [ unit2nix ]
      ++ lib.optional hasGitDeps pkgs.git
      ++ lib.optionals (externalSources != {}) [ pkgs.coreutils pkgs.jq ];
    preferLocalBuild = true;
  } ''
    cd -P -- "$NIX_BUILD_TOP"

    ${lib.optionalString (rustToolchain != null) ''
      export CARGO="${rustToolchain}/bin/cargo"
      export RUSTC="${rustToolchain}/bin/rustc"
      export PATH="${rustToolchain}/bin:$PATH"
    ''}

    export CARGO_HOME="$PWD/cargo-home"
    mkdir -p "$CARGO_HOME"

    # Cargo config: vendor crates-io deps, use CLI git for git deps
    cat ${vendor.cargoConfig} > "$CARGO_HOME/config.toml"
    ${lib.optionalString hasGitDeps ''
      cat >> "$CARGO_HOME/config.toml" <<'GITCFG'

      [net]
      git-fetch-with-cli = true
    GITCFG

      export UNIT2NIX_GIT_ROOT="$PWD/git"
      mkdir -p "$UNIT2NIX_GIT_ROOT/repos" "$UNIT2NIX_GIT_ROOT/bin"
      : > "$UNIT2NIX_GIT_ROOT/repo-map"
      ${initGitReposScript}

      ln -s "${fakeGit}" "$UNIT2NIX_GIT_ROOT/bin/git"
      export PATH="$UNIT2NIX_GIT_ROOT/bin:$PATH"
    ''}

    _plan="$PWD/build-plan.json"

    # Copy the source tree, preserving layout for relative path dependencies.
    cp -r -- "${src}" source
    chmod -R u+w source
    cd -P -- source

    ${lib.optionalString (externalSources != {}) ''
      _workspace_root="$(cd -P -- ${lib.escapeShellArg (if workspaceDir == null then "." else workspaceDir)} && pwd -P)"
      _external_paths=()
      ${lib.concatStringsSep "\n" (lib.mapAttrsToList (relPath: storePath: ''
        _rel=${lib.escapeShellArg relPath}
        _target=${lib.escapeShellArg "${storePath}"}
        _abs="$(realpath -m -s -- "$_workspace_root/$_rel")"
        mkdir -p -- "$(dirname -- "$_abs")"
        ln -sfnT -- "$_target" "$_abs"
        _external_paths+=("$_abs" "''${_target%/}")
      '') externalSources)}
    ''}

    unit2nix --manifest-path ${lib.escapeShellArg "./${manifestRelPath}"} -o "$_plan" --no-check \
      ${lib.optionalString workspace "--workspace"} \
      ${lib.optionalString (package != null) "-p ${lib.escapeShellArg package}"} \
      ${lib.optionalString (bin != null) "--bin ${lib.escapeShellArg bin}"} \
      ${lib.optionalString (features != null) "--features ${lib.escapeShellArg features}"} \
      ${lib.optionalString allFeatures "--all-features"} \
      ${lib.optionalString noDefaultFeatures "--no-default-features"} \
      ${lib.optionalString includeDev "--include-dev"} \
      ${lib.optionalString noLocked "--no-locked"} \
      ${lib.optionalString (members != null) "--members ${lib.escapeShellArg (builtins.concatStringsSep "," members)}"} \
      ${lib.optionalString (buildStd != null) "--build-std ${lib.escapeShellArg buildStd}"} \
      ${lib.optionalString (buildStdFeatures != null) "--build-std-features ${lib.escapeShellArg buildStdFeatures}"}

    ${if externalSources == {} then ''
      cp -- "$_plan" "$out"
    '' else ''
      # Rewrite only local source paths, not package IDs or arbitrary strings.
      # Cargo can report a symlink path as absolute or workspace-relative.
      jq --arg workspace "$_workspace_root" '
        def relocate($mappings):
          . as $original
          | (if startswith("/") then . else $workspace + "/" + . end) as $path
          | first($mappings[]
              | .from as $from
              | select($path == $from or ($path | startswith($from + "/")))
              | .to + $path[($from | length):]) // $original;

        $ARGS.positional as $paths
        | ([range(0; $paths | length; 2) as $i
            | {from: $paths[$i], to: $paths[$i + 1]}]
          | sort_by(.from | length) | reverse) as $mappings
        | .crates |= map_values(
            if .source.type == "local" and (.source.path | type) == "string"
            then .source.path |= relocate($mappings)
            else . end)
      ' --args "''${_external_paths[@]}" < "$_plan" > "$out"
    ''}
  '';
in
if dynamic then
  assert !planOnly || throw "unit2nix: dynamic and planOnly are mutually exclusive";
  assert !(args ? buildRustCrateForPkgs) && defaultCrateOverrides == null && extraCrateOverrides == {}
    && localSourceFilter == null && externalSources == {} && rustSrcPath == null
    && buildStd == null && !includeDev && !workspace && clippyArgs == []
    || throw "unit2nix: dynamic mode supports native aggregate builds without test, clippy, or custom source/builder overrides";
  import ./dynamic-auto.nix { inherit pkgs workspaceSrc members generatedPlan; }
else if planOnly then generatedPlan else import ./build-from-unit-graph.nix {
  inherit pkgs lib buildRustCrateForPkgs defaultCrateOverrides extraCrateOverrides
    clippyArgs members rustToolchain rustSrcPath localSourceFilter;
  src = workspaceSrc;
  resolvedJson = generatedPlan;
  skipStalenessCheck = true;
}
