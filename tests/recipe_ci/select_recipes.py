#!/usr/bin/env python3
"""Choose which recipes test-recipes.yml runs, as a JSON list of paths.

REQUESTED (manual runs) is "all" or recipe paths. Otherwise the recipes come
from the files changed since BASE_SHA.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

SUFFIX = ".fleet.recipe.yaml"

# Run when the processor or this test changes: one app that uses Fleet's default
# scripts, and one command-line tool with its own uninstall script.
SMOKE_TEST = {
    "Caffeine/Caffeine.fleet.recipe.yaml",
    "Fleet/fleetctl.fleet.recipe.yaml",
}


def all_recipes(root):
    return {
        path.relative_to(root).as_posix()
        for path in root.glob(f"*/*{SUFFIX}")
        if path.parent.name != "_templates"
    }


def recipes_for_changes(changed, recipes):
    selected = set()
    for name in changed:
        if name in recipes:
            selected.add(name)
        elif name.startswith(("FleetImporter/", "tests/recipe_ci/")) or (
            name.startswith(".github/workflows/test-recipe")
        ):
            selected |= SMOKE_TEST & recipes
        elif not name.endswith(SUFFIX):
            # An icon or script: test the recipes that sit beside it.
            folder = Path(name).parent.as_posix()
            selected |= {r for r in recipes if Path(r).parent.as_posix() == folder}
    return selected


def main():
    recipes = all_recipes(Path.cwd())
    requested = os.environ.get("REQUESTED", "").split()
    if requested == ["all"]:
        selected = recipes
    elif requested:
        selected = {name.removeprefix("./") for name in requested}
        if unknown := selected - recipes:
            sys.exit(f"Not recipes in this repo: {', '.join(sorted(unknown))}")
    else:
        diff = subprocess.run(
            ["git", "diff", "--name-only", "-z", f"{os.environ['BASE_SHA']}...HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        selected = recipes_for_changes(diff.stdout.split("\0")[:-1], recipes)

    result = json.dumps(sorted(selected))
    print(f"Testing {len(selected)} recipe(s): {result}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as f:
            f.write(f"recipes={result}\n")


if __name__ == "__main__":
    main()
