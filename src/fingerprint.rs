//! Input fingerprinting for incremental Cargo plan generation.

use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{bail, Context, Result};
use sha2::{Digest, Sha256};

use crate::cargo;
use crate::cli::Cli;
use crate::metadata::CargoMetadata;
use crate::output::NixSource;
use crate::source::resolve_out_of_tree_git;

const SKIP_DIRS: &[&str] = &["target", ".git", "node_modules"];
const FINGERPRINT_VERSION: &[u8] = b"unit2nix-inputs-v2";

pub(crate) struct Inputs {
    pub(crate) workspace_manifest: PathBuf,
    hasher: Sha256,
    manifests: BTreeSet<PathBuf>,
}

/// Compute the incremental fingerprint for the selected Cargo workspace.
///
/// # Errors
/// Returns an error if the planner or its inputs cannot be characterized or
/// the workspace's Cargo.lock cannot be read.
pub fn compute_inputs_hash(cli: &Cli) -> Result<String> {
    let inputs = Inputs::collect(cli)?;
    let lock_hash = inputs.lock_hash()?;
    Ok(inputs.with_lock_hash(&lock_hash))
}

impl Inputs {
    pub(crate) fn collect(cli: &Cli) -> Result<Self> {
        let cwd = env::current_dir().context("failed to get Cargo's invocation directory")?;
        let workspace_manifest = cargo::run_cargo(
            &["locate-project", "--workspace", "--message-format", "plain"],
            &cli.manifest_path,
            "cargo locate-project --workspace",
        )?;
        let workspace_manifest =
            PathBuf::from(String::from_utf8(workspace_manifest)?.trim_end_matches(['\r', '\n']));
        if !workspace_manifest.is_absolute() {
            bail!("cargo locate-project did not return an absolute workspace manifest path");
        }
        let workspace_dir = workspace_manifest.parent().context("missing workspace directory")?;
        let mut hasher = Sha256::new();
        record(&mut hasher, b"contract", FINGERPRINT_VERSION);
        record(&mut hasher, b"unit2nix", env!("CARGO_PKG_VERSION").as_bytes());
        record_path(&mut hasher, b"cwd", &cwd);
        record_path(&mut hasher, b"manifest", &cwd.join(&cli.manifest_path));
        record(&mut hasher, b"cli", cli_flags(cli).as_bytes());
        planner_inputs(cli, &cwd, &mut hasher)?;
        let manifests = hash_manifests(&workspace_manifest, &cwd.join(&cli.manifest_path), &mut hasher)?;
        optional_file(&mut hasher, b"crate-hashes", &workspace_dir.join("crate-hashes.json"))?;
        // git-object-hashes.json is Nix vending input, not consumed by the Rust planner.
        Ok(Self { workspace_manifest, hasher, manifests })
    }

    pub(crate) fn lock_hash(&self) -> Result<String> {
        let path = self.workspace_manifest.with_file_name("Cargo.lock");
        Ok(format!("{:x}", Sha256::digest(fs::read(&path).with_context(|| {
            format!("failed to read {}", path.display())
        })?)))
    }

    pub(crate) fn with_lock_hash(&self, lock_hash: &str) -> String {
        let mut hasher = self.hasher.clone();
        record(&mut hasher, b"cargo-lock", lock_hash.as_bytes());
        format!("{:x}", hasher.finalize())
    }

    /// The filesystem scan may not walk a symlink or an ignored directory.
    /// Never cache a plan that used a local manifest we did not fingerprint.
    pub(crate) fn covers(&self, metadata: &CargoMetadata) -> bool {
        self.workspace_manifest == Path::new(&metadata.workspace_root).join("Cargo.toml")
            && metadata.packages.iter().filter(|package| package.source.is_none()).all(|package| {
                Path::new(&package.manifest_path).canonicalize().is_ok_and(|path| self.manifests.contains(&path))
            })
    }
}

fn cli_flags(cli: &Cli) -> String {
    format!(
        "features={:?}\nall_features={}\nno_default_features={}\n\
         target={:?}\npackage={:?}\nbin={:?}\ninclude_dev={}\nmembers={:?}\n\
         workspace={}\nno_locked={}\nbuild_std={:?}\nbuild_std_features={:?}\n",
        cli.features,
        cli.all_features,
        cli.no_default_features,
        cli.target,
        cli.package,
        cli.bin,
        cli.include_dev,
        cli.members,
        cli.workspace,
        cli.no_locked,
        cli.build_std,
        cli.build_std_features,
    )
}

