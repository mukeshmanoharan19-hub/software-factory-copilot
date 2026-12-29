"""Tests for the factory's scripts: python3 -m unittest discover tests

They run the real scripts in a throwaway repo, with a fake `gh` and a local
stand-in for Jira's REST API. The tests play the Copilot agents: they write the
files the agents write and call the scripts the factory agent calls. Nothing
leaves the machine.
"""

import base64
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "factory" / "bin"))
import jira
import usage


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
                     "JIRA_EMAIL": "op@test", "JIRA_API_TOKEN": "secret",
                     "FACTORY_COPILOT_LOGS": str(self.tmp / "debug-logs"),
                     "COPILOT_HOME": str(self.tmp / "copilot")}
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


def call(input=0, output=0, cached=0, model="gpt-5", ts=None, **event):
    """A model call as Copilot Chat's debug log records it."""
    attrs = {"model": model, "inputTokens": input, "outputTokens": output, "cachedTokens": cached}
    return {"ts": ts or int(time.time() * 1000) + 1000, "type": "llm_request", "status": "ok", "attrs": attrs, **event}


def tool(command):
    return {"ts": int(time.time() * 1000) + 1000, "type": "tool_call", "name": "run_in_terminal",
            "attrs": {"args": json.dumps({"command": command})}}


calls = itertools.count()


def host_call(agent_id, input=0, output=0, cached=0):
    """A model call as Copilot's agent host records it."""
    return agent_id, "session.usage_record", {"usage": {
        "model": "gpt-5", "inputTokens": input, "outputTokens": output, "cacheReadTokens": cached,
        "accounting": {"usageId": f"call-{next(calls)}"}}}


