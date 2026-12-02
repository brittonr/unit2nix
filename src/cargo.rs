use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{Context, Result};
use sha2::{Digest, Sha256};

use crate::cli::Cli;
use crate::metadata::{CargoLock, CargoMetadata};
use crate::unit_graph::UnitGraph;

/// Resolve the Cargo.lock path from a manifest path.
fn cargo_lock_path(manifest_path: &Path) -> PathBuf {
    manifest_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join("Cargo.lock")
}

/// Run a cargo subcommand and return its stdout on success.
///
/// Adds `--manifest-path`, checks the exit status, and reports stderr when
/// Cargo fails.
///
/// Respects the `CARGO` environment variable if set (standard Cargo convention).
///
/// # Errors
/// Returns an error if the cargo command fails to execute or exits with
/// a non-zero status code.
pub fn run_cargo(args: &[&str], manifest_path: &Path, description: &str) -> Result<Vec<u8>> {
    run_cargo_with(args, manifest_path, description, None)
}

pub(crate) fn cargo_program() -> OsString {
    std::env::var_os("CARGO").unwrap_or_else(|| "cargo".into())
}

fn cargo_command(cargo_bin: Option<&OsStr>) -> Command {
    match cargo_bin {
        Some(program) => {
            let mut cmd = Command::new(program);
            // Keep Cargo's downstream `CARGO` value consistent with the selected
            // executable, without changing the evaluator's environment.
            cmd.env("CARGO", program);
            cmd
        }
        None => Command::new(cargo_program()),
    }
}

fn run_cargo_with(
    args: &[&str],
    manifest_path: &Path,
    description: &str,
    cargo_bin: Option<&OsStr>,
) -> Result<Vec<u8>> {
    let mut cmd = cargo_command(cargo_bin);
    cmd.args(args);
    cmd.arg("--manifest-path").arg(manifest_path);

    let output = cmd
        .output()
        .with_context(|| format!("failed to run {description}"))?;

    if !output.status.success() {
        return Err(cargo_failure(args, description, &output.stderr, &output.stdout));
    }

    Ok(output.stdout)
}

fn cargo_failure(args: &[&str], description: &str, stderr: &[u8], stdout: &[u8]) -> anyhow::Error {
    let stderr = String::from_utf8_lossy(stderr);
    let stdout = String::from_utf8_lossy(stdout);
    let hint = if args.contains(&"--unit-graph") {
        "\n\nhint: `cargo build --unit-graph` requires nightly Rust \
         (`-Z unstable-options`). Is nightly installed and active?"
    } else {
        ""
    };
    if stdout.is_empty() {
        anyhow::anyhow!("{description} failed:\n{stderr}{hint}")
    } else {
        let end = stdout
            .char_indices()
            .nth(500)
            .map_or(stdout.len(), |(i, _)| i);
        let preview = &stdout[..end];
        anyhow::anyhow!("{description} failed:\nstderr: {stderr}\nstdout (truncated): {preview}{hint}")
    }
}

/// Append common CLI flags (features, target, bin, package, workspace) to an args vector.
fn append_common_args(args: &mut Vec<String>, cli: &Cli) {
    if cli.workspace {
        args.push("--workspace".to_string());
    }
    if let Some(features) = cli.features.as_deref() {
        args.push("--features".to_string());
        args.push(features.to_string());
    }
    if cli.all_features {
        args.push("--all-features".to_string());
    }
    if cli.no_default_features {
        args.push("--no-default-features".to_string());
    }
    if let Some(bin) = cli.bin.as_deref() {
        args.push("--bin".to_string());
        args.push(bin.to_string());
    }
    if let Some(package) = cli.package.as_deref() {
        args.push("--package".to_string());
        args.push(package.to_string());
    }
    if let Some(target) = cli.target.as_deref() {
        args.push("--target".to_string());
        args.push(target.to_string());
    }
    if let Some(build_std) = cli.build_std.as_deref() {
        args.push(format!("-Zbuild-std={build_std}"));
    }
    if let Some(features) = cli.build_std_features.as_deref() {
        args.push(format!("-Zbuild-std-features={features}"));
    }
}

fn unit_graph_args(cli: &Cli) -> Vec<String> {
    let mut args = vec![
        "build".to_string(),
        "--unit-graph".to_string(),
        "-Z".to_string(),
        "unstable-options".to_string(),
    ];
    if !cli.no_locked {
        args.push("--locked".to_string());
    }
    append_common_args(&mut args, cli);
    args
}

fn test_unit_graph_args(cli: &Cli) -> Vec<String> {
    let mut args = vec![
        "test".to_string(),
        "--unit-graph".to_string(),
        "-Z".to_string(),
        "unstable-options".to_string(),
        "--no-run".to_string(),
    ];
    if !cli.no_locked {
        args.push("--locked".to_string());
    }
    append_common_args(&mut args, cli);
    args
}

