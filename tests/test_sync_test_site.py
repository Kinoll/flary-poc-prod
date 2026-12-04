"""Tests of scripts/sync-test-site: local repositories only, never GitHub.

    python3 -m unittest tests/test_sync_test_site.py -v     (or: make test-sync)

Each test builds a "prod" repository and a bare "test" repository in a
temporary directory and puts them into the script's PROFILES as profile "t";
the real profiles stay GitHub URLs only. HOME points at an empty directory
in the temporary one (the bundle of a dropped master goes there).
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_loader = importlib.machinery.SourceFileLoader("sync_test_site",
                                               os.path.join(ROOT, "scripts", "sync-test-site"))
_spec = importlib.util.spec_from_loader("sync_test_site", _loader)
sts = importlib.util.module_from_spec(_spec)
_loader.exec_module(sts)

IDENTITY = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def g(*args, cwd=None):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **IDENTITY}
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=env)
    if p.returncode:
        raise AssertionError(f"git {args}: {p.stderr.decode()}")
    return p.stdout.decode().strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sync-test-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self.write_gitconfig("")
        env = mock.patch.dict(os.environ, {"HOME": self.home, "XDG_CONFIG_HOME": self.home})
        env.start()
        self.addCleanup(env.stop)
        self.prod = os.path.join(self.dir, "prod")
        self.test = os.path.join(self.dir, "test.git")
        g("init", "-q", "-b", "master", self.prod)
        self.commit(self.prod, {"layouts/a.html": "a\n", "content-test/artykuly/x.md": "x\n",
                                "content/artykuly/p.md": "p\n"}, "Start")
        g("init", "-q", "--bare", self.test)
        g("fetch", "-q", self.prod, "master:master", cwd=self.test)
        self.patch_attr("PROFILES", {"t": {"source": self.prod, "target": self.test,
                                           "repo": None}})

    def write_gitconfig(self, text):
        with open(os.path.join(self.home, ".gitconfig"), "w") as f:
            f.write("[user]\n\tname = T\n\temail = t@example.invalid\n" + text)

    def patch_attr(self, name, value):
        p = mock.patch.object(sts, name, value)
        p.start()
        self.addCleanup(p.stop)

    def commit(self, repo, files, message):
        for path, text in files.items():
            full = os.path.join(repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)
        g("add", "-A", cwd=repo)
        g("commit", "-q", "-m", message, cwd=repo)
        return g("rev-parse", "HEAD", cwd=repo)

    def site_commit(self, files, message="Edit on the test site", prepare=None):
        """A commit on the test site's master (as the test CMS would make)."""
        clone = os.path.join(self.dir, "clone")
        shutil.rmtree(clone, ignore_errors=True)
        g("clone", "-q", self.test, clone)
        if prepare:
            prepare(clone)
        sha = self.commit(clone, files, message)
        g("fetch", "-q", "--update-head-ok", clone, "master:master", cwd=self.test)
        return sha

    def tip(self, repo=None, ref="master"):
        return g("rev-parse", ref, cwd=repo or self.test)

    def run_script(self, *args):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--profile", "t", *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sts.main(argv)
        self.assertNotIn("Traceback", err.getvalue())
        return code, out.getvalue(), err.getvalue()


class Sync(Base):
    def test_up_to_date(self):
        code, out, err = self.run_script("--push")
        self.assertEqual(code, 0, err)
        self.assertIn("Up to date", out)

    def test_dry_run_by_default_then_push(self):
        new = self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        old = self.tip()
        code, out, err = self.run_script()
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run", out)
        self.assertEqual(self.tip(), old)
        code, out, err = self.run_script("--push")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.tip(), new)
        self.assertEqual(os.listdir(self.home), [".gitconfig"])  # a fast-forward: no bundle

    def test_a_branch_or_a_full_sha(self):
        g("switch", "-q", "-c", "feature/x", cwd=self.prod)
        feature = self.commit(self.prod, {"layouts/b.html": "b\n"}, "Feature")
        code, out, err = self.run_script("--ref", "refs/heads/feature/x", "--push")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.tip(), feature)
        g("switch", "-q", "master", cwd=self.prod)
        master = self.tip(self.prod)
        code, out, err = self.run_script("--ref", master, "--push")  # feature is not in master
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        g("switch", "-q", "-c", "pr", cwd=self.prod)
        hidden = self.commit(self.prod, {"layouts/c.html": "c\n"}, "PR head")
        g("switch", "-q", "master", cwd=self.prod)
        g("update-ref", "refs/pull/1/head", hidden, cwd=self.prod)
        g("branch", "-q", "-D", "pr", cwd=self.prod)
        g("tag", "v1", master, cwd=self.prod)
        for ref in ("master", "refs/tags/v1", "v1", "refs/pull/1/head", master[:12], hidden, "-x"):
            with self.subTest(ref):
                code, out, err = self.run_script(f"--ref={ref}", "--push")
                self.assertEqual(code, sts.EXIT_USAGE, out + err)
        self.assertEqual(self.tip(), feature)


