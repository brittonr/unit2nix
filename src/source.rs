use std::path::Path;
use std::process::Command;

use anyhow::{bail, Context, Result};

use crate::output::NixSource;

/// Parsed components of a `git+URL?query#fragment` string.
struct ParsedGitUrl {
    /// Base URL (everything before `?` or `#`).
    url: String,
    /// Value of the `?rev=` query parameter, if present.
    rev_query: Option<String>,
    /// The fragment after `#` (commit hash in source strings, `name@version` in `pkg_ids`).
    fragment: String,
}

/// Parse a `git+URL?query#fragment` string into its components.
///
/// The interpretation of the fragment depends on context:
/// - In metadata source strings (`parse_source`): the fragment is the full commit hash.
/// - In package IDs (`infer_source_from_pkg_id`): the fragment is `name@version`.
fn parse_git_url(s: &str) -> Option<ParsedGitUrl> {
    let without_prefix = s.strip_prefix("git+")?;
    let (url_part, fragment) = without_prefix.rsplit_once('#')?;
    let (base_url, query) = url_part.split_once('?').unwrap_or((url_part, ""));
    if base_url.is_empty() || fragment.is_empty() {
        return None;
    }

    let rev_query = query
        .split('&')
        .find_map(|param| param.strip_prefix("rev="))
        .map(str::to_owned);

    Some(ParsedGitUrl {
        url: base_url.to_string(),
        rev_query,
        fragment: fragment.to_string(),
    })
}

/// Cargo represents crates.io with either the git index or the sparse index.
/// Match the entire source ID so a lookalike alternative registry never gets
/// downloaded from static.crates.io.
fn registry_source(source: &str) -> Option<NixSource> {
    match source {
        "registry+https://github.com/rust-lang/crates.io-index" | "sparse+https://index.crates.io/" => {
            Some(NixSource::CratesIo)
        }
        _ => {
            let index = source
                .strip_prefix("registry+")
                .or_else(|| source.strip_prefix("sparse+"))?;
            (!index.is_empty()).then(|| NixSource::Registry { index: index.to_owned() })
        }
    }
}

/// Parse source string from cargo metadata into a [`NixSource`].
///
/// For git dependencies, computes `sub_dir` from the `manifest_path` relative
/// to Cargo's git checkout cache. This handles monorepo git deps where the
/// crate lives in a subdirectory (e.g., `{ git = "...", subdirectory = "crates/foo" }`).
/// Returns:
/// - `Ok(Some(...))` — known source type resolved successfully.
/// - `Ok(None)` — source field is `None` in metadata but `manifest_path` is empty
///   (shouldn't happen in practice; local deps always have a `manifest_path`).
/// - `Err(...)` — unknown or malformed source type. Explicit metadata takes
///   precedence over package ID inference; callers should propagate the error.
///
/// # Errors
/// Returns an error for unknown or malformed source strings.
pub fn parse_source(source: Option<&str>, manifest_path: &str, workspace_root: &str) -> Result<Option<NixSource>> {
    match source {
        None if manifest_path.is_empty() => Ok(None),
        None => {
            // Local path dependency — compute relative path from workspace root
            let manifest = Path::new(manifest_path);
            let crate_dir = manifest.parent().unwrap_or_else(|| Path::new("."));
            let ws = Path::new(workspace_root);
            match crate_dir.strip_prefix(ws) {
                Ok(rel) => {
                    let path = if rel.as_os_str().is_empty() {
                        ".".to_string()
                    } else {
                        rel.to_string_lossy().into_owned()
                    };
                    Ok(Some(NixSource::Local { path }))
                }
                Err(_) => {
                    // Out-of-tree path dependency — try to resolve as a git source
                    // so the Nix build can fetch it without access to the local filesystem.
                    match resolve_out_of_tree_git(crate_dir) {
                        Ok(git_source) => Ok(Some(git_source)),
                        Err(reason) => {
                            let abs = crate_dir.to_string_lossy().into_owned();
                            eprintln!(
                                "warning: cannot use a Git snapshot for out-of-tree path dependency at {abs}: {reason:#}\n  \
                                 Use externalSources to provide this directory to Nix, or commit and push its changes\n  \
                                 to origin, refresh the origin tracking refs, and regenerate the build plan."
                            );
                            Ok(Some(NixSource::Local { path: abs }))
                        }
                    }
                }
            }
        }
        Some(s) if s.starts_with("git+") => {
            let parsed = parse_git_url(s)
                .ok_or_else(|| anyhow::anyhow!("malformed git source URL: {s}"))?;
            // In metadata source strings, the fragment is always the full commit hash.
            let rev = parsed.fragment;
            let sub_dir = compute_git_subdir(manifest_path);
            Ok(Some(NixSource::Git { url: parsed.url, rev, sub_dir, sha256: None }))
        }
        Some(s) => {
            if let Some(registry) = registry_source(s) {
                return Ok(Some(registry));
            }
            bail!(
                "unknown source type in cargo metadata: {s}\n\
                 This likely means a newer Cargo source format that unit2nix doesn't handle yet."
            )
        }
    }
}