class Tokens(Factory):
    """The tests write the logs Copilot would."""

    def log(self, name, *events, session="chat-1"):
        path = self.tmp / "debug-logs" / session / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        return path

    def subagent(self, agent, *calls, ask="", job=None, child="11111111-2222-3333-4444-555555555555", **kwargs):
        header = f"Job: {job or self.job()['id']}. Job folder: {self.repo}/factory/jobs/{job or self.job()['id']}/. {ask}"
        return self.log(f"runSubagent-{agent}-{child}",
                        {"ts": 1, "type": "user_message", "attrs": {"content": header}}, *calls, **kwargs)

    def usage(self, n=1):
        return json.loads((self.jobs / self.job(n)["id"] / "usage.json").read_text())

    def tokens(self, n=1):
        t = self.job(n)["tokens"]
        return t and (t["calls"], t["input"], t["cached"], t["output"])

    def test_counts_by_agent_and_round(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        self.assertIsNone(self.job()["tokens"])
        self.subagent("spec-writer", call(100, 10, 40), call(200, 20, model="claude"))
        self.subagent("reviewer-code", call(50, 5), ask="Review round 2.")
        self.script("job", "sync", "PROJ-1")
        self.assertEqual(self.tokens(), (3, 350, 40, 35))
        runs = {r["agent"]: r for r in self.usage()["runs"].values()}
        self.assertEqual({a: r["round"] for a, r in runs.items()}, {"spec-writer": None, "reviewer-code": 2})
        self.assertEqual(set(runs["spec-writer"]["models"]), {"gpt-5", "claude"})
        self.assertIn("385", self.script("job", "summary"))
        out = self.script("job", "usage", "1")
        self.assertRegex(out, r"reviewer-code +2 +gpt-5 +1 +50 +0 +5 +55")
        self.assertRegex(out, r"total +3 +350 +40 +35 +385")

    def test_the_orchestrators_calls_go_to_the_job_it_works_on(self):
        self.configure(concurrency=2)
        self.jira.add(1), self.jira.add(2)
        self.script("job", "create", "PROJ-1")
        self.script("job", "create", "PROJ-2")
        two = self.job(2)["id"]
        self.log("main", {"ts": 1, "type": "user_message", "attrs": {"content": str(self.repo)}},
                 call(1), tool("factory/bin/job queue"), call(10), tool("factory/bin/job create PROJ-1"), call(100),
                 call(1000), tool(f"cd {self.repo} && factory/bin/job advance {two} spec"), call(10000),
                 tool('factory/bin/job feedback "2" <<EOF\nlike PROJ-1\nEOF'))
        self.script("job", "usage")
        self.assertEqual((self.tokens(1)[1], self.tokens(2)[1]), (111, 11000))

    def test_other_chats_do_not_count(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        job = self.job()["id"]
        self.log("main", call(5), {"type": "tool_call", "attrs": {"args": f"{self.repo}/factory/jobs/{job}/spec.md"}})
        self.log("main", call(5), tool(f"factory/bin/job sync {job}"), session="another-repo")
        self.log("runSubagent-builder-1", {"type": "user_message", "attrs": {
            "content": f"Job folder: /another/repo/factory/jobs/{job}/"}}, call(5), session="another-repo")
        self.subagent("builder", call(5, ts=1000), session="deleted-job-with-this-id")
        self.assertIn(usage.SETTING, self.script("job", "usage", "1"))
        self.assertIsNone(self.job()["tokens"])

    def test_counts_survive_trimmed_and_deleted_logs(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        path = self.subagent("intake", call(100), call(200))
        self.script("job", "usage")
        self.subagent("intake", call(200))
        self.script("job", "usage")
        self.assertEqual(self.tokens()[:2], (2, 300))
        path.unlink()
        self.script("job", "sync", "1")
        self.assertEqual(self.tokens()[:2], (2, 300))
        self.subagent("intake", call(100), call(200), call(300))
        self.script("job", "sync", "1")
        self.assertEqual(self.tokens()[:2], (3, 600))

    def test_calls_without_counts_and_bad_lines(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        bare = {"attrs": {"model": "gpt-5"}}
        path = self.subagent("intake", call(100), call(**bare), call(**bare, status="error"))
        with path.open("a") as f:
            f.write('{"type":"llm_request","attrs":{"inputTok')
        self.assertIn("1 calls reported no token counts", self.script("job", "usage"))
        self.assertEqual(self.tokens()[:2], (2, 100))

    def test_a_failure_to_count_does_not_stop_a_job(self):
        self.jira.add(1)
        self.to_build()
        self.write("usage.json", "not json")
        self.build()
        self.assertIn("token usage wasn't updated", self.advance("gate"))
        self.assertEqual(self.job()["stage"], "gate")

    def host_log(self, *events, session="host-1", cwd=None):
        """A chat's log as Copilot's agent host writes it. `events` are (agent id, type, data[, time])."""
        path = self.tmp / "copilot/session-state" / session / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        later = datetime.fromtimestamp(time.time() + 1, timezone.utc).isoformat(timespec="milliseconds")
        lines = [(None, "session.start", {"context": {"cwd": str(cwd or self.repo)}}), *events]
        path.write_text("".join(json.dumps({
            "id": str(i), "type": e[1], "data": e[2], "timestamp": (e[3] if len(e) > 3 else later).replace("+00:00", "Z"),
            **({"agentId": e[0]} if e[0] else {})}) + "\n" for i, e in enumerate(lines)))

    def host_agent(self, agent_id, name, ask, *calls):
        return [(agent_id, "subagent.started", {"agentName": name}), (agent_id, "user.message", {"content": ask}),
                *(host_call(agent_id, *c) for c in calls)]

    def test_agent_host_logs(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        shutil.copytree(ROOT / ".github/agents", self.repo / ".github/agents")
        ask = f"Job folder: {self.repo}/factory/jobs/{self.job()['id']}/. Build round "
        same = host_call("b", 100, 10, 40)
        self.host_log(
            host_call(None, 1),  # the chat only hands over to a factory agent
            *self.host_agent("f", "factory", "Run the software factory", (1000, 1)),
            ("f", "tool.execution_start", {"arguments": {"command": "factory/bin/job create PROJ-1"}}),
            *self.host_agent("b", "builder", ask + "1"), same, same,
            ("b", "user.message", {"content": ask + "2"}), host_call("b", 200, 20),
            *self.host_agent("a", "approver", "Approve the factory job PROJ-1", (5000, 5)))
        self.script("job", "usage")
        self.assertEqual(self.tokens(), (4, 6300, 40, 36))
        self.assertEqual(sorted((r["agent"], r["round"] or 0) for r in self.usage()["runs"].values()),
                         [("approver", 0), ("builder", 1), ("builder", 2), ("factory", 0)])
        self.script("job", "usage")
        self.assertEqual(self.tokens()[0], 4)

    def test_other_agent_host_chats_do_not_count(self):
        self.jira.add(1)
        self.script("job", "create", "PROJ-1")
        ask = f"Job folder: {self.repo}/factory/jobs/{self.job()['id']}/"
        self.host_log((None, "user.message", {"content": "What is PROJ-1 about?"}), host_call(None, 5))
        self.host_log(*self.host_agent("b", "builder", ask, (5,)), session="another-repo", cwd=self.tmp / "other")
        self.host_log(*self.host_agent("b", "builder", ask), (*host_call("b", 5), "2020-01-01T00:00:00.000Z"),
                      session="deleted-job-with-this-id")
        self.script("job", "usage")
        self.assertIsNone(self.job()["tokens"])

    def test_finds_the_logs_of_this_repos_windows(self):
        storage = self.tmp / "config/Code/User/workspaceStorage"
        for name, folder in (("a", self.repo), ("b", self.tmp / "other"), ("c", self.repo / "sub dir")):
            (storage / name / "GitHub.copilot-chat/debug-logs/chat").mkdir(parents=True)
            (storage / name / "workspace.json").write_text(json.dumps({"folder": folder.as_uri()}))
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.pop("FACTORY_COPILOT_LOGS", None)
        os.environ.update(HOME=str(self.tmp), XDG_CONFIG_HOME=str(self.tmp / "config"))
        found = [s.relative_to(storage).parts[0] for s, ours in usage.sessions(self.repo) if ours]
        self.assertEqual(found, ["a", "c"])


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


class Update(unittest.TestCase):
    """factory/bin/update in a project installed from a local stand-in for the source repository."""

    AGENT = ".github/agents/intake.agent.md"

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@test",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@test"}
        self.up, self.repo = self.tmp / "up", self.tmp / "repo"
        for d in (self.up, self.repo):
            shutil.copytree(ROOT / "factory", d / "factory", ignore=shutil.ignore_patterns("jobs", "__pycache__"))
            shutil.copytree(ROOT / ".github", d / ".github")
            shutil.copy(ROOT / ".env.example", d)
            (d / self.AGENT).write_text("one\ntwo\nthree\nfour\nfive\n")
            self.git(d, "init", "-q", "-b", "main")
        (self.up / "README.md").write_text("not installed\n")
        self.first = self.commit(self.up)
        (self.repo / "factory/checks.sh").write_text("true\n")
        self.set_config(self.repo, lambda c: c["jira"].update(url="https://acme.atlassian.net", project_key="AC"))
        self.record(commit=self.first)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, cwd):
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-qm", "change")
        return self.git(cwd, "rev-parse", "HEAD")

    def record(self, **extra):
        (self.repo / "factory/upstream.json").write_text(json.dumps({"repo": str(self.up), "branch": "main", **extra}))
        self.commit(self.repo)

    def set_config(self, root, change):
        config = json.loads((root / "factory/config.json").read_text())
        change(config)
        (root / "factory/config.json").write_text(json.dumps(config, indent=2) + "\n")

    def edit(self, root, old, new, path=AGENT):
        f = root / path
        self.assertIn(old, f.read_text())
        f.write_text(f.read_text().replace(old, new, 1))

    def update(self, *args, code=0):
        res = subprocess.run(["factory/bin/update", *args], cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, code, res.stdout + res.stderr)
        return res.stdout + res.stderr

    def test_merges_upstream_and_keeps_the_projects_changes(self):
        self.edit(self.repo, "five", "our five")
        self.commit(self.repo)
        self.edit(self.up, "one", "new one")
        (self.up / "factory/bin/extra").write_text("#!/bin/sh\n")
        (self.up / "factory/bin/extra").chmod(0o755)
        (self.up / "factory/bin/route").unlink()
        (self.up / "factory/checks.sh").write_text("false\n")
        (self.up / ".env.example").write_text("JIRA_EMAIL=\nJIRA_API_TOKEN=\nNEW_KEY=\n")
        self.edit(self.up, '"""Pull', '"""Now pull', "factory/bin/update")  # it can replace itself
        self.set_config(self.up, lambda c: (c.update(max_rounds=5), c["jira"].update(url="x", extra=1)))
        head = self.commit(self.up)
        before = self.git(self.repo, "rev-parse", "HEAD")

        said = self.update()
        self.assertEqual((self.repo / self.AGENT).read_text(), "new one\ntwo\nthree\nfour\nour five\n")
        self.assertTrue(os.access(self.repo / "factory/bin/extra", os.X_OK))
        self.assertTrue(os.access(self.repo / "factory/bin/update", os.X_OK))
        self.assertIn("Now pull", (self.repo / "factory/bin/update").read_text())
        self.assertFalse((self.repo / "factory/bin/route").exists())
        self.assertFalse((self.repo / "README.md").exists())
        self.assertEqual((self.repo / "factory/checks.sh").read_text(), "true\n")
        self.assertIn("NEW_KEY=", (self.repo / ".env.example").read_text())
        config = json.loads((self.repo / "factory/config.json").read_text())
        self.assertEqual((config["max_rounds"], config["jira"]["url"], config["jira"]["project_key"], config["jira"]["extra"]),
                         (5, "https://acme.atlassian.net", "AC", 1))
        self.assertIn("kept your `jira.url`", said)
        self.assertEqual(json.loads((self.repo / "factory/upstream.json").read_text())["commit"], head)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)  # nothing committed
        self.assertIn("Already up to date", self.update())

    def test_a_conflict_changes_nothing_until_the_user_chooses(self):
        self.edit(self.repo, "two", "our two")
        self.commit(self.repo)
        self.edit(self.up, "two", "their two")
        self.edit(self.up, "five", "new five")
        self.edit(self.up, "#", "##", "factory/bin/route")
        self.commit(self.up)
        said = self.update(code=2)
        self.assertIn("our two", said)
        self.assertIn("their two", said)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.update("--mine", self.AGENT)
        self.assertEqual((self.repo / self.AGENT).read_text(), "one\nour two\nthree\nfour\nnew five\n")
        self.git(self.repo, "reset", "-q", "--hard")
        self.update("--theirs", self.AGENT)
        self.assertEqual((self.repo / self.AGENT).read_text(), "one\ntheir two\nthree\nfour\nnew five\n")

    def test_an_install_without_a_record_finds_its_version(self):
        self.edit(self.up, "one", "new one")
        self.commit(self.up)
        self.edit(self.repo, "five", "our five")
        self.record()
        self.assertIn(self.first[:7], self.update())
        self.assertEqual((self.repo / self.AGENT).read_text(), "new one\ntwo\nthree\nfour\nour five\n")

    def test_refuses_uncommitted_changes_and_running_jobs(self):
        self.edit(self.up, "one", "new one")
        self.commit(self.up)
        self.edit(self.repo, "five", "our five")
        self.assertIn("uncommitted changes", self.update(code=1))
        self.commit(self.repo)
        job = self.repo / "factory/jobs/001-x/job.json"
        job.parent.mkdir(parents=True)
        job.write_text(json.dumps({"id": "001-x", "stage": "build"}))
        self.assertIn("a job is running", self.update(code=1))
        job.write_text(json.dumps({"id": "001-x", "stage": "needs-human"}))
        self.update()

    def test_refuses_in_the_source_repository(self):
        self.git(self.repo, "remote", "add", "origin", str(self.up))
        self.assertIn("own repository", self.update(code=1))

    def test_the_installer_copies_every_file_updates_manage(self):
        listed = (ROOT / "INSTALL.md").read_text().split("```")[1].split()
        files = [p.relative_to(ROOT).as_posix() for d in ("factory", ".github") for p in (ROOT / d).rglob("*") if p.is_file()]
        self.assertEqual(sorted(listed), sorted([".env.example", *(
            f for f in files if "__pycache__" not in f and not f.startswith("factory/jobs/"))]))


class Wiki(unittest.TestCase):
    def test_markdown(self):
        self.assertEqual(
            jira.to_wiki("### Hi `x{y}`\n- **bold** [a](https://b.c)\n  1. {macro}\n```py\na[0] **b**\n```\n> q"),
            "h3. Hi {{x\\{y\\}}}\n* *bold* [a|https://b.c]\n## \\{macro\\}\n{noformat}\na[0] **b**\n{noformat}\nbq. q")

    def test_long_text_is_cut(self):
        self.assertLess(len(jira.clip("x" * 50000)), 32767)


if __name__ == "__main__":
    unittest.main()
