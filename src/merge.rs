use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::path::Path;

use anyhow::{bail, Context, Result};

use crate::metadata::{CargoLock, CargoMetadata, MetadataPackage};
use crate::output::{
    NixBinTarget, NixBuildPlan, NixCrate, NixCrateConfig, NixDep, NixSource, NixTestConfig,
    NixTestTarget, BUILD_PLAN_VERSION,
};
use crate::source::{infer_source_from_pkg_id, parse_source};
use crate::unit_graph::{Role, Unit, UnitGraph, UnitMode};

/// Extract `(crate_name, version)` from a package ID string.
///
/// Handles these formats:
/// - `registry+...#name@version` → `(name, version)`
/// - `path+file:///.../<name>#version` → `(name, version)`
/// - `git+...#name@version` → `(name, version)`
pub(crate) fn parse_pkg_id(pkg_id: &str) -> Result<(String, String)> {
    let (prefix, fragment) = pkg_id
        .rsplit_once('#')
        .ok_or_else(|| anyhow::anyhow!("malformed package ID (no '#' separator): {pkg_id}"))?;

    if let Some((name, version)) = fragment.rsplit_once('@') {
        return Ok((name.to_string(), version.to_string()));
    }

    // path deps: fragment is just the version, name is in the path
    // e.g., path+file:///home/user/proj/crates/foo#0.1.0
    // git deps without @: git+https://host/repo?rev=abc#0.1.0
    // Strip query params (?rev=, ?branch=) before extracting the name.
    let url_path = prefix.split('?').next().unwrap_or(prefix);
    let name = url_path
        .rsplit('/')
        .next()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| anyhow::anyhow!("malformed package ID (no crate name): {pkg_id}"))?
        .to_string();

    Ok((name, fragment.to_string()))
}

// ---------------------------------------------------------------------------
// Shared helpers for NixCrate construction
// ---------------------------------------------------------------------------

/// Make an absolute path relative to a crate root directory.
fn make_relative(abs_path: &str, crate_root: &Path) -> String {
    Path::new(abs_path)
        .strip_prefix(crate_root)
        .map_or_else(
            |_| abs_path.to_string(),
            |p| p.to_string_lossy().into_owned(),
        )
}

/// Sanitize a string for safe use in bash `export` statements.
///
/// `buildRustCrate` exports `CARGO_PKG_*` env vars via bash using
/// `export CARGO_PKG_DESCRIPTION="..."`, so newlines and embedded
/// double-quotes break the export.
fn sanitize_metadata(s: &str) -> String {
    s.replace(['\n', '\r'], " ").replace('"', "'")
}

/// Cargo package IDs use percent-encoded file URLs. Do not use the
/// process working directory to infer where a missing metadata package lives.
fn path_package_dir(pkg_id: &str) -> Option<String> {
    let (path, _) = pkg_id.strip_prefix("path+file://")?.rsplit_once('#')?;
    if !path.starts_with('/') {
        return None;
    }
    if !path.contains('%') {
        return Some(path.to_owned());
    }
    let mut decoded = Vec::with_capacity(path.len());
    let mut bytes = path.bytes();
    while let Some(byte) = bytes.next() {
        if byte == b'%' {
            let high = char::from(bytes.next()?).to_digit(16)?;
            let low = char::from(bytes.next()?).to_digit(16)?;
            decoded.push((high * 16 + low) as u8);
        } else {
            decoded.push(byte);
        }
    }
    String::from_utf8(decoded).ok()
}

fn resolve_source(
    pkg_id: &str,
    meta_pkg: Option<&MetadataPackage>,
    workspace_root: &str,
    path_dir: Option<&str>,
) -> Result<NixSource> {
    let resolve = || {
        if let Some(meta) = meta_pkg {
            if meta.source.is_none() {
                if let Some(source @ NixSource::Stdlib { .. }) = infer_source_from_pkg_id(pkg_id) {
                    return Ok(Some(source));
                }
            }
            parse_source(meta.source.as_deref(), &meta.manifest_path, workspace_root)
        } else if let Some(source) = infer_source_from_pkg_id(pkg_id) {
            Ok(Some(source))
        } else if let Some(path) = path_dir {
            parse_source(None, &format!("{path}/Cargo.toml"), workspace_root)
        } else {
            Ok(None)
        }
    };
    resolve()
        .with_context(|| format!("could not resolve source for {pkg_id}"))?
        .with_context(|| format!("no supported source for {pkg_id}"))
}

type Checksums<'a> = BTreeMap<(&'a str, &'a str, &'a str), &'a str>;

/// Cargo writes crates.io's canonical source to the lockfile irrespective
/// of the transport used by the registry. All other sources match exactly.
fn checksum_source(source: &str) -> &str {
    match source {
        "sparse+https://index.crates.io/" => "registry+https://github.com/rust-lang/crates.io-index",
        _ => source,
    }
}