// Length framing keeps paths, environment values, and arbitrary file bytes
// unambiguous even when they contain separators or newlines.
fn record(hasher: &mut Sha256, tag: &[u8], value: &[u8]) {
    for field in [tag, value] {
        hasher.update((field.len() as u64).to_le_bytes());
        hasher.update(field);
    }
}

fn record_path(hasher: &mut Sha256, tag: &[u8], path: &Path) {
    record(hasher, tag, path.as_os_str().as_encoded_bytes());
}

fn optional_file(hasher: &mut Sha256, tag: &[u8], path: &Path) -> Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(bytes) => {
            record_path(hasher, b"file", path);
            record(hasher, tag, &bytes);
            Ok(Some(bytes))
        }
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("failed to read {}", path.display())),
    }
}

fn resolve_program(program: &OsStr) -> Option<PathBuf> {
    let path = Path::new(program);
    if path.components().count() != 1 || path.is_absolute() {
        return path.canonicalize().ok();
    }
    env::split_paths(&env::var_os("PATH")?).find_map(|dir| {
        let candidate = dir.join(program);
        #[cfg(windows)]
        let candidate = if candidate.extension().is_none() {
            candidate.with_extension("exe")
        } else {
            candidate
        };
        let metadata = fs::metadata(&candidate).ok()?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if metadata.permissions().mode() & 0o111 == 0 {
                return None;
            }
        }
        metadata.is_file().then(|| candidate.canonicalize().ok()).flatten()
    })
}

fn planner_version(hasher: &mut Sha256, tool: &str, program: &OsStr) -> Result<()> {
    let path = resolve_program(program).with_context(|| format!("could not locate {tool}"))?;
    // Run the original command rather than its canonical path (rustup proxies
    // dispatch based on the invoked basename). Verbose versions include the
    // host and commit; file metadata also detects same-version replacements.
    let output = Command::new(program).arg("-vV").output()
        .with_context(|| format!("could not query {tool} identity"))?;
    if !output.status.success() || !output.stdout.starts_with(tool.as_bytes()) {
        bail!("{tool} -vV did not provide an identity");
    }
    let metadata = fs::metadata(&path).with_context(|| format!("could not inspect {tool}"))?;
    record(hasher, b"program", program.as_encoded_bytes());
    record_path(hasher, b"executable", &path);
    record(hasher, b"exe-size", &metadata.len().to_le_bytes());
    record(hasher, b"exe-modified", format!("{:?}", metadata.modified()?).as_bytes());
    if metadata.len() <= 64 * 1024 {
        // Include small executables verbatim, notably developer wrapper scripts.
        record(hasher, b"exe-content", &fs::read(path)?);
    }
    record(hasher, tool.as_bytes(), &output.stdout);
    Ok(())
}

fn planning_env(key: &str) -> bool {
    matches!(key,
        "CARGO_HOME" | "RUSTC" | "RUSTC_WRAPPER" | "RUSTC_WORKSPACE_WRAPPER"
        | "RUSTC_BOOTSTRAP" | "RUSTFLAGS" | "CARGO_ENCODED_RUSTFLAGS"
        | "RUSTUP_HOME" | "RUSTUP_TOOLCHAIN" | "RUST_TARGET_PATH"
        | "__CARGO_TEST_CHANNEL_OVERRIDE_DO_NOT_USE_THIS"
    ) || ["CARGO_BUILD_", "CARGO_TARGET_", "CARGO_PROFILE_", "CARGO_RESOLVER_", "CARGO_UNSTABLE_"]
        .iter().any(|prefix| key.starts_with(prefix))
        || (key.starts_with("CARGO_REGISTRIES_") && key.ends_with("_INDEX"))
}

