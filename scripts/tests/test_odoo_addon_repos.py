"""Unit tests of odoo_addon_repos.py (parsing addon_repos, safe tarball extraction, token vs SSH deploy key)
and of the test plan with dependency repositories (ADDON_REPOS_PATHS)."""

import contextlib
import io
import os
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import odoo_addon_repos  # noqa: E402

PLAN = os.path.join(HERE, "..", "odoo_test_plan.py")


def tarball(entries):
    """GitHub-like tar.gz: {name: content or None for a directory}."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                data = content.encode()
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class ParseTest(unittest.TestCase):
    def test_default_ref_is_the_series_and_explicit_ref_wins(self):
        self.assertEqual(
            odoo_addon_repos.parse("EclosionIT/eclo-dispersion, EclosionIT/other@feat/x", "19.0"),
            [("EclosionIT", "eclo-dispersion", "19.0"), ("EclosionIT", "other", "feat/x")])

    def test_empty_means_no_repositories(self):
        self.assertEqual(odoo_addon_repos.parse("  ", "19.0"), [])

    def test_rejects_malformed_and_duplicated_entries(self):
        for value in ("eclo-dispersion", "a/b/c", "EclosionIT/x@../main", "EclosionIT/..", "o/r@a;rm",
                      "EclosionIT/x eclosionit/X@19.0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                odoo_addon_repos.parse(value, "19.0")


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.tmp.name, "dest")

    def tearDown(self):
        self.tmp.cleanup()

    def test_drops_the_top_directory(self):
        top = odoo_addon_repos.extract(tarball({
            "EclosionIT-eclo-dispersion-abc1234/": None,
            "EclosionIT-eclo-dispersion-abc1234/eclo_dispersion/__manifest__.py": "{}",
        }), self.dest)
        self.assertEqual(top, "EclosionIT-eclo-dispersion-abc1234")
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "eclo_dispersion", "__manifest__.py")))

    def test_refuses_paths_outside_the_destination(self):
        with self.assertRaises(RuntimeError):
            odoo_addon_repos.extract(tarball({"top/": None, "top/../../evil.py": "x"}), self.dest)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.py")))


KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----"
SHA = "0123456789abcdef0123456789abcdef01234567"


class FakeGit:
    """Stands in for subprocess.run: records each git call and what the SSH key looked like during the fetch."""

    def __init__(self, fail_on=None, stderr=""):
        self.calls, self.fail_on, self.stderr = [], fail_on, stderr
        self.key_file = self.key_mode = self.key_text = self.known_hosts = None

    def __call__(self, command, cwd=None, env=None, **kwargs):
        self.calls.append((command, cwd, env))
        verb = next(arg for arg in command[1:] if not arg.startswith("-") and "=" not in arg)
        if verb == "fetch":
            ssh = shlex.split(env["GIT_SSH_COMMAND"])
            self.key_file = ssh[ssh.index("-i") + 1]
            self.key_mode = stat.S_IMODE(os.stat(self.key_file).st_mode)
            with open(self.key_file) as handle:
                self.key_text = handle.read()
            option = next(o for o in ssh if o.startswith("UserKnownHostsFile="))
            with open(option.split("=", 1)[1]) as handle:
                self.known_hosts = handle.read()
        if verb == self.fail_on:
            raise subprocess.CalledProcessError(128, command, "", self.stderr)
        if verb == "init":
            os.makedirs(os.path.join(cwd, ".git"))
        if verb == "checkout":
            os.makedirs(os.path.join(cwd, "eclo_dispersion"))
            with open(os.path.join(cwd, "eclo_dispersion", "__manifest__.py"), "w") as handle:
                handle.write("{}")
        return subprocess.CompletedProcess(command, 0, SHA + "\n" if verb == "rev-parse" else "", "")


class FetchSshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.tmp.name, "EclosionIT__eclo-dispersion")

    def tearDown(self):
        self.tmp.cleanup()

    def fetch(self, git, ref="19.0"):
        with mock.patch.object(odoo_addon_repos.subprocess, "run", git):
            return odoo_addon_repos.fetch_ssh("EclosionIT", "eclo-dispersion", ref, KEY, self.dest)

    def test_shallow_fetch_of_the_ref_with_a_pinned_host_and_only_that_key(self):
        git = FakeGit()
        self.assertEqual(self.fetch(git, ref="v1.2"), SHA)
        commands = [command for command, _, _ in git.calls]
        self.assertIn(["git", "remote", "add", "origin", "git@github.com:EclosionIT/eclo-dispersion.git"], commands)
        fetch = next(c for c in commands if "fetch" in c)
        self.assertEqual(fetch[fetch.index("--depth"):], ["--depth", "1", "--", "origin", "v1.2"])
        self.assertIn("FETCH_HEAD", next(c for c in commands if "checkout" in c))
        self.assertTrue(all(cwd == self.dest for _, cwd, _ in git.calls))
        ssh = git.calls[2][2]["GIT_SSH_COMMAND"]
        for option in ("IdentitiesOnly=yes", "StrictHostKeyChecking=yes", "BatchMode=yes"):
            self.assertIn(option, ssh)
        self.assertEqual(len(git.known_hosts.splitlines()), 3)
        self.assertTrue(all(line.startswith("github.com ") for line in git.known_hosts.splitlines()))

    def test_key_is_private_while_used_and_gone_after_and_git_dir_dropped(self):
        git = FakeGit()
        self.fetch(git)
        self.assertEqual(git.key_mode, 0o600)
        self.assertEqual(git.key_text, KEY + "\n")  # final newline restored, ssh needs it
        self.assertFalse(os.path.exists(os.path.dirname(git.key_file)))
        self.assertFalse(os.path.exists(os.path.join(self.dest, ".git")))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "eclo_dispersion", "__manifest__.py")))

    def test_key_removed_and_hint_given_when_the_deploy_key_has_no_access(self):
        git = FakeGit(fail_on="fetch", stderr="ERROR: Repository not found.\nfatal: Could not read from remote "
                                              "repository.\n\nPlease make sure you have the correct access "
                                              "rights\nand the repository exists.\n")
        with self.assertRaises(RuntimeError) as raised:
            self.fetch(git)
        self.assertIn("Repository not found", str(raised.exception))
        self.assertIn("deploy key", str(raised.exception))
        self.assertNotIn("fake", str(raised.exception))
        self.assertFalse(os.path.exists(os.path.dirname(git.key_file)))

    def test_missing_ref_is_reported_as_such(self):
        git = FakeGit(fail_on="fetch", stderr="fatal: couldn't find remote ref 19.0-x\n")
        with self.assertRaises(RuntimeError) as raised:
            self.fetch(git, ref="19.0-x")
        self.assertIn("EclosionIT/eclo-dispersion@19.0-x", str(raised.exception))
        self.assertIn("ref does not exist", str(raised.exception))


class MainPathSelectionTest(unittest.TestCase):
    """Which way main() fetches: the token wins, the SSH key is used only without it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, token="", ssh_key=""):
        env = {"ADDON_REPOS": "EclosionIT/eclo-dispersion", "ADDONS_TOKEN": token, "ADDONS_SSH_KEY": ssh_key}
        data = tarball({"EclosionIT-eclo-dispersion-abc1234/": None,
                        "EclosionIT-eclo-dispersion-abc1234/eclo_dispersion/__manifest__.py": "{}"})
        git, stdout = FakeGit(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, "argv", ["x", os.path.join(self.tmp.name, "deps"), "19.0"]), \
                mock.patch.object(odoo_addon_repos, "download", return_value=data) as download, \
                mock.patch.object(odoo_addon_repos.subprocess, "run", git), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()) as stderr:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            code = odoo_addon_repos.main()
        return code, download, git, stdout.getvalue(), stderr.getvalue()

    def test_token_uses_the_api_even_with_a_key(self):
        code, download, git, _, summary = self.run_main(token="tok", ssh_key=KEY)
        self.assertEqual(code, 0)
        download.assert_called_once_with("EclosionIT", "eclo-dispersion", "19.0", "tok")
        self.assertEqual(git.calls, [])
        self.assertIn("`abc1234`", summary)

    def test_key_without_token_uses_git_over_ssh(self):
        code, download, git, paths, summary = self.run_main(ssh_key=KEY)
        self.assertEqual(code, 0)
        download.assert_not_called()
        self.assertTrue(git.calls)
        self.assertEqual(paths.strip(), os.path.join(self.tmp.name, "deps", "EclosionIT__eclo-dispersion"))
        self.assertIn(f"`{SHA}`", summary)

    def test_nothing_set_downloads_anonymously(self):
        code, download, git, _, _ = self.run_main()
        self.assertEqual(code, 0)
        download.assert_called_once_with("EclosionIT", "eclo-dispersion", "19.0", "")
        self.assertEqual(git.calls, [])


class PlanWithDependencyReposTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.output = os.path.join(self.tmp.name, "out")

    def tearDown(self):
        self.tmp.cleanup()

    def module(self, where, name, depends=(), python=()):
        path = os.path.join(self.tmp.name, where, name)
        os.makedirs(path)
        with open(os.path.join(path, "__manifest__.py"), "w") as handle:
            handle.write(repr({"name": name, "depends": list(depends),
                               "external_dependencies": {"python": list(python)}}))

    def plan(self, dependency_paths=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GITHUB_STEP_SUMMARY", "SKIP_MODULES", "ADDON_REPOS_PATHS")}
        env["GITHUB_OUTPUT"] = self.output
        if dependency_paths is not None:
            env["ADDON_REPOS_PATHS"] = dependency_paths
        open(self.output, "w").close()
        subprocess.run([sys.executable, PLAN, os.path.join(self.tmp.name, "repo"), ""],
                       check=True, capture_output=True, env=env)
        with open(self.output) as handle:
            return dict(line.split("=", 1) for line in handle.read().splitlines())

    def test_dependant_is_skipped_without_the_dependency_repo(self):
        self.module("repo", "eclo_dispersion_bancos", ["eclo_dispersion"])
        self.assertEqual(self.plan()["modules"], "")

    def test_dependency_repo_enables_the_tests_without_testing_its_modules(self):
        self.module("repo", "eclo_dispersion_bancos", ["eclo_dispersion"])
        self.module("deps", "eclo_dispersion", ["eclo_base"], python=["yaml"])
        self.module("deps", "eclo_base", python=["zeep"])
        self.module("deps", "eclo_unrelated", python=["xlrd"])
        deps = os.path.join(self.tmp.name, "deps")
        plan = self.plan(deps)
        self.assertEqual(plan["modules"], "eclo_dispersion_bancos")
        self.assertTrue(plan["addons_path"].endswith("," + deps))
        # Python deps of the pulled-in dependency modules, not of unrelated ones.
        self.assertEqual(plan["python_deps"], "PyYAML zeep")

    def test_module_of_the_repository_wins_over_a_copy_in_a_dependency_repo(self):
        self.module("repo", "eclo_a")
        self.module("deps", "eclo_a", ["missing_module"])
        self.assertEqual(self.plan(os.path.join(self.tmp.name, "deps"))["modules"], "eclo_a")


if __name__ == "__main__":
    unittest.main()
