"""Prepare a staged MCPB manifest from the versioned source metadata."""

import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
version = sys.argv[2]
manifest_path = root / "manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
manifest["version"] = version
manifest["description"] = "Mixxx DJ control, optional Essentia analysis, and automated set planning via MCP"
manifest["icon"] = "assets/icon.png"
manifest["server"]["mcp_config"]["args"] = ["run", "--locked", "--directory", "${PWD}", "run_server.py"]
# The server advertises its actual MCP tools during initialization.
manifest.pop("tools", None)
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
project = root / "pyproject.toml"
project.write_text(
    re.sub(
        r"(?ms)^authors = \[.*?^\]\n",
        'authors = [{name = "Mixx-DJ-MCP contributors"}]\n',
        project.read_text(encoding="utf-8"),
    ),
    encoding="utf-8",
)