fn planner_inputs(cli: &Cli, cwd: &Path, hasher: &mut Sha256) -> Result<()> {
    let mut config_dirs: Vec<_> = cwd.ancestors().map(|dir| dir.join(".cargo")).collect();
    #[allow(deprecated)] // Same fallback as Cargo's `home` crate.
    let cargo_home = env::var_os("CARGO_HOME").filter(|value| !value.is_empty())
        .map(|value| cwd.join(value))
        .or_else(|| env::home_dir().map(|home| home.join(".cargo")))
        .context("could not determine Cargo home")?;
    if !config_dirs.contains(&cargo_home) {
        config_dirs.push(cargo_home);
    }

    let planner_env: BTreeMap<_, _> = env::vars_os()
        .filter_map(|(k, v)| k.into_string().ok().filter(|key| planning_env(key)).map(|k| (k, v)))
        .collect();
    for (key, value) in &planner_env {
        record(hasher, b"env-key", key.as_bytes());
        record(hasher, b"env-value", value.as_encoded_bytes());
    }
    if planner_env.contains_key("RUST_TARGET_PATH") {
        bail!("RUST_TARGET_PATH can load target specs from untracked files");
    }
    for (key, value) in &planner_env {
        if key.ends_with("RUSTFLAGS") && has_response_file(&value.to_string_lossy()) {
            bail!("{key} uses an untracked compiler response file");
        }
    }

    // Rustup resolves toolchain files from the invocation directory upwards,
    // just as it does when we run Cargo. Do not search from --manifest-path.
    for dir in cwd.ancestors() {
        for name in ["rust-toolchain", "rust-toolchain.toml"] {
            optional_file(hasher, b"toolchain-file", &dir.join(name))?;
        }
    }

    let mut rustc = None;
    let mut wrapper = None;
    let mut workspace_wrapper = None;
    for dir in config_dirs {
        let legacy = dir.join("config");
        let (path, bytes) = if let Some(bytes) = optional_file(hasher, b"cargo-config", &legacy)? {
            (legacy, bytes)
        } else {
            let path = dir.join("config.toml");
            let Some(bytes) = optional_file(hasher, b"cargo-config", &path)? else { continue };
            (path, bytes)
        };
        let config: toml::Table = std::str::from_utf8(&bytes).ok()
            .and_then(|text| text.parse().ok())
            .with_context(|| format!("could not parse Cargo config {}", path.display()))?;
        let base = dir.parent().unwrap_or(cwd);
        if config.contains_key("include") || config.contains_key("paths") || config.contains_key("patch") {
            bail!("{} uses Cargo config includes or dependency overrides", path.display());
        }
        if config.get("env").and_then(toml::Value::as_table)
            .is_some_and(|env| env.keys().any(|key| planning_env(key) || key == "PATH")) {
            bail!("{} sets planner environment through [env]", path.display());
        }
        if config.get("source").and_then(toml::Value::as_table).is_some_and(|sources| {
            sources.values().any(|source| source.get("directory").is_some()
                || source.get("local-registry").is_some())
        }) {
            bail!("{} references a local Cargo source", path.display());
        }
        let build = config.get("build");
        for (name, selection) in [
            ("rustc", &mut rustc),
            ("rustc-wrapper", &mut wrapper),
            ("rustc-workspace-wrapper", &mut workspace_wrapper),
        ] {
            if let Some(value) = build.and_then(|build| build.get(name)) {
                let program = value.as_str().with_context(|| format!("invalid build.{name} in {}", path.display()))?;
                selection.get_or_insert_with(|| config_program(base, program));
            }
        }
        if let Some(target) = build.and_then(|b| b.get("target")) {
            if let Some(targets) = target.as_array() {
                for target in targets {
                    hash_target_spec(hasher, base, target.as_str().context("invalid build.target")?)?;
                }
            } else {
                hash_target_spec(hasher, base, target.as_str().context("invalid build.target")?)?;
            }
        }
        if build.and_then(|b| b.get("rustflags")).is_some_and(config_response_file)
            || config.get("target").and_then(toml::Value::as_table).is_some_and(|targets| {
                targets.values().any(|target| target.get("rustflags").is_some_and(config_response_file))
            }) {
            bail!("{} references an untracked compiler response file", path.display());
        }
    }
    if let Some(target) = cli.target.as_deref() {
        hash_target_spec(hasher, cwd, target)?;
    }
    if let Some(targets) = planner_env.get("CARGO_BUILD_TARGET") {
        for target in targets.to_str().context("invalid CARGO_BUILD_TARGET")?.split_whitespace() {
            hash_target_spec(hasher, cwd, target)?;
        }
    }

    let selection = |name: &str, default: Option<OsString>| {
        planner_env.get(name).or_else(|| planner_env.get(&format!("CARGO_BUILD_{name}")))
            .cloned().or(default)
    };
    if selection("RUSTC_WRAPPER", wrapper).is_some_and(|p| !p.is_empty())
        || selection("RUSTC_WORKSPACE_WRAPPER", workspace_wrapper).is_some_and(|p| !p.is_empty()) {
        bail!("Cargo compiler wrappers may select an untracked compiler");
    }
    let rustc = selection("RUSTC", rustc).unwrap_or_else(|| OsString::from("rustc"));
    planner_version(hasher, "cargo", &cargo::cargo_program())?;
    planner_version(hasher, "rustc", &rustc)?;
    Ok(())
}