/// Resolve an out-of-tree path dependency as a git source.
///
/// When a path dependency points outside the workspace (e.g. `path = "../sibling-repo/crates/foo"`),
/// this function checks if the path is inside a git repository and extracts the remote URL,
/// current commit, and subdirectory. This lets the Nix build fetch the source via `fetchgit`
/// instead of relying on an absolute filesystem path that won't exist in the Nix sandbox.
///
/// A dirty worktree or a commit not known locally to be reachable from origin
/// must stay a path dependency so it can be supplied via `externalSources`.
pub(crate) fn resolve_out_of_tree_git(crate_dir: &Path) -> Result<NixSource> {
    let git = |args: &[&str]| -> Result<String> {
        let output = Command::new("git")
            .arg("-C")
            .arg(crate_dir)
            .args(["--no-optional-locks", "--no-replace-objects"])
            // Do not contact remotes, even if this Git version tries to fetch
            // missing objects from a promisor remote in a partial clone.
            .env("GIT_NO_LAZY_FETCH", "1")
            .env("GIT_ALLOW_PROTOCOL", "")
            .args(args)
            .output()
            .with_context(|| format!("could not run git {}", args[0]))?;
        if !output.status.success() {
            bail!(
                "git {} failed: {}",
                args[0],
                String::from_utf8_lossy(&output.stderr).trim()
            );
        }
        String::from_utf8(output.stdout).context("Git output was not valid UTF-8")
    };

    let prefix = git(&["rev-parse", "--show-prefix"])?;
    let prefix = prefix.strip_suffix('\n').unwrap_or(&prefix);
    let sub_dir = (!prefix.is_empty()).then(|| prefix.trim_end_matches('/').to_owned());

    let status = git(&[
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignore-submodules=none",
        "--",
        ".",
    ])?;
    if !status.is_empty() {
        bail!("the dependency worktree is dirty (staged, unstaged, or untracked changes)");
    }

    let rev = git(&["rev-parse", "--verify", "HEAD^{commit}"])?;
    let rev = rev.trim().to_owned();
    let origin = git(&["remote", "get-url", "origin"]).context("no usable origin remote")?;
    let origin = origin.trim();
    if origin.is_empty() {
        bail!("origin remote has no URL");
    }

    // Local remote-tracking branches are evidence, not a live verification:
    // they can be stale. Do not count local branches, tags, or other remotes.
    let tracking_refs = git(&[
        "for-each-ref",
        "--contains",
        &rev,
        "--format=%(refname)",
        "refs/remotes/origin/",
    ])?;
    if !tracking_refs.lines().any(|name| name != "refs/remotes/origin/HEAD") {
        bail!("HEAD ({rev}) is not contained in any local origin tracking branch; it may not be pushed");
    }

    let url = normalize_git_url(origin);
    Ok(NixSource::Git {
        url,
        rev,
        sub_dir,
        sha256: None,
    })
}

