#[test]
fn observes_resolver_contexts() {
    let observed = fixture_build::observe();
    println!("observation: {observed} dev-driver={}", dev_driver::observe());
    assert_eq!(observed, "host=host-optional runtime=dev");
    assert_eq!(dev_driver::observe(), "dev");
    let cwd = std::env::current_dir().unwrap();
    let manifest_dir = std::path::PathBuf::from(std::env::var_os("CARGO_MANIFEST_DIR").unwrap());
    assert_eq!(cwd, manifest_dir);
    assert_eq!(std::fs::read_to_string("test-data.txt").unwrap(), "crate-relative fixture\n");
}
