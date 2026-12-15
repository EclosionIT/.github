"""Download the dependency repositories (addon_repos) of the Odoo CI and print their addons paths.

Some module repositories depend on modules of another (private) repository of the organization, e.g.
eclo-dispersion-bancos needs eclo_dispersion from EclosionIT/eclo-dispersion. This script fetches those
repositories so their modules are available to the test plan: they are installed when a tested module
depends on them, but their own tests are not run.

Usage: python3 odoo_addon_repos.py <dest_dir> <default_ref>
Environment:
  ADDON_REPOS   comma or space separated "owner/repo[@ref]"; ref defaults to <default_ref> (the series).
  ADDONS_TOKEN  optional token with Contents: read on those repositories (needed for private ones).

Each repository is downloaded as a tarball from the GitHub API (the odoo image may lack git) and extracted
to <dest_dir>/<owner>__<repo>. The token is only sent to api.github.com in a request header: it is never
written to disk nor forwarded on the redirect to the download host (that URL is already signed). Prints the
addons paths (comma separated) on stdout and a table to the step summary. A malformed entry or a failed
download fails the job: a dependency the caller asked for must not silently vanish (its dependants would be
skipped instead of tested). A repository without modules (yet) is only a warning.

Runs on the Python of the odoo:<version> images (3.9 on 15.0), so no newer syntax.
"""

import io
import os
import re
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from odoo_modules import addons_paths, find_modules  # noqa: E402

API = "https://api.github.com"
SPEC = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:@([A-Za-z0-9._/-]+))?$")


def parse(value, default_ref):
    """Return [(owner, repo, ref)] from the ADDON_REPOS text. Raises ValueError on a malformed entry."""
    repos, seen = [], set()
    for entry in value.replace(",", " ").split():
        match = SPEC.match(entry)
        if not match or match.group(2) in (".", "..") or ".." in (match.group(3) or ""):
            raise ValueError(f"addon_repos: {entry!r} is not owner/repo or owner/repo@ref")
        owner, repo, ref = match.group(1), match.group(2), match.group(3) or default_ref
        key = (owner.lower(), repo.lower())
        if key in seen:
            raise ValueError(f"addon_repos: {owner}/{repo} is listed twice")
        seen.add(key)
        repos.append((owner, repo, ref))
    return repos


class _DropAuthOnOtherHost(urllib.request.HTTPRedirectHandler):
    """Follow redirects without the Authorization header when the host changes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


def download(owner, repo, ref, token):
    url = f"{API}/repos/{owner}/{repo}/tarball/{urllib.parse.quote(ref, safe='')}"
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "eclosionit-odoo-ci",
    })
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_DropAuthOnOtherHost)
    try:
        with opener.open(request, timeout=120) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        hint = ""
        if error.code in (401, 403, 404):
            hint = (" (private repository: pass the secret ADDONS_TOKEN with Contents: read on it)" if not token
                    else " (check that ADDONS_TOKEN can read this repository and that the ref exists)")
        raise RuntimeError(f"{owner}/{repo}@{ref}: HTTP {error.code}{hint}") from None


def extract(data, dest):
    """Extract a GitHub tarball into dest, dropping its top directory. Returns that directory name."""
    os.makedirs(dest)
    top = None
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = []
        for member in archive.getmembers():
            parts = member.name.split("/", 1)
            top = top or parts[0]
            if parts[0] != top:
                raise RuntimeError(f"unexpected entry {member.name!r} in the tarball")
            if len(parts) < 2 or not parts[1]:
                continue
            target = os.path.normpath(parts[1])
            if os.path.isabs(target) or target.split(os.sep)[0] == "..":
                raise RuntimeError(f"unsafe path {member.name!r} in the tarball")
            if not (member.isfile() or member.isdir()):
                continue  # symlinks, devices: not needed for Odoo modules
            member.name = target
            members.append(member)
        # Members validated above; the "data" filter (Python 3.12+, backported to some 3.9-3.11) adds a check.
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        archive.extractall(dest, members=members, **kwargs)  # noqa: S202
    return top or ""


def main():
    dest, default_ref = sys.argv[1], sys.argv[2]
    token = os.environ.get("ADDONS_TOKEN", "")
    try:
        repos = parse(os.environ.get("ADDON_REPOS", ""), default_ref)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    paths, rows = [], []
    for owner, repo, ref in repos:
        target = os.path.join(os.path.abspath(dest), f"{owner}__{repo}")
        try:
            top = extract(download(owner, repo, ref, token), target)
        except (RuntimeError, OSError, tarfile.TarError) as error:
            print(f"::error::addon_repos: {error}", file=sys.stderr)
            return 1
        modules = find_modules(target)
        if not modules:
            # Not fatal: the modules that need it are skipped and listed as "missing" in the test plan.
            print(f"::warning::addon_repos: {owner}/{repo}@{ref} has no Odoo modules", file=sys.stderr)
        paths.extend(addons_paths(modules))
        commit = top.rsplit("-", 1)[-1]
        names = ", ".join(f"`{m}`" for m in sorted(modules)) or "none"
        rows.append(f"| `{owner}/{repo}` | `{ref}` | `{commit}` | {names} |\n")
    if rows:
        text = ("### Dependency repositories (addon_repos)\n\nInstalled only when a tested module needs them; "
                "their tests are not run.\n\n| Repository | Ref | Commit | Modules |\n|---|---|---|---|\n"
                + "".join(rows) + "\n")
        print(text, file=sys.stderr)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(text)
    print(",".join(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
