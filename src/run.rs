use anyhow::{bail, Context, Result};
use std::path::Path;

use crate::cargo;
use crate::cli::Cli;
use crate::fingerprint;
use crate::merge;
use crate::output::{NixBuildPlan, NixSource};
use crate::overrides::{self, print_override_report};
use crate::prefetch;

/// Shared entry point for both `unit2nix` and `cargo unit2nix`.
///
/// # Errors
/// Returns an error if cargo commands fail, merge produces invalid output,
/// or the output file cannot be written.
pub fn run(cli: &Cli) -> Result<()> {
    // --check-overrides: read an existing build plan and report coverage
    if cli.check_overrides {
        return run_check_overrides(cli);
    }

    // Validate: --members and --package are mutually exclusive
    if cli.members.is_some() && cli.package.is_some() {
        bail!("--members and --package cannot be used together");
    }

    // Validate: --workspace and --package are mutually exclusive
    if cli.workspace && cli.package.is_some() {
        bail!("--workspace and --package cannot be used together");
    }

    // Fail open to planning, never to a cache hit, when a planner input is
    // unsupported or cannot be read. Stdout always emits fresh output.
    let inputs = if cli.stdout {
        None
    } else {
        match fingerprint::Inputs::collect(cli) {
            Ok(inputs) => Some(inputs),
            Err(error) => {
                eprintln!("Incremental plan check disabled: {error:#}");
                None
            }
        }
    };
    if !cli.force {
        if let Some(inputs) = &inputs {
            if let Ok(lock_hash) = inputs.lock_hash() {
                if fingerprint::read_existing_inputs_hash(&cli.output).as_deref()
                    == Some(inputs.with_lock_hash(&lock_hash).as_str())
                {
                    eprintln!("Build plan is up to date (use --force to regenerate)");
                    return Ok(());
                }
            }
        }
    }

    let members_filter = cli.members_filter();

    eprintln!("Running cargo build --unit-graph...");
    let unit_graph = cargo::run_unit_graph(cli)?;
    eprintln!("  {} units, {} roots", unit_graph.units.len(), unit_graph.roots.len());

    eprintln!("Running cargo metadata...");
    let metadata = cargo::run_cargo_metadata(cli)?;
    eprintln!("  {} packages", metadata.packages.len());

    // --workspace implies --include-dev: the whole point of --workspace is
    // per-crate test support, which requires dev-deps for all members.
    let include_dev = cli.include_dev || cli.workspace;

    let test_unit_graph = if include_dev {
        eprintln!("Running cargo test --unit-graph (for dev dependencies)...");
        let tug = cargo::run_test_unit_graph(cli)?;
        eprintln!("  {} units, {} roots", tug.units.len(), tug.roots.len());
        Some(tug)
    } else {
        None
    };

    // Read the actual workspace lockfile after Cargo (which may update it if
    // --no-locked is used), including when --manifest-path selects a member.
    let workspace_manifest = Path::new(&metadata.workspace_root).join("Cargo.toml");
    eprintln!("Reading Cargo.lock...");
    let (lock, cargo_lock_hash) = cargo::read_cargo_lock(&workspace_manifest)?;
    eprintln!(
        "  {} packages with checksums",
        lock.package
            .as_ref()
            .map_or(0, |p| p.iter().filter(|p| p.checksum.is_some()).count())
    );
    eprintln!("  sha256: {cargo_lock_hash}");

    eprintln!("Merging...");
    let mut plan = merge::merge(
        &unit_graph,
        &metadata,
        &lock,
        cli.target.as_deref(),
        cargo_lock_hash,
        test_unit_graph.as_ref(),
        members_filter.as_deref(),
    )?;
    eprintln!("  {} crates in build plan", plan.crates.len());
    eprintln!("  {} workspace members", plan.workspace_members.len());
    if let Some(ref t) = plan.target {
        eprintln!("  target: {t}");
    }

    // Apply pre-computed hashes from crate-hashes.json (avoids nix-prefetch-git
    // calls inside sandboxed derivations where network is unavailable).
    prefetch::apply_crate_hashes(&mut plan, &workspace_manifest)?;

    // Prefetch remaining git sources that weren't in crate-hashes.json
    prefetch::prefetch_git_sources(&mut plan)?;

    plan.manifest_hashes = fingerprint::manifest_hashes(&metadata)?;

    // A plan with Git fetch fallbacks is usable, but must retry prefetch on
    // the next invocation even if none of the planning inputs changed.
    let complete = !plan.crates.values().any(|krate| {
        matches!(&krate.source, Some(NixSource::Git { sha256, .. })
            if sha256.as_deref().is_none_or(str::is_empty))
    });
    if complete {
        if let Some(inputs) = inputs {
            if inputs.covers(&metadata) {
                plan.inputs_hash = Some(inputs.with_lock_hash(&plan.cargo_lock_hash));
            } else {
                eprintln!("Incremental plan check disabled: Cargo resolved manifests outside the fingerprint scan");
            }
        }
    }

    let json = serde_json::to_string_pretty(&plan)?;

    if cli.stdout {
        println!("{json}");
    } else {
        std::fs::write(&cli.output, &json)
            .with_context(|| format!("failed to write output to {}", cli.output.display()))?;
        eprintln!("Wrote {}", cli.output.display());
    }

    // Auto-check override coverage after generation (unless suppressed)
    if !cli.no_check {
        let report = overrides::check_overrides(&plan);
        if report.total > 0 {
            eprintln!();
            eprintln!("Override coverage:");
            print_override_report(&report, false);
        }
    }

    Ok(())
}

/// Read an existing build plan JSON and check override coverage.
fn run_check_overrides(cli: &Cli) -> Result<()> {
    let path = &cli.output;

    let contents = std::fs::read_to_string(path)
        .with_context(|| format!("failed to read build plan from {}", path.display()))?;

    let plan: NixBuildPlan = serde_json::from_str(&contents)
        .with_context(|| format!("failed to parse build plan from {}", path.display()))?;

    let report = overrides::check_overrides(&plan);
    print_override_report(&report, cli.json);
    Ok(())
}
