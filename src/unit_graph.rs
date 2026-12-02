use anyhow::{bail, Context, Result};
use serde::Deserialize;

/// Deserialized output of `cargo build --unit-graph -Z unstable-options`.
///
/// Contains the full dependency graph of compilation units, including
/// resolved features, target kinds, and build/run-custom-build modes.
#[derive(Debug, Deserialize)]
pub struct UnitGraph {
    pub units: Vec<Unit>,
    pub roots: Vec<usize>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Role {
    Runtime,
    Host,
}

impl UnitGraph {
    pub(crate) fn root(&self, index: usize) -> Result<&Unit> {
        self.units.get(index).with_context(|| {
            format!("root index {index} out of range ({} units)", self.units.len())
        })
    }

    pub(crate) fn dependency(&self, unit: &Unit, dep: &UnitDep) -> Result<&Unit> {
        self.units.get(dep.index).with_context(|| {
            format!(
                "dependency index {} out of range ({} units): {} {:?} target {} -> {}",
                dep.index, self.units.len(), unit.pkg_id, unit.mode, unit.target.name, dep.extern_crate_name,
            )
        })
    }

    /// Each index can be reached in either or both roles. A native graph has
    /// `platform = None` for both, so use the edges that enter host compilation.
    pub(crate) fn roles(&self) -> Result<Vec<[bool; 2]>> {
        let mut roles = vec![[false; 2]; self.units.len()];
        let mut work = Vec::new();
        let explicit_target = self.units.iter().any(|unit| unit.platform.is_some());
        for &index in &self.roots {
            work.push((index, self.root(index)?.role(Role::Runtime, explicit_target)));
        }

        // Cargo emits root closures, but also classify disconnected units in
        // captured/older graphs. Do not let them override root-derived roles.
        for seed in std::iter::once(None).chain((0..self.units.len()).map(Some)) {
            if let Some(index) = seed {
                if roles[index] == [false; 2] {
                    work.push((index, self.root(index)?.role(Role::Runtime, explicit_target)));
                }
            }
            while let Some((index, role)) = work.pop() {
                let unit = self.root(index)?;
                let seen = &mut roles[index][role as usize];
                if std::mem::replace(seen, true) {
                    continue;
                }
                for dep in &unit.dependencies {
                    let child = self.dependency(unit, dep)?;
                    let child_role = child.role(role, unit.platform.is_some());
                    if role == Role::Host && child_role == Role::Runtime {
                        bail!("unsupported host-to-target edge: {} {:?} -> {} {:?}",
                            unit.pkg_id, unit.mode, child.pkg_id, child.mode);
                    }
                    work.push((dep.index, child_role));
                }
            }
        }
        Ok(roles)
    }
}

/// A single compilation unit in the unit graph.
///
/// Each unit represents one invocation of rustc — a specific crate being
/// compiled in a specific mode (build vs run-custom-build) with specific
/// features enabled.
#[derive(Debug, Deserialize)]
pub struct Unit {
    pub pkg_id: String,
    pub target: UnitTarget,
    pub mode: UnitMode,
    pub features: Vec<String>,
    pub dependencies: Vec<UnitDep>,
    /// Compilation platform: `None` = host (build machine),
    /// `Some(triple)` = cross-compilation target.
    ///
    /// In cross builds (`--target`), crates appear on both platforms with
    /// potentially different features. Build scripts and proc-macros run on
    /// host (None), while the main crate graph targets the cross platform.
    #[serde(default)]
    pub platform: Option<String>,
}

impl Unit {
    pub(crate) fn role(&self, parent: Role, parent_has_explicit_target: bool) -> Role {
        if self.target.has_proc_macro()
            || (self.target.has_custom_build() && self.mode == UnitMode::Build)
            || (self.platform.is_none() && parent_has_explicit_target)
        {
            Role::Host
        } else if self.platform.is_some() {
            Role::Runtime
        } else {
            parent
        }
    }

    pub(crate) fn is_artifact(&self) -> bool {
        self.target.has_lib_like() || self.target.has_bin()
    }
}

/// The compilation mode of a unit.
#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum UnitMode {
    /// Normal compilation: produces a library or binary artifact.
    Build,
    /// Executing a build script: runs build.rs and captures its output.
    RunCustomBuild,
    /// Compiling a crate for testing (lib with `#[cfg(test)]`, or test harness).
    /// Only appears in `cargo test --unit-graph`, not `cargo build --unit-graph`.
    Test,
    /// Running a doctest.
    #[serde(alias = "doctest")]
    Doctest,
    /// Forward-compatible catch-all for any future modes Cargo may add.
    #[serde(other)]
    Other,
}

/// The target being compiled (from `[lib]`, `[[bin]]`, etc).
#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct UnitTarget {
    pub kind: Vec<CrateKind>,
    pub crate_types: Vec<String>,
    pub name: String,
    pub src_path: String,
    pub edition: String,
}

/// The kind of a crate target, as reported by Cargo.
#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum CrateKind {
    Lib,
    Rlib,
    Cdylib,
    Dylib,
    Staticlib,
    ProcMacro,
    Bin,
    CustomBuild,
    Test,
    /// Forward-compatible catch-all for any future kinds Cargo may add.
    #[serde(other)]
    Other,
}

impl CrateKind {
    /// True for library-like kinds: lib, rlib, cdylib, dylib, staticlib.
    #[must_use]
    pub const fn is_lib(&self) -> bool {
        matches!(self, Self::Lib | Self::Rlib | Self::Cdylib | Self::Dylib | Self::Staticlib)
    }

    /// True if this is a procedural macro.
    #[must_use]
    pub const fn is_proc_macro(&self) -> bool {
        matches!(self, Self::ProcMacro)
    }

    /// True for library-like or proc-macro kinds (targets that produce a linkable artifact).
    #[must_use]
    pub const fn is_lib_like(&self) -> bool {
        self.is_lib() || self.is_proc_macro()
    }
}

impl UnitTarget {
    /// True if any kind is a library type (lib, rlib, cdylib, dylib, staticlib).
    #[must_use]
    pub fn has_lib(&self) -> bool {
        self.kind.iter().any(CrateKind::is_lib)
    }

    /// True if any kind is proc-macro.
    #[must_use]
    pub fn has_proc_macro(&self) -> bool {
        self.kind.iter().any(CrateKind::is_proc_macro)
    }

    /// True if any kind is library-like or proc-macro.
    #[must_use]
    pub fn has_lib_like(&self) -> bool {
        self.kind.iter().any(CrateKind::is_lib_like)
    }

    /// True if any kind is bin.
    #[must_use]
    pub fn has_bin(&self) -> bool {
        self.kind.iter().any(|k| matches!(k, CrateKind::Bin))
    }

    pub(crate) fn is_integration_test(&self) -> bool {
        self.kind.contains(&CrateKind::Test)
    }

    /// True if any kind is custom-build (build script).
    #[must_use]
    pub fn has_custom_build(&self) -> bool {
        self.kind.iter().any(|k| matches!(k, CrateKind::CustomBuild))
    }
}

/// A dependency edge between two units in the unit graph.
#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct UnitDep {
    pub index: usize,
    pub extern_crate_name: String,
}
