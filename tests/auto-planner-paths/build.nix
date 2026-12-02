# Build this expression with --option allow-import-from-derivation false to
# also verify that planOnly returns a derivation without importing its output.
{
  pkgs,
  unit2nix,
  rustToolchain ? null,
}:
let
  plan = import ../../lib/auto.nix {
    inherit pkgs unit2nix rustToolchain;
    src = ./project;
    workspaceDir = "workspace.v1";
    externalSources."../sibling.v1" = ./external;
    planOnly = true;
  };
in
pkgs.runCommand "validate-auto-planner-paths" { nativeBuildInputs = [ pkgs.jq ]; } ''
  jq -e --arg external "${./external}/nested" '
    def crate($name): first(.crates[] | select(.crateName == $name));

    . as $plan
    | (has("workspaceRoot") | not)
    and (crate("linked-dep").source == {type: "local", path: $external})
    and (crate("neighbor-dep").source.path | endswith("/source/sibling.v10"))
    and (crate("planner-app").source == {type: "local", path: "."})
    and (crate("planner-app").description == "Uses ../sibling.v1/nested")
    and ([crate("planner-app").dependencies[].packageId] | length == 2)
    and (all(crate("planner-app").dependencies[].packageId; . as $id | $plan.crates[$id] != null))
  ' "${plan}" >/dev/null
  touch "$out"
''
