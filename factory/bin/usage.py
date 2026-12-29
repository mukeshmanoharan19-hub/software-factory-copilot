"""Token counts for the factory's jobs, read from Copilot Chat's debug logs.

Copilot Chat writes these logs when the VS Code setting
`github.copilot.chat.agentDebugLog.fileLogging.enabled` is on. Each chat gets a
folder under `workspaceStorage/<hash>/GitHub.copilot-chat/debug-logs/`:

  main.jsonl                          the chat itself: the factory agent
  runSubagent-<agent>-<session>.jsonl one per subagent it started

Every `llm_request` line carries the token counts the model reported. Nothing
here is estimated: a call without counts is reported as uncounted. `input`
includes `cached`, so a total is input + output.

Copilot deletes old logs and trims long ones, so `merge` keeps what was already
recorded when a log has shrunk. Only counts, model names and times are kept, never
the text of a chat.
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

SETTING = "github.copilot.chat.agentDebugLog.fileLogging.enabled"
COUNTS = ("calls", "input", "cached", "output", "uncounted")
LEAD_MS = 120_000  # the orchestrator's calls that led to `job create` come just before the job starts

ROUND = re.compile(r"\b(?:build|review|final) round:?\s*(\d+)", re.I)
SCRIPT = re.compile(r"factory/bin/(?:job|gate|route)\b")
TARGET = re.compile(r"factory/bin/(?:job\s+(?:create|advance|answer|approve|merge|feedback|reject|agents|sync)"
                    r"|gate|route)\s+[\\\"']*([\w-]+)")
FOLDER = re.compile(r"factory/jobs/([\w-]+)")


# ---- Where the logs are ----------------------------------------------------


def storage_dirs():
    home = Path.home()
    for base in (home / "Library/Application Support", Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")):
        for app in ("Code", "Code - Insiders"):
            yield base / app / "User/workspaceStorage"
    for server in (".vscode-server", ".vscode-server-insiders"):  # SSH, WSL, dev containers
        yield home / server / "data/User/workspaceStorage"


def opened(workspace, repo):
    """True or False when the VS Code window was on this repo or not, None when it can't be told."""
    try:
        uri = json.loads((workspace / "workspace.json").read_text()).get("folder")
    except (OSError, ValueError):
        return None
    if not uri:
        return None  # a multi-root workspace
    folder = Path(os.path.realpath(unquote(urlsplit(uri).path)))
    return folder == repo or folder in repo.parents or repo in folder.parents


def sessions(repo):
    """(folder of one chat, whether its window was on this repo). FACTORY_COPILOT_LOGS
    replaces the search with a list of `debug-logs` folders."""
    override = os.environ.get("FACTORY_COPILOT_LOGS")
    if override is not None:
        found = [(Path(p), None) for p in override.split(os.pathsep) if p]
    else:
        found = [(w / "GitHub.copilot-chat/debug-logs", opened(w, repo))
                 for s in storage_dirs() if s.is_dir() for w in sorted(s.iterdir())]
    for logs, ours in found:
        if ours is not False and logs.is_dir():
            for session in sorted(p for p in logs.iterdir() if p.is_dir()):
                yield session, ours


# ---- Reading a log ---------------------------------------------------------


def events(path, *types):
    """The log's events of these types. Lines are filtered as text first: they can be long."""
    marks = [f'"{t}"'.encode() for t in types]
    with path.open("rb") as f:
        for line in f:
            if any(m in line for m in marks):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue  # the last line can be half written
                if isinstance(e, dict) and e.get("type") in types and isinstance(e.get("attrs"), dict):
                    yield e


def text(value):
    return value if isinstance(value, str) else json.dumps(value)


def prompt(path):
    for e in events(path, "user_message", "llm_request"):
        found = e["attrs"].get("content") or e["attrs"].get("userRequest")
        if found:
            return text(found)
    return ""


def count(n):
    return n if isinstance(n, int) and n >= 0 else 0