fn cargo_metadata_args(cli: &Cli) -> Vec<String> {
    let mut args = vec!["metadata".to_string(), "--format-version=1".to_string()];
    if !cli.no_locked {
        args.push("--locked".to_string());
    }
    if let Some(features) = cli.features.as_deref() {
        args.push("--features".to_string());
        args.push(features.to_string());
    }
    if cli.all_features {
        args.push("--all-features".to_string());
    }
    if cli.no_default_features {
        args.push("--no-default-features".to_string());
    }
    args
}

/// Run `cargo build --unit-graph` and parse the result.
///
/// # Errors
/// Returns an error if cargo fails or the output is not valid unit graph JSON.
pub fn run_unit_graph(cli: &Cli) -> Result<UnitGraph> {
    run_unit_graph_with_cargo(cli, None)
}

pub(crate) fn run_unit_graph_with_cargo(cli: &Cli, cargo_bin: Option<&OsStr>) -> Result<UnitGraph> {
    let args = unit_graph_args(cli);
    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();

    let stdout = run_cargo_with(
        &arg_refs,
        &cli.manifest_path,
        "cargo build --unit-graph",
        cargo_bin,
    )?;
    serde_json::from_slice(&stdout).context("failed to parse unit graph JSON")
}

/// Run `cargo test --unit-graph` and parse the result.
///
/// Like `run_unit_graph` but uses `test` instead of `build`, which includes
/// dev-dependencies and test targets in the unit graph.
///
/// # Errors
/// Returns an error if cargo fails or the output is not valid unit graph JSON.
pub fn run_test_unit_graph(cli: &Cli) -> Result<UnitGraph> {
    run_test_unit_graph_with_cargo(cli, None)
}

pub(crate) fn run_test_unit_graph_with_cargo(
    cli: &Cli,
    cargo_bin: Option<&OsStr>,
) -> Result<UnitGraph> {
    let args = test_unit_graph_args(cli);
    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();

    let stdout = run_cargo_with(
        &arg_refs,
        &cli.manifest_path,
        "cargo test --unit-graph",
        cargo_bin,
    )?;
    serde_json::from_slice(&stdout).context("failed to parse test unit graph JSON")
}

/// Run `cargo metadata` and parse the result.
///
/// Only feature flags are forwarded — `cargo metadata` doesn't accept
/// `--workspace`, `--package`, `--bin`, `--target`, or `-Z` flags.
/// It doesn't need them: metadata always resolves the full workspace
/// with all members. Feature flags matter because they affect which
/// optional dependencies get resolved (and thus appear in `packages[]`).
///
/// # Errors
/// Returns an error if cargo fails or the output is not valid metadata JSON.
pub fn run_cargo_metadata(cli: &Cli) -> Result<CargoMetadata> {
    run_cargo_metadata_with_cargo(cli, None)
}

pub(crate) fn run_cargo_metadata_with_cargo(
    cli: &Cli,
    cargo_bin: Option<&OsStr>,
) -> Result<CargoMetadata> {
    let args = cargo_metadata_args(cli);
    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let stdout = run_cargo_with(&arg_refs, &cli.manifest_path, "cargo metadata", cargo_bin)?;
    serde_json::from_slice(&stdout).context("failed to parse cargo metadata JSON")
}

/// Read and parse the Cargo.lock file, returning both the parsed lock
/// and its SHA256 hash.
///
/// Reads the file once to avoid redundant I/O.  The Nix consumer compares
/// the hash against `builtins.hashFile "sha256"` of the workspace's
/// `Cargo.lock` to detect stale build plans.
///
/// # Errors
/// Returns an error if `Cargo.lock` is missing, unreadable, or not valid TOML.
pub fn read_cargo_lock(manifest_path: &Path) -> Result<(CargoLock, String)> {
    let lock_path = cargo_lock_path(manifest_path);
    let content = std::fs::read(&lock_path).with_context(|| {
        format!(
            "failed to read {}. Run `cargo generate-lockfile` or `cargo update` first",
            lock_path.display()
        )
    })?;
    let hash = Sha256::digest(&content);
    let text = String::from_utf8(content).context("Cargo.lock is not valid UTF-8")?;
    let lock: CargoLock = toml::from_str(&text).context("failed to parse Cargo.lock")?;
    Ok((lock, format!("{hash:x}")))
}

