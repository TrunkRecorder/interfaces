#!/usr/bin/env python3
"""Publishes new releases of what the registry has approved.

  updates.py find             What's new, as JSON: what can be published, and what can't yet and why.
  updates.py apply <id>       Write the entry of one that `find` found (in $FOUND), to be checked.
  updates.py publish          Commit and push the found ones whose check passed.
  updates.py issues           An issue for each entry with a release that waits or needs a maintainer.

.github/workflows/updates.yml runs these. Each is a job of its own, because a
check may run what was released: `find` runs nothing it downloads and hands the
entries on as a job's output, and only `publish`, which downloads nothing, can write.

A release is published without anyone looking at it when its repository is the
one approved (approved.json), it's a later version, and it asks for nothing a
maintainer should see first (`reasons_to_hold`). A community one waits a day
first, so that a maintainer, or its author, can stop it.

The same file is in TrunkRecorder/plugins and TrunkRecorder/interfaces: change both.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from calendar import timegm
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved  # noqa: E402
import registry  # noqa: E402

HOUR = 3600
# How long a release waits, by the entry's tier.
WAIT = {"official": 0, "community": 24 * HOUR}
# A release this new that can't be read may still be uploading its files.
SETTLING = 2 * HOUR
# The fields a maintainer approves again when they change. (`repository` can't: see approved.py.)
HELD_FIELDS = ("name", "license", "access")
# Published in one run at most: a job's output and a job matrix both have limits. The rest go in the next.
AT_MOST = 20
BOT = "github-actions[bot]"
ERRORS = (registry.Problem, OSError, ValueError, KeyError)


# ─── Releases ────────────────────────────────────────────────────────────

def version_key(v):
    """Orders versions: numbers, then a prerelease (1.0.0-beta) before its release."""
    core, _, pre = v.partition("-")
    return [int(n) for n in core.split(".")], not pre, pre


def unix(t):
    return timegm(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ"))


def utc(t):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))


def released(rel):
    """When a release became what it is now: replacing one of its files starts its wait again."""
    return max(unix(t) for t in [rel["published_at"], *(a["updated_at"] for a in rel.get("assets", []))])


def newer_releases(entry, releases):
    """[(version, release)] later than the entry's, latest first."""
    found = []
    for r in releases:
        v = r["tag_name"][1:]
        if r.get("draft") or r.get("prerelease") or not r["tag_name"].startswith("v") or not registry.SEMVER_RE.fullmatch(v) or "-" in v:
            continue
        if version_key(v) > version_key(entry["version"]):
            found.append((v, r))
    return sorted(found, key=lambda f: version_key(f[0]), reverse=True)


def quoted(v):
    """Someone else's text, safe in an issue: no formatting, no mentions, not long."""
    return "`" + re.sub(r"[`\s]+", " ", str(v))[:100] + "`"


def reasons_to_hold(old, new):
    return [f"its {k} changes from {quoted(old.get(k))} to {quoted(new.get(k))}" for k in HELD_FIELDS if old.get(k) != new.get(k)]


def look(entry, approval, now, go_ahead=None):
    """(the entry to publish, or None; [what to say of each release that isn't]).
    `go_ahead` is a version a maintainer said to publish: it neither waits nor is held."""
    owner, repo = registry.parse_repository(entry["repository"])
    ready, notes = None, []

    def note(version, state, **more):
        notes.append({"version": version, "state": state, **more})

    try:
        releases = registry.github(f"/repos/{owner}/{repo}/releases?per_page=30")
        newer = newer_releases(entry, releases)
        moved = newer and approved.moved(approval, registry.github(f"/repos/{owner}/{repo}"))
    except ERRORS as e:
        return None, [{"version": None, "state": "unreachable", "why": [str(e)]}]
    for version, rel in newer:
        if version in approval.get("blocked", []):
            continue
        if moved:
            note(version, "held", why=[moved])
            break
        said_yes = version == go_ahead
        if approval.get("updates") == "manual" and not said_yes:
            note(version, "held", why=["its updates are published by hand (`approved.json`)"])
            break
        until = released(rel) + WAIT[entry["tier"]]
        if now < until and not said_yes:
            note(version, "waiting", until=until)
            continue
        try:
            new = registry.release_entry(entry["repository"], rel["tag_name"], entry["tier"])
            if new["id"] != entry["id"]:
                raise registry.Problem(f"it says its id is {quoted(new['id'])}")
        except registry.Unreachable as e:
            note(version, "unreachable", why=[str(e)])
            break
        except ERRORS as e:
            note(version, "settling" if now < released(rel) + SETTLING else "failed", why=[str(e)])
            continue
        why = [] if said_yes else reasons_to_hold(entry, new)
        if why:
            note(version, "held", why=why)
            continue
        ready = new
        break
    return ready, notes


