pub const HOST: &str = observe_macro::observe!();

pub fn observe() -> String {
    format!("host={HOST} runtime={}", configured_helper::observe())
}
