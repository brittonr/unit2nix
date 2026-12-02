pub fn marker() -> u8 {
    linked_dep::marker() + neighbor_dep::marker()
}