fn config_program(base: &Path, value: &str) -> OsString {
    if value.contains('/') || (cfg!(windows) && value.contains('\\')) {
        base.join(value).into_os_string()
    } else {
        value.into()
    }
}

fn has_response_file(flags: &str) -> bool {
    flags.split(|c: char| c.is_whitespace() || c == '\x1f').any(|flag| flag.starts_with('@'))
}

fn config_response_file(flags: &toml::Value) -> bool {
    flags.as_str().is_some_and(has_response_file)
        || flags.as_array().is_some_and(|flags| flags.iter().any(config_response_file))
}

fn hash_target_spec(hasher: &mut Sha256, base: &Path, target: &str) -> Result<()> {
    if target.ends_with(".json") {
        let path = base.join(target);
        optional_file(hasher, b"target-spec", &path)?
            .with_context(|| format!("could not read target specification {}", path.display()))?;
    }
    Ok(())
}

/// Return raw SHA256 hashes keyed by paths relative to Cargo's workspace root.
/// Include the virtual/root manifest and the manifests of local packages under
/// it; registry, git, or out-of-tree package files are not part of Nix `src`.
pub(crate) fn manifest_hashes(metadata: &CargoMetadata) -> Result<BTreeMap<String, String>> {
    let root = Path::new(&metadata.workspace_root);
    let mut paths = BTreeSet::from([root.join("Cargo.toml")]);
    paths.extend(metadata.packages.iter().filter(|package| package.source.is_none())
        .map(|package| PathBuf::from(&package.manifest_path))
        .filter(|path| path.starts_with(root)));
    paths.into_iter().map(|path| {
        let relative = path.strip_prefix(root)?;
        let relative = relative.components().map(|component| {
            if let std::path::Component::Normal(name) = component {
                return name.to_str().context("manifest path is not UTF-8");
            }
            bail!("manifest path is not relative to the workspace")
        }).collect::<Result<Vec<_>>>()?.join("/");
        let contents = fs::read(&path).with_context(|| format!("failed to read {}", path.display()))?;
        Ok((relative, format!("{:x}", Sha256::digest(contents))))
    }).collect()
}

/// Read the `inputsHash` from an existing build plan file.
///
/// Returns `None` if the file is missing, invalid, from an older format, or
/// still has unprefetched Git sources.
#[must_use]
pub fn read_existing_inputs_hash(path: &Path) -> Option<String> {
    let content = std::fs::read_to_string(path).ok()?;
    let value: serde_json::Value = serde_json::from_str(&content).ok()?;
    if value.get("crates").and_then(serde_json::Value::as_object).is_some_and(|crates| {
        crates.values().filter_map(|krate| krate.get("source")).any(|source| {
            source.get("type").and_then(serde_json::Value::as_str) == Some("git")
                && !source.get("sha256").and_then(serde_json::Value::as_str).is_some_and(|s| !s.is_empty())
        })
    }) {
        return None;
    }
    value.get("inputsHash")?.as_str().map(String::from)
}

