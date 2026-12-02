fn main() {
    let out = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    let host = configured_helper::observe();
    std::fs::write(out.join("observation.rs"), format!("pub const HOST: &str = {host:?};\n"))
        .unwrap();
}
