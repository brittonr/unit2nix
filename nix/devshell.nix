# Development shell for unit2nix
{ pkgs, nightlyToolchain }:
pkgs.mkShell {
  buildInputs = with pkgs; [
    (nightlyToolchain.override { extensions = [ "clippy" "rustfmt" ]; })

    # Git dep prefetching
    nix-prefetch-git

    # Benchmarking
    hyperfine

    # Nix tools
    nixfmt
  ];

  shellHook = ''
    echo "unit2nix devshell — Rust ${nightlyToolchain.version} (.#nightlyToolchain)"
    echo "  cargo build           Build unit2nix"
    echo "  cargo test            Run tests"
  '';
}
