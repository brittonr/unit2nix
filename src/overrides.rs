//! Known -sys crate registry for `--check-overrides`.
//!
//! Built-in coverage and known exceptions are shared with the Nix builder.
//! The nixpkgs entries are advisory: the CLI does not evaluate the caller's package set.

use std::collections::BTreeMap;
use std::sync::LazyLock;

use serde::{Deserialize, Serialize};

use crate::output::NixBuildPlan;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct OverrideRegistry {
    built_ins: BTreeMap<String, String>,
    nixpkgs: BTreeMap<String, String>,
    known_no_override: Vec<String>,
    known_no_override_prefixes: Vec<String>,
}

static REGISTRY: LazyLock<OverrideRegistry> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../lib/crate-overrides.json"))
        .expect("invalid embedded crate-overrides.json")
});

/// Override status for a single crate in the report.
#[derive(Debug, Serialize)]
pub struct CrateOverrideStatus {
    pub name: String,
    pub links: String,
    pub status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// Aggregate override coverage report.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct OverrideReport {
    pub total: usize,
    pub covered: usize,
    pub no_override_needed: usize,
    pub missing: usize,
    pub crates: Vec<CrateOverrideStatus>,
}

impl OverrideRegistry {
    fn is_known_no_override(&self, crate_name: &str, links_value: &str) -> bool {
        self.known_no_override.iter().any(|name| name == crate_name)
            || self
                .known_no_override_prefixes
                .iter()
                .any(|prefix| links_value.starts_with(prefix.as_str()))
    }

    fn note(&self, crate_name: &str) -> Option<&String> {
        self.built_ins
            .get(crate_name)
            .or_else(|| self.nixpkgs.get(crate_name))
    }
}

/// Analyze override coverage for a build plan and return a structured report.
#[must_use]
pub fn check_overrides(plan: &NixBuildPlan) -> OverrideReport {
    let mut with_links: Vec<(&str, &str)> = Vec::new();
    for crate_info in plan.crates.values() {
        if let Some(ref links) = crate_info.links {
            with_links.push((&crate_info.crate_name, links));
        }
    }

    with_links.sort_by_key(|(name, _)| *name);

    let mut covered_count = 0;
    let mut no_override_count = 0;
    let mut missing_count = 0;
    let mut crate_statuses = Vec::with_capacity(with_links.len());

    for &(crate_name, links_value) in &with_links {
        let registry = &*REGISTRY;
        if registry.is_known_no_override(crate_name, links_value) {
            no_override_count += 1;
            crate_statuses.push(CrateOverrideStatus {
                name: crate_name.to_string(),
                links: links_value.to_string(),
                status: "no-override-needed",
                note: Some("Rust-internal".to_string()),
            });
        } else if let Some(note) = registry.note(crate_name) {
            covered_count += 1;
            crate_statuses.push(CrateOverrideStatus {
                name: crate_name.to_string(),
                links: links_value.to_string(),
                status: "covered",
                note: Some(note.clone()),
            });
        } else {
            missing_count += 1;
            crate_statuses.push(CrateOverrideStatus {
                name: crate_name.to_string(),
                links: links_value.to_string(),
                status: "unknown",
                note: None,
            });
        }
    }

    OverrideReport {
        total: with_links.len(),
        covered: covered_count,
        no_override_needed: no_override_count,
        missing: missing_count,
        crates: crate_statuses,
    }
}

