"""Decide which modules of the repository can be installed and tested in CI.

A module is testable when it is installable and every module in its dependency tree exists in the addons
paths (Odoo core, the repository and, when available, Enterprise). The others are skipped with the missing
modules listed, so a module that needs Enterprise does not break CI when there is no Enterprise access.

Usage: python3 odoo_test_plan.py <repo_root> <extra_addons_path>[,<extra_addons_path>...]
Optional: SKIP_MODULES (environment, comma or space separated) lists modules of the repository that are not
installed nor tested on their own (they are still installed when a tested module depends on them).
Optional: ADDON_REPOS_PATHS (environment, comma separated) are the addons paths of the dependency repositories
(odoo-ci.yml input addon_repos). Their modules satisfy dependencies and are installed when a tested module
needs them, but they are never tested; their external_dependencies.python are installed when they are in the
dependency tree of a tested module.
Writes `modules` (comma separated), `addons_path` and `python_deps` (pip names of the
external_dependencies.python of the tested modules, as Odoo.sh installs them) to $GITHUB_OUTPUT and a report
to the step summary.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from odoo_modules import addons_paths, find_modules, read_manifest  # noqa: E402

# Import name -> pip package, for external_dependencies whose names differ.
PIP_NAMES = {
    "dateutil": "python-dateutil", "yaml": "PyYAML", "PIL": "Pillow", "OpenSSL": "pyOpenSSL",
    "Crypto": "pycryptodome", "Cryptodome": "pycryptodomex", "jwt": "PyJWT", "bs4": "beautifulsoup4",
    "docx": "python-docx", "pptx": "python-pptx", "magic": "python-magic", "slugify": "python-slugify",
    "dotenv": "python-dotenv", "ldap": "python-ldap", "usb": "pyusb", "serial": "pyserial",
    "zeep": "zeep", "xlsxwriter": "XlsxWriter", "xlrd": "xlrd", "openpyxl": "openpyxl",
}


def available_modules(paths):
    found = {}
    for path in paths:
        if not os.path.isdir(path):
            continue
        for entry in sorted(os.listdir(path)):
            module_dir = os.path.join(path, entry)
            if os.path.isfile(os.path.join(module_dir, "__manifest__.py")):
                found.setdefault(entry, module_dir)
    return found


def main():
    root = sys.argv[1]
    extra = [path for path in sys.argv[2].split(",") if path]
    dependency_paths = [os.path.abspath(p) for p in os.environ.get("ADDON_REPOS_PATHS", "").split(",") if p]
    repo_modules = find_modules(root)
    repo_paths = addons_paths(repo_modules)
    # Dependency repositories go last: a module of the repository itself always wins over a copy there.
    available = available_modules(extra + repo_paths + dependency_paths)

    manifests = {}

    def manifest(name):
        if name not in manifests:
            try:
                manifests[name] = read_manifest(available[name])
            except (ValueError, SyntaxError, OSError):
                manifests[name] = None
        return manifests[name]

    def missing_dependencies(name, seen):
        if name in seen:
            return set()
        seen.add(name)
        if name not in available:
            return {name}
        data = manifest(name)
        if data is None:
            return {f"{name} (unreadable manifest)"}
        missing = set()
        for dependency in data.get("depends", []) or []:
            missing |= missing_dependencies(dependency, seen)
        return missing

    skip = {name for name in os.environ.get("SKIP_MODULES", "").replace(",", " ").split() if name}
    testable, skipped = [], []
    for name in sorted(repo_modules):
        if name in skip:
            skipped.append((name, "skipped by the caller (skip_modules)"))
            continue
        data = manifest(name)
        if data is None or not data.get("installable", True):
            skipped.append((name, "not installable"))
            continue
        missing = missing_dependencies(name, set())
        if missing:
            skipped.append((name, "missing: " + ", ".join(sorted(missing))))
        else:
            testable.append(name)

    def dependency_tree(name, seen):
        if name not in seen and name in available and manifest(name) is not None:
            seen.add(name)
            for dependency in manifest(name).get("depends", []) or []:
                dependency_tree(dependency, seen)
        return seen

    # Python dependencies of the tested modules and of the dependency-repository modules they pull in
    # (core and Enterprise modules are covered by the image).
    from_dependency_repos = {name for name, path in available.items()
                             if os.path.dirname(os.path.abspath(path)) in dependency_paths}
    python_deps = set()
    needed = set()
    for name in testable:
        needed |= {name} | (dependency_tree(name, set()) & from_dependency_repos)
    for name in sorted(needed):
        for dependency in (manifest(name).get("external_dependencies", {}) or {}).get("python", []) or []:
            python_deps.add(PIP_NAMES.get(dependency, dependency))

    addons_path = ",".join(extra + repo_paths + dependency_paths)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"modules={','.join(testable)}\naddons_path={addons_path}\npython_deps={' '.join(sorted(python_deps))}\n")
    report = [f"### Odoo test plan\n\n{len(testable)} module(s) to install and test, {len(skipped)} skipped.\n"]
    if testable:
        report.append("\n**Tested:** " + ", ".join(f"`{name}`" for name in testable) + "\n")
    if python_deps:
        report.append("\n**Python external dependencies:** " + ", ".join(f"`{dep}`" for dep in sorted(python_deps)) + "\n")
    if skipped:
        report.append("\n| Skipped module | Reason |\n|---|---|\n")
        report.extend(f"| `{name}` | {reason} |\n" for name, reason in skipped)
    text = "".join(report)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)


if __name__ == "__main__":
    main()
