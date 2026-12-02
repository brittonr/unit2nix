/// A greeting message.
#[cfg_attr(feature = "serde", derive(serde::Serialize, serde::Deserialize))]
pub struct Greeting {
    pub message: String,
}

impl Greeting {
    pub fn new(name: &str) -> Self {
        Self {
            message: format!("Hello, {name}!"),
        }
    }
}

/// Serialize a greeting to JSON (only available with `serde` feature).
#[cfg(feature = "serde")]
pub fn to_json(greeting: &Greeting) -> String {
    serde_json::to_string(greeting).expect("serialization should not fail")
}

#[cfg(test)]
mod tests {
    use super::*;
    use pretty_assertions::assert_eq;

    #[test]
    fn greeting_works() {
        let g = Greeting::new("world");
        assert_eq!(g.message, "Hello, world!");
    }

    #[test]
    fn fixture_paths_are_relative_to_the_crate() {
        let manifest = std::fs::read_to_string("Cargo.toml").expect("read crate manifest");
        assert!(manifest.contains("name = \"sample-lib\""));
        let manifest_dir = std::env::var_os("CARGO_MANIFEST_DIR").expect("manifest directory");
        assert_eq!(
            std::fs::canonicalize(manifest_dir).unwrap(),
            std::env::current_dir().unwrap(),
        );
    }

    #[cfg(feature = "serde")]
    #[test]
    fn json_roundtrip() {
        let g = Greeting::new("nix");
        let json = to_json(&g);
        let parsed: Greeting = serde_json::from_str(&json).unwrap();
        assert_eq!(parsed.message, "Hello, nix!");
    }
}
