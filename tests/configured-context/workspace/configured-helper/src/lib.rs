pub fn observe() -> &'static str {
    #[cfg(feature = "host")]
    {
        host_only::observe()
    }
    #[cfg(all(not(feature = "host"), feature = "dev"))]
    {
        "dev"
    }
    #[cfg(not(any(feature = "host", feature = "dev")))]
    {
        "runtime"
    }
}
