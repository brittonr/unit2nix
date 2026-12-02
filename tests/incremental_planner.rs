#![cfg(unix)]

use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tempfile::TempDir;

const MANIFEST: &str = "[package]\nname = 'app'\nversion = '0.1.0'\nedition = '2021'\n";
const LOCK: &str = "version = 3\n\n[[package]]\nname = 'app'\nversion = '0.1.0'\n";
const CARGO: &str = r#"
set -eu
case "$1" in
    -vV) cat "$FIXTURE/cargo-version";;
    locate-project) printf '%s\n' "$FIXTURE/workspace/Cargo.toml";;
    build|test)
        echo "$*" >> "$FIXTURE/oracle.log"
        if [ ! -e "$FIXTURE/workspace/Cargo.lock" ]; then
            case " $* " in
                *' --locked '*) exit 1;;
                *) cp "$FIXTURE/initial-lock" "$FIXTURE/workspace/Cargo.lock";;
            esac
        fi
        cat "$FIXTURE/graph.json";;
    metadata) cat "$FIXTURE/metadata.json";;
    *) exit 1;;
esac
"#;

fn put(path: impl AsRef<Path>, contents: impl AsRef<[u8]>) {
    let path = path.as_ref();
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, contents).unwrap();
}

fn script(path: impl AsRef<Path>, body: &str) {
    let path = path.as_ref();
    put(path, format!("#!/bin/sh\n{body}\n"));
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

fn success(output: Output) -> String {
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "command failed: {stderr}");
    stderr.into_owned()
}

fn hit(stderr: &str) {
    assert!(stderr.contains("Build plan is up to date"), "{stderr}");
}

fn generated(stderr: &str) {
    assert!(stderr.contains("Running cargo build --unit-graph"), "{stderr}");
    assert!(!stderr.contains("Build plan is up to date"), "{stderr}");
}

struct Fixture {
    tmp: TempDir,
}

impl Fixture {
    fn new() -> Self {
        let fixture = Self { tmp: tempfile::tempdir().unwrap() };
        put(fixture.path("workspace/Cargo.toml"), MANIFEST);
        put(fixture.path("workspace/Cargo.lock"), LOCK);
        put(fixture.path("initial-lock"), LOCK);
        put(fixture.path("cargo-version"), "cargo 1.99.0-nightly\ncommit-hash: abc\n");
        script(fixture.path("bin/cargo"), CARGO);
        script(fixture.path("bin/rustc"), "echo 'rustc 1.99.0-nightly'");
        fs::create_dir_all(fixture.path("invoke/child")).unwrap();
        fixture.oracle(false);
        fixture
    }

    fn path(&self, path: &str) -> PathBuf {
        self.tmp.path().join(path)
    }

    fn oracle(&self, with_git: bool) {
        let root = self.path("workspace");
        let app = format!("path+file://{}#app@0.1.0", root.display());
        let git_source = "git+https://example.invalid/dep?rev=abc#abcd1234567890";
        let git = "git+https://example.invalid/dep?rev=abc#dep@0.1.0";
        let unit = |id: &str, name: &str, dependencies| json!({
            "pkg_id": id, "target": { "kind": ["lib"], "crate_types": ["lib"], "name": name,
                "src_path": root.join("src/lib.rs"), "edition": "2021" },
            "mode": "build", "features": [], "dependencies": dependencies
        });
        let mut units = vec![unit(&app, "app", if with_git {
            json!([{ "index": 1, "extern_crate_name": "dep" }])
        } else { json!([]) })];
        let mut packages = vec![json!({ "id": app, "manifest_path": root.join("Cargo.toml") })];
        if with_git {
            units.push(unit(git, "dep", json!([])));
            packages.push(json!({
                "id": git, "source": git_source, "manifest_path": self.path("checkout/Cargo.toml")
            }));
        }
        put(self.path("graph.json"), json!({ "units": units, "roots": [0] }).to_string());
        put(self.path("metadata.json"), json!({
            "workspace_root": root, "workspace_members": [app], "packages": packages
        }).to_string());
    }

    fn command(&self) -> Command {
        let mut path = vec![self.path("bin")];
        path.extend(env::split_paths(&env::var_os("PATH").unwrap()));
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_unit2nix"));
        cmd.env_clear()
            .env("PATH", env::join_paths(path).unwrap())
            .env("HOME", self.path("home"))
            .env("CARGO_HOME", self.path("cargo-home"))
            .env("CARGO", self.path("bin/cargo"))
            .env("FIXTURE", self.tmp.path())
            .current_dir(self.path("invoke/child"))
            .arg("--manifest-path").arg(self.path("workspace/Cargo.toml"))
            .arg("--output").arg(self.path("plan.json"))
            .arg("--no-check");
        cmd
    }