/// Normalize a git remote URL for use with `nix-prefetch-git`.
///
/// Converts SSH URLs (`git@github.com:user/repo.git`) to HTTPS
/// (`https://github.com/user/repo.git`) since `nix-prefetch-git`
/// can't use SSH keys inside the Nix sandbox.
fn normalize_git_url(url: &str) -> String {
    // git@github.com:user/repo.git → https://github.com/user/repo.git
    if let Some(rest) = url.strip_prefix("git@") {
        if let Some((host, path)) = rest.split_once(':') {
            return format!("https://{host}/{path}");
        }
    }
    // ssh://git@github.com/user/repo.git → https://github.com/user/repo.git
    if let Some(rest) = url.strip_prefix("ssh://git@") {
        return format!("https://{rest}");
    }
    url.to_string()
}

/// Compute the subdirectory of a crate within a git checkout.
///
/// Cargo stores git checkouts at `~/.cargo/git/checkouts/<name>/<hash>/`.
/// If the crate's Cargo.toml is at `.../checkouts/<name>/<hash>/sub/path/Cargo.toml`,
/// this returns `Some("sub/path")`. Returns `None` if the crate is at the repo root.
#[must_use]
pub fn compute_git_subdir(manifest_path: &str) -> Option<String> {
    // Look for the checkouts/<name>/<hash>/ pattern
    let parts: Vec<&str> = manifest_path.split('/').collect();
    let checkout_idx = parts.iter().position(|&p| p == "checkouts")?;

    // checkouts/<name>/<hash>/ is 3 components after "checkouts"
    let root_idx = checkout_idx + 3;
    if root_idx >= parts.len() {
        return None;
    }

    // Everything between the checkout root and "Cargo.toml" is the subdirectory
    let end_idx = parts.len() - 1; // skip "Cargo.toml"
    if parts[end_idx] != "Cargo.toml" {
        return None;
    }

    if end_idx <= root_idx {
        return None; // Crate is at repo root
    }

    let sub = parts[root_idx..end_idx].join("/");
    if sub.is_empty() { None } else { Some(sub) }
}

/// Infer source type from a package ID when metadata is missing.
///
/// Some crates appear in the unit graph but not in `cargo metadata` (e.g.,
/// transitive deps pulled in by feature-specific resolution that metadata's
/// resolver doesn't include). The `pkg_id` format encodes the source:
/// - `registry+https://...#name@version` or `sparse+https://...#name@version` → registry
/// - `path+file:///...#version` → local
/// - `git+https://...?rev=HASH#name@version` → git (rev from query param)
/// - `git+https://...#HASH` → git (rev from fragment)
#[must_use]
pub fn infer_source_from_pkg_id(pkg_id: &str) -> Option<NixSource> {
    if let Some(registry) = registry_source(pkg_id.split('#').next()?) {
        Some(registry)
    } else if pkg_id.starts_with("git+") {
        let parsed = parse_git_url(pkg_id)?;
        // In pkg_ids, the fragment is `name@version` (NOT a git rev).
        // The actual rev comes from the `?rev=` query parameter.
        // Fall back to the fragment only if it looks like a bare hash.
        let rev = if let Some(rev) = parsed.rev_query.filter(|rev| !rev.is_empty()) {
            rev
        } else if parsed.fragment.bytes().all(|c| c.is_ascii_hexdigit()) {
            // Fragment is a bare commit hash (no name@ prefix)
            parsed.fragment
        } else {
            eprintln!(
                "warning: git dep has neither ?rev= nor a commit fragment, \
                 cannot determine rev: {pkg_id}"
            );
            return None;
        };
        Some(NixSource::Git {
            url: parsed.url,
            rev,
            sub_dir: None,
            sha256: None,
        })
    } else {
        // path+ or unknown — local, unless it points into rust-src.
        detect_stdlib_source(pkg_id).map(|stdlib_path| NixSource::Stdlib { path: stdlib_path })
    }
}

