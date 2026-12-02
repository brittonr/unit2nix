use std::collections::BTreeMap;
use serde::{Deserialize, Serialize};

/// Schema version for the build plan JSON output.
pub const BUILD_PLAN_VERSION: u32 = 2;

/// Top-level build plan consumed by `build-from-unit-graph.nix`.
///
/// Contains every crate in the dependency graph with its resolved features,
/// dependencies, source info, and metadata. The Nix consumer walks this
/// to build each crate individually with `buildRustCrate`.
#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixBuildPlan {
    pub version: u32,
    pub roots: Vec<String>,
    /// Workspace member name → package ID (from cargo metadata).
    pub workspace_members: BTreeMap<String, String>,
    /// Target triple this plan was resolved for (null = host).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target: Option<String>,
    /// SHA256 hash of the Cargo.lock file content.
    /// Used by the Nix consumer to detect stale build plans.
    #[serde(default)]
    pub cargo_lock_hash: String,
    /// SHA256 fingerprint of all inputs (Cargo.lock, Cargo.toml files, CLI flags,
    /// unit2nix version). Used by the CLI to skip regeneration when inputs are unchanged.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub inputs_hash: Option<String>,
    /// SHA256 hashes of local manifests, keyed by workspace-relative paths.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub manifest_hashes: BTreeMap<String, String>,
    pub crates: BTreeMap<String, NixCrate>,
}

/// A single crate in the build plan, with everything needed to build it.
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixCrate {
    pub crate_name: String,
    pub version: String,
    pub edition: String,
    pub sha256: Option<String>,
    pub source: Option<NixSource>,
    #[serde(flatten)]
    pub config: NixCrateConfig,
    /// Host context override, used for build dependencies and proc macros.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<NixCrateConfig>,
    /// Configuration from `cargo test`; absent when identical to the build graph.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub test: Option<NixTestConfig>,
    /// This package exists only in the test graph.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub test_only: bool,
    /// Dev-only dependencies (only populated for workspace members when --include-dev is used).
    /// These are deps that appear in `cargo test --unit-graph` but not `cargo build --unit-graph`.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub dev_dependencies: Vec<NixDep>,
    pub proc_macro: bool,
    pub lib_path: Option<String>,
    pub lib_name: Option<String>,
    pub lib_crate_types: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub crate_tests: Vec<NixTestTarget>,
    pub links: Option<String>,
    // Package metadata (for CARGO_PKG_* env vars in build scripts)
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub authors: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub homepage: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub license: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub repository: Option<String>,
}

/// Settings for one Cargo graph and host/runtime role, separate from package/source identity.
#[derive(Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixCrateConfig {
    pub features: Vec<String>,
    pub dependencies: Vec<NixDep>,
    pub build_dependencies: Vec<NixDep>,
    pub build: Option<String>,
    pub crate_bin: Vec<NixBinTarget>,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixTestConfig {
    #[serde(flatten)]
    pub config: NixCrateConfig,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<NixCrateConfig>,
}

/// Where a crate's source comes from.
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "kebab-case")]
pub enum NixSource {
    /// The default crates.io registry.
    CratesIo,
    /// A non-crates.io registry (e.g. corporate Artifactory).
    Registry {
        /// Registry index URL.
        index: String,
    },
    /// A local path dependency within the workspace.
    Local { path: String },
    /// A Rust standard library crate built from source via `-Z build-std`.
    ///
    /// These crates (core, alloc, compiler_builtins, etc.) live in the Rust
    /// toolchain's `lib/rustlib/src/rust/library/` directory. The Nix consumer
    /// resolves them from a `rustSrcPath` parameter.
    Stdlib {
        /// Crate subdirectory within the stdlib source tree (e.g. "alloc", "core").
        path: String,
    },
    /// A git dependency.
    Git {
        url: String,
        rev: String,
        /// Subdirectory within the git repo (for monorepo deps).
        /// Only present when the crate isn't at the repo root.
        /// Serialized as `subDir` to match fetch-source.nix expectations.
        #[serde(rename = "subDir", skip_serializing_if = "Option::is_none")]
        sub_dir: Option<String>,
        /// SHA256 hash from nix-prefetch-git. When present, the Nix consumer
        /// uses `pkgs.fetchgit` (a fixed-output derivation) for pure evaluation.
        /// When absent, falls back to `builtins.fetchGit` (requires --impure).
        #[serde(skip_serializing_if = "Option::is_none")]
        sha256: Option<String>,
    },
}

/// A dependency reference in the build plan.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixDep {
    pub package_id: String,
    pub extern_crate_name: String,
    /// An edge from a target unit to an ordinary host unit (explicit target graphs).
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub host: bool,
}

/// A binary target within a crate.
#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct NixBinTarget {
    pub name: String,
    pub path: String,
}

/// A test target within a crate (from `[[test]]` in Cargo.toml).
#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NixTestTarget {
    pub name: String,
    pub path: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub required_features: Vec<String>,
}
