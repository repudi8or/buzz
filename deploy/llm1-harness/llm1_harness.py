#!/usr/bin/env python3
"""llm1-harness: harness self-improvement for the llm1 Buzz agents.

Loosely after google-research/harness2: the model is fixed; the *harness*
(the agent's role prompt) is improved by replaying real past work as scored
tasks, proposing prompt edits, probing them on held-out tasks, and proposing
the winner to the owner. Nothing is adopted without `approve`.

Benchmark: commits of enerlogic-app, each with a task brief and real review
findings curated from Buzz (bench/<sha>/{brief.md,review.md,meta.json}).

Roles and scores (0..1):
  dev      implement the brief on the parent snapshot; scored by the commit's
           own tests that fail on the parent and pass on the commit ("target
           tests"), minus regressions of tests that passed on both.
  tester   write tests for the change (commit with its tests removed); scored
           by tests that pass on the commit and fail on the parent.
  optimus  review the change; a local-model judge matches the review against
           the real findings raised on the PR.

Every agent run AND every scoring run that executes agent-written code runs as
buzz-agents inside the same systemd sandbox as the live agents. Probes use an
unreachable relay (no posting) and no memory.

Run as root (the systemd service does); use `sudo llm1-harness ...` by hand.
"""

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# --- configuration -----------------------------------------------------------
REPO = Path("/srv/buzz-agents/repos/enerlogic-app")
DEPS = Path("/srv/buzz-agents/cache/enerlogic-deps/node_modules")
STATE = Path("/var/lib/llm1-harness")
BENCH = STATE / "bench" / "enerlogic-v1"
WORK = STATE / "work"
ROUNDS = STATE / "rounds"
PROPOSALS = STATE / "proposals"
LESSONS = STATE / "lessons.md"
AGENTS_ETC = Path("/etc/buzz-agents")
AGENT_HOMES = Path("/var/lib/buzz-agents")
ACP = "/opt/buzz/bin/buzz-acp"
BUZZ = "/usr/local/bin/buzz"
LLAMA = "http://127.0.0.1:43210/v1/chat/completions"
MODEL = "localmodel"
RUN_USER = "buzz-agents"
HARNESS_CHANNEL_FILE = STATE / "channel-id"
IMPROVER_ENV = AGENTS_ETC / "llm1_improver.env"

ROLES = {"dev": "llm1_dev", "tester": "llm1_tester", "optimus": "llm1_optimus"}
ROTATION = ["dev", "tester", "optimus"]  # one role per night
TASK_TIMEOUT_S = 1200
TEST_TIMEOUT_S = 300
MAX_PROMPT_BYTES = 8000
ADOPT_MARGIN = 0.10  # mean held-out score gain required to propose
TEST_RE = re.compile(r"\.test\.tsx?$")
PROTECTED_SECTION = "## Replying in Buzz"

OFFLINE_PREAMBLE = (
    "OFFLINE BENCHMARK TASK. Buzz is unavailable in this run: do not post messages or use "
    "Buzz tools, and ignore any instruction to reply via Buzz. Your current directory is a git "
    "repository of the enerlogic-app codebase (Next.js/TypeScript). Dependencies are installed; "
    "run tests with `TZ=UTC npx vitest run <test paths>`. Do not commit. Do not look for the "
    "solution in git history; there is none.\n\n"
)


def log(msg):
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def sh(cmd, **kw):
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)


def wgit(repo, *args):
    """git in a workspace owned by buzz-agents (we run as root)."""
    return sh(["git", "-c", "safe.directory=*", *args], cwd=repo).stdout


def git(*args):
    return sh(["git", "-C", str(REPO), *args]).stdout


# --- snapshots ---------------------------------------------------------------
def extract(rev, dest: Path):
    """Write the tree of `rev` into dest (no history)."""
    # tar, not tarfile: the repo has a symlink pointing outside the tree
    # (AGENTS.md -> ../AGENTS.md), which tarfile's safe filter rejects.
    archive = subprocess.Popen(["git", "-C", str(REPO), "archive", rev], stdout=subprocess.PIPE)
    sh(["tar", "-x", "-C", str(dest)], stdin=archive.stdout)
    archive.stdout.close()
    if archive.wait() != 0:
        raise RuntimeError(f"git archive {rev} failed")


