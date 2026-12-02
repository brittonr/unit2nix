include!(concat!(env!("OUT_DIR"), "/observation.rs"));

pub fn observe() -> String {
    format!("host={HOST} runtime={}", configured_helper::observe())
}
