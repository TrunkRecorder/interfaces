"""approved.json: the repositories a maintainer approved, by entry id.

  "pager": { "repository_id": 123, "owner_id": 45 }

The ids are GitHub's numbers for the repository and the account it's in. A
name can come to mean someone else's (an account renamed, a repository handed
over, or deleted and made again); the numbers can't, so a release is published
by itself (updates.py) only while they're the same.

Optional: "updates": "manual" (a maintainer publishes each one), and
"blocked": ["1.2.3"] (versions never to publish).

The same file is in TrunkRecorder/plugins and TrunkRecorder/interfaces: change both.
"""
import json
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "approved.json"
KEYS = {"repository_id", "owner_id", "updates", "blocked"}


def load():
    return json.loads(PATH.read_text())


def save(approvals):
    PATH.write_text(json.dumps(dict(sorted(approvals.items())), indent=2) + "\n")


def ids(repo):
    """What to keep of a repository, as GitHub's API describes it."""
    return {"repository_id": repo["id"], "owner_id": repo["owner"]["id"]}


def add(id, repo):
    """Approve an entry's repository; what a maintainer set for it stays."""
    approvals = load()
    approvals[id] = {**approvals.get(id, {}), **ids(repo)}
    save(approvals)


def moved(approval, repo):
    """How the repository isn't the one approved, if it isn't."""
    now = ids(repo)
    if now["repository_id"] != approval["repository_id"]:
        return "its repository isn't the one that was approved: it was deleted and made again, or renamed and replaced"
    if now["owner_id"] != approval["owner_id"]:
        return "its repository changed hands"
    return None


def problems(entry_ids):
    """What's wrong with approved.json, without the network."""
    try:
        approvals = load()
    except (OSError, ValueError) as e:
        return [f"approved.json: {e}"]
    if not isinstance(approvals, dict):
        return ["approved.json: not a JSON object"]
    entry_ids = set(entry_ids)
    p = [f"approved.json: {id} is missing (add-release adds it)" for id in sorted(entry_ids - set(approvals))]
    p += [f"approved.json: {id} has no entry" for id in sorted(set(approvals) - entry_ids)]
    for id, a in approvals.items():
        if not isinstance(a, dict) or not all(type(a.get(k)) is int for k in ("repository_id", "owner_id")):
            p.append(f"approved.json: {id}: repository_id and owner_id, numbers")
            continue
        p += [f"approved.json: {id}: {k} isn't a setting" for k in sorted(set(a) - KEYS)]
        if a.get("updates", "manual") != "manual":
            p.append(f'approved.json: {id}: updates is "manual", or left out')
        blocked = a.get("blocked", [])
        if not isinstance(blocked, list) or not all(isinstance(v, str) for v in blocked):
            p.append(f'approved.json: {id}: blocked is a list of versions, ["1.2.3"]')
    return p