class ForeignCommits(Base):
    def test_test_content_is_refused_with_pr_commands_that_work(self):
        # Diff and apply settings that would break a naive command.
        self.write_gitconfig("[diff]\n\tnoprefix = true\n\trelative = true\n"
                             "[apply]\n\twhitespace = fix\n")
        foreign = self.site_commit({"content-test/artykuly/y.md": "y  \n"})
        self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        self.assertIn("Edit on the test site", err)
        self.assertEqual(self.tip(), foreign)
        # Run the printed commands (except gh) in a clone of prod.
        clone = os.path.join(self.dir, "prclone")
        g("clone", "-q", self.prod, clone)
        commands = [line for line in err.splitlines() if line.startswith("git ")]
        self.assertTrue(any("git apply --index" in c for c in commands), err)
        for command in commands:
            res = subprocess.run(command, shell=True, cwd=clone, capture_output=True,
                                 env={k: v for k, v in os.environ.items()
                                      if not k.startswith("GIT_")})
            self.assertEqual(res.returncode, 0, f"{command}: {res.stderr.decode()}")
        branch = [b for b in g("branch", "--format=%(refname:short)", cwd=self.prod).split()
                  if b.startswith("test-content-")][0]
        # Same blob (same bytes, trailing spaces kept despite apply.whitespace=fix).
        self.assertEqual(g("rev-parse", f"{branch}:content-test/artykuly/y.md", cwd=self.prod),
                         g("rev-parse", f"{foreign}:content-test/artykuly/y.md", cwd=self.test))
        changed = g("diff", "--name-only", f"master..{branch}", cwd=self.prod).split()
        self.assertEqual(changed, ["content-test/artykuly/y.md"])

    def test_a_mode_change_in_test_content_is_test_content(self):
        def chmod(clone):
            os.chmod(os.path.join(clone, "content-test/artykuly/x.md"), 0o755)
        self.site_commit({}, prepare=chmod)
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        self.assertIn("git apply --index", err)

    def test_absorbed_test_content_goes_on(self):
        self.site_commit({"content-test/artykuly/y.md": "y\n"})
        new = self.commit(self.prod, {"content-test/artykuly/y.md": "y\n"}, "Keep test content")
        code, out, err = self.run_script("--push")
        self.assertEqual(code, 0, out + err)
        self.assertIn("already in", out)
        self.assertEqual(self.tip(), new)

    def test_other_changes_need_discard_and_can_be_restored(self):
        foreign = self.site_commit({"layouts/a.html": "hand edit\n"})
        new = self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        self.assertIn("not only test content", err)
        self.assertEqual(self.tip(), foreign)
        code, out, err = self.run_script("--push", "--discard")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.tip(), new)
        bundle = os.path.join(self.home, f"sync-test-site-{foreign[:12]}.bundle")
        self.assertTrue(os.path.exists(bundle), out)
        # The printed restore works: the old master comes back.
        restore = [line for line in out.splitlines() if line.startswith("git ")]
        self.assertEqual(len(restore), 3, out)
        self.addCleanup(shutil.rmtree, f"/tmp/sync-test-site-restore-{foreign[:12]}", True)
        for command in restore:
            res = subprocess.run(command, shell=True, capture_output=True,
                                 env={k: v for k, v in os.environ.items()
                                      if not k.startswith("GIT_")})
            self.assertEqual(res.returncode, 0, f"{command}: {res.stderr.decode()}")
        self.assertEqual(self.tip(), foreign)

    def test_an_unrelated_history_needs_discard(self):
        other = os.path.join(self.dir, "other")
        g("init", "-q", "-b", "master", other)
        root = self.commit(other, {"README": "old test history\n"}, "Old root")
        g("fetch", "-q", "--update-head-ok", other, "+master:master", cwd=self.test)
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        self.assertIn("unrelated history", err)
        self.assertEqual(self.tip(), root)
        code, out, err = self.run_script("--push", "--discard")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.tip(), self.tip(self.prod))

    def test_symlink_or_submodule_in_test_content_is_not_test_content(self):
        def symlink(clone):
            os.symlink("/etc/passwd", os.path.join(clone, "content-test/link"))

        def submodule(clone):  # an embedded repository: "git add" records a gitlink
            sub = os.path.join(clone, "content-test", "sub")
            g("init", "-q", sub)
            self.commit(sub, {"f": "f\n"}, "Sub")
        start = self.tip()
        for name, prepare in (("symlink", symlink), ("submodule", submodule)):
            with self.subTest(name):
                g("update-ref", "refs/heads/master", start, cwd=self.test)
                self.site_commit({f"content-test/artykuly/{name}.md": "z\n"}, prepare=prepare)
                code, out, err = self.run_script("--push")
                self.assertEqual(code, sts.EXIT_REFUSED, out + err)
                self.assertIn("not only test content", err)

    def test_cms_drafts_block_only_a_dropped_history(self):
        g("update-ref", "refs/heads/cms/posts/draft", self.tip(), cwd=self.test)
        new = self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        code, out, err = self.run_script("--push")  # fast-forward: the draft stays valid
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.tip(), new)
        g("update-ref", "refs/heads/cms/posts/draft2", self.tip(), cwd=self.test)
        self.site_commit({"layouts/a.html": "hand edit\n"})
        newer = self.commit(self.prod, {"layouts/a.html": "c\n"}, "Change again")
        code, out, err = self.run_script("--push", "--discard")
        self.assertEqual(code, sts.EXIT_REFUSED, out + err)
        self.assertIn("refs/heads/cms/posts/draft", err)
        code, out, err = self.run_script("--push", "--discard", "--discard-drafts")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.tip(), newer)


