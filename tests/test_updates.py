"""Tests for tools/updates.py and tools/approved.py that need no network: python3 -m unittest

The same file is in TrunkRecorder/plugins and TrunkRecorder/interfaces: change both.
"""
import copy
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import approved  # noqa: E402
import registry  # noqa: E402
import updates  # noqa: E402

NOW = updates.unix("2027-01-10T12:00:00Z")
APPROVAL = {"repository_id": 1, "owner_id": 2}
ENTRY = {"id": "pager", "name": "Pager", "license": "MIT", "tier": "community", "version": "1.2.0", "commit": "c" * 40, "repository": "https://github.com/someone/pager"}


def release(version, hours_ago=100, assets=(), **over):
    at = lambda h: updates.time.strftime("%Y-%m-%dT%H:%M:%SZ", updates.time.gmtime(NOW - h * 3600))  # noqa: E731
    return {"tag_name": f"v{version}", "published_at": at(hours_ago), "assets": [{"updated_at": at(h)} for h in assets], **over}


class Look(unittest.TestCase):
    def look(self, releases, approval=APPROVAL, repo=None, new=None, go_ahead=None, **entry):
        """`new`: what every release's entry says other than the listed one's, or an exception."""
        repo = repo or {"id": 1, "owner": {"id": 2}}
        old = {**ENTRY, **entry}

        def release_entry(_repository, tag, tier):
            if isinstance(new, Exception):
                raise new
            return {**old, "version": tag[1:], "tag": tag, "tier": tier, **(new or {})}

        with mock.patch.object(registry, "github", lambda path: releases if "/releases" in path else repo), mock.patch.object(registry, "release_entry", release_entry):
            ready, notes = updates.look(old, approval, NOW, go_ahead)
        return ready and ready["version"], [(n["version"], n["state"]) for n in notes]

    def test_a_community_release_waits_a_day(self):
        self.assertEqual(self.look([release("1.3.0", 23)]), (None, [("1.3.0", "waiting")]))
        self.assertEqual(self.look([release("1.3.0", 25)]), ("1.3.0", []))

    def test_an_official_one_doesnt(self):
        self.assertEqual(self.look([release("1.3.0", 0)], tier="official"), ("1.3.0", []))

    def test_replacing_a_file_starts_the_wait_again(self):
        self.assertEqual(self.look([release("1.3.0", 100, assets=[100, 1])]), (None, [("1.3.0", "waiting")]))

    def test_releasing_often_doesnt_hold_up_the_ones_before(self):
        self.assertEqual(self.look([release("1.5.0", 1), release("1.4.0", 30), release("1.3.0", 50)]), ("1.4.0", [("1.5.0", "waiting")]))

    def test_only_later_full_releases(self):
        rs = [release("1.2.0"), release("1.1.9"), release("2.0.0", prerelease=True), release("2.0.0", draft=True), release("2.0.0-beta"), {**release("2.0.0"), "tag_name": "nightly"}]
        self.assertEqual(self.look(rs), (None, []))
        self.assertEqual(self.look([release("1.10.0")], version="1.9.0"), ("1.10.0", []))

    def test_changes_a_maintainer_sees_first(self):
        for change in ({"name": "OpenMHz"}, {"license": "Proprietary"}, {"access": "control"}):
            with self.subTest(change):
                self.assertEqual(self.look([release("1.3.0")], new=change), (None, [("1.3.0", "held")]))
                self.assertEqual(self.look([release("1.3.0")], new=change, go_ahead="1.3.0"), ("1.3.0", []))
        self.assertEqual(self.look([release("1.3.0")], new={"description": "Pages more."}), ("1.3.0", []))

    def test_a_repository_that_isnt_the_one_approved_is_never_published(self):
        for repo in ({"id": 9, "owner": {"id": 2}}, {"id": 1, "owner": {"id": 9}}):
            self.assertEqual(self.look([release("1.3.0")], repo=repo, go_ahead="1.3.0"), (None, [("1.3.0", "held")]))

    def test_another_id_is_refused(self):
        self.assertEqual(self.look([release("1.3.0")], new={"id": "openmhz"}, go_ahead="1.3.0"), (None, [("1.3.0", "failed")]))

    def test_blocked_and_by_hand(self):
        self.assertEqual(self.look([release("1.3.0")], {**APPROVAL, "blocked": ["1.3.0"]}, go_ahead="1.3.0"), (None, []))
        self.assertEqual(self.look([release("1.4.0"), release("1.3.0")], {**APPROVAL, "blocked": ["1.4.0"]}), ("1.3.0", []))
        manual = {**APPROVAL, "updates": "manual"}
        self.assertEqual(self.look([release("1.3.0")], manual), (None, [("1.3.0", "held")]))
        self.assertEqual(self.look([release("1.3.0")], manual, go_ahead="1.3.0"), ("1.3.0", []))

    def test_a_maintainers_go_ahead_is_for_one_version(self):
        self.assertEqual(self.look([release("1.3.0", 1)], go_ahead="1.3.0"), ("1.3.0", []))
        self.assertEqual(self.look([release("1.4.0", 1)], go_ahead="1.3.0"), (None, [("1.4.0", "waiting")]))

    def test_files_may_still_be_uploading(self):
        bad = registry.Problem("no SHA256SUMS")
        self.assertEqual(self.look([release("1.3.0", 1)], tier="official", new=bad), (None, [("1.3.0", "settling")]))
        self.assertEqual(self.look([release("1.3.0", 3)], tier="official", new=bad), (None, [("1.3.0", "failed")]))

    def test_github_out_of_reach(self):
        with mock.patch.object(registry, "github", side_effect=OSError("down")):
            self.assertEqual(updates.look(ENTRY, APPROVAL, NOW)[1][0]["state"], "unreachable")
        # Nor is the release's fault, or a reason to publish the one before it.
        down = registry.http_problem("x", OSError("down"))
        self.assertEqual(self.look([release("1.4.0"), release("1.3.0")], new=down), (None, [("1.4.0", "unreachable")]))