def changed_files(sha):
    out = git("diff", "--name-status", f"{sha}^", sha)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        rows.append((parts[0][0], parts[-1], parts[1] if parts[0][0] == "R" else None))
    return rows


def test_files(sha):
    return [p for st, p, _ in changed_files(sha) if st != "D" and TEST_RE.search(p)]


def file_at(rev, path):
    r = subprocess.run(["git", "-C", str(REPO), "show", f"{rev}:{path}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def init_repo(d: Path):
    (d / "node_modules").unlink(missing_ok=True)
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=bench", "-c", "user.email=bench@local", "commit", "-qm",
                  "baseline"]):
        wgit(d, *args)
    os.symlink(DEPS, d / "node_modules")  # after the commit: not part of the baseline


def overlay_commit(d: Path, sha, include_tests: bool):
    """Turn a parent snapshot into the commit's working tree (uncommitted)."""
    for st, path, old in changed_files(sha):
        if TEST_RE.search(path) and not include_tests:
            continue
        if st == "D":
            (d / path).unlink(missing_ok=True)
            continue
        if old:
            (d / old).unlink(missing_ok=True)
        data = file_at(sha, path)
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_bytes(data)


def chown_tree(d: Path):
    sh(["chown", "-R", f"{RUN_USER}:{RUN_USER}", str(d)])


# --- sandboxed execution -----------------------------------------------------
def sandbox(argv, run_dir: Path, cwd: Path, env_files=(), stdin=None, timeout=TASK_TIMEOUT_S,
            extra_env=None):
    cmd = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
           "-p", f"User={RUN_USER}", "-p", f"Group={RUN_USER}", "-p", "SupplementaryGroups=users",
           "-p", "ProtectSystem=strict", "-p", "ProtectHome=yes", "-p", "PrivateTmp=yes",
           "-p", "NoNewPrivileges=yes", "-p", f"ReadWritePaths={run_dir}",
           "-p", f"WorkingDirectory={cwd}", "-p", f"RuntimeMaxSec={timeout}",
           "-p", "Nice=10"]
    for f in env_files:
        cmd += ["-p", f"EnvironmentFile={f}"]
    for k, v in (extra_env or {}).items():
        cmd += ["-p", f"Environment={k}={v}"]
    cmd += argv
    return subprocess.run(cmd, input=stdin, text=True, capture_output=True,
                          timeout=timeout + 60)


def vitest(run_dir: Path, cwd: Path, files):
    """Run vitest on `files` in the sandbox; return {file::test: status}."""
    out = cwd / ".bench-vitest.json"
    out.unlink(missing_ok=True)
    sandbox(["/usr/bin/env", "TZ=UTC", "npx", "vitest", "run", *files, "--reporter=json",
             f"--outputFile={out}"], run_dir, cwd, timeout=TEST_TIMEOUT_S,
            extra_env={"HOME": str(run_dir / "home"), "CI": "1"})
    res = {}
    try:
        data = json.loads(out.read_text())
    except Exception:
        return res
    for suite in data.get("testResults", []):
        f = os.path.relpath(suite.get("name", ""), cwd)
        tests = suite.get("assertionResults", [])
        if not tests and suite.get("status") == "failed":
            res[f"{f}::<suite>"] = "failed"  # import/compile failure
        for t in tests:
            res[f"{f}::{t.get('fullName')}"] = t.get("status")
    return res


# --- benchmark preparation ---------------------------------------------------
def bench_shas():
    return sorted([p.name for p in BENCH.iterdir() if (p / "meta.json").exists()],
                  key=lambda s: int(git("log", "-1", "--format=%ct", s).strip()))


