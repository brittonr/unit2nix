//! C FFI interface for calling from the C++ Nix plugin shim.

use std::ffi::{CStr, CString, OsStr};
use std::os::raw::c_char;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::PathBuf;
use std::ptr;

use crate::cargo;
use crate::cli::Cli;
use crate::fingerprint;
use crate::merge;
use crate::output::NixBuildPlan;

/// Cargo binary path baked in at build time from the Nix store.
/// Falls back to "cargo" (from `PATH`) when not set.
const BUILTIN_CARGO_PATH: &str = match option_env!("UNIT2NIX_CARGO_PATH") {
    Some(p) => p,
    None => "cargo",
};

/// Input from the Nix side — the entire attrset serialized as JSON.
#[derive(serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct PluginInput {
    /// Path to Cargo.toml
    manifest_path: String,
    /// Optional target triple
    #[serde(default)]
    target: Option<String>,
    /// Include dev dependencies (runs cargo test --unit-graph)
    #[serde(default)]
    include_dev: bool,
    /// Features to enable (comma-separated)
    #[serde(default)]
    features: Option<String>,
    /// Enable all features
    #[serde(default)]
    all_features: bool,
    /// Disable default features
    #[serde(default)]
    no_default_features: bool,
    /// Build a specific binary
    #[serde(default)]
    bin: Option<String>,
    /// Build a specific package
    #[serde(default)]
    package: Option<String>,
    /// Build only specific workspace members (comma-separated)
    #[serde(default)]
    members: Option<String>,
    /// Resolve all workspace members (passes --workspace to cargo)
    #[serde(default)]
    workspace: bool,
}

/// Resolve a Cargo workspace via unit-graph and return a [`NixBuildPlan`].
fn resolve_impl(input: &PluginInput) -> Result<NixBuildPlan, String> {
    let cargo_bin = Some(OsStr::new(BUILTIN_CARGO_PATH));

    // Construct a Cli struct to pass to cargo functions
    let cli = Cli {
        manifest_path: PathBuf::from(&input.manifest_path),
        features: input.features.clone(),
        bin: input.bin.clone(),
        package: input.package.clone(),
        all_features: input.all_features,
        no_default_features: input.no_default_features,
        target: input.target.clone(),
        output: PathBuf::from("build-plan.json"),
        stdout: false,
        check_overrides: false,
        include_dev: input.include_dev,
        members: input.members.clone(),
        no_check: true,
        json: false,
        force: false,
        workspace: input.workspace,
        no_locked: false,
        build_std: None,
        build_std_features: None,
    };

    let members_filter = cli.members_filter();

    // Run cargo commands
    let unit_graph = cargo::run_unit_graph_with_cargo(&cli, cargo_bin)
        .map_err(|e| format!("cargo build --unit-graph failed: {e}"))?;

    let metadata = cargo::run_cargo_metadata_with_cargo(&cli, cargo_bin)
        .map_err(|e| format!("cargo metadata failed: {e}"))?;

    let (lock, cargo_lock_hash) = cargo::read_cargo_lock(&cli.manifest_path)
        .map_err(|e| format!("failed to read Cargo.lock: {e}"))?;

    // --workspace implies --include-dev
    let include_dev = cli.include_dev || cli.workspace;

    let test_unit_graph = if include_dev {
        Some(
            cargo::run_test_unit_graph_with_cargo(&cli, cargo_bin)
                .map_err(|e| format!("cargo test --unit-graph failed: {e}"))?,
        )
    } else {
        None
    };

    // Merge
    let mut plan = merge::merge(
        &unit_graph,
        &metadata,
        &lock,
        cli.target.as_deref(),
        cargo_lock_hash,
        test_unit_graph.as_ref(),
        members_filter.as_deref(),
    )
    .map_err(|e| format!("merge failed: {e}"))?;
    plan.manifest_hashes = fingerprint::manifest_hashes(&metadata)
        .map_err(|e| format!("failed to hash Cargo manifests: {e}"))?;

    // Skip prefetch — the Nix wrapper handles git sources

    Ok(plan)
}

fn resolve_json(input: &CStr) -> Result<CString, String> {
    let json = input
        .to_str()
        .map_err(|e| format!("Invalid UTF-8 in input: {e}"))?;
    let input = serde_json::from_str(json).map_err(|e| format!("Failed to parse plugin input: {e}"))?;
    let plan = resolve_impl(&input)?;
    let json = serde_json::to_vec(&plan).map_err(|e| format!("Failed to serialize output: {e}"))?;
    CString::new(json).map_err(|_| "internal error: output JSON contained a NUL byte".into())
}

fn complete_resolution(
    out: &mut *mut c_char,
    err_out: &mut *mut c_char,
    resolve: impl FnOnce() -> Result<CString, String>,
) -> i32 {
    let result = catch_unwind(AssertUnwindSafe(|| {
        resolve().map_err(|msg| {
            CString::new(msg)
                .unwrap_or_else(|_| c"internal error: error message contained a NUL byte".to_owned())
        })
    }));

    match result {
        Ok(Ok(json)) => {
            *out = json.into_raw();
            0
        }
        Ok(Err(msg)) => {
            *err_out = msg.into_raw();
            1
        }
        Err(payload) => {
            // A custom panic payload can itself panic in Drop. Do not let a
            // secondary panic unwind across the ABI boundary either.
            if let Err(secondary) = catch_unwind(AssertUnwindSafe(|| drop(payload))) {
                std::mem::forget(secondary);
            }
            *err_out = c"internal error: Rust panicked while resolving Cargo workspace"
                .to_owned()
                .into_raw();
            1
        }
    }
}