fn build_nix_crate(
    ctx: &MergeContext<'_>,
    pkg_id: &str,
    units: &PackageUnits<'_>,
    meta_pkg: Option<&MetadataPackage>,
    include_bins: bool,
) -> Result<Option<NixCrate>> {
    let primary = units.primary();
    let Some(artifact) = primary.artifacts.first().or_else(|| primary.harnesses.first()) else {
        return Ok(None);
    };

    let lib_unit = primary.artifacts.iter().chain(&primary.harnesses)
        .copied().find(|u| u.target.has_lib_like());
    let primary = lib_unit.unwrap_or(artifact);
    let (crate_name, version) = parse_pkg_id(pkg_id)?;
    let lock_source = if let Some(meta) = meta_pkg {
        meta.source.as_deref()
    } else {
        pkg_id.rsplit_once('#').map(|(source, _)| source)
    };
    let sha256 = lock_source.and_then(|source| {
        ctx.checksums.get(&(crate_name.as_str(), version.as_str(), checksum_source(source)))
    }).map(|checksum| (*checksum).to_owned());

    let path_dir = (meta_pkg.is_none()).then(|| path_package_dir(pkg_id)).flatten();
    let source = resolve_source(pkg_id, meta_pkg, ctx.workspace_root, path_dir.as_deref())?;
    let crate_root = meta_pkg
        .and_then(|meta| Path::new(&meta.manifest_path).parent())
        .or_else(|| path_dir.as_deref().map(Path::new))
        .unwrap_or_else(|| Path::new(""));

    let config = units.primary().config(ctx.graph, crate_root, include_bins)?;
    let host = if units.has_runtime() && !units.host.is_empty() {
        let host = units.host.config(ctx.graph, crate_root, false)?;
        (host != config).then_some(host)
    } else {
        None
    };
    let mut dev_dependencies = BTreeSet::new();
    if include_bins {
        for unit in &units.primary().harnesses {
            dev_dependencies.extend(artifact_deps(ctx.graph, unit, units.primary().role)?);
        }
        dev_dependencies.retain(|dep| config.dependencies.binary_search(dep).is_err());
    }

    let proc_macro = primary.target.has_proc_macro();
    let lib_path = lib_unit
        .map(|lu| make_relative(&lu.target.src_path, crate_root))
        .filter(|p| p != "src/lib.rs");
    let lib_name = lib_unit.and_then(|lu| {
        let n = lu.target.name.replace('-', "_");
        if n == crate_name.replace('-', "_") {
            None
        } else {
            Some(n)
        }
    });

    let lib_crate_types = lib_unit
        .map(|lu| lu.target.crate_types.clone())
        .unwrap_or_default();

    let crate_tests: Vec<NixTestTarget> = meta_pkg
        .map(|m| {
            m.targets
                .iter()
                .filter(|t| t.kind.iter().any(|k| k == "test") && !t.required_features.is_empty())
                .map(|t| NixTestTarget {
                    name: t.name.clone(),
                    path: make_relative(&t.src_path, crate_root),
                    required_features: t.required_features.clone(),
                })
                .collect()
        })
        .unwrap_or_default();

    let links = meta_pkg.and_then(|m| m.links.clone());


    let authors = meta_pkg
        .and_then(|m| m.authors.clone())
        .unwrap_or_default();
    let description = meta_pkg
        .and_then(|m| m.description.clone())
        .map(|s| sanitize_metadata(&s));
    let homepage = meta_pkg.and_then(|m| m.homepage.clone());
    let license = meta_pkg.and_then(|m| m.license.clone());
    let repository = meta_pkg.and_then(|m| m.repository.clone());

    Ok(Some(NixCrate {
        crate_name,
        version,
        edition: primary.target.edition.clone(),
        sha256,
        source: Some(source),
        config,
        host,
        test: None,
        test_only: false,
        dev_dependencies: dev_dependencies.into_iter().collect(),
        proc_macro,
        lib_path,
        lib_name,
        lib_crate_types,
        crate_tests,
        links,
        authors,
        description,
        homepage,
        license,
        repository,
    }))
}

// ---------------------------------------------------------------------------
// Core merge logic
// ---------------------------------------------------------------------------

/// Merge cargo unit-graph, metadata, and lockfile into a Nix build plan.
///
/// Project build and test graphs independently. Only package metadata and
/// source identity are shared; test-only settings never participate in builds.
///
/// # Errors
/// Returns contextual errors for malformed or unsupported graph data.
pub fn merge(
    unit_graph: &UnitGraph,
    metadata: &CargoMetadata,
    lock: &CargoLock,
    target: Option<&str>,
    cargo_lock_hash: String,
    test_unit_graph: Option<&UnitGraph>,
    members_filter: Option<&[String]>,
) -> Result<NixBuildPlan> {
    // Index metadata packages by their id
    let meta_by_id: BTreeMap<&str, &MetadataPackage> = metadata
        .packages
        .iter()
        .map(|p| (p.id.as_str(), p))
        .collect();

    let checksums = lock.package.iter().flatten().filter_map(|pkg| {
        Some(((pkg.name.as_str(), pkg.version.as_str(), checksum_source(pkg.source.as_deref()?)),
            pkg.checksum.as_deref()?))
    }).collect();
    let workspace_ids: HashSet<&str> = metadata.workspace_members.iter().map(String::as_str).collect();
    let mut crates = project_graph(unit_graph, metadata, &meta_by_id, &workspace_ids, &checksums)
        .context("invalid build unit graph")?;
    validate_references(&crates)?;

    let roots = unit_graph.roots.iter().map(|&index| {
        let unit = unit_graph.root(index)?;
        if !crates.contains_key(&unit.pkg_id) {
            bail!("unsupported build root {} ({:?} {})", unit.pkg_id, unit.mode, unit.target.name);
        }
        Ok(unit.pkg_id.clone())
    }).collect::<Result<Vec<_>>>()?;

    if let Some(graph) = test_unit_graph {
        let test_crates = project_graph(graph, metadata, &meta_by_id, &workspace_ids, &checksums)
            .context("invalid test unit graph")?;
        validate_references(&test_crates)?;
        for (id, mut test) in test_crates {
            if let Some(build) = crates.get_mut(&id) {
                if build.config != test.config || build.host != test.host {
                    build.test = Some(NixTestConfig { config: test.config, host: test.host });
                }
                build.dev_dependencies = test.dev_dependencies;
            } else {
                test.test_only = true;
                crates.insert(id, test);
            }
        }
    }

    // Workspace members: map name → package ID for members present in the build plan.
    // Only includes members that actually appear in the resolved dependency graph,
    // not all workspace members (some may be excluded by feature/package selection).
    let workspace_members: BTreeMap<String, String> = metadata
        .workspace_members
        .iter()
        .filter_map(|wm_id| {
            crates.get(wm_id).filter(|info| !info.test_only)
                .map(|info| (info.crate_name.clone(), wm_id.clone()))
        })
        .collect();

    let (filtered_roots, filtered_workspace_members) =
        apply_members_filter(roots, workspace_members, members_filter)?;

    Ok(NixBuildPlan {
        version: BUILD_PLAN_VERSION,
        roots: filtered_roots,
        workspace_members: filtered_workspace_members,
        target: target.map(str::to_owned),
        cargo_lock_hash,
        inputs_hash: None, // set by run() after merge
        manifest_hashes: BTreeMap::new(),
        crates,
    })
}

/// Apply workspace member filtering (--members flag).
///
/// When `filter` is `Some`, validates requested names exist and returns only
/// matching members and their roots. When `None`, passes through unchanged.
fn apply_members_filter(
    roots: Vec<String>,
    workspace_members: BTreeMap<String, String>,
    filter: Option<&[String]>,
) -> Result<(Vec<String>, BTreeMap<String, String>)> {
    let Some(filter) = filter else {
        return Ok((roots, workspace_members));
    };

    // Validate all requested names exist
    let valid_names: Vec<&str> = workspace_members.keys().map(String::as_str).collect();
    for name in filter {
        if !workspace_members.contains_key(name) {
            bail!(
                "unknown workspace member '{name}'. Valid members: {}",
                valid_names.join(", ")
            );
        }
    }

    // Filter workspace_members to only requested names
    let requested: HashSet<&str> = filter.iter().map(String::as_str).collect();
    let filtered_wm: BTreeMap<String, String> = workspace_members
        .into_iter()
        .filter(|(name, _)| requested.contains(name.as_str()))
        .collect();

    // Filter roots to only package IDs of selected members
    let member_pkg_ids: HashSet<&str> = filtered_wm.values().map(String::as_str).collect();
    let filtered_roots: Vec<String> = roots
        .into_iter()
        .filter(|r| member_pkg_ids.contains(r.as_str()))
        .collect();

    Ok((filtered_roots, filtered_wm))
}