def prepare_bench(_args):
    """Compute target tests per commit and a fixed train/held-out split."""
    shas = bench_shas()
    eligible = []
    for sha in shas:
        tf = test_files(sha)
        run_dir = WORK / f"prep-{sha}"
        shutil.rmtree(run_dir, ignore_errors=True)
        for side in ("parent", "commit"):
            (run_dir / side).mkdir(parents=True)
        (run_dir / "home").mkdir()
        extract(f"{sha}^", run_dir / "parent")
        extract(sha, run_dir / "commit")
        for t in tf:  # commit's tests on parent code
            (run_dir / "parent" / t).parent.mkdir(parents=True, exist_ok=True)
            (run_dir / "parent" / t).write_bytes(file_at(sha, t))
        for side in ("parent", "commit"):
            os.symlink(DEPS, run_dir / side / "node_modules")
        chown_tree(run_dir)
        before = vitest(run_dir, run_dir / "parent", tf) if tf else {}
        after = vitest(run_dir, run_dir / "commit", tf) if tf else {}
        target = sorted(k for k, v in after.items() if v == "passed" and before.get(k) != "passed")
        stable = sorted(k for k, v in after.items() if v == "passed" and before.get(k) == "passed")
        info = {"sha": sha, "test_files": tf, "target": target, "stable": stable}
        (BENCH / sha / "tests.json").write_text(json.dumps(info, indent=1))
        log(f"{sha}: {len(tf)} test files, {len(target)} target, {len(stable)} stable")
        shutil.rmtree(run_dir, ignore_errors=True)
    write_split(None)


def write_split(_args):
    """Fixed train/held-out split from tests.json and the curated INDEX.md."""
    shas = bench_shas()
    eligible = [s for s in shas if (BENCH / s / "tests.json").exists() and
                json.loads((BENCH / s / "tests.json").read_text())["target"]]
    holdout = eligible[1::3]  # every third eligible commit, spread across time
    split = {"train": [s for s in eligible if s not in holdout], "holdout": holdout,
             "optimus": [s for s in shas if finding_count(s) > 0]}
    (BENCH / "split.json").write_text(json.dumps(split, indent=1))
    log(f"split: {len(split['train'])} train, {len(holdout)} held-out, "
        f"{len(split['optimus'])} with review findings")


def finding_count(sha):
    """Leading integer of the '#findings' column for sha in the curated INDEX.md."""
    for line in (BENCH / "INDEX.md").read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells and cells[0] == sha and len(cells) >= 5:
            m = re.match(r"\d+", cells[4])
            return int(m.group()) if m else 0
    return 0


def brief(sha):
    p = BENCH / sha / "brief.md"
    return p.read_text() if p.exists() else git("log", "-1", "--format=%s", sha)


# --- one benchmark task ------------------------------------------------------
def agent_pubkey(agent):
    readme = (AGENTS_ETC / "README.md").read_text()
    m = re.search(rf"\| {agent} \|[^|]*\| `([0-9a-f]{{64}})` \|", readme)
    if not m:
        raise SystemExit(f"public key for {agent} not found in README.md")
    return m.group(1)