/// Resolve a Cargo workspace. Input and output are JSON strings.
///
/// Returns 0 and sets `out` on success, or returns 1 on failure (including
/// caught Rust unwinds). Both non-null output slots are cleared first. On
/// failure `err_out` receives a message if it is non-null and distinct from
/// `out`. The caller owns any returned string and must free it with
/// [`free_string`].
///
/// # Safety
/// A non-null `input_json` must point to a readable NUL-terminated C string.
/// Each non-null output pointer must be aligned and point to writable storage
/// for a `char *`, disjoint from the input. `out` and `err_out` must either
/// be disjoint or point to the same slot (which is rejected).
#[no_mangle]
pub unsafe extern "C" fn resolve_unit_graph(
    input_json: *const c_char,
    out: *mut *mut c_char,
    err_out: *mut *mut c_char,
) -> i32 {
    // Use raw writes so callers can pass uninitialized output slots.
    if !out.is_null() {
        unsafe { out.write(ptr::null_mut()) };
    }
    if !err_out.is_null() {
        unsafe { err_out.write(ptr::null_mut()) };
    }
    if out == err_out || err_out.is_null() {
        return 1;
    }
    if input_json.is_null() || out.is_null() {
        let error = c"resolve_unit_graph received a null input or output pointer";
        unsafe { err_out.write(error.to_owned().into_raw()) };
        return 1;
    }

    // SAFETY: Nulls and aliased output slots were rejected above. The caller
    // guarantees the input string and output slots are otherwise valid.
    unsafe {
        complete_resolution(&mut *out, &mut *err_out, || {
            resolve_json(CStr::from_ptr(input_json))
        })
    }
}

/// Free a string returned by `resolve_unit_graph`.
///
/// # Safety
/// `s` must be null or a pointer returned through an output slot of
/// [`resolve_unit_graph`]. A non-null pointer must not have been freed or its
/// string length changed since it was returned.
#[no_mangle]
pub unsafe extern "C" fn free_string(s: *mut c_char) {
    if !s.is_null() {
        drop(unsafe { CString::from_raw(s) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn take_string(value: *mut c_char) -> String {
        assert!(!value.is_null());
        // SAFETY: Called only on a returned, still-owned Rust C string.
        unsafe {
            let text = CStr::from_ptr(value).to_string_lossy().into_owned();
            free_string(value);
            text
        }
    }

    #[test]
    fn null_pointers_are_rejected_and_available_slots_are_cleared() {
        let input = c"{}";
        let mut slot: c_char = 0;
        let mut out = &mut slot as *mut c_char;
        let mut err = ptr::null_mut();
        assert_eq!(
            unsafe { resolve_unit_graph(ptr::null(), &mut out, &mut err) },
            1
        );
        assert!(out.is_null());
        assert!(take_string(err).contains("null"));

        assert_eq!(
            unsafe { resolve_unit_graph(input.as_ptr(), ptr::null_mut(), &mut err) },
            1
        );
        assert!(take_string(err).contains("null"));

        out = &mut slot;
        assert_eq!(
            unsafe { resolve_unit_graph(input.as_ptr(), &mut out, ptr::null_mut()) },
            1
        );
        assert!(out.is_null());
        unsafe { free_string(ptr::null_mut()) };
    }

    #[test]
    fn invalid_input_returns_an_owned_error() {
        for (input, message) in [
            (c"\xff", "Invalid UTF-8"),
            (c"{}", "Failed to parse plugin input"),
        ] {
            let mut untouched: c_char = 0;
            let mut out = &mut untouched as *mut c_char;
            let mut err = ptr::null_mut();
            assert_eq!(
                unsafe { resolve_unit_graph(input.as_ptr(), &mut out, &mut err) },
                1
            );
            assert!(out.is_null());
            assert!(take_string(err).contains(message));
        }
    }

    #[test]
    fn resolution_transfers_only_the_applicable_string() {
        let mut out = ptr::null_mut();
        let mut err = ptr::null_mut();
        assert_eq!(
            complete_resolution(&mut out, &mut err, || Ok(c"{}".to_owned())),
            0
        );
        assert!(err.is_null());
        assert_eq!(take_string(out), "{}");
        out = ptr::null_mut();

        assert_eq!(
            complete_resolution(&mut out, &mut err, || Err("unexpected\0NUL".into())),
            1
        );
        assert!(out.is_null());
        assert!(take_string(err).contains("contained a NUL byte"));
    }

    #[test]
    fn panic_becomes_an_owned_error() {
        let mut out = ptr::null_mut();
        let mut err = ptr::null_mut();
        assert_eq!(
            complete_resolution(&mut out, &mut err, || panic!("test unwind")),
            1
        );
        assert!(out.is_null());
        assert!(take_string(err).contains("Rust panicked"));
    }
}
