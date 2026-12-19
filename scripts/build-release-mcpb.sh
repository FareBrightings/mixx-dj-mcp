#!/usr/bin/env bash
set -euo pipefail

version=${1:?Specify the release version}
output_dir=${2:?Specify the output directory}
source_ref=${3:-HEAD}
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
mkdir -p "$output_dir"
output_dir=$(cd "$output_dir" && pwd)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

git archive "$source_ref" src/mixx_dj_mcp mcpb/manifest.json mcpb/run_server.py mcpb/assets/icon.png mcpb/.mcpbignore LICENSE |
    tar -x -C "$stage"
mv "$stage/src" "$stage/LICENSE" "$stage/mcpb/"
git show "$source_ref:pyproject.toml" > "$stage/mcpb/pyproject.toml"
git show "$source_ref:uv.lock" > "$stage/mcpb/uv.lock"
git show "$source_ref:docs/ESSENTIA.md" > "$stage/mcpb/README.md"
python "$PWD/scripts/configure-release-mcpb.py" "$stage/mcpb" "$version"
npx --yes @anthropic-ai/mcpb@2.1.2 pack "$stage/mcpb" "$output_dir/mixx-dj-mcp-v$version.mcpb"
