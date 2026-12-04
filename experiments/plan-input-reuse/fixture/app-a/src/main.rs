fn main() {
    let label = if cfg!(feature = "shout") { "SHOUT" } else { "quiet" };
    println!("a/base {} {label}", shared::message());
}
