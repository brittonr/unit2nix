# Experimental, native stock-nixpkgs replay. Keep the producer lazy unless enabled.
{ pkgs, workspaceSrc, members, generatedPlan }:
let
  inherit (pkgs.lib) escapeShellArgs;
  name = "unit2nix-dynamic-workspace";
  system = pkgs.stdenv.hostPlatform.system;
  producer = pkgs.runCommand "${name}.drv" {
    __contentAddressed = true;
    outputHashMode = "text";
    outputHashAlgo = "sha256";
    requiredSystemFeatures = [ "recursive-nix" ];
    nativeBuildInputs = [ pkgs.nixVersions.nix_2_34 pkgs.jq ];
  } ''
    test "$(nix --version)" = 'nix (Nix) 2.34.6'
    test "$(wc -c < ${generatedPlan})" -le 2097152
    jq -e '(.crates | length) <= 256' ${generatedPlan} >/dev/null
    drv=$(timeout 90 nix-instantiate --extra-experimental-features ca-derivations \
      --option allow-import-from-derivation false --option max-call-depth 1000 \
      ${./.}/dynamic-replay.nix ${escapeShellArgs [
        "--argstr" "nixpkgs" "${pkgs.path}"
        "--argstr" "workspace" "${workspaceSrc}"
        "--argstr" "membersJson" (builtins.toJSON members)
        "--argstr" "plan" "${generatedPlan}"
      ]})
    test -f "$drv"
    cp -- "$drv" "$out"
  '';
in
assert system == "x86_64-linux" && pkgs.stdenv.buildPlatform.system == system
  || throw "unit2nix: dynamic mode requires native x86_64-linux";
assert builtins.nixVersion == "2.36.0" && builtins ? outputOf
  || throw "unit2nix: dynamic mode requires Nix 2.36.0 with dynamic-derivations";
{
  allWorkspaceMembers = pkgs.runCommand "${name}-result" { } ''
    ln -s ${builtins.outputOf producer.outPath "out"} "$out"
  '';
}