struct MergeContext<'a> {
    graph: &'a UnitGraph,
    checksums: &'a Checksums<'a>,
    workspace_root: &'a str,
}

fn project_graph(
    graph: &UnitGraph,
    metadata: &CargoMetadata,
    meta_by_id: &BTreeMap<&str, &MetadataPackage>,
    workspace_ids: &HashSet<&str>,
    checksums: &Checksums<'_>,
) -> Result<BTreeMap<String, NixCrate>> {
    let ctx = MergeContext { graph, checksums, workspace_root: &metadata.workspace_root };
    let mut packages = BTreeMap::<&str, PackageUnits<'_>>::new();
    for (unit, roles) in graph.units.iter().zip(graph.roles()?) {
        let units = packages.entry(&unit.pkg_id).or_default();
        for group in [&mut units.runtime, &mut units.host] {
            if !roles[group.role as usize] {
                continue;
            }
            match unit.mode {
                UnitMode::Build if unit.is_artifact() => group.artifacts.push(unit),
                UnitMode::Test if unit.is_artifact() || unit.target.is_integration_test() => {
                    group.harnesses.push(unit);
                }
                _ => {}
            }
        }
    }
    let mut crates = BTreeMap::new();
    for (id, units) in packages {
        if let Some(info) = build_nix_crate(&ctx, id, &units, meta_by_id.get(id).copied(), workspace_ids.contains(id))
            .with_context(|| format!("projecting package {id}"))?
        {
            crates.insert(id.to_owned(), info);
        }
    }
    Ok(crates)
}

struct PackageUnits<'a> {
    runtime: RoleUnits<'a>,
    host: RoleUnits<'a>,
}

impl Default for PackageUnits<'_> {
    fn default() -> Self {
        Self { runtime: RoleUnits::new(Role::Runtime), host: RoleUnits::new(Role::Host) }
    }
}

impl<'a> PackageUnits<'a> {
    fn has_runtime(&self) -> bool {
        !self.runtime.is_empty()
    }

    fn primary(&self) -> &RoleUnits<'a> {
        if self.has_runtime() { &self.runtime } else { &self.host }
    }
}

struct RoleUnits<'a> {
    role: Role,
    artifacts: Vec<&'a Unit>,
    harnesses: Vec<&'a Unit>,
}

impl<'a> RoleUnits<'a> {
    const fn new(role: Role) -> Self {
        Self { role, artifacts: Vec::new(), harnesses: Vec::new() }
    }

    fn is_empty(&self) -> bool {
        self.artifacts.is_empty() && self.harnesses.is_empty()
    }

    fn config(&self, graph: &'a UnitGraph, crate_root: &Path, include_bins: bool) -> Result<NixCrateConfig> {
        let mut config = NixCrateConfig::default();
        let Some(primary) = self.artifacts.first().or_else(|| self.harnesses.first()) else {
            return Ok(config);
        };
        let units = if self.artifacts.is_empty() { &self.harnesses } else { &self.artifacts };
        config.features.clone_from(&primary.features);
        config.features.sort_unstable();
        let mut targets = BTreeMap::new();
        let mut deps = None;
        let mut script: Option<&Unit> = None;
        for &unit in units {
            if !same_features(&config.features, &unit.features) {
                bail!("different features for {:?} targets {} and {}", self.role, primary.target.name, unit.target.name);
            }
            let key = (unit.target.has_lib_like(), unit.target.has_bin(), &unit.target.name);
            if let Some(previous) = targets.insert(key, unit) {
                check_equivalent(self.role, previous, unit)?;
            } else if include_bins && unit.target.has_bin() {
                config.crate_bin.push(NixBinTarget {
                    name: unit.target.name.clone(),
                    path: make_relative(&unit.target.src_path, crate_root),
                });
            }
            if let Some(selected) = compiled_script(graph, unit)? {
                if let Some(previous) = script {
                    check_equivalent(self.role, previous, selected)?;
                }
                script = Some(selected);
            }
            // Harness units are not dependencies of other crates. When there
            // is no Build unit, their edges go on the public test root only.
            if unit.mode == UnitMode::Build {
                // buildRustCrate compiles the lib and bins separately but
                // passes them the same external dependencies. Do not union
                // different edge sets into either configured target.
                let selected = artifact_deps(graph, unit, self.role)?;
                if deps.as_ref().is_some_and(|previous| previous != &selected) {
                    bail!("different dependency edges for {:?} targets {} and {}", self.role, primary.target.name, unit.target.name);
                }
                deps = Some(selected);
            }
        }
        config.dependencies = deps.into_iter().flatten().collect();
        if let Some(script) = script {
            if !same_features(&config.features, &script.features) {
                bail!("build script {} has different features from its artifact", script.target.name);
            }
            let path = make_relative(&script.target.src_path, crate_root);
            config.build = (path != "build.rs").then_some(path);
            config.build_dependencies = artifact_deps(graph, script, Role::Host)?.into_iter().collect();
        }
        Ok(config)
    }
}

fn same_features(sorted: &[String], other: &[String]) -> bool {
    sorted.len() == other.len() && (sorted == other || other.iter().all(|f| sorted.binary_search(f).is_ok()))
}

fn check_equivalent(role: Role, a: &Unit, b: &Unit) -> Result<()> {
    if a.mode != b.mode || a.platform != b.platform || a.target != b.target
        || a.features != b.features || a.dependencies != b.dependencies
    {
        bail!("distinct Cargo units for {role:?} {:?} target {} cannot share one buildRustCrate derivation", a.mode, a.target.name);
    }
    Ok(())
}

fn compiled_script<'a>(graph: &'a UnitGraph, owner: &Unit) -> Result<Option<&'a Unit>> {
    let mut script = None;
    for dep in &owner.dependencies {
        let run = graph.dependency(owner, dep)?;
        if run.mode != UnitMode::RunCustomBuild || run.pkg_id != owner.pkg_id {
            continue;
        }
        for edge in &run.dependencies {
            let unit = graph.dependency(run, edge)?;
            if unit.mode == UnitMode::Build && unit.target.has_custom_build() && unit.pkg_id == run.pkg_id {
                if script.replace(unit).is_some() {
                    bail!("multiple build-script compilation units for {}", owner.target.name);
                }
            }
        }
        if script.is_none() {
            bail!("missing build-script compilation unit for {}", owner.target.name);
        }
    }
    Ok(script)
}

