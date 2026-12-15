"""Unit tests of odoo_addon_repos.py (parsing addon_repos, safe tarball extraction) and of the test plan
with dependency repositories (ADDON_REPOS_PATHS)."""

import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest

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
