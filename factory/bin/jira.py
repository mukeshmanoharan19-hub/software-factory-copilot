"""Jira Cloud, where the factory's issues live. `factory/bin/job` is the only caller.

`Jira.fetch` returns an issue as:

  {key, title, body, author, trusted, labels, open, status, url,
   comments: [{author, id, body, created, factory}]}

`trusted` holds the ids of the accounts whose comments agents may read, and
`factory` marks comments the factory wrote. Credentials come from JIRA_EMAIL and
JIRA_API_TOKEN in the environment or the project-root .env file.
"""

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MARKER = "(Posted by the software factory)"
MAX_TEXT = 32000  # Jira rejects comments and descriptions over 32,767 characters
JIRA_ENV_KEYS = {"JIRA_EMAIL", "JIRA_API_TOKEN"}


class Refused(Exception):
    pass


def order(key):
    """Sort key: issue number, oldest first."""
    return int(key.split("-")[-1])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would resend the Authorization header to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


def _load_project_env():
    """Read only Jira credentials from this checkout's simple .env file."""
    path = Path(__file__).resolve().parents[2] / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    except OSError as e:
        raise Refused(f"could not read project .env: {e}") from None

    for number, line in enumerate(lines, start=1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("export "):
            entry = entry[7:].lstrip()
        key, separator, value = entry.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise Refused(f"invalid project .env entry on line {number}")
        if key not in JIRA_ENV_KEYS or os.environ.get(key):
            continue
        value = value.strip()
        if value[:1] in {"'", '"'}:
            if len(value) < 2 or value[-1] != value[0]:
                raise Refused(f"unclosed quote in project .env on line {number}")
            value = value[1:-1]
        os.environ[key] = value


class Jira:
    """Jira Cloud's REST API v2, whose text fields are plain wiki-markup strings."""

    def __init__(self, config):
        _load_project_env()
        self.queue = config["labels"]["queue"]
        self.config = config.get("jira") or {}
        self.project = self.config.get("project_key", "").upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+", self.project):
            raise Refused("set jira.project_key in factory/config.json, e.g. PROJ")
        self.url = self.config.get("url", "").rstrip("/")
        parts = urllib.parse.urlsplit(self.url)
        local = parts.hostname in {"localhost", "127.0.0.1"}
        if not parts.hostname or not (parts.scheme == "https" or (local and parts.scheme == "http")):
            raise Refused("set jira.url in factory/config.json to an https URL, e.g. https://acme.atlassian.net")
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._me = None

    def _request(self, method, path, query=None, body=None):
        email, token = os.environ.get("JIRA_EMAIL"), os.environ.get("JIRA_API_TOKEN")
        if not email or not token:
            raise Refused("set JIRA_EMAIL and JIRA_API_TOKEN in the project .env or environment to use Jira")
        url = f"{self.url}/rest/api/2/{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method=method, headers={
            "Accept": "application/json", "Content-Type": "application/json",
            "Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode(),
        }, data=None if body is None else json.dumps(body).encode())
        for attempt in range(3):
            try:
                with self._opener.open(req, timeout=30) as res:
                    raw = res.read()
                    return json.loads(raw) if raw.strip() else None
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    wait = e.headers.get("Retry-After", "")
                    time.sleep(min(int(wait) if wait.isdigit() else 5, 60))
                    continue
                raise Refused(f"Jira {method} {path} failed: {self._error(e)}") from None
            except (OSError, ValueError) as e:
                raise Refused(f"Jira {method} {path} failed: {getattr(e, 'reason', e)}") from None

    @staticmethod
    def _error(e):
        try:
            data = json.loads(e.read())
            detail = "; ".join([*data.get("errorMessages", []),
                                *(f"{k}: {v}" for k, v in (data.get("errors") or {}).items())])
        except (ValueError, AttributeError, TypeError):
            detail = ""
        if e.code == 401:
            detail = detail or "check JIRA_EMAIL and JIRA_API_TOKEN"
        return f"HTTP {e.code}" + (f": {detail}" if detail else "")

    def _pages(self, path, items, query=None):
        """Every item of a startAt/maxResults/total endpoint."""
        found, start = [], 0
        while True:
            page = self._request("GET", path, {**(query or {}), "startAt": start, "maxResults": 100})
            found += page[items]
            start += len(page[items])
            if not page[items] or start >= page["total"]:
                return found

    def parse(self, arg):
        """PROJ-12, proj-12 or 12; None for anything else, other projects included."""
        m = re.fullmatch(r"(?:([A-Za-z][A-Za-z0-9_]+)-)?([0-9]+)", arg)
        if not m or (m[1] and m[1].upper() != self.project):
            return None
        return f"{self.project}-{int(m[2])}"

    def me(self):
        if self._me is None:
            self._me = self._request("GET", "myself")["accountId"]
        return self._me

    def _allowed(self, account):
        """The operator and jira.trusted_accounts may queue work; "*" trusts everyone."""
        trusted = self.config.get("trusted_accounts", [])
        return "*" in trusted or account in trusted or account == self.me()

    def fetch(self, key):
        i = self._request("GET", f"issue/{key}",
                          {"fields": "summary,description,reporter,creator,labels,status"})
        if i["key"] != key:
            raise Refused(f"{key} was moved to {i['key']}")
        f = i["fields"]
        creator, reporter = f.get("creator") or {}, f.get("reporter") or {}
        author = reporter or creator
        comments = self._pages(f"issue/{key}/comment", "comments", {"orderBy": "created"})
        return {
            "key": key, "title": f["summary"], "body": f.get("description") or "",
            "author": author.get("displayName", "unknown"),
            "trusted": {a["accountId"] for a in (creator, reporter) if a.get("accountId")} | {self.me()},
            "labels": set(f.get("labels") or []),
            "open": f["status"]["statusCategory"]["key"] != "done", "status": f["status"]["name"],
            "url": f"{self.url}/browse/{key}",
            "comments": [self._comment(c) for c in comments],
        }

    def _comment(self, c):
        author, body = c.get("author") or {}, c.get("body") or ""
        # The marker is visible text anyone can type, so it counts only from a trusted account.
        factory = body.startswith(MARKER) and self._allowed(author.get("accountId"))
        return {"author": author.get("displayName", "unknown"), "id": author.get("accountId"),
                "body": body.removeprefix(MARKER) if factory else body,
                "created": c["created"], "factory": factory}

    def list_open(self):
        jql = (f'project = "{self.project}" AND labels = "{self.queue}" '
               "AND statusCategory != Done ORDER BY created ASC")
        found, token = [], None
        while True:
            query = {"jql": jql, "fields": "summary", "maxResults": 100}
            if token:
                query["nextPageToken"] = token
            page = self._request("GET", "search/jql", query)
            found += [{"key": i["key"], "title": i["fields"]["summary"]} for i in page["issues"]]
            token = page.get("nextPageToken")
            if not token:
                return found

    def refusal(self, key):
        """Why this issue's queue label doesn't count, or None.

        Anyone who can edit a Jira issue can label it, so the label alone isn't
        a trust boundary. The changelog says who added it; an issue created with
        the label has no entry, and then its creator did.
        """
        if "*" in self.config.get("trusted_accounts", []):
            return None
        who = None
        for entry in sorted(self._pages(f"issue/{key}/changelog", "values"), key=lambda e: int(e["id"])):
            for item in entry["items"]:
                if item["field"] == "labels":
                    before, after = ((item.get(k) or "").split() for k in ("fromString", "toString"))
                    if self.queue in after and self.queue not in before:
                        who = entry.get("author") or {}
        if who is None:
            who = self._request("GET", f"issue/{key}", {"fields": "creator"})["fields"].get("creator") or {}
        if self._allowed(who.get("accountId")):
            return None
        return (f"{who.get('displayName', 'an unknown account')} ({who.get('accountId')}) added the "
                f"{self.queue} label and isn't in jira.trusted_accounts")

    def comment(self, key, body, factory=True):
        text = to_wiki(body)
        self._request("POST", f"issue/{key}/comment",
                      body={"body": clip(f"{MARKER}\n\n{text}" if factory else text)})

    def label(self, key, add=(), remove=()):
        ops = [{"add": l} for l in add] + [{"remove": l} for l in remove]
        self._request("PUT", f"issue/{key}", body={"update": {"labels": ops}})

    def create(self, title, body):
        return self._request("POST", "issue", body={"fields": {
            "project": {"key": self.project}, "summary": title, "description": clip(to_wiki(body)),
            "issuetype": {"name": self.config.get("issue_type", "Task")}, "labels": [self.queue],
        }})["key"]

    def pr_opened(self, key, pr_url):
        self.comment(key, f"### Factory: needs a human\n\nThe pull request is ready to review: {pr_url}")

    def finish(self, key, pr_url):
        """Jira doesn't see the merge, so say so and move the issue to done_status."""
        self.comment(key, f"### Factory: merged\n\n{pr_url}")
        done = self.config.get("done_status")
        if not done:
            return
        options = self._request("GET", f"issue/{key}/transitions")["transitions"]
        match = [t for t in options if t["to"]["name"].lower() == done.lower()]
        if not match:
            if self.fetch(key)["status"].lower() == done.lower():
                return
            raise Refused(f"{key} has no transition to {done!r}; it can go to: "
                          + (", ".join(t["to"]["name"] for t in options) or "nothing"))
        self._request("POST", f"issue/{key}/transitions", body={"transition": {"id": match[0]["id"]}})


def clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n\n(cut: too long for Jira)"


def _inline(text):
    """One line of Markdown → wiki markup. Braces and brackets are markup in Jira, so escape them."""
    escape = lambda s: re.sub(r"([{}\[\]])", r"\\\1", s)
    out, last = [], 0
    for m in re.finditer(r"`([^`]+)`|\[([^\]]+)\]\((https?://[^)\s]+)\)|\*\*(.+?)\*\*", text):
        out.append(escape(text[last:m.start()]))
        if m[1]:
            out.append("{{" + escape(m[1]) + "}}")
        elif m[2]:
            out.append(f"[{escape(m[2]).replace('|', ' ')}|{m[3]}]")
        else:
            out.append(f"*{_inline(m[4])}*")
        last = m.end()
    return "".join(out) + escape(text[last:])


def to_wiki(markdown):
    """The Markdown the factory's files use, as Jira wiki markup."""
    out, fence = [], None
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            fence = None if fence else "{noformat}"
            out.append("{noformat}")
        elif fence:
            out.append(line.replace("{noformat}", "{ noformat }"))
        elif m := re.match(r"(#{1,6}) +(.*)", line):
            out.append(f"h{len(m[1])}. {_inline(m[2])}")
        elif m := re.match(r"( *)([-*+]|\d+[.)]) +(.*)", line):
            mark = "*" if m[2] in "-*+" else "#"
            out.append(f"{mark * (len(m[1]) // 2 + 1)} {_inline(m[3])}")
        elif m := re.match(r"> ?(.*)", line):
            out.append(f"bq. {_inline(m[1])}" if m[1].strip() else "")
        else:
            out.append(_inline(line))
    if fence:
        out.append("{noformat}")
    return "\n".join(out)
