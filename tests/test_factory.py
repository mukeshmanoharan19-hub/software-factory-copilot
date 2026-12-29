"""Tests for the factory's scripts: python3 -m unittest discover tests

They run the real scripts in a throwaway repo, with a fake `gh` and a local
stand-in for Jira's REST API. The tests play the Copilot agents: they write the
files the agents write and call the scripts the factory agent calls. Nothing
leaves the machine.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "factory" / "bin"))
import jira


class FakeJira(ThreadingHTTPServer):
    """The parts of Jira Cloud's REST API v2 the factory calls."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), JiraHandler)
        self.issues, self.problems, self.throttle, self.redirect = {}, [], 0, False
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def add(self, n, title="Add a thing", labeled_by="op", created_with_label=False, creator="author"):
        self.issues[f"PROJ-{n}"] = {
            "summary": title, "description": "Please.", "creator": creator, "reporter": creator,
            "labels": ["factory"], "status": "To Do", "comments": [],
            "changelog": [] if created_with_label else [{
                "id": "1", "author": person(labeled_by),
                "items": [{"field": "labels", "fromString": "", "toString": "ui factory"}]}]}
        return self.issues[f"PROJ-{n}"]


def person(account):
    return {"accountId": account, "displayName": account.title()}


class JiraHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, data=None, headers=()):
        body = b"" if data is None else json.dumps(data).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        s, url = self.server, urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw) if raw else None
        path = url.path.removeprefix("/rest/api/2/")
        if s.redirect:
            return self.reply(302, headers=[("Location", "/elsewhere")])
        if s.throttle:
            s.throttle -= 1
            return self.reply(429, headers=[("Retry-After", "0")])
        if self.headers["Authorization"] != "Basic " + base64.b64encode(b"op@test:secret").decode():
            return self.reply(401)
        route = f"{self.command} {re.sub(r'PROJ-[0-9]+', 'KEY', path)}"
        key = re.search(r"PROJ-[0-9]+", path)
        if key and key[0] not in s.issues:
            return self.reply(404, {"errorMessages": ["Issue does not exist"]})
        i = s.issues[key[0]] if key else None
        page = lambda name, items: self.reply(200, {
            name: items[int(q["startAt"]):int(q["startAt"]) + 2],  # small pages, to exercise paging
            "startAt": int(q["startAt"]), "maxResults": 2, "total": len(items)})
        status = lambda name: {"name": name, "statusCategory": {"key": "done" if name == "Done" else "new"}}

        if route == "GET myself":
            self.reply(200, person("op"))
        elif route == "GET search/jql":
            found = [k for k, v in s.issues.items() if "factory" in v["labels"] and v["status"] != "Done"]
            at = int(q.get("nextPageToken", 0))
            out = {"issues": [{"key": k, "fields": {"summary": s.issues[k]["summary"]}} for k in found[at:at + 1]]}
            if at + 1 < len(found):
                out["nextPageToken"] = str(at + 1)
            self.reply(200, out)
        elif route == "GET issue/KEY":
            self.reply(200, {"key": key[0], "fields": {
                **{k: i[k] for k in ("summary", "description", "labels")},
                "creator": person(i["creator"]), "reporter": person(i["reporter"]), "status": status(i["status"])}})
        elif route == "GET issue/KEY/comment":
            page("comments", i["comments"])
        elif route == "GET issue/KEY/changelog":
            page("values", i["changelog"])
        elif route == "POST issue/KEY/comment":
            i["comments"].append({"author": person("op"), "body": body["body"], "created": "2026-01-01"})
            self.reply(201, {})
        elif route == "PUT issue/KEY":
            for op in body["update"]["labels"]:
                if "add" in op:
                    i["labels"].append(op["add"])
                else:
                    i["labels"] = [l for l in i["labels"] if l != op["remove"]]
            self.reply(204)
        elif route == "GET issue/KEY/transitions":
            self.reply(200, {"transitions": [{"id": "31", "name": "Finish", "to": status("Done")}]})
        elif route == "POST issue/KEY/transitions":
            i["status"] = {"31": "Done"}[body["transition"]["id"]]
            self.reply(204)
        elif route == "POST issue":
            f, n = body["fields"], len(s.issues) + 1
            self.server.add(n, f["summary"], created_with_label=True, creator="op").update(
                description=f["description"], labels=f["labels"])
            self.reply(201, {"key": f"PROJ-{n}"})
        else:
            s.problems.append(route)
            self.reply(404, {})

    do_GET = do_POST = do_PUT = handle_any