#[cfg(test)]
mod tests {
    use super::{
        cargo_command, cargo_failure, cargo_metadata_args, read_cargo_lock, test_unit_graph_args,
        unit_graph_args,
    };
    use crate::cli::Cli;
    use std::ffi::OsStr;
    use std::path::{Path, PathBuf};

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
    fn unit_graph_args_include_common_flags() {
        let mut cli = make_cli();
        cli.workspace = true;
        cli.features = Some("serde,cli".to_string());
        cli.all_features = true;
        cli.no_default_features = true;
        cli.bin = Some("unit2nix".to_string());
        cli.package = Some("unit2nix".to_string());
        cli.target = Some("aarch64-unknown-linux-gnu".to_string());
        cli.build_std = Some("core,alloc".to_string());
        cli.build_std_features = Some("compiler-builtins-mem".to_string());

        assert_eq!(
            unit_graph_args(&cli),
            vec![
                "build",
                "--unit-graph",
                "-Z",
                "unstable-options",
                "--locked",
                "--workspace",
                "--features",
                "serde,cli",
                "--all-features",
                "--no-default-features",
                "--bin",
                "unit2nix",
                "--package",
                "unit2nix",
                "--target",
                "aarch64-unknown-linux-gnu",
                "-Zbuild-std=core,alloc",
                "-Zbuild-std-features=compiler-builtins-mem",
            ]
            .into_iter()
            .map(str::to_owned)
            .collect::<Vec<_>>()
        );
    }

    #[test]
    fn unit_graph_args_skip_locked_when_requested() {
        let mut cli = make_cli();
        cli.no_locked = true;

        assert!(
            !unit_graph_args(&cli).contains(&"--locked".to_string()),
            "--locked should be omitted when --no-locked is set"
        );
    }

    #[test]
    fn test_unit_graph_args_include_no_run() {
        let args = test_unit_graph_args(&make_cli());
        assert_eq!(args[0], "test");
        assert!(args.contains(&"--unit-graph".to_string()));
        assert!(args.contains(&"--no-run".to_string()));
        assert!(args.contains(&"--locked".to_string()));
    }

    #[test]
    fn cargo_metadata_args_forward_only_feature_flags() {
        let mut cli = make_cli();
        cli.workspace = true;
        cli.features = Some("serde".to_string());
        cli.all_features = true;
        cli.no_default_features = true;
        cli.bin = Some("unit2nix".to_string());
        cli.package = Some("unit2nix".to_string());
        cli.target = Some("aarch64-unknown-linux-gnu".to_string());
        cli.build_std = Some("core,alloc".to_string());

        assert_eq!(
            cargo_metadata_args(&cli),
            vec![
                "metadata",
                "--format-version=1",
                "--locked",
                "--features",
                "serde",
                "--all-features",
                "--no-default-features",
            ]
            .into_iter()
            .map(str::to_owned)
            .collect::<Vec<_>>()
        );
    }

    #[test]
    fn cargo_command_uses_explicit_executable_and_child_environment() {
        let program = OsStr::new("/example/toolchain/bin/cargo");
        let command = cargo_command(Some(program));
        assert_eq!(command.get_program(), program);
        assert_eq!(
            command.get_envs().collect::<Vec<_>>(),
            [(OsStr::new("CARGO"), Some(program))],
        );
    }

    #[test]
    fn cargo_failure_includes_unit_graph_hint() {
        let err = cargo_failure(
            &["build", "--unit-graph"],
            "cargo build --unit-graph",
            b"nightly unavailable",
            b"",
        )
        .to_string();
        assert!(err.contains("nightly unavailable"), "got: {err}");
        assert!(err.contains("requires nightly Rust"), "got: {err}");
    }

    #[test]
    fn cargo_failure_includes_bounded_stdout_preview() {
        let stdout = "é".repeat(700);
        let err = cargo_failure(
            &["metadata"],
            "cargo metadata",
            b"bad metadata",
            stdout.as_bytes(),
        )
        .to_string();
        assert_eq!(
            err,
            format!(
                "cargo metadata failed:\nstderr: bad metadata\nstdout (truncated): {}",
                "é".repeat(500),
            ),
        );
    }

    #[test]
    fn cargo_lock_hash_is_sha256_hex() {
        // Hash our own Cargo.lock as a smoke test
        let (_lock, hash) =
            read_cargo_lock(Path::new("./Cargo.toml")).expect("should read Cargo.lock");
        assert_eq!(hash.len(), 64, "SHA256 hex should be 64 chars, got: {hash}");
        assert!(
            hash.chars().all(|c| c.is_ascii_hexdigit()),
            "hash should be hex, got: {hash}"
        );
    }

    #[test]
    fn cargo_lock_hash_is_deterministic() {
        let (_, h1) = read_cargo_lock(Path::new("./Cargo.toml")).unwrap();
        let (_, h2) = read_cargo_lock(Path::new("./Cargo.toml")).unwrap();
        assert_eq!(h1, h2, "same file should produce same hash");
    }

    #[test]
    fn cargo_lock_parses_and_hashes_together() {
        let (lock, hash) = read_cargo_lock(Path::new("./Cargo.toml")).unwrap();
        assert!(!hash.is_empty(), "hash should not be empty");
        // Our own Cargo.lock should have packages
        assert!(
            lock.package.is_some(),
            "Cargo.lock should have a [[package]] section"
        );
    }
}