/// Walk the workspace and follow Cargo path dependencies transitively, resolving
/// each relative path against the manifest that declared it.
fn hash_manifests(workspace: &Path, selected: &Path, hasher: &mut Sha256) -> Result<BTreeSet<PathBuf>> {
    let root = workspace.parent().context("missing workspace directory")?.canonicalize()?;
    let mut pending = BTreeSet::from([workspace.to_path_buf(), selected.to_path_buf()]);
    collect_cargo_tomls(&root, &mut pending)?;
    let mut seen = BTreeSet::new();
    let mut repos = BTreeSet::new();
    while let Some(path) = pending.pop_first() {
        let canonical = match path.canonicalize() {
            Ok(path) => path,
            Err(e) if e.kind() == ErrorKind::NotFound && path != workspace && path != selected => continue,
            Err(e) => return Err(e).with_context(|| format!("failed to resolve {}", path.display())),
        };
        // Include the mapping itself even when multiple deps reach this file.
        // A symlink retarget can change what Cargo resolves without a TOML edit.
        record_path(hasher, b"manifest-path", &path);
        record_path(hasher, b"manifest-resolved", &canonical);
        if !seen.insert(canonical.clone()) {
            continue;
        }
        let bytes = fs::read(&canonical).with_context(|| format!("failed to read {}", canonical.display()))?;
        record(hasher, b"manifest-contents", &bytes);
        let doc: toml::Table = toml::from_str(std::str::from_utf8(&bytes)?)
            .with_context(|| format!("failed to parse {}", canonical.display()))?;
        let manifest_dir = path.parent().context("missing manifest directory")?;
        pending.extend(extract_path_deps(&doc).map(|dep| manifest_dir.join(dep).join("Cargo.toml")));
        if let Some(workspace) = doc.get("package").and_then(|p| p.get("workspace")).and_then(toml::Value::as_str) {
            pending.insert(manifest_dir.join(workspace).join("Cargo.toml"));
        }
        if !canonical.starts_with(&root) {
            let dep_dir = canonical.parent().context("missing manifest directory")?;
            if let Some(repo) = git_output(dep_dir, &["rev-parse", "--show-toplevel"])? {
                if repos.insert(repo.clone()) {
                    let repo_dir = Path::new(&repo);
                    record_path(hasher, b"external-repo", repo_dir);
                    if let Some(head) = git_output(repo_dir, &["rev-parse", "HEAD"])? {
                        record(hasher, b"external-head", head.as_bytes());
                    }
                }
                // Use the same decision as merge: dirtiness and tracking refs
                // can change whether this dependency is pinned without a HEAD change.
                if let Ok(NixSource::Git { url, rev, sub_dir, .. }) = resolve_out_of_tree_git(dep_dir) {
                    record(hasher, b"external-source-url", url.as_bytes());
                    record(hasher, b"external-source-rev", rev.as_bytes());
                    if let Some(sub_dir) = sub_dir {
                        record(hasher, b"external-source-subdir", sub_dir.as_bytes());
                    }
                }
            }
        }
    }
    Ok(seen)
}

fn collect_cargo_tomls(dir: &Path, out: &mut BTreeSet<PathBuf>) -> Result<()> {
    for entry in fs::read_dir(dir).with_context(|| format!("failed to scan {}", dir.display()))? {
        let entry = entry?;
        let ty = entry.file_type()?;
        let name = entry.file_name();
        if ty.is_dir() && !SKIP_DIRS.contains(&name.to_str().unwrap_or_default()) {
            collect_cargo_tomls(&entry.path(), out)?;
        } else if name == "Cargo.toml" && (ty.is_file() || ty.is_symlink()) {
            out.insert(entry.path());
        }
    }
    Ok(())
}

fn dependency_paths(table: Option<&toml::Value>) -> impl Iterator<Item = &str> {
    table.and_then(toml::Value::as_table).into_iter().flat_map(|t| t.values())
        .filter_map(|spec| spec.get("path").and_then(toml::Value::as_str))
}

fn extract_path_deps(doc: &toml::Table) -> impl Iterator<Item = &str> {
    const TABLES: &[&str] = &[
        "dependencies", "dev-dependencies", "dev_dependencies", "build-dependencies", "build_dependencies",
    ];
    TABLES.iter().flat_map(|key| dependency_paths(doc.get(*key)))
        .chain(doc.get("target").and_then(toml::Value::as_table).into_iter()
            .flat_map(|targets| targets.values())
            .flat_map(|target| TABLES.iter().flat_map(move |key| dependency_paths(target.get(*key)))))
        .chain(dependency_paths(doc.get("workspace").and_then(|ws| ws.get("dependencies"))))
        .chain(doc.get("patch").and_then(toml::Value::as_table).into_iter()
            .flat_map(|registries| registries.values()).flat_map(|patch| dependency_paths(Some(patch))))
        .chain(dependency_paths(doc.get("replace")))
}