    fn run(&self, args: &[&str]) -> String {
        success(self.command().args(args).output().unwrap())
    }

    fn plan(&self) -> Value {
        serde_json::from_slice(&fs::read(self.path("plan.json")).unwrap()).unwrap()
    }

    fn graph_runs(&self) -> usize {
        fs::read_to_string(self.path("oracle.log")).unwrap().lines().count()
    }
}

#[test]
fn selected_planner_identity_and_legacy_fingerprint_invalidate() {
    let fixture = Fixture::new();
    put(fixture.path("plan.json"), json!({"inputsHash": "0".repeat(64)}).to_string());
    generated(&fixture.run(&[]));
    let first = fixture.plan();
    assert_eq!(first["inputsHash"].as_str().unwrap().len(), 64);
    hit(&fixture.run(&[]));
    assert_eq!(fixture.graph_runs(), 1);
    hit(&success(fixture.command().env("UNRELATED_ENV", "new").output().unwrap()));
    assert_eq!(fixture.plan(), first);

    put(fixture.path("cargo-version"), "cargo 1.100.0-nightly\ncommit-hash: def\n");
    generated(&fixture.run(&[]));
    assert_ne!(fixture.plan()["inputsHash"], first["inputsHash"]);
    script(fixture.path("bin/cargo"), &format!("# same version, new executable\n{CARGO}"));
    generated(&fixture.run(&[]));
    script(fixture.path("bin/rustc"), "echo 'rustc 1.100.0-nightly'");
    generated(&fixture.run(&[]));
    hit(&fixture.run(&[]));
    script(fixture.path("bin/other-cargo"), CARGO);
    generated(&success(fixture.command().env("CARGO", fixture.path("bin/other-cargo")).output().unwrap()));
    assert_eq!(fixture.graph_runs(), 5);
}

#[test]
fn invocation_config_toolchain_home_and_env_are_tracked() {
    let fixture = Fixture::new();
    generated(&fixture.run(&[]));
    // Cargo searches from its working directory, not --manifest-path.
    put(fixture.path("workspace/.cargo/config.toml"), "[build]\ntarget = 'unused'\n");
    hit(&fixture.run(&[]));
    put(fixture.path("invoke/.cargo/config.toml"), "[build]\ntarget = 'example-one'\n");
    generated(&fixture.run(&[]));
    put(fixture.path("invoke/.cargo/config"), "[build]\ntarget = 'example-two'\n");
    generated(&fixture.run(&[]));
    put(fixture.path("invoke/.cargo/config.toml"), "intentionally ignored by Cargo");
    hit(&fixture.run(&[]));
    put(fixture.path("cargo-home/config.toml"), "[build]\nrustflags = ['--cfg', 'custom']\n");
    generated(&fixture.run(&[]));
    put(fixture.path("invoke/rust-toolchain.toml"), "[toolchain]\nchannel = 'nightly'\n");
    generated(&fixture.run(&[]));
    put(fixture.path("invoke/rust-toolchain.toml"), "[toolchain]\nchannel = 'nightly-2026-01-01'\n");
    generated(&fixture.run(&[]));
    generated(&success(fixture.command().env("CARGO_BUILD_TARGET", "example-env").output().unwrap()));
    script(fixture.path("bin/config-rustc"), "echo 'rustc 1.99.0-nightly'");
    put(fixture.path("invoke/.cargo/config"), "[build]\nrustc = '../bin/config-rustc'\n");
    generated(&fixture.run(&[]));
    hit(&fixture.run(&[]));
    script(fixture.path("bin/config-rustc"), "echo 'rustc 1.100.0-nightly'");
    generated(&fixture.run(&[]));
    put(fixture.path("invoke/.cargo/config"), "include = 'extra.toml'\n");
    let stderr = fixture.run(&[]);
    generated(&stderr);
    assert!(stderr.contains("Incremental plan check disabled"), "{stderr}");
    assert!(fixture.plan().get("inputsHash").is_none());
    put(fixture.path("invoke/.cargo/config"), "not a valid config");
    let stderr = fixture.run(&[]);
    generated(&stderr);
    assert!(stderr.contains("could not parse Cargo config"), "{stderr}");
}

