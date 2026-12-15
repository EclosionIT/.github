"""Download the dependency repositories (addon_repos) of the Odoo CI and print their addons paths.

Some module repositories depend on modules of another (private) repository of the organization, e.g.
eclo-dispersion-bancos needs eclo_dispersion from EclosionIT/eclo-dispersion. This script fetches those
repositories so their modules are available to the test plan: they are installed when a tested module
depends on them, but their own tests are not run.

Usage: python3 odoo_addon_repos.py <dest_dir> <default_ref>
Environment:
  ADDON_REPOS     comma or space separated "owner/repo[@ref]"; ref defaults to <default_ref> (the series).
  ADDONS_TOKEN    optional token with Contents: read on those repositories (needed for private ones).
  ADDONS_SSH_KEY  optional private key of a read-only deploy key; used only when ADDONS_TOKEN is empty.

Each repository ends up in <dest_dir>/<owner>__<repo>, fetched one of two ways:
- Token or nothing (public repositories): downloaded as a tarball from the GitHub API (the odoo image may
  lack git). The token is only sent to api.github.com in a request header: it is never written to disk nor
  forwarded on the redirect to the download host (that URL is already signed).
- ADDONS_SSH_KEY (and no token): git over SSH, shallow fetch of the ref (branch, tag or commit sha). Needs
  git and ssh (the workflow installs them). The key is written with mode 0600 to a private temporary
  directory, removed when done even on failure, and never printed; GitHub's host keys are pinned below
  (StrictHostKeyChecking=yes). A deploy key reads only the one repository it is added to, so with several
  private dependency repositories use ADDONS_TOKEN (or a GitHub App token) instead.

Prints the addons paths (comma separated) on stdout and a table to the step summary. A malformed entry or
a failed download fails the job: a dependency the caller asked for must not silently vanish (its dependants
would be skipped instead of tested). A repository without modules (yet) is only a warning.

Runs on the Python of the odoo:<version> images (3.9 on 15.0), so no newer syntax.
"""

import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from odoo_modules import addons_paths, find_modules  # noqa: E402

API = "https://api.github.com"
SPEC = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:@([A-Za-z0-9._/-]+))?$")
# GitHub's SSH host keys, as published in https://api.github.com/meta (ssh_keys) and with the fingerprints of
# https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
# (checked 2026-12-15: ED25519 +DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU, ECDSA p2QAMXNIC1TJYWeIOttrVc98/
# R1BUFWu3/LiyKgUfQM, RSA uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s). Update here if GitHub rotates them.
GITHUB_HOST_KEYS = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMj"
    "NuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=",
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6"
    "+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHn"
    "sKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6Xyvxvj"
    "Jwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUC"
    "I0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=",
)
GIT_TIMEOUT = 300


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
            hint = (" (private repository: pass the secret ADDONS_TOKEN with Contents: read on it, or"
                    " ADDONS_SSH_KEY with a deploy key of it)" if not token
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


def _git_error(owner, repo, ref, stderr):
    """RuntimeError for a failed git step, with a hint for the usual causes (no key or ref in the message)."""
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    # git/ssh end with a generic "Please make sure you have the correct access rights..."; the first
    # "ERROR:"/"fatal:" line is the one that says what happened.
    marked = [line for line in lines if line.lower().startswith(("error:", "fatal:"))]
    detail = (marked or lines or ["git failed"])[0]
    text = (stderr or "").lower()
    if "couldn't find remote ref" in text or "not our ref" in text or "unadvertised object" in text:
        hint = "the ref does not exist in the repository"
    elif ("permission denied" in text or "repository not found" in text or "could not read from remote" in text
          or "access denied" in text):
        hint = ("ADDONS_SSH_KEY has no access: add its public key as a read-only deploy key on this repository "
                "(a deploy key reads only one repository; for several use ADDONS_TOKEN)")
    elif "host key verification failed" in text or "remote host identification has changed" in text:
        hint = "GitHub's SSH host key did not match the pinned ones (GITHUB_HOST_KEYS in odoo_addon_repos.py)"
    else:
        hint = "check that ADDONS_SSH_KEY can read this repository and that the ref exists"
    return RuntimeError(f"{owner}/{repo}@{ref}: git over SSH failed: {detail} ({hint})")


def fetch_ssh(owner, repo, ref, key, dest):
    """Shallow-fetch owner/repo at ref (branch, tag or sha) into dest with git over SSH. Returns the commit."""
    os.makedirs(dest)
    secrets_dir = tempfile.mkdtemp(prefix="addon-repos-ssh-")  # mode 0700
    try:
        key_file = os.path.join(secrets_dir, "id")
        descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            # ssh rejects a key without its final newline; secrets often lose it (or gain \r\n).
            handle.write(key.replace("\r\n", "\n").strip() + "\n")
        known_hosts = os.path.join(secrets_dir, "known_hosts")
        with open(known_hosts, "w", encoding="utf-8") as handle:
            handle.write("".join(f"github.com {host_key}\n" for host_key in GITHUB_HOST_KEYS))
        env = dict(os.environ)
        env["GIT_SSH_COMMAND"] = " ".join([
            "ssh", "-i", shlex.quote(key_file), "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UserKnownHostsFile=" + shlex.quote(known_hosts), "-o", "BatchMode=yes",
        ])
        env["GIT_TERMINAL_PROMPT"] = "0"
        steps = (
            ["git", "init", "-q"],
            ["git", "remote", "add", "origin", f"git@github.com:{owner}/{repo}.git"],
            ["git", "-c", "protocol.version=2", "fetch", "-q", "--depth", "1", "--", "origin", ref],
            ["git", "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"],
            ["git", "rev-parse", "FETCH_HEAD"],
        )
        for command in steps:
            try:
                result = subprocess.run(command, cwd=dest, env=env, check=True, capture_output=True, text=True,
                                        timeout=GIT_TIMEOUT)
            except subprocess.CalledProcessError as error:
                raise _git_error(owner, repo, ref, error.stderr) from None
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"{owner}/{repo}@{ref}: git timed out after {GIT_TIMEOUT}s") from None
        commit = result.stdout.strip()
    finally:
        shutil.rmtree(secrets_dir, ignore_errors=True)
    shutil.rmtree(os.path.join(dest, ".git"), ignore_errors=True)
    return commit


def fetch(owner, repo, ref, token, ssh_key, dest):
    """Fetch one repository into dest: tarball with the token (or anonymous), else git over SSH with the key.
    Returns the commit."""
    if not token and ssh_key:
        return fetch_ssh(owner, repo, ref, ssh_key, dest)
    return extract(download(owner, repo, ref, token), dest).rsplit("-", 1)[-1]


def main():
    dest, default_ref = sys.argv[1], sys.argv[2]
    token = os.environ.get("ADDONS_TOKEN", "")
    ssh_key = os.environ.get("ADDONS_SSH_KEY", "")
    try:
        repos = parse(os.environ.get("ADDON_REPOS", ""), default_ref)
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    paths, rows = [], []
    for owner, repo, ref in repos:
        target = os.path.join(os.path.abspath(dest), f"{owner}__{repo}")
        try:
            commit = fetch(owner, repo, ref, token, ssh_key, target)
        except (RuntimeError, OSError, tarfile.TarError) as error:
            print(f"::error::addon_repos: {error}", file=sys.stderr)
            return 1
        modules = find_modules(target)
        if not modules:
            # Not fatal: the modules that need it are skipped and listed as "missing" in the test plan.
            print(f"::warning::addon_repos: {owner}/{repo}@{ref} has no Odoo modules", file=sys.stderr)
        paths.extend(addons_paths(modules))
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
