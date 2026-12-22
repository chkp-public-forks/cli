import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import release_sync as sync


class ReleaseSyncTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="release-sync-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.upstream = self.root / "upstream"
        self.origin = self.root / "origin.git"
        self.work = self.root / "work"
        self.env = patch.dict(os.environ, {
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_TERMINAL_PROMPT": "0",
            "REPOSITORY": "test/fork",
            "DEFAULT_BRANCH": "chkp-trunk2",
            "RUN_URL": "https://github.com/test/fork/actions/runs/1",
            "GITHUB_OUTPUT": str(self.root / "output"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.upstream.mkdir()
        self.run_git(self.upstream, "init", "-b", "trunk")
        (self.upstream / "base.txt").write_text("base\n")
        self.run_git(self.upstream, "add", ".")
        self.run_git(self.upstream, "commit", "-m", "base")
        self.run_git(self.root, "clone", "--bare", str(self.upstream), str(self.origin))
        self.run_git(self.upstream, "switch", "-c", "chkp-trunk2")
        self.db = {
            "release": {
                "id": 123, "tag_name": "v1.2.3", "published_at": "2026-01-02T03:04:05Z",
                "draft": False, "prerelease": False,
            },
            "issues": [], "pulls": [], "comments": [], "reviews": [],
        }
        self.issue_writes = []

    def run_git(self, cwd, *args):
        prefix = [f"--git-dir={self.origin}"] if cwd == self.origin else []
        return subprocess.run(
            ["git", *prefix, *args], cwd=cwd, text=True, capture_output=True, check=True
        ).stdout.strip()

    def setup_history(self, conflict=False):
        (self.upstream / ("base.txt" if conflict else "fork.txt")).write_text("fork change\n")
        self.run_git(self.upstream, "add", ".")
        self.run_git(self.upstream, "commit", "-m", "fork change")
        self.run_git(self.upstream, "push", str(self.origin), "chkp-trunk2")
        self.run_git(self.origin, "symbolic-ref", "HEAD", "refs/heads/chkp-trunk2")
        self.run_git(self.upstream, "switch", "trunk")
        (self.upstream / ("base.txt" if conflict else "release.txt")).write_text("release change\n")
        self.run_git(self.upstream, "add", ".")
        self.run_git(self.upstream, "commit", "-m", "release")
        self.release_sha = self.run_git(self.upstream, "rev-parse", "HEAD")
        self.run_git(self.upstream, "tag", "v1.2.3")
        (self.upstream / "later.txt").write_text("after release\n")
        self.run_git(self.upstream, "add", ".")
        self.run_git(self.upstream, "commit", "-m", "later")
        self.trunk_sha = self.run_git(self.upstream, "rev-parse", "HEAD")
        self.run_git(self.root, "clone", str(self.origin), str(self.work))
        original_dir = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, original_dir)
        actual_git = sync.git

        def fake_git(*args):
            return actual_git(*(str(self.upstream) if x == "https://github.com/cli/cli.git" else x for x in args))

        for attribute, replacement in (("git", fake_git), ("api", self.fake_api), ("pages", self.fake_pages)):
            mock = patch.object(sync, attribute, replacement)
            mock.start()
            self.addCleanup(mock.stop)

    def fake_pages(self, path):
        if path.startswith("repos/test/fork/issues?"):
            return self.db["issues"]
        if path.startswith("repos/test/fork/pulls?"):
            return self.db["pulls"]
        if path.startswith("repos/test/fork/pulls/1/reviews?"):
            return self.db["reviews"]
        if path.startswith("repos/test/fork/issues/1/comments?"):
            return self.db["comments"]
        raise AssertionError(path)

    def fake_api(self, path, *args):
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        fields = dict(args[i + 1].split("=", 1) for i in range(len(args)) if args[i] == "-f")
        if path == "repos/cli/cli/releases/latest":
            return self.db["release"]
        if path == "repos/test/fork/issues" and method == "POST":
            self.issue_writes.append(fields["body"])
            issue = {"number": len(self.db["issues"]) + 1, "body": fields["body"],
                     "title": fields["title"], "user": {"login": "github-actions[bot]"}}
            self.db["issues"].append(issue)
            return issue
        if path == "repos/test/fork/issues/1":
            issue = self.db["issues"][0]
            if method == "PATCH":
                self.issue_writes.append(fields["body"])
                issue["body"] = fields["body"]
            return issue
        if path == "repos/test/fork/issues/1/comments" and method == "POST":
            comment = {"body": fields["body"], "user": {"login": "github-actions[bot]"}}
            self.db["comments"].append(comment)
            return comment
        if path == "repos/test/fork/pulls" and method == "POST":
            pr = {"number": 1, "html_url": "https://github.com/test/fork/pull/1"}
            self.db["pulls"].append(pr)
            return pr
        if path == "repos/test/fork/pulls/1":
            return self.db["pulls"][0]
        raise AssertionError((path, args))

    def test_branch_number(self):
        self.assertEqual(sync.next_branch(["origin/chkp-trunk2", "origin/chkp-trunk9",
                                           "origin/chkp-trunk-old"]), "chkp-trunk10")

    def assert_no_issue_commits(self, *commits):
        for body in self.issue_writes:
            state = sync.parse_state(body)
            self.assertFalse({"release", "source", "upstream", "base", "squash", "commit"} & state.keys())
            for commit in commits:
                self.assertNotIn(commit, body)
                self.assertNotIn(commit, json.dumps(state))
        for comment in self.db["comments"]:
            for commit in commits:
                self.assertNotIn(commit, comment["body"])

    def test_sync_and_retry(self):
        self.setup_history()
        sync.prepare()
        head = self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3")
        self.assertEqual(self.run_git(self.origin, "rev-parse", f"{head}^"), self.release_sha)
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/trunk"), self.trunk_sha)
        self.assertEqual(self.run_git(self.origin, "show", f"{head}:fork.txt"), "fork change")
        self.assertEqual(self.run_git(self.origin, "show", f"{head}:release.txt"), "release change")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_git(self.origin, "show", f"{head}:later.txt")
        sync.prepare()
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3"), head)
        self.run_git(self.origin, "update-ref", "-d", "refs/heads/chkp-trunk3")
        state = sync.parse_state(self.db["issues"][0]["body"])
        state["status"] = "ready"
        self.db["issues"][0]["body"] = sync.issue_body(state)
        sync.prepare()
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3"), head)
        self.assertEqual(len(self.db["issues"]), 1)
        with patch.dict(os.environ, {"ISSUE_NUMBER": "1", "PREPARE_RESULT": "success",
                                     "BUILD_RESULT": "success", "BUILD_REQUESTED": "true"}):
            sync.report()
            sync.report()
        self.assertEqual(sync.parse_state(self.db["issues"][0]["body"])["status"], "success")
        self.assertEqual(len(self.db["comments"]), 1)
        Path(os.environ["GITHUB_OUTPUT"]).write_text("")
        sync.prepare()
        self.assertNotIn("build=true", Path(os.environ["GITHUB_OUTPUT"]).read_text())
        with patch.dict(os.environ, {"ISSUE_NUMBER": "1", "PREPARE_RESULT": "success",
                                     "BUILD_RESULT": "skipped", "BUILD_REQUESTED": ""}):
            sync.report()
        self.assertEqual(len(self.db["comments"]), 1)
        self.assert_no_issue_commits(head, self.release_sha, self.trunk_sha)

    def test_conflict_requires_review_and_resumes(self):
        self.setup_history(conflict=True)
        with self.assertRaisesRegex(ValueError, "Rebase conflict"):
            sync.prepare()
        state = sync.parse_state(self.db["issues"][0]["body"])
        self.assertEqual(state["status"], "conflict")
        self.assertEqual(state["pr"], "https://github.com/test/fork/pull/1")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_git(self.origin, "rev-parse", "--verify", "refs/heads/chkp-trunk3")
        self.run_git(self.work, "fetch", "origin", "release-sync-123-changes", "release-sync-123-base")
        self.run_git(self.work, "switch", "-c", "resolution", "origin/release-sync-123-changes")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_git(self.work, "merge", "--no-edit", "origin/release-sync-123-base")
        (self.work / "base.txt").write_text("resolved fork and release\n")
        self.run_git(self.work, "add", "base.txt")
        self.run_git(self.work, "commit", "-m", "resolve conflict")
        self.run_git(self.work, "push", "origin", "HEAD:refs/heads/release-sync-123-changes")
        resolved = self.run_git(self.work, "rev-parse", "HEAD")
        self.db["pulls"][0].update({"head": {"sha": resolved}, "base": {"sha": self.release_sha}, "mergeable": True})
        with self.assertRaisesRegex(ValueError, "needs human approval"):
            sync.prepare()
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_git(self.origin, "rev-parse", "--verify", "refs/heads/chkp-trunk3")
        self.db["reviews"] = [{"state": "APPROVED", "commit_id": resolved,
                               "user": {"type": "User", "login": "reviewer"}}]
        sync.prepare()
        target = self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3")
        self.assertEqual(self.run_git(self.origin, "rev-parse", f"{target}^"), self.release_sha)
        self.assertEqual(self.run_git(self.origin, "show", f"{target}:base.txt"), "resolved fork and release")
        self.assert_no_issue_commits(target, resolved, self.release_sha, self.trunk_sha)

    def test_diverged_trunk_is_not_overwritten(self):
        self.setup_history()
        self.run_git(self.work, "switch", "-c", "different", "origin/trunk")
        (self.work / "different.txt").write_text("different\n")
        self.run_git(self.work, "add", ".")
        self.run_git(self.work, "commit", "-m", "independent")
        self.run_git(self.work, "push", "origin", "HEAD:refs/heads/trunk")
        before = self.run_git(self.origin, "rev-parse", "refs/heads/trunk")
        with self.assertRaisesRegex(ValueError, "diverged"):
            sync.prepare()
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/trunk"), before)
        self.assert_no_issue_commits(before, self.release_sha, self.trunk_sha)

    def test_issue_state_cannot_redirect_trunk(self):
        self.setup_history()
        sync.prepare()
        self.run_git(self.work, "switch", "-c", "attacker", "origin/trunk")
        (self.work / "attacker.txt").write_text("unexpected\n")
        self.run_git(self.work, "add", ".")
        self.run_git(self.work, "commit", "-m", "untrusted change")
        self.run_git(self.work, "push", "origin", "HEAD:refs/heads/attacker")
        attacker = self.run_git(self.work, "rev-parse", "HEAD")
        state = sync.parse_state(self.db["issues"][0]["body"])
        state["status"] = "pending"
        state["upstream"] = attacker
        encoded = base64.b64encode(json.dumps(state).encode()).decode()
        self.db["issues"][0]["body"] = sync.MARKER.sub(
            f"<!-- release-sync-state:{encoded} -->", self.db["issues"][0]["body"]
        )
        sync.prepare()
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/trunk"), self.trunk_sha)
        self.assert_no_issue_commits(attacker, self.release_sha, self.trunk_sha)

    def test_retry_does_not_replace_branch_if_default_changes(self):
        self.setup_history()
        sync.prepare()
        original = self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3")
        self.run_git(self.work, "switch", "-c", "change-default", "origin/chkp-trunk2")
        (self.work / "extra.txt").write_text("new fork change\n")
        self.run_git(self.work, "add", ".")
        self.run_git(self.work, "commit", "-m", "change default")
        self.run_git(self.work, "push", "origin", "HEAD:refs/heads/chkp-trunk2")
        with self.assertRaisesRegex(ValueError, "different commit"):
            sync.prepare()
        self.assertEqual(self.run_git(self.origin, "rev-parse", "refs/heads/chkp-trunk3"), original)
        self.assert_no_issue_commits(original, self.release_sha, self.trunk_sha)


class PaginationTest(unittest.TestCase):
    def test_github_collection_requests_are_paginated(self):
        with patch.object(sync, "command", return_value=json.dumps([[1, 2], [3]])) as command:
            self.assertEqual(sync.pages("repos/test/fork/issues"), [1, 2, 3])
        command.assert_called_once_with("gh", "api", "repos/test/fork/issues", "--paginate", "--slurp")


if __name__ == "__main__":
    unittest.main()