#[test]
fn no_locked_generates_and_fingerprints_the_new_lockfile() {
    let fixture = Fixture::new();
    generated(&fixture.run(&[]));
    let locked_hash = fixture.plan()["inputsHash"].clone();
    generated(&fixture.run(&["--no-locked"]));
    assert_ne!(fixture.plan()["inputsHash"], locked_hash);
    hit(&fixture.run(&["--no-locked"]));
    fs::remove_file(fixture.path("workspace/Cargo.lock")).unwrap();
    generated(&fixture.run(&["--no-locked"]));
    hit(&fixture.run(&["--no-locked"]));
    let invocations = fs::read_to_string(fixture.path("oracle.log")).unwrap();
    assert!(invocations.lines().next().unwrap().contains(" --locked "));
    assert!(invocations.lines().skip(1).all(|line| !line.contains(" --locked ")));
}

#[test]
fn failed_git_hash_is_retried_and_changed_crate_hashes_invalidate() {
    let fixture = Fixture::new();
    fixture.oracle(true);
    let prefetch = fixture.path("bin/nix-prefetch-git");
    script(&prefetch, "echo tried >> \"$FIXTURE/prefetch.log\"; exit 1");
    generated(&fixture.run(&[]));
    assert!(fixture.plan().get("inputsHash").is_none());
    assert_eq!(git_hash(&fixture.plan()), Value::Null);
    script(&prefetch, r#"echo tried >> "$FIXTURE/prefetch.log"; echo '{"sha256":"prefetched"}'"#);
    generated(&fixture.run(&[]));
    assert_eq!(git_hash(&fixture.plan()), "prefetched");
    hit(&fixture.run(&[]));
    assert_eq!(fs::read_to_string(fixture.path("prefetch.log")).unwrap().lines().count(), 2);

    let key = "https://example.invalid/dep#dep@0.1.0";
    let hashes = fixture.path("workspace/crate-hashes.json");
    for hash in ["supplied", "corrected"] {
        put(&hashes, json!({ (key): hash }).to_string());
        generated(&fixture.run(&[]));
        assert_eq!(git_hash(&fixture.plan()), hash);
        hit(&fixture.run(&[]));
    }
    fs::remove_file(hashes).unwrap();
    generated(&fixture.run(&[]));
    assert_eq!(git_hash(&fixture.plan()), "prefetched");
    put(fixture.path("workspace/git-object-hashes.json"), "{}");
    hit(&fixture.run(&[]));
}

fn git_hash(plan: &Value) -> Value {
    plan["crates"].as_object().unwrap().values().find(|krate| krate["source"]["type"] == "git")
        .unwrap()["source"]["sha256"].clone()
}

fn git(repo: &Path, args: &[&str]) {
    success(Command::new("git").args(args).current_dir(repo)
        .env("GIT_CONFIG_GLOBAL", "/dev/null").env("GIT_CONFIG_SYSTEM", "/dev/null")
        .env("GIT_AUTHOR_DATE", "2020-01-01T00:00:00Z").env("GIT_COMMITTER_DATE", "2020-01-01T00:00:00Z")
        .output().unwrap());
}

#[test]
fn external_dependency_tables_and_transitive_heads_are_tracked() {
    let fixture = Fixture::new();
    put(fixture.path("workspace/Cargo.toml"), "[workspace]\nmembers = ['member']\n\
        [workspace.dependencies]\nfrom_workspace = { path = '../workspace-dep' }\n\
        [patch.crates-io]\nfrom_patch = { path = '../patch-dep' }\n");
    put(fixture.path("workspace/member/Cargo.toml"), format!("{MANIFEST}\n\
        [dependencies]\nfrom_workspace = {{ workspace = true }}\n\
        [target.'cfg(unix)'.dev-dependencies]\nfrom_target = {{ path = '../../target-dep' }}\n\
        [target.'cfg(windows)'.build-dependencies]\nfrom_build = {{ path = '../../build-dep' }}\n"));
    let dependencies = ["workspace-dep", "patch-dep", "target-dep", "build-dep", "transitive-dep"];
    for dep in dependencies {
        let repo = fixture.path(dep);
        let deps = if dep == "workspace-dep" { "\n[dependencies]\ntransitive = { path = '../transitive-dep' }\n" } else { "" };
        put(repo.join("Cargo.toml"), format!("[package]\nname = '{dep}'\nversion = '0.1.0'\n{deps}"));
        git(&repo, &["init", "-q"]);
        git(&repo, &["add", "Cargo.toml"]);
        git(&repo, &["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial"]);
    }
    generated(&fixture.run(&[]));
    hit(&fixture.run(&[]));
    for dep in dependencies {
        git(&fixture.path(dep), &["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "next"]);
        generated(&fixture.run(&[]));
        hit(&fixture.run(&[]));
    }
    assert_eq!(fixture.graph_runs(), 6);
    let repo = fixture.path("workspace-dep");
    git(&repo, &["remote", "add", "origin", "https://example.invalid/path-dep.git"]);
    git(&repo, &["update-ref", "refs/remotes/origin/main", "HEAD"]);
    generated(&fixture.run(&[]));
    hit(&fixture.run(&[]));
    put(repo.join("untracked.txt"), "dirty");
    generated(&fixture.run(&[]));
    hit(&fixture.run(&[]));
}

#[test]
fn real_cargo_ancestor_target_config_matches_force_and_hashes_manifests() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().join("workspace");
    let app = root.join("members/app");
    let dep = root.join("members/wasm-only");
    let manifest = "[workspace]\nresolver = '2'\nmembers = ['members/app', 'members/wasm-only']\n";
    let app_manifest = format!("{MANIFEST}\n[target.'cfg(target_arch = \"wasm32\")'.dependencies]\nwasm-only = {{ path = '../wasm-only' }}\n");
    put(root.join("Cargo.toml"), manifest);
    put(app.join("Cargo.toml"), &app_manifest);
    put(app.join("src/lib.rs"), "");
    put(dep.join("Cargo.toml"), MANIFEST.replace("'app'", "'wasm-only'"));
    put(dep.join("src/lib.rs"), "");
    put(root.join("unrelated/Cargo.toml"), "# not a workspace member or dependency\n");
    let invoke = tmp.path().join("invoke");
    let cwd = invoke.join("child");
    fs::create_dir_all(&cwd).unwrap();
    let cargo = env::var_os("CARGO").unwrap_or_else(|| "cargo".into());
    let setup = |cmd: &mut Command| {
        cmd.current_dir(&cwd).env("CARGO_HOME", tmp.path().join("cargo-home"))
            .env_remove("CARGO_BUILD_TARGET").env_remove("RUSTFLAGS").env_remove("CARGO_ENCODED_RUSTFLAGS")
            .env_remove("RUSTC_WRAPPER").env_remove("CARGO_BUILD_RUSTC_WRAPPER")
            .env_remove("RUSTC_WORKSPACE_WRAPPER").env_remove("CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER");
    };
    let mut lockfile = Command::new(&cargo);
    setup(&mut lockfile);
    success(lockfile.arg("generate-lockfile").arg("--manifest-path").arg(app.join("Cargo.toml")).output().unwrap());
    let saved_lock = fs::read(root.join("Cargo.lock")).unwrap();
    let plan_path = tmp.path().join("build-plan.json");
    let run = |extra: &[&str]| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_unit2nix"));
        setup(&mut command);
        success(command.env("CARGO", &cargo).arg("--manifest-path").arg(app.join("Cargo.toml"))
            .arg("--output").arg(&plan_path).arg("--no-check").args(extra).output().unwrap())
    };
    let plan = || serde_json::from_slice::<Value>(&fs::read(&plan_path).unwrap()).unwrap();
    let includes_wasm = |plan: &Value| plan["crates"].as_object().unwrap().values()
        .any(|krate| krate["crateName"] == "wasm-only");
    generated(&run(&[]));
    assert!(!includes_wasm(&plan()));
    hit(&run(&[]));
    put(invoke.join(".cargo/config.toml"), "[build]\ntarget = 'wasm32-unknown-unknown'\n");
    generated(&run(&[]));
    let updated = plan();
    assert!(includes_wasm(&updated));
    assert_eq!(updated["manifestHashes"]["Cargo.toml"], format!("{:x}", Sha256::digest(manifest)));
    assert_eq!(updated["manifestHashes"]["members/app/Cargo.toml"], format!("{:x}", Sha256::digest(&app_manifest)));
    assert!(updated["manifestHashes"].get("unrelated/Cargo.toml").is_none());
    generated(&run(&["--force"]));
    assert_eq!(plan(), updated);
    assert_eq!(fs::read(root.join("Cargo.lock")).unwrap(), saved_lock);
    hit(&run(&[]));
}