def make_run(agent, round_, requests):
    """One agent's usage from its llm_request events, or None if it made no call that counts."""
    models, times = {}, []
    for e in requests:
        a = e["attrs"]
        counted = "inputTokens" in a or "outputTokens" in a
        if not counted and e.get("status") == "error":
            continue  # a failed call
        m = models.setdefault(str(a.get("model") or "unknown"), dict.fromkeys(COUNTS, 0))
        m["calls"] += 1
        m["input"] += count(a.get("inputTokens"))
        m["cached"] += count(a.get("cachedTokens"))
        m["output"] += count(a.get("outputTokens"))
        m["uncounted"] += not counted
        times.append(count(e.get("ts")))
    if not times:
        return None
    started = datetime.fromtimestamp(min(times) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"agent": agent, "round": round_, "started": started, "models": models}


def agent_name(path, known):
    rest = path.stem.removeprefix("runSubagent-")
    named = [n for n in known if rest == n or rest.startswith(n + "-")]
    return max(named, key=len) if named else re.sub(r"-[0-9a-f]{8}-[0-9a-f-]{27}$", "", rest)


def target(args, issues):
    """The job a tool call of the orchestrator is about, or None."""
    m = TARGET.search(args)
    if m:
        ref = m[1]
        for job_id, issue in issues.items():
            if ref in (job_id, issue) or (ref.isdigit() and issue.endswith("-" + ref)):
                return job_id
        return None
    ids = {i for i in FOLDER.findall(args) if i in issues}
    return ids.pop() if len(ids) == 1 else None


def orchestrated(path, issues, seen):
    """Split the factory agent's own calls by the job it was working on. A call belongs to
    the job its tool call names, otherwise to the job before it. {} if this chat never
    ran the factory's scripts."""
    owned, current, factory = [], None, False  # owned: [event, job id]
    for e in events(path, "llm_request", "tool_call"):
        if e["type"] == "llm_request":
            if e.get("spanId") not in seen:
                owned.append([e, current])
            continue
        args = text(e["attrs"].get("args") or "")
        factory = factory or bool(SCRIPT.search(args))
        job_id = target(args, issues)
        if job_id:
            if current is None:
                for pair in owned:
                    pair[1] = job_id
            elif owned:
                owned[-1][1] = job_id
            current = job_id
    out = {}
    for e, job_id in owned if factory else []:
        if job_id:
            out.setdefault(job_id, []).append(e)
    return out


# ---- Jobs ------------------------------------------------------------------


def scan(repo, started, issues):
    """{job id: {log key: run}} for the jobs in `started` ({job id: ISO time}).
    `issues` maps every job id to its issue key, to tell jobs apart."""
    since = {j: datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() * 1000 for j, t in started.items()}
    if not since:
        return {}
    oldest = min(since.values()) / 1000
    known = [p.name.removesuffix(".agent.md") for p in (repo / ".github/agents").glob("*.agent.md")]
    folder = re.compile(re.escape(f"{repo}/factory/jobs/") + r"([\w-]+)")
    out = {j: {} for j in since}
    for session, ours in sessions(repo):
        seen = set()
        for path in sorted(session.glob("runSubagent-*.jsonl")):
            if path.stat().st_mtime < oldest:
                continue
            asked = prompt(path)
            m = folder.search(asked)
            requests = list(events(path, "llm_request"))
            seen.update(e["spanId"] for e in requests if e.get("spanId"))
            # Deleting a job frees its id, so an older log can name an earlier job.
            if not m or m[1] not in since or not requests or count(requests[0].get("ts")) < since[m[1]]:
                continue
            n = ROUND.search(asked)
            run = make_run(agent_name(path, known), int(n[1]) if n else None, requests)
            if run:
                out[m[1]][f"{session.name}/{path.stem}"] = run
        main = session / "main.jsonl"
        if not main.exists() or main.stat().st_mtime < oldest:
            continue
        if not ours and str(repo).encode() not in main.read_bytes():
            continue
        for job_id, requests in orchestrated(main, issues, seen).items():
            if job_id in since:
                run = make_run("factory", None, [e for e in requests
                                                 if count(e.get("ts")) >= since[job_id] - LEAD_MS])
                if run:
                    out[job_id][f"{session.name}/main"] = run
    return out


def total(runs):
    return {k: sum(m[k] for r in runs for m in r["models"].values()) for k in COUNTS}


def merge(old, new):
    """Recorded runs updated with freshly read ones; a run never loses calls."""
    runs = dict(old)
    for key, run in new.items():
        if key not in runs or total([run])["calls"] >= total([runs[key]])["calls"]:
            runs[key] = run
    return dict(sorted(runs.items(), key=lambda kv: (kv[1]["started"], kv[0])))