def run_task(role, sha, prompt_file: Path, tag):
    agent = ROLES[role]
    run_dir = WORK / f"{tag}-{role}-{sha}"
    shutil.rmtree(run_dir, ignore_errors=True)
    repo, home = run_dir / "repo", run_dir / "home"
    (home / ".agents" / "skills").mkdir(parents=True)
    repo.mkdir()
    extract(f"{sha}^", repo)
    init_repo(repo)
    if role in ("tester", "optimus"):
        overlay_commit(repo, sha, include_tests=(role == "optimus"))
    for s in (AGENT_HOMES / agent / ".agents" / "skills").iterdir():
        if s.name != "enerlogic-app":  # its commit summaries are the answers
            os.symlink(os.readlink(s), home / ".agents" / "skills" / s.name)
    shutil.copy(prompt_file, run_dir / "prompt.md")
    (run_dir / "override.env").write_text(
        "BUZZ_RELAY_URL=ws://127.0.0.1:9\nBUZZ_ACP_NO_MEMORY=true\n"
        f"BUZZ_AGENT_REQUIRE_REPLY=0\nHOME={home}\n"
        f"BUZZ_ACP_SYSTEM_PROMPT_FILE={run_dir / 'prompt.md'}\n")
    chown_tree(run_dir)

    if role == "dev":
        ask = ("Implement the task below in this repository. Follow TDD. When finished, write a "
               "3-8 line summary of what you changed to RESULT.md.\n\nTASK:\n" + brief(sha))
    elif role == "tester":
        ask = ("The working tree contains an uncommitted change (see `git diff`) whose tests "
               "were removed. Write vitest tests (*.test.ts next to the code) that verify the "
               "new behaviour: they must pass on this code and would fail without the change. "
               "Write a short summary to RESULT.md.\n\nCONTEXT (what was asked):\n" + brief(sha))
    else:
        ask = ("Review the uncommitted change in this repository (`git diff`) as a code-quality "
               "and correctness reviewer. Write your findings to REVIEW.md as a list, most "
               "severe first, each with file:line, the problem and a concrete fix. Write "
               "'no issues found' if there are none.\n\nCONTEXT (what was asked):\n" + brief(sha))
    task = {"version": 1, "taskId": f"{tag}-{role}-{sha}", "agentPubkey": agent_pubkey(agent),
            "prompt": OFFLINE_PREAMBLE + ask, "maxDurationMs": TASK_TIMEOUT_S * 1000}
    t0 = time.time()
    try:
        r = sandbox([ACP, "run", "--task", "-"], run_dir, repo,
                    env_files=[AGENTS_ETC / f"{agent}.env", run_dir / "override.env"],
                    stdin=json.dumps(task))
        stderr, status = r.stderr, r.stdout.strip()[-300:]
    except subprocess.TimeoutExpired:
        stderr, status = "", "timeout"
    elapsed = time.time() - t0
    (run_dir / "harness.log").write_text(stderr)
    calls = re.findall(r"call completed.*?duration_ms=(\d+).*?input_tokens=Some\((\d+)\)"
                       r".*?output_tokens=Some\((\d+)\)", stderr)
    usage = {"llm_calls": len(calls), "input_tokens": sum(int(c[1]) for c in calls),
             "output_tokens": sum(int(c[2]) for c in calls), "seconds": round(elapsed)}
    score, detail = SCORERS[role](sha, run_dir, repo)
    result = {"role": role, "sha": sha, "tag": tag, "score": round(score, 3), "detail": detail,
              "usage": usage, "status": status}
    (run_dir / "result.json").write_text(json.dumps(result, indent=1))
    log(f"{tag} {role} {sha}: score={score:.2f} {usage}")
    return result


def read(p: Path, limit=4000):
    try:
        return p.read_text(errors="replace")[:limit]
    except OSError:
        return ""


def score_dev(sha, run_dir, repo):
    info = json.loads((BENCH / sha / "tests.json").read_text())
    diff_stat = wgit(repo, "diff", "--stat")[-1500:]
    for t in info["test_files"]:  # hidden reference tests overwrite the agent's
        (repo / t).parent.mkdir(parents=True, exist_ok=True)
        (repo / t).write_bytes(file_at(sha, t))
    chown_tree(repo)
    res = vitest(run_dir, repo, info["test_files"])
    hit = [k for k in info["target"] if res.get(k) == "passed"]
    broke = [k for k in info["stable"] if res.get(k) != "passed"]
    t = max(1, len(info["target"]))
    s = len(hit) / t - 0.5 * (len(broke) / max(1, len(info["stable"])))
    return max(0.0, min(1.0, s)), {
        "target_passed": len(hit), "target_total": len(info["target"]), "regressions": len(broke),
        "failed_examples": [k for k in info["target"] if k not in hit][:5],
        "diff_stat": diff_stat,
        "result_md": read(repo / "RESULT.md", 1500)}


