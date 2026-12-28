#!/usr/bin/env python3
"""Install, check and uninstall a package the way Fleet would. Run as root.

This deletes apps and runs uninstall scripts, so it only runs in GitHub Actions.

Several steps follow Fleet's own test for its maintained apps
(cmd/maintained-apps/validate in fleetdm/fleet).
"""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

OSQUERY = "/opt/osquery/lib/osquery.app/Contents/MacOS/osqueryd"
LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
SCRIPT_TIMEOUT = 3600  # Fleet's own limit for install and uninstall scripts


class CheckFailed(Exception):
    pass


def query(sql):
    result = subprocess.run(
        [OSQUERY, "-S", "--json", sql], capture_output=True, text=True, timeout=120
    )
    if result.returncode or not result.stdout.strip():
        raise CheckFailed(f"osquery couldn't run: {sql}\n{result.stderr.strip()}")
    return json.loads(result.stdout)


def run_script(name, body, installer):
    print(f"::group::{name}\n{body}\n--- output ---", flush=True)
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "script.sh"
        script.write_text(body, encoding="utf-8")
        script.chmod(0o700)
        # Like Fleet, use the script's own interpreter if it names one.
        command = [str(script)] if body.startswith("#!") else ["/bin/sh", str(script)]
        result = subprocess.run(
            command,
            cwd=folder,
            env={**os.environ, "INSTALLER_PATH": str(installer)},
            stdout=sys.stdout,
            stderr=subprocess.STDOUT,
            timeout=SCRIPT_TIMEOUT,
        )
    print("::endgroup::", flush=True)
    if result.returncode:
        raise CheckFailed(f"{name} exited with status {result.returncode}")


def find_apps(bundle_id):
    safe_id = bundle_id.replace("'", "''")
    return query(
        "SELECT path, bundle_short_version, bundle_version FROM apps "
        f"WHERE bundle_identifier = '{safe_id}'"
    )


def receipts():
    """Return installer receipts as {package ID: details}."""
    ids = subprocess.run(
        ["pkgutil", "--pkgs"], capture_output=True, text=True, check=True
    ).stdout.split()
    found = {}
    for pkg_id in ids:
        info = subprocess.run(
            ["pkgutil", "--pkg-info-plist", pkg_id], capture_output=True, check=False
        )
        if info.returncode == 0:
            found[pkg_id] = plistlib.loads(info.stdout)
    return found


