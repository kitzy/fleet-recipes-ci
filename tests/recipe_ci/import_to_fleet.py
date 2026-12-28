#!/usr/bin/env python3
"""Upload a built package to a throwaway Fleet server with FleetImporter.

Saves what Fleet stored (including the default install and uninstall scripts it
fills in) so check_install.py can run exactly what a real host would.
"""

import argparse
import json
import secrets
import sys
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FLEET_URL = "http://127.0.0.1:8080"
FLEET_ID = 0  # Unassigned


def load_fleet_importer():
    """Import the real processor without AutoPkg, which isn't on this runner."""
    stub = types.ModuleType("autopkglib")

    class Processor:
        def __init__(self):
            self.env = {}

        def output(self, msg, verbose_level=1):
            print(f"FleetImporter: {msg}", flush=True)

    class ProcessorError(Exception):
        pass

    stub.Processor = Processor
    stub.ProcessorError = ProcessorError
    sys.modules["autopkglib"] = stub
    sys.path.insert(0, str(REPO / "FleetImporter"))
    from FleetImporter import FleetImporter

    return FleetImporter


def request(path, token=None, payload=None):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(FLEET_URL + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"{}")


def wait_for_fleet(timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{FLEET_URL}/healthz", timeout=5):
                return
        except OSError as e:
            if time.monotonic() > deadline:
                sys.exit(f"Fleet didn't start within {timeout} seconds: {e}")
            time.sleep(2)


def set_up_fleet():
    """Create the first admin and return their API token."""
    password = f"{secrets.token_urlsafe(24)}-1!"
    response = request(
        "/api/v1/setup",
        payload={
            "admin": {
                "admin": True,
                "email": "ci@example.com",
                "name": "CI",
                "password": password,
                "password_confirmation": password,
            },
            "org_info": {"org_name": "Recipe tests"},
            "server_url": FLEET_URL,
        },
    )
    return response["token"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", required=True)
    parser.add_argument("--build", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    build = json.loads((args.build / "inputs.json").read_text(encoding="utf-8"))
    inputs, bundle_id = build["inputs"], build["bundle_id"]

    wait_for_fleet()
    token = set_up_fleet()

    importer = load_fleet_importer()()
    # These two need macOS tools. The build job already found the bundle ID.
    importer._extract_bundle_id_from_pkg = lambda pkg_path: bundle_id
    importer._extract_icon_from_pkg = lambda pkg_path: None
    importer.env = {
        **inputs,
        "pkg_path": str(args.build / inputs["pkg_path"]),
        "RECIPE_DIR": str((REPO / args.recipe).parent),
        "fleet_api_base": FLEET_URL,
        "fleet_api_token": token,
        "fleet_id": FLEET_ID,
        "gitops_mode": False,
        # Off by default in recipes, but users can turn it on, so test it.
        "automatic_update": True,
        # Labels have to exist on the server already, and this one is empty.
        "labels_include_any": [],
        "labels_exclude_any": [],
        "labels_include_all": [],
    }
    importer.main()

    title_id = importer.env.get("fleet_title_id")
    if not title_id:
        sys.exit("FleetImporter finished without adding a software title.")
    title = request(
        f"/api/v1/fleet/software/titles/{title_id}?{importer._fleet_id_param}={FLEET_ID}",
        token,
    )["software_title"]
    package = (title.get("packages") or [title.get("software_package")])[0]
    if not package:
        sys.exit(f"Fleet has no package for title {title_id}.")

    # FleetImporter only warns when it can't create the policy, so check.
    policy = importer._find_existing_policy(
        FLEET_URL,
        token,
        FLEET_ID,
        importer._format_policy_name(inputs["software_title"]),
    )
    if not policy and (bundle_id or inputs.get("auto_update_policy_query")):
        sys.exit("FleetImporter didn't create the auto-update policy.")

    result = {
        "package": inputs["pkg_path"],
        "title": inputs["software_title"],
        "version": inputs["version"],
        "bundle_id": bundle_id,
        "custom_policy": bool(inputs.get("auto_update_policy_query")),
        "policy_query": policy["query"] if policy else "",
        **{
            key: package.get(key) or ""
            for key in (
                "pre_install_query",
                "install_script",
                "post_install_script",
                "uninstall_script",
            )
        },
    }
    for key in ("install_script", "uninstall_script"):
        if not result[key]:
            sys.exit(f"Fleet returned no {key}.")
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        sys.exit(f"Fleet returned {e.code} for {e.url}: {e.read().decode()}")