class Push(Base):
    def test_lease_refuses_a_moved_target(self):
        self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        moved = []
        self.patch_attr("before_push", lambda: moved.append(
            self.site_commit({"layouts/a.html": "meanwhile\n"}, "Meanwhile")))
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_LEASE, out + err)
        self.assertEqual(self.tip(), moved[0])

    def test_other_push_failures_are_classified(self):
        self.site_commit({"layouts/a.html": "hand edit\n"})
        self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        g("config", "receive.denyNonFastForwards", "true", cwd=self.test)
        code, out, err = self.run_script("--push", "--discard")
        self.assertEqual(code, sts.EXIT_PUSH, out + err)
        self.assertIn("push failed (other)", err)
        self.assertIn("non-fast-forward", err)
        for text, kind in (("! [remote rejected] master (protected branch hook declined)",
                            "protected branch"),
                           ("remote: error: GH006: Protected branch update failed", "protected branch"),
                           ("git@github.com: Permission denied (publickey).", "authentication"),
                           ("fatal: Authentication failed for 'https://github.com/x'", "authentication"),
                           ("ssh: Could not resolve hostname github.com", "network"),
                           ("fatal: unable to access 'https://github.com/x/': Could not resolve host",
                            "network"),
                           ("!\trefs/heads/master\t[rejected] (stale info)", "lease")):
            self.assertEqual(sts.classify(text), kind, text)