class Publish(unittest.TestCase):
    """On a clone of a registry of its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.origin, self.root = Path(tmp.name) / "origin.git", Path(tmp.name) / "clone"
        self.entry = registry.entries()[0]
        folder = registry.entry_path("x").parent
        shutil.copytree(folder, self.root / folder.name)
        shutil.copy(registry.INDEX, self.root)
        shutil.copy(approved.PATH, self.root)
        name = "PLUGINS" if hasattr(registry, "PLUGINS") else "INTERFACES"
        for target, attr, value in [(registry, "ROOT", self.root), (registry, name, self.root / folder.name), (registry, "INDEX", self.root / "index.json"), (approved, "PATH", self.root / "approved.json")]:
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        for a in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@example.com"], ["config", "commit.gpgsign", "false"], ["remote", "add", "origin", str(self.origin)], ["add", "."], ["commit", "-qm", "start"], ["push", "-q", "origin", "HEAD:main"]):
            updates.git(*a)

    def found(self, version="99.0.0"):
        text = registry.dump(self.entry).replace(self.entry["version"], version)
        return {"was": self.entry["version"], "entry": registry.json.loads(text)}

    def listed(self):
        return registry.json.loads(updates.git("show", "origin/main:" + str(registry.entry_path(self.entry["id"]).relative_to(self.root))).stdout)["version"]

    def test_commits_the_entry_and_the_index(self):
        self.assertEqual([e["version"] for e in updates.publish([self.found()])], ["99.0.0"])
        self.assertEqual(self.listed(), "99.0.0")
        self.assertIn('"version": "99.0.0"', updates.git("show", "origin/main:index.json").stdout)
        # Found again by a run that started before: left alone.
        self.assertEqual(updates.publish([self.found("98.0.0")]), [])

    def test_a_block_that_came_meanwhile_counts(self):
        a = approved.load()
        a[self.entry["id"]]["blocked"] = ["99.0.0"]
        approved.save(a)
        updates.git("commit", "-qam", "block")
        updates.git("push", "-q", "origin", "HEAD:main")
        self.assertEqual(updates.publish([self.found()]), [])

    def test_an_entry_that_isnt_valid_is_refused(self):
        bad = self.found()
        bad["entry"]["tag"] = "v1"
        with self.assertRaises(registry.Problem):
            updates.publish([bad])
        self.assertEqual(self.listed(), self.entry["version"])


class Issues(unittest.TestCase):
    def sync(self, notes, existing=(), ready=(), failed=()):
        calls = []

        def api(method, path, body=None):
            if method == "GET":
                return list(existing)
            calls.append((method, path, body))

        with mock.patch.object(updates, "api", api), mock.patch.dict(os.environ, {"RUN_URL": "https://example.com/run"}):
            updates.sync_issues({"ready": list(ready), "notes": notes}, set(failed))
        return calls

    def note(self, state, version="1.3.0", **more):
        return {"id": "pager", "was": "1.2.0", "repository": ENTRY["repository"], "commit": ENTRY["commit"], "version": version, "state": state, "until": NOW, "why": ["its name changes"], **more}

    def opened(self, notes, by=updates.BOT):
        title, body = updates.issue("pager", notes)
        return {"number": 7, "title": title, "body": body, "user": {"login": by}}

    def test_opened_once_and_closed_when_done(self):
        waiting = [self.note("waiting")]
        [(method, path, body)] = self.sync(waiting)
        self.assertEqual((method, path, body["title"]), ("POST", "/issues", "pager 1.3.0: waiting"))
        self.assertEqual(self.sync(waiting, [self.opened(waiting)]), [])
        self.assertEqual(self.sync([], [self.opened(waiting)]), [("PATCH", "/issues/7", {"state": "closed"})])

    def test_says_when_it_changes(self):
        calls = self.sync([self.note("held")], [self.opened([self.note("waiting")])])
        self.assertEqual([c[:2] for c in calls], [("PATCH", "/issues/7"), ("POST", "/issues/7/comments")])

    def test_github_out_of_reach_changes_nothing(self):
        self.assertEqual(self.sync([self.note("unreachable", None)], [self.opened([self.note("waiting")])]), [])

    def test_someone_elses_issue_is_left_alone(self):
        self.assertEqual(self.sync([], [self.opened([self.note("waiting")], by="someone")]), [])

    def test_a_failed_check(self):
        e = registry.entries()[0]
        [(_, _, body)] = self.sync([], ready=[{"was": e["version"], "entry": {**e, "version": "99.0.0"}}], failed=[e["id"]])
        self.assertIn("its check failed", body["body"])

    def test_others_text_cant_mention_or_format(self):
        self.assertEqual(updates.quoted("a`\n@someone"), "`a @someone`")


class Approved(unittest.TestCase):
    def test_the_list_is_right(self):
        self.assertEqual(approved.problems(e["id"] for e in registry.entries()), [])

    def test_whats_wrong(self):
        good = approved.load()
        id = next(iter(good))
        for change, says in [({"repository_id": "1"}, "numbers"), ({"updates": "auto"}, "manual"), ({"blocked": "1.0.0"}, "list"), ({"other": 1}, "other")]:
            bad = copy.deepcopy(good)
            bad[id].update(change)
            with self.subTest(change), mock.patch.object(approved, "load", lambda b=bad: b):
                [p] = approved.problems(good)
                self.assertIn(says, p)
        with mock.patch.object(approved, "load", lambda: {}):
            self.assertEqual(len(approved.problems(["a", "b"])), 2)


if __name__ == "__main__":
    unittest.main()