def find(now, go_ahead=(None, None)):
    """{"ready": [{was, entry}], "notes": [{id, was, repository, commit, version, state, …}]}"""
    approvals = approved.load()
    ready, notes = [], []
    for entry in registry.entries():
        id = entry["id"]
        if id not in approvals:
            # (`check` refuses this too: one entry left out doesn't stop the others.)
            notes.append({"id": id, "was": entry["version"], "version": None, "state": "unreachable", "why": ["it isn't in approved.json"]})
            continue
        new, said = look(entry, approvals[id], now, go_ahead[1] if go_ahead[0] == id else None)
        about = {"id": id, "was": entry["version"], "repository": entry["repository"], "commit": entry["commit"]}
        notes += [{**about, **n} for n in said]
        if new and len(ready) < AT_MOST:
            ready.append({"was": entry["version"], "entry": new})
    if go_ahead[0] and not any((r["entry"]["id"], r["entry"]["version"]) == go_ahead for r in ready):
        print(f"::warning::{go_ahead[0]} {go_ahead[1]} can't be published: see the summary", file=sys.stderr)
    return {"ready": ready, "notes": notes}


def summary(found):
    lines = ["| | From | To | |", "|---|---|---|---|"]
    for r in found["ready"]:
        lines.append(f"| {r['entry']['id']} | {r['was']} | {r['entry']['version']} | ready |")
    for n in found["notes"]:
        lines.append(f"| {n['id']} | {n['was']} | {n['version'] or ''} | {n['state']}: {explain(n)} |")
    return "\n".join(lines if len(lines) > 2 else ["Nothing new."]) + "\n"


def explain(n):
    if n["state"] == "waiting":
        return f"publishes after {utc(n['until'])}"
    return "; ".join(re.sub(r"\s+", " ", w)[:500] for w in n["why"])


# ─── Publishing ──────────────────────────────────────────────────────────

def write(entry):
    problems = registry.validate(entry, entry["id"])
    if problems:
        raise registry.Problem(f"{entry['id']}: " + "; ".join(problems))
    registry.entry_path(entry["id"]).write_text(registry.dump(entry))
    registry.build_index()


def still_wanted(r):
    """Whether what `find` decided still holds: main may have moved since."""
    e = r["entry"]
    path = registry.entry_path(e["id"])
    approval = approved.load().get(e["id"])
    return path.exists() and approval is not None and registry.load(path)["version"] == r["was"] and e["version"] not in approval.get("blocked", [])


def git(*args, check=True):
    return subprocess.run(["git", *args], cwd=registry.ROOT, check=check, capture_output=True, text=True)


def publish(ready):
    """One commit for each, on top of origin/main as it is now. (For a CI checkout: it resets it.)"""
    for _ in range(3):
        git("fetch", "origin", "main")
        git("reset", "--hard", "origin/main")
        done = []
        for r in ready:
            e = r["entry"]
            if not still_wanted(r):
                print(f"{e['id']} {e['version']}: changed meanwhile, left for the next run")
                continue
            write(e)
            git("add", "--all", registry.entry_path(e["id"]).parent.name, registry.INDEX.name)
            git("commit", "-m", f"{e['id']} {e['version']} (was {r['was']})\n\n{e['repository']}/releases/tag/{e['tag']}")
            done.append(e)
        if not done:
            return []
        pushed = git("push", "origin", "HEAD:main", check=False)
        if pushed.returncode == 0:
            return done
        print(pushed.stderr, file=sys.stderr)
    raise registry.Problem("couldn't push to main: it kept moving")


def api(method, path, body=None):
    """The GitHub API on this repository, with the workflow's token."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GH_TOKEN']}", "User-Agent": "trunk-recorder-registry"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def passed():
    """The ids whose check job succeeded, as GitHub says: a job that ran a release's code isn't asked."""
    jobs = api("GET", f"/actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs?per_page=100")["jobs"]
    return {j["name"][len("Check "):] for j in jobs if j["name"].startswith("Check ") and j["conclusion"] == "success"}


# ─── Issues ──────────────────────────────────────────────────────────────

def marker(id):
    return f"<!-- updates: {id} -->"


def issue(id, notes):
    """(title, body) for an entry's releases that a maintainer may want to act on."""
    n = notes[0]
    versions = ", ".join(x["version"] for x in notes)
    held = any(x["state"] != "waiting" for x in notes)
    kind = registry.entry_path(id).parent.name
    lines = [marker(id), ""]
    for x in notes:
        says = {"waiting": "Publishes by itself after " + utc(x.get("until", 0)) + ".", "held": "Needs a maintainer: ", "failed": "Can't be published: "}[x["state"]]
        if x["state"] != "waiting":
            says += explain(x) + "."
        lines.append(f"- **{x['version']}** ([release]({n['repository']}/releases/tag/v{x['version']}), [changes]({n['repository']}/compare/{n['commit']}...v{x['version']})): {says}")
    run = f"https://github.com/{os.environ.get('GITHUB_REPOSITORY', f'TrunkRecorder/{kind}')}/actions/workflows/updates.yml"
    lines += [
        "",
        f"{n['was']} is listed now.",
        "",
        f"- **Publish one now:** [run the workflow]({run}) with `{id}` and the version. (Not for a repository that changed hands, or a failed check.)",
        f"- **Stop one:** add its version to `blocked` under `{id}` in `approved.json`.",
        "",
        "This issue closes by itself.",
    ]
    return f"{id} {versions}: " + ("needs a maintainer" if held else "waiting"), "\n".join(lines)