fn git_output(dir: &Path, args: &[&str]) -> Result<Option<String>> {
    let output = Command::new("git").arg("-C").arg(dir).args(args).output()
        .with_context(|| format!("failed to query Git in {}", dir.display()))?;
    if output.status.success() {
        Ok(Some(String::from_utf8(output.stdout)?.trim_end_matches(['\r', '\n']).to_string()))
    } else {
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn make_cli() -> Cli {
        Cli {
            manifest_path: PathBuf::from("./Cargo.toml"),
            features: None,
            bin: None,
            package: None,
            all_features: false,
            no_default_features: false,
            target: None,
            output: PathBuf::from("build-plan.json"),
            stdout: false,
            check_overrides: false,
            include_dev: false,
            members: None,
            no_check: false,
            json: false,
            force: false,
            workspace: false,
            no_locked: false,
            build_std: None,
            build_std_features: None,
        }
    }

    #[test]
    fn fingerprint_is_deterministic_sha256() {
        let inputs = Inputs { workspace_manifest: PathBuf::new(), hasher: Sha256::new(), manifests: BTreeSet::new() };
        let hash = inputs.with_lock_hash("lock-hash");
        assert_eq!(hash, inputs.with_lock_hash("lock-hash"));
        assert_eq!(hash.len(), 64);
        assert!(hash.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn fingerprint_changes_with_features() {
        let cli1 = make_cli();
        let mut cli2 = make_cli();
        cli2.features = Some("serde".to_string());

        assert_ne!(cli_flags(&cli1), cli_flags(&cli2));
    }

    #[test]
    fn fingerprint_changes_with_target() {
        let cli1 = make_cli();
        let mut cli2 = make_cli();
        cli2.target = Some("aarch64-unknown-linux-gnu".to_string());

        assert_ne!(cli_flags(&cli1), cli_flags(&cli2));
    }

    #[test]
    fn fingerprint_changes_with_include_dev() {
        let cli1 = make_cli();
        let mut cli2 = make_cli();
        cli2.include_dev = true;

        assert_ne!(cli_flags(&cli1), cli_flags(&cli2));
    }

    #[test]
    fn fingerprint_changes_with_workspace() {
        let cli1 = make_cli();
        let mut cli2 = make_cli();
        cli2.workspace = true;

        assert_ne!(cli_flags(&cli1), cli_flags(&cli2));
    }

    #[test]
    fn read_existing_hash_missing_file() {
        assert_eq!(read_existing_inputs_hash(Path::new("/nonexistent")), None);
    }

    #[test]
    fn read_existing_hash_no_field() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("plan.json");
        std::fs::write(&path, r#"{"version": 1, "crates": {}}"#).unwrap();
        assert_eq!(read_existing_inputs_hash(&path), None);
    }

    #[test]
    fn read_existing_hash_present() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("plan.json");
        std::fs::write(
            &path,
            r#"{"version": 1, "inputsHash": "abc123def456"}"#,
        )
        .unwrap();
        assert_eq!(
            read_existing_inputs_hash(&path),
            Some("abc123def456".to_string())
        );
    }

    #[test]
    fn collect_cargo_tomls_finds_root() {
        let directory = tempfile::tempdir().unwrap();
        fs::write(directory.path().join("Cargo.toml"), "").unwrap();
        let mut paths = BTreeSet::new();
        collect_cargo_tomls(directory.path(), &mut paths).unwrap();
        assert!(
            paths.iter().any(|p| p.ends_with("Cargo.toml")),
            "should find at least the root Cargo.toml"
        );
    }

    #[test]
    fn collect_cargo_tomls_skips_target() {
        let directory = tempfile::tempdir().unwrap();
        let target = directory.path().join("target");
        fs::create_dir(&target).unwrap();
        fs::write(target.join("Cargo.toml"), "").unwrap();
        let mut paths = BTreeSet::new();
        collect_cargo_tomls(directory.path(), &mut paths).unwrap();
        assert!(
            !paths.iter().any(|p| p
                .components()
                .any(|c| c.as_os_str() == "target")),
            "should not descend into target/"
        );
    }

    #[test]
    fn extract_path_deps_finds_deps() {
        let toml = r#"
[package]
name = "test"
version = "0.1.0"

[dependencies]
foo = { path = "../foo" }
bar = "1.0"
baz = { version = "2", features = ["serde"] }
qux = { path = "crates/qux" }

[dev-dependencies]
testlib = { path = "../testlib" }

[build-dependencies]
codegen = { path = "../codegen", version = "0.1" }
"#;
        let doc = toml.parse().unwrap();
        let mut paths: Vec<_> = extract_path_deps(&doc).collect();
        paths.sort();
        assert_eq!(paths, vec![
            "../codegen",
            "../foo",
            "../testlib",
            "crates/qux",
        ]);
    }

    #[test]
    fn extract_path_deps_empty_manifest() {
        let toml = r#"
[package]
name = "test"
version = "0.1.0"
"#;
        assert_eq!(extract_path_deps(&toml.parse().unwrap()).next(), None);
    }

    #[test]
    fn extract_path_deps_no_path_deps() {
        let toml = r#"
[package]
name = "test"
version = "0.1.0"

[dependencies]
serde = { version = "1", features = ["derive"] }
tokio = "1"
"#;
        assert_eq!(extract_path_deps(&toml.parse().unwrap()).next(), None);
    }
}
