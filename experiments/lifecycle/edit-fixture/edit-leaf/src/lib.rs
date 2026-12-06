/// Expose every enabled feature so a leaked or unified feature is observable.
pub fn features() -> &'static str {
    const NAMES: [&str; 8] = [
        "",
        "alpha",
        "beta",
        "alpha,beta",
        "gamma",
        "alpha,gamma",
        "beta,gamma",
        "alpha,beta,gamma",
    ];
    let mask = cfg!(feature = "alpha") as usize
        | ((cfg!(feature = "beta") as usize) << 1)
        | ((cfg!(feature = "gamma") as usize) << 2);
    NAMES[mask]
}