def installed_files(pkg_id, info):
    listing = subprocess.run(
        ["pkgutil", "--only-files", "--files", pkg_id],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    root = Path(info.get("volume", "/")) / info.get("install-location", "").lstrip("/")
    return [root / name for name in listing]


def apps_on_disk():
    """Return apps in the usual folders, including ones an installer moved there."""
    folders = [Path("/Applications"), Path("/Library/Application Support")]
    return {
        app
        for folder in folders
        for pattern in ("*.app", "*/*.app")
        for app in folder.glob(pattern)
        # Skip helpers inside an app.
        if not any(parent.suffix == ".app" for parent in app.parents)
    }


def register_apps(files, new_apps):
    """Tell LaunchServices about newly installed apps.

    osquery's apps table only lists apps LaunchServices knows, and it doesn't
    always notice new ones right away.
    """
    apps = set(new_apps)
    for file in files:
        # Outermost app only: "A.app/Contents/Helper.app/x" gives "A.app".
        for parent in reversed(file.parents):
            if parent.suffix == ".app":
                apps.add(parent)
                break
    for app in sorted(apps):
        if app.is_dir():
            subprocess.run([LSREGISTER, "-f", str(app)], check=False)


def gatekeeper_problem(path):
    """Return why Gatekeeper would refuse to open an app, or None."""
    result = subprocess.run(
        ["spctl", "--assess", "--type", "execute", "-v", path],
        capture_output=True,
        text=True,
    )
    return result.stderr.strip() if result.returncode else None


def check(folder, passed, warnings):
    fleet = json.loads((folder / "fleet.json").read_text(encoding="utf-8"))
    installer = folder / fleet["package"]
    bundle_id = fleet["bundle_id"]

    # Runners come with browsers and other apps. Start without this one.
    if bundle_id:
        for app in find_apps(bundle_id):
            print(f"Removing preinstalled {app['path']}")
            # A helper inside an app we just removed is already gone.
            shutil.rmtree(app["path"], ignore_errors=True)
    before = receipts()
    apps_before = apps_on_disk()

    if fleet["pre_install_query"]:
        if not query(fleet["pre_install_query"]):
            raise CheckFailed(
                "The pre-install query returned nothing, so Fleet would skip the install"
            )
        passed.append("Pre-install query allows the install")

    run_script("Install script", fleet["install_script"], installer)
    passed.append("Install script ran")
    if fleet["post_install_script"]:
        run_script("Post-install script", fleet["post_install_script"], installer)
        passed.append("Post-install script ran")

    new_receipts = {k: v for k, v in receipts().items() if before.get(k) != v}
    if not new_receipts:
        raise CheckFailed("The install left no package receipt")
    print("Package receipts:")
    for pkg_id, info in new_receipts.items():
        print(f"  {pkg_id} {info.get('pkg-version')}")
    files = [f for k, v in new_receipts.items() for f in installed_files(k, v)]

    new_apps = apps_on_disk() - apps_before
    apps = []
    if bundle_id:
        # The default policy also passes when the app is missing, so check for
        # the app itself first. It can take a moment to show up.
        register_apps(files, new_apps)
        for _ in range(10):
            if apps := find_apps(bundle_id):
                break
            time.sleep(3)
        message = f"osquery can't find {bundle_id} after the install"
        if apps:
            passed.append(
                "Installed "
                + ", ".join(
                    f"{a['path']} ({a['bundle_short_version']}, build {a['bundle_version']})"
                    for a in apps
                )
            )
        elif fleet["custom_policy"] and new_apps:
            # A suite can skip some of its apps, depending on the macOS version.
            warnings.append(message)
            passed.append(f"Installed {', '.join(map(str, sorted(new_apps)))}")
        else:
            raise CheckFailed(message)
        for app in apps:
            if problem := gatekeeper_problem(app["path"]):
                warnings.append(f"Gatekeeper rejects {problem}")

    if fleet["policy_query"]:
        if not query(fleet["policy_query"]):
            raise CheckFailed(
                f"The auto-update policy fails right after installing {fleet['version']}, "
                f"so Fleet would keep reinstalling it. Query: {fleet['policy_query']}"
            )
        # A policy that looks for the wrong thing also passes. Asking for a
        # different version must make it fail.
        other_version = fleet["policy_query"].replace(fleet["version"], "0.0.0.1")
        if query(other_version):
            raise CheckFailed(
                "The auto-update policy passes for any version, so Fleet would "
                f"never update it. Query: {fleet['policy_query']}"
            )
        passed.append("Auto-update policy passes, and notices other versions")
    else:
        warnings.append(
            "No auto-update policy: the package has no app and the recipe sets no query"
        )

    run_script("Uninstall script", fleet["uninstall_script"], installer)
    passed.append("Uninstall script ran")

    if bundle_id and (left := [a["path"] for a in apps if Path(a["path"]).exists()]):
        raise CheckFailed(f"Still there after uninstalling: {', '.join(left)}")
    if left := [str(app) for app in sorted(new_apps) if app.exists()]:
        raise CheckFailed(f"Still there after uninstalling: {', '.join(left)}")
    left = [str(f) for f in files if os.path.lexists(f)]
    if left:
        message = f"{len(left)} file(s) left after uninstalling, such as {', '.join(left[:5])}"
        if not bundle_id:
            # Fleet's default script only removes apps, so a command-line tool
            # needs its own UNINSTALL_SCRIPT.
            raise CheckFailed(message)
        warnings.append(message)
    passed.append("Uninstall removed the software")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("This removes software from the Mac it runs on. Only run it in CI.")
    if os.geteuid() != 0:
        sys.exit("Run this as root, like Fleet does.")

    passed, warnings, error = [], [], None
    try:
        check(Path(sys.argv[1]), passed, warnings)
    except (CheckFailed, subprocess.SubprocessError) as e:
        error = str(e)

    lines = [f"- ✅ {p}" for p in passed] + [f"- ⚠️ {w}" for w in warnings]
    if error:
        lines.append(f"- ❌ {error}")
    print("\n".join(lines))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    sys.exit(1 if error else 0)


if __name__ == "__main__":
    main()