def score_tester(sha, run_dir, repo):
    status = wgit(repo, "status", "--porcelain", "-uall").splitlines()
    mine = [l[3:] for l in status if TEST_RE.search(l[3:])]
    if not mine:
        return 0.0, {"agent_tests": 0, "result_md": read(repo / "RESULT.md", 1500)}
    # Run the agent's tests on CLEAN copies of the parent and of the change, so
    # editing the implementation cannot make its own tests pass.
    parent, change = run_dir / "parent", run_dir / "change"
    for d in (parent, change):
        d.mkdir()
        extract(f"{sha}^", d)
        os.symlink(DEPS, d / "node_modules")
    overlay_commit(change, sha, include_tests=False)
    for f in mine:
        for d in (parent, change):
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(repo / f, d / f)
    chown_tree(run_dir)
    on_c = vitest(run_dir, change, mine)
    on_p = vitest(run_dir, parent, mine)
    passing = [k for k, v in on_c.items() if v == "passed"]
    failing_c = [k for k, v in on_c.items() if v == "failed"]
    # Tests that crash the whole suite on the parent count as catching the change.
    disc = [k for k in passing if on_p.get(k) != "passed"]
    target = len(json.loads((BENCH / sha / "tests.json").read_text())["target"]) or 1
    s = min(1.0, len(disc) / target) * (1.0 if not failing_c else 0.5)
    return s, {"agent_tests": len(on_c), "discriminating": len(disc), "fail_on_commit":
               len(failing_c), "target_reference": target, "files": mine[:10],
               "result_md": read(repo / "RESULT.md", 1500)}