def sync_issues(found, failed):
    """Open, update and close the issues to say what's so now. `failed`: the ids whose check didn't pass."""
    notes = {}
    for n in found["notes"]:
        notes.setdefault(n["id"], []).append(n)
    for r in found["ready"]:
        e = r["entry"]
        if e["id"] in failed:
            was = registry.load(registry.entry_path(e["id"]))
            notes.setdefault(e["id"], []).append({"id": e["id"], "was": r["was"], "repository": e["repository"], "commit": was["commit"], "version": e["version"], "state": "failed", "why": [f"its check failed ([log]({os.environ['RUN_URL']}))"]})
    ours = {}
    for i in api("GET", "/issues?state=open&per_page=100"):
        m = re.match(r"<!-- updates: (\S+) -->", i.get("body") or "")
        # Anyone can open an issue that looks like one of these.
        if m and i["user"]["login"] == BOT and "pull_request" not in i:
            ours[m[1]] = i
    for id in sorted(set(notes) | set(ours)):
        mine = [n for n in notes.get(id, []) if n["state"] in ("waiting", "held", "failed")]
        # Not known this time: whatever was said stands.
        states = {n["state"] for n in notes.get(id, [])}
        if "unreachable" in states or ("settling" in states and not mine):
            continue
        old = ours.get(id)
        if not mine:
            api("PATCH", f"/issues/{old['number']}", {"state": "closed"})
            continue
        title, body = issue(id, mine)
        if old is None:
            api("POST", "/issues", {"title": title, "body": body})
        elif old["title"] != title:
            api("PATCH", f"/issues/{old['number']}", {"title": title, "body": body})
            # An edit notifies nobody.
            api("POST", f"/issues/{old['number']}/comments", {"body": f"Now: {title}"})
        elif re.sub(r"\(\[log\].*?\)\)", "", old["body"].replace("\r\n", "\n")) != re.sub(r"\(\[log\].*?\)\)", "", body):
            api("PATCH", f"/issues/{old['number']}", {"body": body})


# ─── Commands ────────────────────────────────────────────────────────────

def output(name, value):
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"{name}={json.dumps(value)}\n")


def main():
    ap = argparse.ArgumentParser(prog="updates.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find", help="what's new")
    f.add_argument("--publish", nargs=2, metavar=("ID", "VERSION"), default=(None, None), help="one that needn't wait and isn't held: a maintainer looked at it")
    a = sub.add_parser("apply", help="write the entry of one that was found")
    a.add_argument("id")
    sub.add_parser("publish", help="commit and push those whose check passed")
    sub.add_parser("issues", help="say what waits or needs a maintainer")
    args = ap.parse_args()
    if args.cmd == "find":
        go_ahead = tuple((s or "").strip() or None for s in args.publish)
        found = find(time.time(), (go_ahead[0], go_ahead[1] and go_ahead[1].removeprefix("v")))
        print(json.dumps(found, indent=2, ensure_ascii=False))
        output("found", found)
        output("ids", [r["entry"]["id"] for r in found["ready"]])
        if "GITHUB_STEP_SUMMARY" in os.environ:
            Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(summary(found))
        return
    found = json.loads(os.environ["FOUND"])
    if args.cmd == "apply":
        write(next(r["entry"] for r in found["ready"] if r["entry"]["id"] == args.id))
        return
    ok = passed() if found["ready"] else set()
    if args.cmd == "publish":
        for e in publish([r for r in found["ready"] if r["entry"]["id"] in ok]):
            print(f"{e['id']} {e['version']}: published")
    else:
        sync_issues(found, {r["entry"]["id"] for r in found["ready"]} - ok)


if __name__ == "__main__":
    try:
        main()
    except registry.Problem as e:
        print(e, file=sys.stderr)
        sys.exit(1)
