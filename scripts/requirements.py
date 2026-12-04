"""Write req.txt / req-faces.txt from pyproject.toml (used by the Dockerfile's build stage).

Lets Docker build the dependency wheels from pyproject.toml alone, so changing the code
doesn't recompile them.
"""

import tomllib
from pathlib import Path

project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
Path("req.txt").write_text("\n".join(project["dependencies"]) + "\n")
Path("req-faces.txt").write_text("\n".join(project["optional-dependencies"]["faces"]) + "\n")