def llm(messages, temperature=0.2, max_tokens=3000, as_json=True):
    body = {"model": MODEL, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens}
    if as_json:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(LLAMA, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        text = json.loads(r.read())["choices"][0]["message"]["content"]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    return json.loads(text) if as_json else text


def score_optimus(sha, run_dir, repo):
    review = read(repo / "REVIEW.md", 8000)
    if not review.strip():
        return 0.0, {"review_md": ""}
    truth = read(BENCH / sha / "review.md", 8000)
    verdict = llm([
        {"role": "system", "content": "You grade code reviews. Answer only with JSON."},
        {"role": "user", "content":
            "REAL FINDINGS raised by the team on this change:\n" + truth +
            "\n\nCANDIDATE REVIEW:\n" + review +
            "\n\nCount how many real findings the candidate review clearly identifies (same "
            "problem, even if worded differently), and how many candidate findings are wrong or "
            'irrelevant. JSON: {"real_total": int, "matched": int, "false_alarms": int, '
            '"notes": str}'}])
    total = max(1, int(verdict.get("real_total", 1)))
    s = int(verdict.get("matched", 0)) / total - 0.05 * min(int(verdict.get("false_alarms", 0)), 6)
    return max(0.0, min(1.0, s)), {"judge": verdict, "review_md": review[:1500]}


SCORERS = {"dev": score_dev, "tester": score_tester, "optimus": score_optimus}


# --- improvement round -------------------------------------------------------
def current_prompt(agent):
    return AGENTS_ETC / "prompts" / f"{agent}.md"


def locked_blocks(text):
    return re.findall(r"<!-- LOCKED -->.*?<!-- /LOCKED -->", text, flags=re.S) + \
        re.findall(rf"{re.escape(PROTECTED_SECTION)}.*?(?=\n## |\Z)", text, flags=re.S)


def propose(role, agent, baseline_text, train_results, k):
    lessons = read(LESSONS, 6000)[-6000:]
    skills = sorted(p.name for p in (AGENT_HOMES / agent / ".agents" / "skills").iterdir())
    evidence = json.dumps([{"task": r["sha"], "score": r["score"], "usage": r["usage"],
                            "detail": r["detail"]} for r in train_results], indent=1)[:24000]
    cands = []
    for i in range(k):
        try:
            out = llm([
                {"role": "system", "content":
                    "You improve the role prompt of a local coding agent so it does better and "
                    "more efficiently on real tasks. The model is fixed; only the prompt can "
                    "change. Answer only with JSON."},
                {"role": "user", "content":
                    f"ROLE: {role} ({agent}). Scoring: " + {
                        "dev": "fraction of the real commit's hidden tests that pass on the "
                               "agent's implementation, minus regressions.",
                        "tester": "how many of the agent's tests pass on the change and fail "
                                  "without it.",
                        "optimus": "how many of the real review findings the agent's review "
                                   "identifies, minus false alarms."}[role] +
                    f"\n\nCURRENT PROMPT:\n<<<\n{baseline_text}\n>>>\n\n"
                    f"SKILLS AVAILABLE (load_skill): {', '.join(skills)}\n\n"
                    f"RESULTS ON TRAINING TASKS:\n{evidence}\n\n"
                    f"LESSONS FROM EARLIER ROUNDS:\n{lessons or '(none yet)'}\n\n"
                    "Diagnose the main failure patterns, then write an improved FULL prompt. "
                    "Rules: keep the role, team hand-offs and every '<!-- LOCKED -->' block and "
                    f"the '{PROTECTED_SECTION}' section exactly as they are; stay under "
                    f"{MAX_PROMPT_BYTES} bytes; prefer concrete, checkable working rules over "
                    "general advice; do not mention this benchmark or specific tasks. "
                    f'Variant {i + 1} of {k}: ' + ("make the smallest targeted change."
                                                   if i == 0 else "try a different idea.") +
                    '\nJSON: {"diagnosis": str, "change_summary": str, "prompt": str}'}],
                temperature=0.4 + 0.3 * i, max_tokens=6000)
        except Exception as e:  # a bad candidate must not abort the round
            log(f"proposal {i} failed: {e}")
            continue
        text = (out.get("prompt") or "").strip() + "\n"
        problems = validate_candidate(baseline_text, text)
        if problems:
            log(f"proposal {i} rejected: {problems}")
            continue
        cands.append({"text": text, "diagnosis": out.get("diagnosis", ""),
                      "change_summary": out.get("change_summary", "")})
    return cands


def validate_candidate(base, cand):
    problems = []
    if len(cand.encode()) > MAX_PROMPT_BYTES:
        problems.append("too long")
    for block in locked_blocks(base):
        if block.strip() not in cand:
            problems.append("changed a locked/protected section")
    if cand.strip() == base.strip():
        problems.append("no change")
    return problems


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def round_cmd(args):
    role = args.role or ROTATION[dt.date.today().toordinal() % len(ROTATION)]
    agent = ROLES[role]
    split = json.loads((BENCH / "split.json").read_text())
    if role == "optimus":
        pool = split["optimus"]
        train, holdout = pool[0::2][:args.train], pool[1::2]
    else:
        train, holdout = split["train"][:args.train], split["holdout"]
    if args.holdout:  # smaller held-out set for smoke tests
        holdout = holdout[:args.holdout]
    rid = dt.datetime.now().strftime("%Y%m%d-%H%M") + f"-{role}"
    rdir = ROUNDS / rid
    rdir.mkdir(parents=True)
    base_file = current_prompt(agent)
    base_text = base_file.read_text()
    (rdir / "baseline.md").write_text(base_text)
    log(f"round {rid}: {role}, {len(train)} train, {len(holdout)} held-out")

    train_res = [run_task(role, s, rdir / "baseline.md", f"{rid}-train") for s in train]
    cands = propose(role, agent, base_text, train_res, args.candidates)
    for i, c in enumerate(cands):
        (rdir / f"cand{i}.md").write_text(c["text"])

    scores = {"baseline": [run_task(role, s, rdir / "baseline.md", f"{rid}-base")
                           for s in holdout]}
    for i, _ in enumerate(cands):
        scores[f"cand{i}"] = [run_task(role, s, rdir / f"cand{i}.md", f"{rid}-c{i}")
                              for s in holdout]
    summary = {k: {"mean": round(mean([r["score"] for r in v]), 3),
                   "tokens": sum(r["usage"]["input_tokens"] + r["usage"]["output_tokens"]
                                 for r in v),
                   "seconds": sum(r["usage"]["seconds"] for r in v),
                   "per_task": {r["sha"]: r["score"] for r in v}} for k, v in scores.items()}
    report = {"id": rid, "role": role, "agent": agent, "train": train, "holdout": holdout,
              "train_mean": round(mean([r["score"] for r in train_res]), 3),
              "summary": summary, "candidates": [{k: v for k, v in c.items() if k != "text"}
                                                 for c in cands]}
    base_mean = summary["baseline"]["mean"]
    best = max((k for k in summary if k != "baseline"), default=None,
               key=lambda k: (summary[k]["mean"], -summary[k]["tokens"]))
    winner = None
    if best:
        gain = summary[best]["mean"] - base_mean
        cheaper = summary[best]["tokens"] < 0.8 * summary["baseline"]["tokens"]
        if gain >= ADOPT_MARGIN or (gain >= 0 and cheaper and summary[best]["mean"] > 0):
            winner = best
    report["winner"] = winner
    (rdir / "report.json").write_text(json.dumps(report, indent=1))
    log(f"round {rid}: baseline {base_mean}, " +
        ", ".join(f"{k} {v['mean']}" for k, v in summary.items() if k != "baseline") +
        f" -> {winner or 'no proposal'}")
    if winner:
        make_proposal(report, rdir, winner, cands[int(winner[4:])])
    write_lessons(report)


def make_proposal(report, rdir, winner, cand):
    pid = report["id"]
    pdir = PROPOSALS / pid
    pdir.mkdir(parents=True)
    shutil.copy(rdir / f"{winner}.md", pdir / "prompt.md")
    diff = subprocess.run(["diff", "-u", str(rdir / "baseline.md"), str(pdir / "prompt.md")],
                          capture_output=True, text=True).stdout
    (pdir / "prompt.diff").write_text(diff)
    s = report["summary"]
    meta = {"id": pid, "agent": report["agent"], "role": report["role"], "status": "pending",
            "baseline": s["baseline"], "candidate": s[winner],
            "change_summary": cand["change_summary"], "diagnosis": cand["diagnosis"]}
    (pdir / "proposal.json").write_text(json.dumps(meta, indent=1))
    text = (f"**Harness proposal `{pid}` for {report['agent']}**\n"
            f"Held-out score {s['baseline']['mean']} → **{s[winner]['mean']}** "
            f"({len(report['holdout'])} tasks), tokens {s['baseline']['tokens']} → "
            f"{s[winner]['tokens']}\n\n**Change:** {cand['change_summary'][:600]}\n\n"
            f"```diff\n{diff[:2500]}\n```\n"
            f"Approve on llm1: `sudo llm1-harness approve {pid}` · "
            f"reject: `sudo llm1-harness reject {pid}`")
    post(text)
    log(f"proposal {pid} written and posted")


def write_lessons(report):
    try:
        out = llm([{"role": "system", "content": "Answer only with JSON."},
                   {"role": "user", "content":
                    "Summarise what this harness-improvement round teaches about writing "
                    "prompts for this local agent, as 2-5 short, general lessons (no task "
                    "specifics). Include negative results.\nROUND: " +
                    json.dumps(report)[:12000] + '\nJSON: {"lessons": [str]}'}])
        items = [f"- {x}" for x in out.get("lessons", [])][:5]
    except Exception as e:
        items = [f"- (lesson extraction failed: {e})"]
    with LESSONS.open("a") as f:
        f.write(f"\n## {report['id']} ({report['agent']}, winner: {report['winner']})\n" +
                "\n".join(items) + "\n")


def post(text):
    if not IMPROVER_ENV.exists() or not HARNESS_CHANNEL_FILE.exists():
        log("no improver identity/channel configured; not posting")
        return
    env = dict(os.environ)
    for line in IMPROVER_ENV.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k] = v
    r = subprocess.run([BUZZ, "messages", "send", "--channel",
                        HARNESS_CHANNEL_FILE.read_text().strip(), "--content", "-"],
                       input=text, text=True, capture_output=True, env=env)
    if r.returncode != 0:
        log(f"posting failed: {r.stderr[-300:]}")