fn artifact_deps(graph: &UnitGraph, unit: &Unit, role: Role) -> Result<BTreeSet<NixDep>> {
    unit.dependencies.iter().filter_map(|dep| match graph.dependency(unit, dep) {
        Err(err) => Some(Err(err)),
        Ok(child) if child.pkg_id == unit.pkg_id || child.mode == UnitMode::RunCustomBuild => None,
        Ok(child) => Some(Ok(NixDep {
            package_id: child.pkg_id.clone(),
            extern_crate_name: dep.extern_crate_name.clone(),
            host: role == Role::Runtime && !child.target.has_proc_macro()
                && child.role(role, unit.platform.is_some()) == Role::Host,
        })),
    }).collect()
}

// ---------------------------------------------------------------------------
// Validation
// ---------------------------------------------------------------------------

/// Validate that every dependency reference resolves to a crate in the plan.
fn validate_references(crates: &BTreeMap<String, NixCrate>) -> Result<()> {
    let mut missing_refs: Vec<(String, String)> = Vec::new();
    for (pkg_id, crate_info) in crates {
        let configs = std::iter::once(&crate_info.config).chain(crate_info.host.as_ref())
            .chain(crate_info.test.iter().flat_map(|test| std::iter::once(&test.config).chain(test.host.as_ref())));
        let all_deps = configs.flat_map(|cfg| cfg.dependencies.iter().chain(&cfg.build_dependencies))
            .chain(&crate_info.dev_dependencies);
        for dep in all_deps {
            if !crates.contains_key(&dep.package_id) {
                missing_refs.push((pkg_id.clone(), dep.package_id.clone()));
            }
        }
    }
    if !missing_refs.is_empty() {
        eprintln!("error: {} dangling dependency references:", missing_refs.len());
        for (from, to) in &missing_refs {
            let from_name = crates
                .get(from)
                .map_or("?", |c| c.crate_name.as_str());
            eprintln!("  {from_name} ({from}) -> {to}");
        }
        bail!(
            "{} dependencies reference crates not in the build plan \
             (likely a missing crate kind — see unit2nix bug tracker)",
            missing_refs.len()
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::metadata::{CargoLock, CargoMetadata, LockPackage, MetadataPackage};
    use crate::output::{NixCrate, NixDep};
    use crate::unit_graph::{CrateKind, Unit, UnitDep, UnitGraph, UnitMode, UnitTarget};
    use std::collections::BTreeMap;
    use std::path::Path;

    // ---------------------------------------------------------------------------
    // Test fixtures / helpers
    // ---------------------------------------------------------------------------

    /// Create a minimal `NixCrate` for tests. Override fields after construction.
    fn make_nix_crate(name: &str, version: &str) -> NixCrate {
        NixCrate {
            crate_name: name.to_string(),
            version: version.to_string(),
            edition: "2021".to_string(),
            ..NixCrate::default()
        }
    }

    fn make_unit(
        pkg_id: &str,
        kind: Vec<CrateKind>,
        mode: UnitMode,
        features: Vec<&str>,
        deps: Vec<(usize, &str)>,
    ) -> Unit {
        make_unit_with_platform(pkg_id, kind, mode, features, deps, None)
    }

    fn make_unit_with_platform(
        pkg_id: &str,
        kind: Vec<CrateKind>,
        mode: UnitMode,
        features: Vec<&str>,
        deps: Vec<(usize, &str)>,
        platform: Option<&str>,
    ) -> Unit {
        Unit {
            pkg_id: pkg_id.to_string(),
            target: UnitTarget {
                kind,
                crate_types: vec!["lib".to_string()],
                name: "test".to_string(),
                src_path: "/path/to/src/lib.rs".to_string(),
                edition: "2021".to_string(),
            },
            mode,
            features: features.iter().map(|s| s.to_string()).collect(),
            dependencies: deps
                .iter()
                .map(|(idx, name)| UnitDep {
                    index: *idx,
                    extern_crate_name: name.to_string(),
                })
                .collect(),
            platform: platform.map(str::to_string),
        }
    }

    fn make_meta_pkg(id: &str, source: Option<&str>, manifest_path: &str) -> MetadataPackage {
        MetadataPackage {
            id: id.to_string(),
            source: source.map(str::to_string),
            manifest_path: manifest_path.to_string(),
            links: None,
            targets: vec![],
            authors: Some(vec!["Test Author <test@example.com>".to_string()]),
            description: Some("A test package".to_string()),
            homepage: None,
            license: Some("MIT".to_string()),
            repository: None,
        }
    }

    fn make_lock_pkg(name: &str, version: &str, checksum: Option<&str>) -> LockPackage {
        LockPackage {
            name: name.to_string(),
            version: version.to_string(),
            source: Some("registry+https://github.com/rust-lang/crates.io-index".into()),
            checksum: checksum.map(str::to_string),
        }
    }

    // ---------------------------------------------------------------------------
    // parse_pkg_id tests (existing)
    // ---------------------------------------------------------------------------

    #[test]
    fn parse_registry_pkg_id() {
        let (name, version) =
            parse_pkg_id("registry+https://github.com/rust-lang/crates.io-index#serde@1.0.200")
                .unwrap();
        assert_eq!(name, "serde");
        assert_eq!(version, "1.0.200");
    }

    #[test]
    fn parse_path_pkg_id() {
        let (name, version) =
            parse_pkg_id("path+file:///home/user/project/crates/aspen-core#0.1.0").unwrap();
        assert_eq!(name, "aspen-core");
        assert_eq!(version, "0.1.0");
    }

    #[test]
    fn parse_git_pkg_id() {
        let (name, version) =
            parse_pkg_id("git+https://github.com/example/repo.git?rev=abc123#my-crate@0.5.0")
                .unwrap();
        assert_eq!(name, "my-crate");
        assert_eq!(version, "0.5.0");
    }

    #[test]
    fn parse_pkg_id_malformed_no_hash() {
        let result = parse_pkg_id("garbage-with-no-hash");
        assert!(result.is_err(), "should error on malformed pkg_id");
    }

    // ---------------------------------------------------------------------------
    // make_relative tests
    // ---------------------------------------------------------------------------

    #[test]
    fn make_relative_strips_prefix() {
        let crate_root = Path::new("/home/user/project/crates/foo");
        let abs_path = "/home/user/project/crates/foo/src/lib.rs";
        let result = make_relative(abs_path, crate_root);
        assert_eq!(result, "src/lib.rs");
    }

    #[test]
    fn make_relative_returns_original_on_mismatch() {
        let crate_root = Path::new("/home/user/project/crates/foo");
        let abs_path = "/other/path/src/lib.rs";
        let result = make_relative(abs_path, crate_root);
        assert_eq!(result, abs_path);
    }

    // ---------------------------------------------------------------------------
    // sanitize_metadata tests
    // ---------------------------------------------------------------------------

    #[test]
    fn sanitize_metadata_replaces_newlines() {
        let input = "Line one\nLine two\r\nLine three";
        let result = sanitize_metadata(input);
        // Note: \r\n becomes two spaces because both \n and \r are replaced
        assert_eq!(result, "Line one Line two  Line three");
        assert!(!result.contains('\n'));
        assert!(!result.contains('\r'));
    }

    #[test]
    fn sanitize_metadata_replaces_quotes() {
        let input = r#"Some "quoted" text"#;
        let result = sanitize_metadata(input);
        assert_eq!(result, "Some 'quoted' text");
        assert!(!result.contains('"'));
    }

    // ---------------------------------------------------------------------------
    // validate_references tests
    // ---------------------------------------------------------------------------

    #[test]
    fn validate_references_passes_when_all_valid() {
        let mut crates = BTreeMap::new();
        let mut pkg_a = make_nix_crate("pkg_a", "0.1.0");
        pkg_a.config.dependencies = vec![NixDep {
            package_id: "pkg_b#0.2.0".to_string(),
            extern_crate_name: "pkg_b".to_string(),
            host: false,
        }];
        crates.insert("pkg_a#0.1.0".to_string(), pkg_a);
        crates.insert("pkg_b#0.2.0".to_string(), make_nix_crate("pkg_b", "0.2.0"));

        let result = validate_references(&crates);
        assert!(result.is_ok());
    }

    #[test]
    fn validate_references_fails_with_dangling_refs() {
        let mut crates = BTreeMap::new();
        let mut pkg_a = make_nix_crate("pkg_a", "0.1.0");
        pkg_a.config.dependencies = vec![NixDep {
            package_id: "missing#0.9.0".to_string(),
            extern_crate_name: "missing".to_string(),
            host: false,
        }];
        crates.insert("pkg_a#0.1.0".to_string(), pkg_a);

        let result = validate_references(&crates);
        assert!(result.is_err());
    }

    #[test]
    fn validate_references_checks_build_dependencies() {
        let mut crates = BTreeMap::new();
        let mut pkg_a = make_nix_crate("pkg_a", "0.1.0");
        pkg_a.config.build_dependencies = vec![NixDep {
            package_id: "missing-build#0.9.0".to_string(),
            extern_crate_name: "missing_build".to_string(),
            host: false,
        }];
        crates.insert("pkg_a#0.1.0".to_string(), pkg_a);

        let err = validate_references(&crates).unwrap_err().to_string();
        assert!(err.contains("reference crates not in the build plan"), "got: {err}");
    }

    #[test]
    fn validate_references_checks_dev_dependencies() {
        let mut crates = BTreeMap::new();
        let mut pkg_a = make_nix_crate("pkg_a", "0.1.0");
        pkg_a.dev_dependencies = vec![NixDep {
            package_id: "missing-dev#0.9.0".to_string(),
            extern_crate_name: "missing_dev".to_string(),
            host: false,
        }];
        crates.insert("pkg_a#0.1.0".to_string(), pkg_a);

        let err = validate_references(&crates).unwrap_err().to_string();
        assert!(err.contains("reference crates not in the build plan"), "got: {err}");
    }

    // ---------------------------------------------------------------------------
    // merge with test graph (end-to-end)
    // ---------------------------------------------------------------------------

    /// Dev-only crates appear in the build plan when a test graph is provided.
    #[test]
    fn merge_with_test_graph_includes_dev_only_crates() {
        let build_graph = UnitGraph {
            units: vec![make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![])],
            roots: vec![0],
        };
        let test_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit(
                    "ws#0.1.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(2, "test_only")],
                ),
                make_unit("test_only#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg("test_only#0.1.0", None, "/workspace/test_only/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws#0.1.0".to_string()],
        };
        let lock = CargoLock { package: None };

        let plan = merge(&build_graph, &metadata, &lock, None, "h".to_string(), Some(&test_graph), None).unwrap();

        assert!(plan.crates.contains_key("test_only#0.1.0"));
        assert_eq!(plan.crates["test_only#0.1.0"].crate_name, "test_only");
        assert!(plan.crates["test_only#0.1.0"].test_only);
    }

    /// Extra test features and an optional proc-macro edge on a shared
    /// library must not leak into its production config.
    #[test]
    fn merge_with_test_graph_isolates_test_features_and_edges() {
        let zc_id = "registry+https://github.com/rust-lang/crates.io-index#zerocopy@0.8.40";
        let zc_derive_id = "registry+https://github.com/rust-lang/crates.io-index#zerocopy-derive@0.8.40";

        let build_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "zerocopy")]),
                make_unit(zc_id, vec![CrateKind::Lib], UnitMode::Build, vec!["simd"], vec![]),
            ],
            roots: vec![0],
        };

        let test_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "zerocopy")]),
                make_unit(
                    zc_id,
                    vec![CrateKind::Lib],
                    UnitMode::Build,
                    vec!["derive", "simd", "zerocopy-derive"],
                    vec![(2, "zerocopy_derive")],
                ),
                make_unit(zc_derive_id, vec![CrateKind::ProcMacro], UnitMode::Build, vec![], vec![]),
                make_unit(
                    "ws#0.1.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(1, "zerocopy"), (4, "half")],
                ),
                make_unit("half#2.0.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "zerocopy")]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg("half#2.0.0", None, "/workspace/half/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws#0.1.0".to_string()],
        };
        let lock = CargoLock { package: None };

        let plan = merge(&build_graph, &metadata, &lock, None, "h".to_string(), Some(&test_graph), None).unwrap();

        let zc = &plan.crates[zc_id];
        assert_eq!(zc.config.features, vec!["simd"]);
        assert!(zc.config.dependencies.is_empty());
        let test = &zc.test.as_ref().unwrap().config;
        assert_eq!(test.features, vec!["derive", "simd", "zerocopy-derive"]);
        assert_eq!(test.dependencies[0].package_id, zc_derive_id);

        // zerocopy-derive and half both in the plan
        assert!(plan.crates.contains_key(zc_derive_id));
        assert!(plan.crates.contains_key("half#2.0.0"));

        // half is classified as a dev-dep of the workspace member
        let ws = &plan.crates["ws#0.1.0"];
        let dev_dep_ids: Vec<&str> = ws.dev_dependencies.iter().map(|d| d.package_id.as_str()).collect();
        assert!(dev_dep_ids.contains(&"half#2.0.0"));
    }

    // ---------------------------------------------------------------------------
    // merge tests (end-to-end)
    // ---------------------------------------------------------------------------

    #[test]
    fn merge_simple_workspace() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("ws_pkg#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec!["default"], vec![(1, "dep")]),
                make_unit("dep#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws_pkg#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg(
                    "dep#0.2.0",
                    Some("registry+https://github.com/rust-lang/crates.io-index"),
                    "/registry/dep/Cargo.toml",
                ),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws_pkg#0.1.0".to_string()],
        };

        let lock = CargoLock {
            package: Some(vec![make_lock_pkg("dep", "0.2.0", Some("def456"))]),
        };

        let plan = merge(&unit_graph, &metadata, &lock, None, "hash123".to_string(), None, None).unwrap();

        assert_eq!(plan.version, BUILD_PLAN_VERSION);
        assert!(serde_json::to_value(&plan).unwrap().get("workspaceRoot").is_none());
        assert_eq!(plan.roots.len(), 1);
        assert_eq!(plan.roots[0], "ws_pkg#0.1.0");
        assert_eq!(plan.cargo_lock_hash, "hash123");

        assert_eq!(plan.crates.len(), 2);
        assert!(plan.crates.contains_key("ws_pkg#0.1.0"));
        assert!(plan.crates.contains_key("dep#0.2.0"));

        let ws_crate = &plan.crates["ws_pkg#0.1.0"];
        assert_eq!(ws_crate.crate_name, "ws_pkg");
        assert_eq!(ws_crate.config.features, vec!["default"]);
        assert_eq!(ws_crate.config.dependencies.len(), 1);
        assert_eq!(ws_crate.config.dependencies[0].package_id, "dep#0.2.0");

        let dep_crate = &plan.crates["dep#0.2.0"];
        assert_eq!(dep_crate.crate_name, "dep");
        assert_eq!(dep_crate.sha256, Some("def456".to_string()));
    }

    #[test]
    fn merge_includes_workspace_members_mapping() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 1],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
                make_meta_pkg("member_b#0.2.0", None, "/workspace/b/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string(), "member_b#0.2.0".to_string()],
        };

        let lock = CargoLock { package: None };

        let plan = merge(&unit_graph, &metadata, &lock, None, "hash".to_string(), None, None).unwrap();

        assert_eq!(plan.workspace_members.len(), 2);
        assert_eq!(plan.workspace_members.get("member_a"), Some(&"member_a#0.1.0".to_string()));
        assert_eq!(plan.workspace_members.get("member_b"), Some(&"member_b#0.2.0".to_string()));
    }

    // ---------------------------------------------------------------------------
    // Workspace filtering tests
    // ---------------------------------------------------------------------------

    #[test]
    fn merge_members_filter_selects_subset() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "dep")]),
                make_unit("dep#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 2],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
                make_meta_pkg("dep#0.3.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/dep/Cargo.toml"),
                make_meta_pkg("member_b#0.2.0", None, "/workspace/b/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string(), "member_b#0.2.0".to_string()],
        };

        let lock = CargoLock { package: None };
        let filter = vec!["member_a".to_string()];

        let plan = merge(&unit_graph, &metadata, &lock, None, "h".to_string(), None, Some(&filter)).unwrap();

        // Only member_a in workspace_members and roots
        assert_eq!(plan.workspace_members.len(), 1);
        assert!(plan.workspace_members.contains_key("member_a"));
        assert!(!plan.workspace_members.contains_key("member_b"));
        assert_eq!(plan.roots.len(), 1);
        assert_eq!(plan.roots[0], "member_a#0.1.0");

        // All crates still present (needed as transitive deps)
        assert_eq!(plan.crates.len(), 3);
    }

    #[test]
    fn merge_target_propagates_to_plan() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("ws_pkg#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws_pkg#0.1.0", None, "/workspace/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws_pkg#0.1.0".to_string()],
        };

        let lock = CargoLock { package: None };

        // With target set
        let plan = merge(
            &unit_graph, &metadata, &lock,
            Some("aarch64-unknown-linux-gnu"),
            "hash".to_string(), None, None,
        ).unwrap();
        assert_eq!(plan.target, Some("aarch64-unknown-linux-gnu".to_string()));

        // Without target
        let plan_no_target = merge(
            &unit_graph, &metadata, &lock,
            None,
            "hash".to_string(), None, None,
        ).unwrap();
        assert_eq!(plan_no_target.target, None);
    }

    #[test]
    fn merge_cross_target_records_host_feature_override() {
        let pkg_id = "dep#0.2.0";
        let unit_graph = UnitGraph {
            units: vec![
                make_unit_with_platform("ws_pkg#0.1.0", vec![CrateKind::Lib], UnitMode::Build,
                    vec![], vec![(1, "dep_host"), (2, "dep")], Some("aarch64-unknown-none")),
                make_unit_with_platform(
                    pkg_id,
                    vec![CrateKind::Lib],
                    UnitMode::Build,
                    vec!["default", "std"],
                    vec![],
                    None,
                ),
                make_unit_with_platform(
                    pkg_id,
                    vec![CrateKind::Lib],
                    UnitMode::Build,
                    vec!["alloc"],
                    vec![],
                    Some("aarch64-unknown-none"),
                ),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws_pkg#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg(pkg_id, Some("registry+https://github.com/rust-lang/crates.io-index"), "/registry/dep/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws_pkg#0.1.0".to_string()],
        };

        let plan = merge(
            &unit_graph,
            &metadata,
            &CargoLock { package: None },
            Some("aarch64-unknown-none"),
            "hash".to_string(),
            None,
            None,
        ).unwrap();

        let dep = &plan.crates[pkg_id];
        assert_eq!(dep.config.features, vec!["alloc"]);
        assert_eq!(dep.host.as_ref().unwrap().features, vec!["default", "std"]);
    }

    #[test]
    fn merge_plan_is_reference_closed_after_members_filter() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "dep")]),
                make_unit("dep#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(2, "leaf")]),
                make_unit("leaf#0.4.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 3],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
                make_meta_pkg("dep#0.3.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/dep/Cargo.toml"),
                make_meta_pkg("leaf#0.4.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/leaf/Cargo.toml"),
                make_meta_pkg("member_b#0.2.0", None, "/workspace/b/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string(), "member_b#0.2.0".to_string()],
        };

        let filter = vec!["member_a".to_string()];
        let plan = merge(
            &unit_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            None,
            Some(&filter),
        ).unwrap();

        validate_references(&plan.crates).unwrap();
        let root_ids: BTreeSet<_> = plan.roots.iter().cloned().collect();
        let member_ids: BTreeSet<_> = plan.workspace_members.values().cloned().collect();
        assert!(root_ids.is_subset(&member_ids), "roots should be selected workspace members");
        assert!(root_ids.iter().all(|id| plan.crates.contains_key(id)), "roots must exist in crate map");
        assert!(plan.crates.contains_key("dep#0.3.0"), "transitive dep should stay in crate map");
        assert!(plan.crates.contains_key("leaf#0.4.0"), "transitive dep closure should stay intact");
    }

    #[test]
    fn merge_test_graph_only_assigns_dev_dependencies_to_workspace_members() {
        let build_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "dep_a")]),
                make_unit("dep_a#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };
        let test_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "dep_a")]),
                make_unit("dep_a#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit(
                    "ws#0.1.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(1, "dep_a"), (3, "dev_only")],
                ),
                make_unit("dev_only#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg("dep_a#0.2.0", None, "/workspace/dep_a/Cargo.toml"),
                make_meta_pkg("dev_only#0.3.0", None, "/workspace/dev_only/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws#0.1.0".to_string()],
        };

        let plan = merge(
            &build_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            Some(&test_graph),
            None,
        ).unwrap();

        assert_eq!(plan.crates["ws#0.1.0"].dev_dependencies.len(), 1);
        assert!(plan.crates["dep_a#0.2.0"].dev_dependencies.is_empty());
        assert!(plan.crates["dev_only#0.3.0"].dev_dependencies.is_empty());
        validate_references(&plan.crates).unwrap();
    }

    #[test]
    fn merge_rejects_malformed_metadata_source_without_fallback() {
        let dep_id = "registry+https://github.com/rust-lang/crates.io-index#dep@0.2.0";
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("ws#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(1, "dep")]),
                make_unit(dep_id, vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg(dep_id, Some("unknown+https://example.invalid/index"), "/registry/dep/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws#0.1.0".to_string()],
        };

        let error = merge(
            &unit_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            None,
            None,
        ).unwrap_err();
        let message = format!("{error:#}");
        assert!(message.contains(dep_id) && message.contains("unknown+https://example.invalid/index"));
    }

    #[test]
    fn merge_build_script_dependencies_stay_separate_from_normal_dependencies() {
        let mut lib_unit = make_unit(
            "ws#0.1.0",
            vec![CrateKind::Lib],
            UnitMode::Build,
            vec![],
            vec![(2, "runtime_dep"), (4, "build_script_build")],
        );
        lib_unit.target.src_path = "/workspace/src/lib.rs".to_string();

        let mut build_script_unit = make_unit(
            "ws#0.1.0",
            vec![CrateKind::CustomBuild],
            UnitMode::Build,
            vec![],
            vec![(3, "build_dep")],
        );
        build_script_unit.target.src_path = "/workspace/build-support/custom-build.rs".to_string();

        let unit_graph = UnitGraph {
            units: vec![
                lib_unit,
                build_script_unit,
                make_unit(
                    "runtime_dep#0.2.0",
                    vec![CrateKind::Lib],
                    UnitMode::Build,
                    vec![],
                    vec![],
                ),
                make_unit(
                    "build_dep#0.3.0",
                    vec![CrateKind::Lib],
                    UnitMode::Build,
                    vec![],
                    vec![],
                ),
                make_unit("ws#0.1.0", vec![CrateKind::CustomBuild], UnitMode::RunCustomBuild, vec![], vec![(1, "build_script_build")]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("ws#0.1.0", None, "/workspace/Cargo.toml"),
                make_meta_pkg("runtime_dep#0.2.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/runtime/Cargo.toml"),
                make_meta_pkg("build_dep#0.3.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/build/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["ws#0.1.0".to_string()],
        };

        let plan = merge(
            &unit_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            None,
            None,
        ).unwrap();

        let ws = &plan.crates["ws#0.1.0"];
        assert_eq!(ws.config.dependencies.len(), 1);
        assert_eq!(ws.config.dependencies[0].package_id, "runtime_dep#0.2.0");
        assert_eq!(ws.config.build_dependencies.len(), 1);
        assert_eq!(ws.config.build_dependencies[0].package_id, "build_dep#0.3.0");
        assert_eq!(ws.config.build.as_deref(), Some("build-support/custom-build.rs"));
        validate_references(&plan.crates).unwrap();
    }

    #[test]
    fn merge_bin_only_workspace_member_keeps_bin_target_metadata() {
        let mut bin_unit = make_unit(
            "bin_only#0.1.0",
            vec![CrateKind::Bin],
            UnitMode::Build,
            vec!["cli"],
            vec![],
        );
        bin_unit.target.name = "bin-only".to_string();
        bin_unit.target.src_path = "/workspace/src/bin/main.rs".to_string();

        let unit_graph = UnitGraph {
            units: vec![bin_unit],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![make_meta_pkg("bin_only#0.1.0", None, "/workspace/Cargo.toml")],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["bin_only#0.1.0".to_string()],
        };

        let plan = merge(
            &unit_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            None,
            None,
        ).unwrap();

        let bin = &plan.crates["bin_only#0.1.0"];
        assert_eq!(bin.config.features, vec!["cli"]);
        assert_eq!(bin.lib_path, None);
        assert_eq!(bin.lib_name, None);
        assert_eq!(bin.config.crate_bin.len(), 1);
        assert_eq!(bin.config.crate_bin[0].name, "bin-only");
        assert_eq!(bin.config.crate_bin[0].path, "src/bin/main.rs");
    }

    #[test]
    fn merge_members_filter_with_test_graph_keeps_selected_member_dev_dependencies() {
        let build_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 1],
        };
        let test_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit(
                    "member_a#0.1.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(4, "dev_a")],
                ),
                make_unit(
                    "member_b#0.2.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(5, "dev_b")],
                ),
                make_unit("dev_a#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("dev_b#0.4.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 1],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
                make_meta_pkg("member_b#0.2.0", None, "/workspace/b/Cargo.toml"),
                make_meta_pkg("dev_a#0.3.0", None, "/workspace/dev_a/Cargo.toml"),
                make_meta_pkg("dev_b#0.4.0", None, "/workspace/dev_b/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string(), "member_b#0.2.0".to_string()],
        };
        let filter = vec!["member_a".to_string()];

        let plan = merge(
            &build_graph,
            &metadata,
            &CargoLock { package: None },
            None,
            "hash".to_string(),
            Some(&test_graph),
            Some(&filter),
        ).unwrap();

        assert_eq!(plan.workspace_members.len(), 1);
        assert_eq!(plan.workspace_members.get("member_a"), Some(&"member_a#0.1.0".to_string()));
        assert_eq!(plan.roots, vec!["member_a#0.1.0".to_string()]);
        assert_eq!(plan.crates["member_a#0.1.0"].dev_dependencies.len(), 1);
        assert_eq!(plan.crates["member_a#0.1.0"].dev_dependencies[0].package_id, "dev_a#0.3.0");
        validate_references(&plan.crates).unwrap();
    }

    #[test]
    fn merge_matrix_preserves_internal_crate_graph_across_filter_and_test_graph_variants() {
        let build_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(2, "shared")]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(2, "shared")]),
                make_unit("shared#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0, 1],
        };
        let test_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(2, "shared")]),
                make_unit("member_b#0.2.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![(2, "shared")]),
                make_unit("shared#0.3.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("dev_a#0.4.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit("dev_b#0.5.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
                make_unit(
                    "member_a#0.1.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(2, "shared"), (3, "dev_a")],
                ),
                make_unit(
                    "member_b#0.2.0",
                    vec![CrateKind::Lib],
                    UnitMode::Test,
                    vec![],
                    vec![(2, "shared"), (4, "dev_b")],
                ),
            ],
            roots: vec![0, 1],
        };
        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
                make_meta_pkg("member_b#0.2.0", None, "/workspace/b/Cargo.toml"),
                make_meta_pkg("shared#0.3.0", Some("registry+https://github.com/rust-lang/crates.io-index"), "/reg/shared/Cargo.toml"),
                make_meta_pkg("dev_a#0.4.0", None, "/workspace/dev_a/Cargo.toml"),
                make_meta_pkg("dev_b#0.5.0", None, "/workspace/dev_b/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string(), "member_b#0.2.0".to_string()],
        };

        for use_test_graph in [false, true] {
            for filter in [None, Some(vec!["member_a".to_string()])] {
                let plan = merge(
                    &build_graph,
                    &metadata,
                    &CargoLock { package: None },
                    None,
                    "hash".to_string(),
                    use_test_graph.then_some(&test_graph),
                    filter.as_deref(),
                ).unwrap();

                validate_references(&plan.crates).unwrap();
                assert!(plan.crates.contains_key("member_a#0.1.0"));
                assert!(plan.crates.contains_key("member_b#0.2.0"));
                assert!(plan.crates.contains_key("shared#0.3.0"));

                if let Some(filter) = &filter {
                    assert_eq!(plan.workspace_members.len(), 1, "filter={filter:?} test_graph={use_test_graph}");
                    assert_eq!(plan.workspace_members.get("member_a"), Some(&"member_a#0.1.0".to_string()));
                    assert_eq!(plan.roots, vec!["member_a#0.1.0".to_string()]);
                } else {
                    assert_eq!(plan.workspace_members.len(), 2, "test_graph={use_test_graph}");
                    assert_eq!(plan.roots.len(), 2, "test_graph={use_test_graph}");
                }

                if use_test_graph {
                    assert_eq!(plan.crates["member_a#0.1.0"].dev_dependencies.len(), 1);
                    assert_eq!(plan.crates["member_b#0.2.0"].dev_dependencies.len(), 1);
                } else {
                    assert!(plan.crates["member_a#0.1.0"].dev_dependencies.is_empty());
                    assert!(plan.crates["member_b#0.2.0"].dev_dependencies.is_empty());
                }
            }
        }
    }

    #[test]
    fn merge_members_filter_invalid_name_errors() {
        let unit_graph = UnitGraph {
            units: vec![
                make_unit("member_a#0.1.0", vec![CrateKind::Lib], UnitMode::Build, vec![], vec![]),
            ],
            roots: vec![0],
        };

        let metadata = CargoMetadata {
            packages: vec![
                make_meta_pkg("member_a#0.1.0", None, "/workspace/a/Cargo.toml"),
            ],
            workspace_root: "/workspace".to_string(),
            workspace_members: vec!["member_a#0.1.0".to_string()],
        };

        let lock = CargoLock { package: None };
        let filter = vec!["nonexistent".to_string()];

        let result = merge(&unit_graph, &metadata, &lock, None, "h".to_string(), None, Some(&filter));

        assert!(result.is_err());
        let msg = result.unwrap_err().to_string();
        assert!(msg.contains("unknown workspace member 'nonexistent'"), "got: {msg}");
        assert!(msg.contains("member_a"), "should list valid members, got: {msg}");
    }

    #[test]
    fn checksums_distinguish_registries_with_the_same_name_and_version() {
        let io = "registry+https://github.com/rust-lang/crates.io-index#dep@1.0.0";
        let private = "sparse+https://example.invalid/index/#dep@1.0.0";
        let graph = UnitGraph {
            units: [io, private].into_iter().map(|id|
                make_unit(id, vec![CrateKind::Lib], UnitMode::Build, vec![], vec![])).collect(),
            roots: vec![0, 1],
        };
        let metadata = CargoMetadata {
            packages: vec![], workspace_root: "/workspace".into(), workspace_members: vec![],
        };
        let lock = CargoLock { package: Some(vec![
            make_lock_pkg("dep", "1.0.0", Some("crates-io-checksum")),
            LockPackage { source: Some("sparse+https://example.invalid/index/".into()),
                ..make_lock_pkg("dep", "1.0.0", Some("private-checksum")) },
        ]) };
        let plan = merge(&graph, &metadata, &lock, None, "hash".into(), None, None).unwrap();
        assert_eq!(plan.crates[io].sha256.as_deref(), Some("crates-io-checksum"));
        assert_eq!(plan.crates[private].sha256.as_deref(), Some("private-checksum"));
    }

    #[test]
    fn malformed_graph_indices_report_graph_and_package_context() {
        let id = "path+file:///workspace/app#0.1.0";
        let mut build = UnitGraph {
            units: vec![make_unit(id, vec![CrateKind::Lib], UnitMode::Build, vec![], vec![])],
            roots: vec![0],
        };
        let metadata = CargoMetadata {
            packages: vec![], workspace_root: "/workspace".into(), workspace_members: vec![id.into()],
        };
        let lock = CargoLock { package: None };
        let test = UnitGraph {
            units: vec![make_unit(id, vec![CrateKind::Test], UnitMode::Test, vec![], vec![(10, "dev")])],
            roots: vec![0],
        };
        let error = merge(&build, &metadata, &lock, None, "hash".into(), Some(&test), None).unwrap_err();
        let message = format!("{error:#}");
        assert!(message.contains("invalid test unit graph") && message.contains("dependency index 10") && message.contains(id));
        build.roots = vec![7];
        let error = merge(&build, &metadata, &lock, None, "hash".into(), None, None).unwrap_err();
        let message = format!("{error:#}");
        assert!(message.contains("invalid build unit graph") && message.contains("root index 7"));
    }
}
