"""What the factory knows about Jira. `factory/bin/job` is the only caller.

Nothing here connects to Jira. The orchestrator does, through the Jira MCP server
set up in VS Code: it saves what it read as a JSON file and hands that to `job jira`, and it
makes the updates `job` lists. The file holds:

  {"me": {"id": <account id>, "name": ...},       the connected Jira account
   "queue": [{"key", "title"}, ...],              every issue the JQL search found
   "issues": [{"key", "title", "body", "status", "done": bool, "labels": [...],
               "creator": {"id", "name"}, "reporter": {"id", "name"},
               "comments": [{"by": {"id", "name"}, "created", "body"}, ...],
               "label_changes": [{"by": {"id", "name"}, "created", "from", "to"}, ...]}]}

`queue` and `issues` are each optional. `label_changes` is the changelog's
entries for the labels field, and is only needed for an issue without a job.
`creator` may be left out, because some MCP servers don't return it. An issue whose
changelog doesn't show who added the label then doesn't run.
An `id` is the account id, or the user key or name on Jira Server and Data Center.
"""

import json
import re
import time
import urllib.parse

MARKER = "(Posted by the software factory)"
MAX_TEXT = 32000  # Jira rejects comments over 32,767 characters
FRESH = 600  # seconds that something read from Jira counts as current


class Refused(Exception):
    pass


def order(key):
    """Sort key: issue number, oldest first."""
    return int(key.split("-")[-1])


def clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n\n(cut: too long for Jira)"


def _check(data, where, **types):
    if not isinstance(data, dict):
        raise Refused(f"{where} isn't an object")
    for name, kind in types.items():
        if not isinstance(data.get(name), kind):
            raise Refused(f"{where} needs `{name}` ({kind.__name__})")


def _account(data, where):
    _check(data, where, id=str, name=str)
    if not data["id"].strip():
        raise Refused(f"{where} has an empty `id`")


def _labels(value):
    return value.split() if isinstance(value, str) else list(value or [])