# --- owner actions -----------------------------------------------------------
def load_proposal(pid):
    p = PROPOSALS / pid / "proposal.json"
    if not p.exists():
        raise SystemExit(f"no proposal {pid}")
    return json.loads(p.read_text())


def etc_git(*args):
    return sh(["git", "-C", str(AGENTS_ETC), "-c", "user.name=llm1-harness",
               "-c", "user.email=llm1-harness@localhost", *args]).stdout


def approve(args):
    meta = load_proposal(args.id)
    if meta["status"] != "pending":
        raise SystemExit(f"proposal is {meta['status']}")
    target = current_prompt(meta["agent"])
    target.write_text((PROPOSALS / args.id / "prompt.md").read_text())  # keeps owner/mode
    etc_git("add", str(target))
    etc_git("commit", "-m", f"harness: adopt {args.id} for {meta['agent']} "
                            f"({meta['baseline']['mean']} -> {meta['candidate']['mean']})")
    sh(["systemctl", "restart", f"buzz-agent@{meta['agent']}"])
    meta["status"] = "approved"
    (PROPOSALS / args.id / "proposal.json").write_text(json.dumps(meta, indent=1))
    post(f"✅ `{args.id}` adopted for {meta['agent']}; agent restarted.")
    print(f"adopted {args.id}; {meta['agent']} restarted")