/// Print an override report in human-readable or JSON format.
///
/// # Panics
/// Panics if JSON serialization of the report fails (should never happen
/// for this type).
pub fn print_override_report(report: &OverrideReport, json: bool) {
    if json {
        match serde_json::to_string_pretty(report) {
            Ok(s) => println!("{s}"),
            Err(e) => eprintln!("error: failed to serialize override report: {e}"),
        }
        return;
    }

    if report.total == 0 {
        println!("No crates with native link requirements found.");
        println!("This is a pure Rust project — no overrides needed.");
        return;
    }

    println!(
        "Found {} crate(s) with native link requirements:\n",
        report.total
    );

    for cs in &report.crates {
        let icon = match cs.status {
            "covered" | "no-override-needed" => "✓",
            _ => "?",
        };
        let detail = cs
            .note
            .as_deref()
            .map_or(String::new(), |n| format!(" ({n})"));
        let status_label = match cs.status {
            "covered" => "covered",
            "no-override-needed" => "no override needed",
            _ => "may need extraCrateOverrides",
        };
        println!(
            "  {icon} {:30}  links={:20}  {status_label}{detail}",
            cs.name, cs.links
        );
    }

    println!();
    println!(
        "Summary: {} covered, {} no-override-needed, {} may need attention",
        report.covered, report.no_override_needed, report.missing
    );
    if report.missing > 0 {
        println!();
        println!("For missing crates, add overrides via extraCrateOverrides:");
        println!("  buildFromUnitGraph {{");
        println!("    extraCrateOverrides = {{");
        println!("      <crate-name> = attrs: {{");
        println!("        nativeBuildInputs = [ pkgs.pkg-config ];");
        println!("        buildInputs = [ pkgs.<library> ];");
        println!("      }};");
        println!("    }};");
        println!("  }};");
        println!();
        println!("See docs/sys-crate-overrides.md for details.");
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::output::{NixBuildPlan, NixCrate};
    use std::collections::BTreeMap;

    fn make_plan(crates: Vec<(&str, Option<&str>)>) -> NixBuildPlan {
        let mut plan_crates = BTreeMap::new();
        for (name, links) in crates {
            let pkg_id = format!("registry+https://github.com/rust-lang/crates.io-index#{name}@1.0.0");
            plan_crates.insert(
                pkg_id,
                NixCrate {
                    crate_name: name.to_string(),
                    version: "1.0.0".to_string(),
                    links: links.map(str::to_owned),
                    ..NixCrate::default()
                },
            );
        }
        NixBuildPlan {
            version: 1,
            roots: vec![],
            workspace_members: BTreeMap::new(),
            target: None,
            cargo_lock_hash: String::new(),
            inputs_hash: None,
            manifest_hashes: BTreeMap::new(),
            crates: plan_crates,
        }
    }

    #[test]
    fn report_covered_and_unknown() {
        let plan = make_plan(vec![
            ("ring", Some("ring_core_0_17_14_")),
            ("my-custom-sys", Some("my_custom")),
            ("serde", None),
        ]);
        let report = check_overrides(&plan);
        assert_eq!(report.total, 2, "only crates with links");
        assert_eq!(report.no_override_needed, 1, "ring_core_ prefix is known-no-override");
        assert_eq!(report.missing, 1, "my-custom-sys is unknown");
        assert_eq!(report.covered, 0);
    }

    #[test]
    fn report_uses_shared_override_registry() {
        let plan = make_plan(vec![
            ("wasm-bindgen-shared", Some("wasm_bindgen")),
            ("liblzma-sys", Some("lzma")),
            ("clang-sys", Some("clang")),
        ]);
        let report = check_overrides(&plan);
        assert_eq!(report.total, 3);
        assert_eq!(report.covered, 2);
        assert_eq!(report.no_override_needed, 1);
        assert_eq!(report.missing, 0);
        let statuses: Vec<_> = report
            .crates
            .iter()
            .map(|entry| (entry.name.as_str(), entry.status))
            .collect();
        assert_eq!(
            statuses,
            [
                ("clang-sys", "covered"),
                ("liblzma-sys", "covered"),
                ("wasm-bindgen-shared", "no-override-needed"),
            ]
        );
    }

    #[test]
    fn report_pure_rust() {
        let plan = make_plan(vec![
            ("serde", None),
            ("tokio", None),
        ]);
        let report = check_overrides(&plan);
        assert_eq!(report.total, 0);
        assert_eq!(report.missing, 0);
        assert!(report.crates.is_empty());
    }

    #[test]
    fn report_json_roundtrip() {
        let plan = make_plan(vec![
            ("ring", Some("ring_core_0_17_14_")),
            ("libz-sys", Some("z")),
        ]);
        let report = check_overrides(&plan);
        let json = serde_json::to_string(&report).expect("serialize");
        let parsed: serde_json::Value = serde_json::from_str(&json).expect("parse");
        assert_eq!(parsed["total"], 2);
        assert!(parsed["crates"].is_array());
        assert_eq!(parsed["crates"].as_array().unwrap().len(), 2);
    }
}
