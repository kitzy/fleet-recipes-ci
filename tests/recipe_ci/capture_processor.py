"""Stand-in for FleetImporter that saves its inputs instead of uploading.

test-recipe.yml copies this over FleetImporter.py after renaming the real one to
RealFleetImporter.py. AutoPkg then resolves the recipe exactly as usual, and the
Linux job replays the saved inputs through the real processor.
"""

import importlib.util
import json
import os
import shutil
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "RealFleetImporter", Path(__file__).with_name("RealFleetImporter.py")
)
_real = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_real)

__all__ = ["FleetImporter"]


class FleetImporter(_real.FleetImporter):
    description = "Saves FleetImporter's inputs for testing."

    def main(self):
        output = Path(os.environ["RECIPE_CI_OUTPUT"])
        pkg_path = Path(self.env["pkg_path"])
        shutil.copy2(pkg_path, output / pkg_path.name)

        inputs = {
            key: self.env[key]
            for key in self.input_variables
            # Server addresses and credentials aren't used, so don't save them.
            if key in self.env and not key.startswith(("aws_", "github_", "fleet_api_"))
        }
        inputs["pkg_path"] = pkg_path.name
        result = {
            "inputs": inputs,
            # Needs macOS tools, so look it up here rather than on Linux.
            "bundle_id": self._extract_bundle_id_from_pkg(pkg_path),
        }
        (output / "inputs.json").write_text(
            json.dumps(result, indent=2, default=str), encoding="utf-8"
        )
        self.output(f"Saved inputs for {pkg_path.name}")