/// Detect if a `path+file:///...` package ID points to the Rust stdlib source.
///
/// When `-Z build-std` is used, crates like `core`, `alloc`, and
/// `compiler_builtins` appear in the unit graph with pkg_ids like:
/// `path+file:///nix/store/.../rustlib/src/rust/library/alloc#1.92.0`
///
/// These are NOT workspace-local crates — they live in the toolchain. We detect
/// them by the `rustlib/src/rust/library/` path segment and extract the crate's
/// subdirectory (e.g. "alloc", "core").
///
/// `compiler_builtins` lives under `library/../vendor/compiler_builtins` or
/// may be pulled from the registry. The `rustlib/src/rust` prefix is the
/// reliable signal.
#[must_use]
fn detect_stdlib_source(pkg_id: &str) -> Option<String> {
    // Strip the path+ prefix and fragment
    let path_part = pkg_id.strip_prefix("path+file://")?;
    let path_part = path_part.split('#').next()?;

    // Look for the rustlib/src/rust/ marker
    let marker = "rustlib/src/rust/";
    let idx = path_part.find(marker)?;
    let after_marker = &path_part[idx + marker.len()..];

    // The remaining path is relative to the rust source root
    // e.g. "library/alloc" or "vendor/compiler_builtins"
    if after_marker.is_empty() {
        None
    } else {
        Some(after_marker.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::env_lock;
    use std::path::PathBuf;

    #[test]
    fn crates_io_source_is_exact_in_metadata_and_package_ids() {
        for source in [
            "registry+https://github.com/rust-lang/crates.io-index",
            "sparse+https://index.crates.io/",
        ] {
            assert!(matches!(parse_source(Some(source), "", "").unwrap(), Some(NixSource::CratesIo)));
            assert!(matches!(infer_source_from_pkg_id(&format!("{source}#crate@1.0.0")), Some(NixSource::CratesIo)));
        }
    }

    #[test]
    fn alternative_registries_stay_distinct_in_metadata_and_package_ids() {
        for (kind, index) in [
            ("registry", "https://example.com/index.git"),
            ("sparse", "https://example.com/index/"),
            ("registry", "https://github.com/rust-lang/crates.io-index-alternate"),
            ("sparse", "https://index.crates.io/alternate/"),
        ] {
            let source = format!("{kind}+{index}");
            for parsed in [
                parse_source(Some(&source), "", "").unwrap(),
                infer_source_from_pkg_id(&format!("{source}#crate@1.0.0")),
            ] {
                match parsed {
                    Some(NixSource::Registry { index: actual }) => assert_eq!(actual, index),
                    other => panic!("expected Registry, got {other:?}"),
                }
            }
        }
    }

    #[test]
    fn parse_source_local() {
        let source = parse_source(None, "/home/user/project/crates/foo/Cargo.toml", "/home/user/project").unwrap();
        match source {
            Some(NixSource::Local { path }) => assert_eq!(path, "crates/foo"),
            other => panic!("expected Local, got {other:?}"),
        }
    }

    #[test]
    fn parse_source_local_root() {
        let source = parse_source(None, "/home/user/project/Cargo.toml", "/home/user/project").unwrap();
        match source {
            Some(NixSource::Local { path }) => assert_eq!(path, "."),
            other => panic!("expected Local with '.', got {other:?}"),
        }
    }

    #[test]
    fn parse_source_git() {
        let source = parse_source(
            Some("git+https://github.com/example/repo.git?rev=abc123#abc123def456"),
            "/home/user/.cargo/git/checkouts/repo/abc123/Cargo.toml",
            "",
        ).unwrap();
        match source {
            Some(NixSource::Git { url, rev, sub_dir, sha256 }) => {
                assert_eq!(url, "https://github.com/example/repo.git");
                assert_eq!(rev, "abc123def456", "should use fragment (full hash) as rev");
                assert_eq!(sub_dir, None, "root-level crate should have no sub_dir");
                assert_eq!(sha256, None, "sha256 is filled later by prefetch");
            }
            other => panic!("expected Git, got {other:?}"),
        }
    }

    #[test]
    fn parse_source_git_subdir() {
        let source = parse_source(
            Some("git+https://github.com/org/monorepo.git?rev=abc123#abc123def456"),
            "/home/user/.cargo/git/checkouts/monorepo/abc123/crates/my-crate/Cargo.toml",
            "",
        ).unwrap();
        match source {
            Some(NixSource::Git { url, rev, sub_dir, sha256 }) => {
                assert_eq!(url, "https://github.com/org/monorepo.git");
                assert_eq!(rev, "abc123def456");
                assert_eq!(sub_dir, Some("crates/my-crate".to_string()));
                assert_eq!(sha256, None, "sha256 is filled later by prefetch");
            }
            other => panic!("expected Git with sub_dir, got {other:?}"),
        }
    }

    #[test]
    fn parse_source_unknown_type_errors() {
        let result = parse_source(Some("future+https://example.com/index/"), "", "");
        assert!(result.is_err(), "unknown source type should return Err");
        let msg = result.unwrap_err().to_string();
        assert!(msg.contains("unknown source type in cargo metadata"), "error should mention unknown type: {msg}");
    }

    #[test]
    fn parse_source_malformed_git_errors() {
        // Missing fragment (no #)
        let result = parse_source(Some("git+https://example.com/repo.git"), "", "");
        assert!(result.is_err(), "malformed git URL should return Err");
        let msg = result.unwrap_err().to_string();
        assert!(msg.contains("malformed"), "error should mention malformed: {msg}");
    }

    #[test]
    fn compute_git_subdir_root() {
        assert_eq!(
            compute_git_subdir("/home/user/.cargo/git/checkouts/repo/abc123/Cargo.toml"),
            None
        );
    }

    #[test]
    fn compute_git_subdir_nested() {
        assert_eq!(
            compute_git_subdir("/home/user/.cargo/git/checkouts/repo/abc123/sub/path/Cargo.toml"),
            Some("sub/path".to_string())
        );
    }

    #[test]
    fn compute_git_subdir_no_checkouts() {
        assert_eq!(
            compute_git_subdir("/some/random/path/Cargo.toml"),
            None
        );
    }

    #[test]
    fn infer_git_with_rev_query_param() {
        // pkg_id format: git+URL?rev=HASH#name@version
        // The rev should come from ?rev=, NOT the fragment's version.
        let source = infer_source_from_pkg_id(
            "git+https://github.com/example/repo.git?rev=abc123def456#my-crate@0.5.0",
        );
        match source {
            Some(NixSource::Git { url, rev, .. }) => {
                assert_eq!(url, "https://github.com/example/repo.git");
                assert_eq!(rev, "abc123def456", "should use ?rev= query param, not fragment version");
            }
            other => panic!("expected Git, got {other:?}"),
        }
    }

    #[test]
    fn infer_git_with_bare_hash() {
        // When fragment is a bare hash (no @), use it directly
        let source = infer_source_from_pkg_id(
            "git+https://github.com/example/repo.git#abc123def456",
        );
        match source {
            Some(NixSource::Git { url, rev, .. }) => {
                assert_eq!(url, "https://github.com/example/repo.git");
                assert_eq!(rev, "abc123def456");
            }
            other => panic!("expected Git, got {other:?}"),
        }
    }

    #[test]
    fn infer_git_no_rev_with_name_at_version() {
        // If no ?rev= and fragment is name@version, we can't determine the rev
        let source = infer_source_from_pkg_id(
            "git+https://github.com/example/repo.git#my-crate@0.5.0",
        );
        assert!(source.is_none(), "should return None when rev cannot be determined");
    }

    #[test]
    fn infer_stdlib_alloc() {
        let source = infer_source_from_pkg_id(
            "path+file:///nix/store/abc123-rust-1.92.0/lib/rustlib/src/rust/library/alloc#1.92.0",
        );
        match source {
            Some(NixSource::Stdlib { path }) => assert_eq!(path, "library/alloc"),
            other => panic!("expected Stdlib, got {other:?}"),
        }
    }

    #[test]
    fn infer_stdlib_core() {
        let source = infer_source_from_pkg_id(
            "path+file:///nix/store/abc123-rust-1.92.0/lib/rustlib/src/rust/library/core#1.92.0",
        );
        match source {
            Some(NixSource::Stdlib { path }) => assert_eq!(path, "library/core"),
            other => panic!("expected Stdlib, got {other:?}"),
        }
    }

    #[test]
    fn infer_stdlib_compiler_builtins() {
        let source = infer_source_from_pkg_id(
            "path+file:///nix/store/abc123-rust-1.92.0/lib/rustlib/src/rust/vendor/compiler_builtins#0.1.139",
        );
        match source {
            Some(NixSource::Stdlib { path }) => assert_eq!(path, "vendor/compiler_builtins"),
            other => panic!("expected Stdlib, got {other:?}"),
        }
    }

    #[test]
    fn infer_local_not_stdlib() {
        // A regular path+ dep should NOT be detected as stdlib
        let source = infer_source_from_pkg_id(
            "path+file:///home/user/project/crates/my-crate#0.1.0",
        );
        assert!(source.is_none(), "regular path dep should return None (local), not Stdlib");
    }

    #[test]
    fn detect_stdlib_source_basic() {
        assert_eq!(
            detect_stdlib_source("path+file:///nix/store/abc/lib/rustlib/src/rust/library/alloc#1.92.0"),
            Some("library/alloc".to_string()),
        );
    }

    #[test]
    fn detect_stdlib_source_not_stdlib() {
        assert_eq!(
            detect_stdlib_source("path+file:///home/user/project#0.1.0"),
            None,
        );
    }

    fn fixture_git(repo: &Path, args: &[&str]) -> String {
        let output = Command::new("git")
            .arg("-C")
            .arg(repo)
            .args(["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"])
            .args(["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"])
            .env("GIT_CONFIG_NOSYSTEM", "1")
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .args(args)
            .output()
            .expect("git must be installed");
        assert!(output.status.success(), "git {args:?}: {}", String::from_utf8_lossy(&output.stderr));
        String::from_utf8(output.stdout).unwrap().trim().to_owned()
    }

    fn external_git_fixture() -> (tempfile::TempDir, PathBuf, PathBuf) {
        let temp = tempfile::tempdir().unwrap();
        let repo = temp.path().join("repo");
        let dep = repo.join("crates/dep");
        std::fs::create_dir_all(&dep).unwrap();
        fixture_git(&repo, &["init", "--template=", "--initial-branch=main"]);
        std::fs::write(dep.join("Cargo.toml"), "[package]\nname = 'dep'\n").unwrap();
        std::fs::write(repo.join("README"), "unchanged").unwrap();
        fixture_git(&repo, &["add", "."]);
        fixture_git(&repo, &["commit", "-m", "initial"]);
        // Populate tracking refs without contacting a server.
        fixture_git(&repo, &["remote", "add", "origin", "https://example.invalid/repo.git"]);
        fixture_git(&repo, &["update-ref", "refs/remotes/origin/main", "HEAD"]);
        (temp, repo, dep)
    }

    fn external_source(temp: &tempfile::TempDir, dep: &Path) -> NixSource {
        parse_source(
            None,
            dep.join("Cargo.toml").to_str().unwrap(),
            temp.path().join("workspace").to_str().unwrap(),
        ).unwrap().unwrap()
    }

    #[test]
    fn clean_subdirectory_at_an_origin_ancestor_can_use_git() {
        let _guard = env_lock().lock().unwrap_or_else(|e| e.into_inner());
        let (temp, repo, dep) = external_git_fixture();
        fixture_git(&repo, &["commit", "--allow-empty", "-m", "newer origin commit"]);
        fixture_git(&repo, &["update-ref", "refs/remotes/origin/main", "HEAD"]);
        fixture_git(&repo, &["checkout", "--detach", "HEAD^"]);
        std::fs::write(repo.join("README"), "modified outside the dependency").unwrap();

        match external_source(&temp, &dep) {
            NixSource::Git { url, rev, sub_dir, .. } => {
                assert_eq!(url, "https://example.invalid/repo.git");
                assert_eq!(rev, fixture_git(&repo, &["rev-parse", "HEAD"]));
                assert_eq!(sub_dir.as_deref(), Some("crates/dep"));
            }
            other => panic!("expected Git, got {other:?}"),
        }
    }

    #[test]
    fn dirty_out_of_tree_dependency_stays_local() {
        let _guard = env_lock().lock().unwrap_or_else(|e| e.into_inner());
        let (temp, repo, dep) = external_git_fixture();
        let manifest = dep.join("Cargo.toml");
        let original = std::fs::read(&manifest).unwrap();
        let assert_local = || {
            assert!(matches!(external_source(&temp, &dep), NixSource::Local { path } if Path::new(&path) == dep.as_path()));
        };

        std::fs::write(&manifest, "# unstaged change\n").unwrap();
        assert_local();
        fixture_git(&repo, &["add", "crates/dep/Cargo.toml"]);
        assert_local();

        std::fs::write(&manifest, original).unwrap();
        fixture_git(&repo, &["add", "crates/dep/Cargo.toml"]);
        std::fs::write(dep.join("untracked.rs"), "// untracked source\n").unwrap();
        assert_local();
    }

    #[test]
    fn out_of_tree_head_not_on_origin_stays_local() {
        let _guard = env_lock().lock().unwrap_or_else(|e| e.into_inner());
        let (temp, repo, dep) = external_git_fixture();
        fixture_git(&repo, &["commit", "--allow-empty", "-m", "unpublished commit"]);
        fixture_git(&repo, &["update-ref", "refs/remotes/upstream/main", "HEAD"]);
        assert!(matches!(external_source(&temp, &dep), NixSource::Local { path } if Path::new(&path) == dep.as_path()));
    }

    // ---------------------------------------------------------------------------
    // normalize_git_url tests
    // ---------------------------------------------------------------------------

    #[test]
    fn normalize_ssh_git_url() {
        assert_eq!(
            normalize_git_url("git@github.com:user/repo.git"),
            "https://github.com/user/repo.git"
        );
    }

    #[test]
    fn normalize_ssh_protocol_url() {
        assert_eq!(
            normalize_git_url("ssh://git@github.com/user/repo.git"),
            "https://github.com/user/repo.git"
        );
    }

    #[test]
    fn normalize_https_url_unchanged() {
        let url = "https://github.com/user/repo.git";
        assert_eq!(normalize_git_url(url), url);
    }

    #[test]
    fn normalize_ssh_gitlab_url() {
        assert_eq!(
            normalize_git_url("git@gitlab.com:org/project.git"),
            "https://gitlab.com/org/project.git"
        );
    }

    #[test]
    fn normalize_git_url_is_idempotent_for_supported_forms() {
        for host in ["github.com", "gitlab.com"] {
            for org in ["org", "team-name"] {
                for repo in ["repo", "tool-kit"] {
                    let expected = format!("https://{host}/{org}/{repo}.git");
                    for candidate in [
                        format!("git@{host}:{org}/{repo}.git"),
                        format!("ssh://git@{host}/{org}/{repo}.git"),
                        expected.clone(),
                    ] {
                        let normalized = normalize_git_url(&candidate);
                        assert_eq!(normalized, expected, "candidate: {candidate}");
                        assert_eq!(
                            normalize_git_url(&normalized),
                            normalized,
                            "normalization should be idempotent for {candidate}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn detect_stdlib_source_rejects_generated_non_stdlib_paths() {
        for prefix in ["/home/user/project", "/tmp/build/workspace", "/nix/store/abc/library"] {
            for suffix in ["core", "alloc", "vendor/compiler_builtins"] {
                let pkg_id = format!("path+file://{prefix}/{suffix}#0.1.0");
                assert_eq!(
                    detect_stdlib_source(&pkg_id),
                    None,
                    "non-rustlib path should not be treated as stdlib: {pkg_id}"
                );
            }
        }
    }
}