class Safety(Base):
    def test_real_profiles_are_github_urls_only(self):
        real = importlib.util.module_from_spec(_spec)
        _loader.exec_module(real)
        for name, p in real.PROFILES.items():
            for url in (p["source"], p["target"]):
                self.assertRegex(url, r"^git@github\.com:"
                                      r"(Kinoll/flary-poc-(prod|test)|magazynflary/(prod|test))\.git$")
            self.assertTrue(p["repo"])

    def test_git_config_cannot_send_the_push_elsewhere(self):
        other = os.path.join(self.dir, "other.git")
        g("init", "-q", "--bare", other)
        self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        old = self.tip()
        cases = {
            "insteadOf": f'[url "{other}"]\n\tinsteadOf = {self.test}\n',
            "pushInsteadOf": f'[url "{other}"]\n\tpushInsteadOf = {self.test}\n',
            "remote named like the URL, second pushurl":
                f'[remote "{self.test}"]\n\tpushurl = {self.test}\n\tpushurl = {other}\n',
            "remote named like the URL, url": f'[remote "{self.test}"]\n\turl = {other}\n',
            "remote named like the URL, receivepack":
                f'[remote "{self.test}"]\n\treceivepack = touch {self.dir}/RAN; git-receive-pack\n',
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.write_gitconfig(text)
                code, out, err = self.run_script("--push")
                self.assertEqual(code, sts.EXIT_USAGE, out + err)
                self.assertIn("would change where", err)
                self.assertEqual(self.tip(), old)
                self.assertEqual(g("for-each-ref", cwd=other), "")
                self.assertFalse(os.path.exists(os.path.join(self.dir, "RAN")))

    def test_settings_that_choose_credentials_are_shown(self):
        self.write_gitconfig("[core]\n\tsshCommand = ssh -i key\n\taskPass = /bin/true\n"
                             "[gpg]\n\tprogram = gpg2\n")
        code, out, err = self.run_script()
        self.assertEqual(code, 0, out + err)
        for key in ("core.sshcommand", "core.askpass", "gpg.program"):
            self.assertIn(f"note: your git config sets {key}", out)

    def test_no_git_environment_and_no_hooks(self):
        hooks = os.path.join(self.home, "hooks")
        os.makedirs(hooks)
        marker = os.path.join(self.dir, "RAN")
        with open(os.path.join(hooks, "pre-push"), "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(os.path.join(hooks, "pre-push"), 0o755)
        self.write_gitconfig(f"[core]\n\thooksPath = {hooks}\n[push]\n\tfollowTags = true\n")
        g("tag", "-a", "-m", "t", "v9", cwd=self.prod)
        new = self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        env = {"GIT_DIR": self.prod, "GIT_WORK_TREE": self.dir,
               "GIT_INDEX_FILE": os.path.join(self.dir, "idx")}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_script("--push")
        self.assertEqual(code, 0, out + err)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.tip(), new)
        self.assertEqual(g("for-each-ref", "--format=%(refname)", cwd=self.test), "refs/heads/master")

    def test_usage_refusals(self):
        for args in (["--profile", "nope"], ["--profile=-x"], ["--ref=-x"]):
            with self.subTest(args):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = sts.main(args)
                self.assertEqual(code, sts.EXIT_USAGE, err.getvalue())

    def test_the_test_repository_must_build_as_test(self):
        self.patch_attr("PROFILES", {"t": {"source": self.prod, "target": self.test,
                                           "repo": "owner/test"}})
        self.commit(self.prod, {"layouts/a.html": "b\n"}, "Change")
        old = self.tip()
        bin_dir = os.path.join(self.dir, "bin")  # git, but no gh
        os.makedirs(bin_dir)
        os.symlink(shutil.which("git"), os.path.join(bin_dir, "git"))
        with mock.patch.dict(os.environ, {"PATH": bin_dir}):
            code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_USAGE, out + err)
        self.assertIn("gh (GitHub CLI) is not installed", err)
        self.patch_attr("variable_is_test", lambda repo: "production")
        code, out, err = self.run_script("--push")
        self.assertEqual(code, sts.EXIT_USAGE, out + err)
        self.assertIn("HUGO_ENVIRONMENT is 'production'", err)
        self.assertEqual(self.tip(), old)
        code, out, err = self.run_script("--skip-variable-check")
        self.assertEqual(code, 0, out + err)
        self.patch_attr("variable_is_test", lambda repo: "test")
        code, out, err = self.run_script("--push")
        self.assertEqual(code, 0, out + err)


if __name__ == "__main__":
    unittest.main()