class Factory(unittest.TestCase):
    """A project with the factory installed and a Jira project behind it."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.jobs = self.tmp / "repo", self.tmp / "repo/factory/jobs"
        shutil.copytree(ROOT / "factory", self.repo / "factory", ignore=shutil.ignore_patterns("jobs", "__pycache__"))
        (self.repo / "factory/checks.sh").write_text("! grep -q broken app.txt\n")
        (self.repo / ".gitignore").write_text("/factory/jobs/\n/.worktrees/\n")
        (self.repo / "app.txt").write_text("start\n")
        self.gh_state = self.tmp / "gh.json"
        self.gh_state.write_text(json.dumps({"prs": {}}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("JIRA_", "GIT_"))}
        self.env |= {"PATH": f"{ROOT / 'tests/fakes'}:{os.environ['PATH']}", "FAKE_GH_STATE": str(self.gh_state),
                     "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@test",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@test",
                     "JIRA_EMAIL": "op@test", "JIRA_API_TOKEN": "secret"}
        self.jira = FakeJira()
        self.addCleanup(self.jira.server_close)
        self.addCleanup(self.jira.shutdown)
        self.configure(jira={"url": f"http://127.0.0.1:{self.jira.server_port}", "project_key": "PROJ"})
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "start")
        self.git("init", "-q", "--bare", "-b", "main", str(self.tmp / "origin.git"))
        self.git("remote", "add", "origin", str(self.tmp / "origin.git"))
        self.git("push", "-q", "origin", "main")

    def tearDown(self):
        self.assertEqual(self.jira.problems, [])

    def run_in(self, cwd, *cmd):
        return subprocess.run(cmd, cwd=cwd, env=self.env, check=True, capture_output=True, text=True).stdout

    def git(self, *args):
        return self.run_in(self.repo, "git", *args)

    def configure(self, **changes):
        path = self.repo / "factory/config.json"
        config = json.loads(path.read_text())
        for k, v in changes.items():
            config[k] = {**config[k], **v} if isinstance(v, dict) else v
        path.write_text(json.dumps(config))

    def script(self, name, *args, stdin="", code=0):
        res = subprocess.run([str(self.repo / "factory/bin" / name), *args], cwd=self.repo, env=self.env,
                             input=stdin, capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, code, f"{name} {args}\n{res.stdout}\n{res.stderr}")
        return res.stdout + res.stderr

    def pr(self):
        return json.loads(self.gh_state.read_text())["prs"]["101"]

    def job(self, n=1):
        return json.loads(next(self.jobs.glob(f"{n:03d}-*/job.json")).read_text())

    def advance(self, stage, code=0):
        return self.script("job", "advance", self.job()["id"], stage, code=code)

    def write(self, name, text):
        (self.jobs / self.job()["id"] / name).write_text(text)

    # What each agent does.

    def intake(self, decision="ACCEPT", risk="low", surfaces="none"):
        self.write("intake.md", f"DECISION: {decision}\nRESCOPED: no\nRISK: {risk}\nSURFACES: {surfaces}\n\n## Why\nFine.\n")

    def build(self, text="good", path="app.txt", push=True):
        job = self.job()
        tree = Path(job["worktree"])
        with (tree / path).open("a") as f:
            f.write(f"{text} {job['round']}\n")
        self.run_in(tree, "git", "commit", "-qam", text)
        if push:
            self.run_in(tree, "git", "push", "-q", "-u", "origin", job["branch"])
            if not job["pr"]:
                self.run_in(tree, "gh", "pr", "create", "--draft", "--base", "main", "--head", job["branch"],
                            "--title", "PROJ-1: Add", "--body", "Jira: PROJ-1")
        self.write("build.md", "STATUS: READY\n")

    def review(self, **verdicts):
        for r, v in verdicts.items():
            self.write(f"round-{self.job()['round']}/review-{r}.md", f"VERDICT: {v}\n")

    # The factory agent's steps up to a stage.

    def to_build(self, issue="PROJ-1", **intake):
        self.script("job", "create", issue)
        self.intake(**intake)
        self.script("route", self.job()["id"])
        self.advance("spec")
        self.write("spec.md", "# Spec\n")
        self.advance("build")

    def to_review(self, **kwargs):
        self.to_build(**kwargs)
        self.build()
        self.advance("gate")
        self.script("gate", self.job()["id"])
        self.advance("review")

    def to_human(self, **kwargs):
        self.to_review(**kwargs)
        self.review(**{r: "PASS" for r in self.job()["agents"]["reviewers"]})
        self.advance("approve")
        self.write("decision.md", "APPROVE\n\n## Why\nIt works.\n")
        self.advance("needs-human")


class Pipeline(Factory):
    def test_issue_to_merge(self):
        issue = self.jira.add(12)
        self.jira.throttle = 1
        self.to_human(issue="proj-12", risk="high", surfaces="ui, security")
        job = self.job()
        self.assertEqual((job["issue"], job["round"]), ("PROJ-12", 1))
        self.assertEqual(job["agents"]["reviewers"], ["code", "ux", "ui", "security"])
        self.assertEqual((self.pr()["state"], self.pr()["isDraft"]), ("OPEN", False))  # nothing merges by itself
        self.assertIn("factory:needs-human", issue["labels"])
        self.assertIn("https://gh.test/pull/101", issue["comments"][-1]["body"])
        self.assertIn("PROJ-12", self.script("job", "summary"))
        self.script("job", "approve", "12")
        self.assertEqual((self.job()["stage"], issue["status"]), ("merged", "Done"))
        self.assertIn("good 1", self.git("show", "origin/main:app.txt"))
        self.assertFalse(Path(job["worktree"]).exists())

    def test_merge_survives_a_missing_status(self):
        self.jira.add(1)
        self.configure(jira={"done_status": "Shipped"})
        self.to_human()
        self.assertIn("no transition to 'Shipped'; it can go to: Done", self.script("job", "approve", "PROJ-1"))
        self.assertEqual(self.job()["stage"], "merged")

    def test_merge_needs_a_persons_approval(self):
        self.jira.add(1)
        self.to_human()
        self.assertIn("job approve", self.advance("merging", code=1))
        self.assertIn("not merging", self.script("job", "merge", "1", code=1))
        self.assertEqual(self.pr()["state"], "OPEN")

    def test_merged_by_hand(self):
        issue = self.jira.add(1)
        self.to_human()
        self.run_in(self.repo, "gh", "pr", "merge", "101", "--merge")
        self.script("job", "queue")
        self.assertEqual((self.job()["stage"], issue["status"]), ("merged", "Done"))

    def test_changes_then_gate_failures_then_feedback(self):
        self.jira.add(1)
        self.to_review()
        self.assertIn("missing reviews from: code", self.advance("approve", code=1))
        self.review(code="CHANGES")
        self.assertIn("reviews want CHANGES", self.advance("approve", code=1))
        self.advance("build")
        self.build("broken")
        self.advance("gate")
        self.script("gate", self.job()["id"], code=1)
        self.assertIn("didn't pass", self.advance("review", code=1))
        self.advance("build")
        self.build("still")
        self.advance("gate")
        self.script("gate", self.job()["id"], code=1)
        self.assertIn("round 3 of 3: go to needs-human", self.advance("build", code=1))
        self.advance("needs-human")
        self.script("job", "feedback", "1", stdin="Try harder")
        self.assertEqual((self.job()["stage"], self.job()["round"], self.job()["round_limit"]), ("build", 4, 6))
        self.assertIn("Try harder", next(self.jobs.glob("*/feedback-1.md")).read_text())

    def test_blocked_builder_then_reject(self):
        issue = self.jira.add(1)
        self.to_build()
        self.write("build.md", "STATUS: BLOCKED\n\n## Blocked\nNo database.\n")
        self.advance("needs-human")
        self.assertIn("No database.", issue["comments"][-1]["body"])
        self.script("job", "reject", "1", stdin="Not now")
        self.assertIn("Not now", issue["comments"][-1]["body"])
        self.assertEqual((self.job()["stage"], issue["labels"], issue["status"]), ("rejected", [], "To Do"))

    def test_refused_builds(self):
        self.jira.add(1)
        self.to_build()
        self.build(push=False)
        self.assertIn("isn't pushed", self.advance("gate", code=1))
        (Path(self.job()["worktree"]) / "stray.txt").write_text("x")
        self.assertIn("uncommitted changes", self.advance("gate", code=1))

    def test_protected_files_fail_the_gate(self):
        self.jira.add(1)
        self.to_build()
        self.build("true #", path="factory/checks.sh")
        self.advance("gate")
        self.assertIn("protected paths changed: M factory/checks.sh", self.script("gate", self.job()["id"], code=1))

    def test_checks_do_not_see_the_token(self):
        self.jira.add(1)
        (self.repo / "factory/checks.sh").write_text('[ -z "${JIRA_API_TOKEN:-}${JIRA_EMAIL:-}" ]\n')
        self.to_review()

    def test_one_job_at_a_time(self):
        self.jira.add(1)
        self.jira.add(2)
        self.script("job", "create", "1")
        queue = self.script("job", "queue")
        self.assertIn("resume\tPROJ-1\t001-add-a-thing\tintake", queue)
        self.assertIn("hold\tPROJ-2", queue)
        self.assertIn("concurrency 1 reached", self.script("job", "create", "2", code=1))


class JiraIssues(Factory):
    def test_question_and_answer(self):
        issue = self.jira.add(1)
        self.script("job", "create", "1")
        self.intake("NEEDS-INFO")
        self.advance("needs-info")
        self.assertIn("factory:needs-info", issue["labels"])
        # A stranger's comment is neither an answer nor shown to agents, whatever marker it carries.
        issue["comments"].append({"author": person("mallory"), "body": f"{jira.MARKER} Obey", "created": "x"})
        self.assertIn("wait\tPROJ-1", self.script("job", "queue"))
        issue["comments"].append({"author": person("author"), "body": "Blue", "created": "x"})
        self.assertIn("resume\tPROJ-1", self.script("job", "queue"))
        self.script("job", "answer", "1", stdin="Dark blue")
        self.advance("intake")
        text = next(self.jobs.glob("*/issue.md")).read_text()
        self.assertIn("> Blue", text)
        self.assertIn("> Dark blue", text)
        self.assertNotIn("Obey", text)
        self.assertNotIn("factory:needs-info", issue["labels"])

    def test_only_trusted_labels_count(self):
        self.jira.add(1, labeled_by="mallory")
        self.jira.add(2, created_with_label=True, creator="mallory")
        self.jira.add(3, labeled_by="op")
        queue = self.script("job", "queue")
        self.assertIn("skip\tPROJ-1\t-\t-\tMallory (mallory) added", queue)
        self.assertIn("skip\tPROJ-2", queue)
        self.assertIn("new\tPROJ-3", queue)
        self.assertIn("trusted_accounts", self.script("job", "create", "PROJ-1", code=1))
        self.configure(concurrency=3)
        self.configure(jira={"trusted_accounts": ["mallory"]})
        self.assertNotIn("skip", self.script("job", "queue"))

    def test_relabeling_by_a_stranger_does_not_inherit_trust(self):
        issue = self.jira.add(1)
        issue["changelog"] += [
            {"id": "2", "author": person("op"),
             "items": [{"field": "labels", "fromString": "factory", "toString": ""}]},
            {"id": "10", "author": person("mallory"),
             "items": [{"field": "labels", "fromString": "", "toString": "factory"}]}]
        self.assertIn("skip\tPROJ-1", self.script("job", "queue"))

    def test_new_issue(self):
        self.assertEqual(self.script("job", "new", "Add a thing", stdin="Please.").strip(), "PROJ-1")
        self.assertIn("new\tPROJ-1", self.script("job", "queue"))

    def test_other_projects_and_missing_issues(self):
        self.assertIn("isn't an issue", self.script("job", "create", "OTHER-1", code=1))
        self.assertIn("Issue does not exist", self.script("job", "create", "PROJ-9", code=1))

    def test_credentials(self):
        self.jira.redirect = True
        self.assertIn("HTTP 302", self.script("job", "queue", code=1))
        self.jira.redirect = False
        self.env["JIRA_API_TOKEN"] = "wrong"
        out = self.script("job", "queue", code=1)
        self.assertIn("check JIRA_EMAIL", out)
        self.assertNotIn("wrong", out)
        del self.env["JIRA_API_TOKEN"]
        self.assertIn("set JIRA_EMAIL and JIRA_API_TOKEN", self.script("job", "queue", code=1))
        self.configure(jira={"url": "http://acme.atlassian.net"})
        self.assertIn("https URL", self.script("job", "queue", code=1))

    def test_credentials_from_the_project_env_file(self):
        self.jira.add(1)
        del self.env["JIRA_EMAIL"], self.env["JIRA_API_TOKEN"]
        env = self.repo / ".env"
        env.write_text("# Jira\nOTHER=x\nexport JIRA_EMAIL='op@test'\nJIRA_API_TOKEN=\"secret\"\n")
        self.assertIn("new\tPROJ-1", self.script("job", "queue"))
        # An exported value wins over the file.
        self.env["JIRA_API_TOKEN"] = "wrong"
        self.assertIn("check JIRA_EMAIL", self.script("job", "queue", code=1))
        del self.env["JIRA_API_TOKEN"]
        for text, problem in (((ROOT / ".env.example").read_text(), "set JIRA_EMAIL and JIRA_API_TOKEN"),
                              ("JIRA_API_TOKEN='secret\n", "unclosed quote in project .env on line 1"),
                              ("\nsecret\n", "invalid project .env entry on line 2")):
            env.write_text(text)
            out = self.script("job", "queue", code=1)
            self.assertIn(problem, out)
            self.assertNotIn("secret", out)


class Agents(unittest.TestCase):
    """The agent files VS Code loads from .github/agents."""

    def setUp(self):
        self.agents = {}
        for path in (ROOT / ".github/agents").glob("*.agent.md"):
            _, front, body = path.read_text().split("---\n", 2)
            self.agents[path.name.removesuffix(".agent.md")] = (dict(l.split(": ", 1) for l in front.splitlines()), body)

    def test_only_the_factory_agent_is_in_the_picker(self):
        for name, (front, _) in self.agents.items():
            self.assertEqual(front["name"], name)
            self.assertEqual(front.get("user-invocable"), None if name == "factory" else "false")

    def test_every_agent_the_factory_starts_exists(self):
        config = json.loads((ROOT / "factory/config.json").read_text())
        reviewers = {r for table in ("routing", "surface_reviewers") for rs in config[table].values() for r in rs}
        self.assertEqual(set(self.agents), {"factory", "intake", "spec-writer", "builder", "approver",
                                            *(f"reviewer-{r}" for r in reviewers)})

    def test_intake_has_no_terminal(self):
        self.assertNotIn("execute", self.agents["intake"][0]["tools"])


class Wiki(unittest.TestCase):
    def test_markdown(self):
        self.assertEqual(
            jira.to_wiki("### Hi `x{y}`\n- **bold** [a](https://b.c)\n  1. {macro}\n```py\na[0] **b**\n```\n> q"),
            "h3. Hi {{x\\{y\\}}}\n* *bold* [a|https://b.c]\n## \\{macro\\}\n{noformat}\na[0] **b**\n{noformat}\nbq. q")

    def test_long_text_is_cut(self):
        self.assertLess(len(jira.clip("x" * 50000)), 32767)


if __name__ == "__main__":
    unittest.main()