class Jira:
    def __init__(self, config, folder):
        self.queue = config["labels"]["queue"]
        self.config = config.get("jira") or {}
        self.folder = folder
        self.project = self.config.get("project_key", "").upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+", self.project):
            raise Refused("set jira.project_key in factory/config.json, e.g. PROJ")
        self.url = self.config.get("url", "").rstrip("/")
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme != "https" or not parts.hostname:
            raise Refused("set jira.url in factory/config.json to an https URL, e.g. https://acme.atlassian.net")
        self.jql = (f'project = "{self.project}" AND labels = "{self.queue}" '
                    "AND statusCategory != Done ORDER BY created ASC")

    def parse(self, arg):
        """PROJ-12, proj-12 or 12; None for anything else, other projects included."""
        m = re.fullmatch(r"(?:([A-Za-z][A-Za-z0-9_]+)-)?([0-9]+)", arg)
        if not m or (m[1] and m[1].upper() != self.project):
            return None
        return f"{self.project}-{int(m[2])}"

    # ---- What the orchestrator read ----

    def save(self, data):
        """Check and keep the contents of a `job jira` file. Returns the issues' keys."""
        _check(data, "the file", me=dict)
        _account(data["me"], "me")
        if "queue" not in data and "issues" not in data:
            raise Refused("the file has neither `queue` nor `issues`")
        for name in ("queue", "issues"):
            if not isinstance(data.get(name, []), list):
                raise Refused(f"`{name}` isn't a list")
        for i in data.get("queue", []):
            _check(i, "an issue in `queue`", key=str, title=str)
            self._own(i["key"])
        for i in data.get("issues", []):
            _check(i, "an issue in `issues`", key=str)
            key = self._own(i["key"])
            _check(i, key, title=str, body=str, status=str, done=bool, labels=list, reporter=dict,
                   comments=list)
            if "creator" in i:
                _check(i, key, creator=dict)
                _account(i["creator"], f"{key} creator")
            _account(i["reporter"], f"{key} reporter")
            for c in i["comments"]:
                _check(c, f"a comment of {key}", by=dict, created=str, body=str)
                _account(c["by"], f"the author of a comment of {key}")
            if "label_changes" in i:
                _check(i, key, label_changes=list)
                for c in i["label_changes"]:
                    _check(c, f"a label change of {key}", by=dict, created=str)
                    _account(c["by"], f"the author of a label change of {key}")
                    if "from" not in c or "to" not in c:
                        raise Refused(f"a label change of {key} needs `from` and `to`")
        if "queue" in data:
            self._write("queue", data["queue"])
        for i in data.get("issues", []):
            self._write(i["key"], i | {"me": data["me"]["id"]})
        return [i["key"] for i in data.get("issues", [])]

    def _own(self, key):
        if self.parse(key) != key:
            raise Refused(f"{key!r} isn't an issue in Jira project {self.project}")
        return key

    def _write(self, name, data):
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.folder / f"{name}.tmp"
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(self.folder / f"{name}.json")

    def _read(self, name):
        path = self.folder / f"{name}.json"
        try:
            if time.time() - path.stat().st_mtime <= FRESH:
                return json.loads(path.read_text())
        except FileNotFoundError:
            pass
        return None

    def forget(self, key):
        """Drop the saved issue: it was used, or an update has changed it."""
        (self.folder / f"{key}.json").unlink(missing_ok=True)

    def list_open(self):
        found = self._read("queue")
        if found is None:
            raise Refused("search Jira first, and save every result as `queue` with "
                          f"`factory/bin/job jira`. JQL: {self.jql}")
        return found

    def has(self, key, label_changes=False):
        i = self._read(key)
        return i is not None and (not label_changes or "label_changes" in i)

    def fetch(self, key):
        """The saved issue. `trusted` holds the ids of the accounts whose comments
        agents may read, and `factory` marks comments the factory wrote."""
        i = self._read(key)
        if i is None:
            raise Refused(f"read {key} from Jira first, and save it with `factory/bin/job jira`")
        return {
            "key": key, "title": i["title"], "body": i["body"], "author": i["reporter"]["name"],
            "trusted": {i.get("creator", i["reporter"])["id"], i["reporter"]["id"], i["me"]},
            "labels": set(i["labels"]), "open": not i["done"], "status": i["status"],
            "url": f"{self.url}/browse/{key}",
            "comments": [self._comment(c, i["me"]) for c in sorted(i["comments"], key=lambda c: c["created"])],
        }

    def _allowed(self, account, me):
        """The operator and jira.trusted_accounts may queue work; "*" trusts everyone."""
        trusted = self.config.get("trusted_accounts", [])
        return "*" in trusted or account in trusted or account == me

    def _comment(self, c, me):
        # The marker is visible text anyone can type, so it counts only from a trusted account.
        body = c["body"].lstrip()
        factory = body.startswith(MARKER) and self._allowed(c["by"]["id"], me)
        return {"author": c["by"]["name"], "id": c["by"]["id"], "created": c["created"],
                "body": body.removeprefix(MARKER) if factory else c["body"], "factory": factory}

    def refusal(self, key):
        """Why this issue's queue label doesn't count, or None.

        Anyone who can edit a Jira issue can label it, so the label alone isn't
        a trust boundary. The changelog says who added it; an issue created with
        the label has no entry, and then its creator did.
        """
        if "*" in self.config.get("trusted_accounts", []):
            return None
        i = self._read(key)
        if i is None or "label_changes" not in i:
            raise Refused(f"read {key} and its changelog from Jira first, and save it with its "
                          "`label_changes` with `factory/bin/job jira`")
        who = i.get("creator")
        for c in sorted(i["label_changes"], key=lambda c: c["created"]):
            if self.queue in _labels(c["to"]) and self.queue not in _labels(c["from"]):
                who = c["by"]
        if who is None:
            return (f"Jira doesn't show who added the {self.queue} label: "
                    "remove it and add it again yourself")
        if self._allowed(who["id"], i["me"]):
            return None
        return f"{who['name']} ({who['id']}) added the {self.queue} label and isn't in jira.trusted_accounts"