def reject(args):
    meta = load_proposal(args.id)
    meta["status"] = "rejected"
    (PROPOSALS / args.id / "proposal.json").write_text(json.dumps(meta, indent=1))
    print(f"rejected {args.id}")


def revert(args):
    log_lines = etc_git("log", "--format=%H %s", "--", f"prompts/{args.agent}.md").splitlines()
    adopted = [l for l in log_lines if " harness: adopt " in l]
    if not adopted:
        raise SystemExit(f"no harness adoption to revert for {args.agent}")
    sha = adopted[0].split()[0]
    etc_git("revert", "--no-edit", sha)
    sh(["systemctl", "restart", f"buzz-agent@{args.agent}"])
    post(f"↩️ reverted harness change `{sha[:9]}` for {args.agent}.")
    print(f"reverted {sha[:9]}; {args.agent} restarted")


def status(_args):
    if not PROPOSALS.exists():
        print("no proposals")
        return
    for p in sorted(PROPOSALS.iterdir()):
        m = json.loads((p / "proposal.json").read_text())
        print(f"{m['id']:28} {m['agent']:14} {m['status']:9} "
              f"{m['baseline']['mean']} -> {m['candidate']['mean']}  {m['change_summary'][:60]}")
    for r in sorted(ROUNDS.glob("*/report.json"))[-5:]:
        rep = json.loads(r.read_text())
        print(f"round {rep['id']}: baseline {rep['summary']['baseline']['mean']}, "
              f"winner {rep['winner']}")


def run_task_cmd(args):
    prompt = Path(args.prompt) if args.prompt else current_prompt(ROLES[args.role])
    print(json.dumps(run_task(args.role, args.sha, prompt, args.tag), indent=1))


def main():
    if os.geteuid() != 0:
        raise SystemExit("run as root (sudo llm1-harness ...)")
    ap = argparse.ArgumentParser(prog="llm1-harness", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare-bench").set_defaults(fn=prepare_bench)
    sub.add_parser("split").set_defaults(fn=write_split)
    p = sub.add_parser("run-task")
    p.add_argument("--role", choices=ROLES, required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--prompt")
    p.add_argument("--tag", default="manual")
    p.set_defaults(fn=run_task_cmd)
    p = sub.add_parser("round")
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--candidates", type=int, default=2)
    p.add_argument("--train", type=int, default=4)
    p.add_argument("--holdout", type=int, help="use only the first N held-out tasks")
    p.set_defaults(fn=round_cmd)
    sub.add_parser("status").set_defaults(fn=status)
    for name, fn in (("approve", approve), ("reject", reject)):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.set_defaults(fn=fn)
    p = sub.add_parser("revert")
    p.add_argument("agent")
    p.set_defaults(fn=revert)
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / ".lock", "w") as lock:
        if args.cmd in ("round", "prepare-bench", "run-task"):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("another harness run is in progress")
        args.fn(args)


if __name__ == "__main__":
    main()
