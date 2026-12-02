#!/usr/bin/env python3
"""Feature test of KI with a real agent: the same questions to Claude Code (headless) with the ki MCP
and without it, then one verdict against a criterion fixed before the run, and a list of problems.

    bench/agent_ab.py --tasks tasks.json --env ki-env.sh --out run-dir [--reps 3] [--jobs 4]
                      [--model sonnet] [--only I1,I7] [--arms plain,ki] [--guard on|reminder|off] [--hooks DIR]
                      [--plain-from OLD-RUN-DIR] [--all-reps]

An arm is `plain` (no KI) or `ki`, optionally with its own model: `--arms plain,ki,ki@haiku,plain@haiku`
asks whether a cheaper model with KI answers as well as the default model without it. Every arm is
compared with `plain`; the exit code follows `ki`.

Two arms have no access to the code at all: they run in an empty folder with Read, Grep, Glob and Bash
switched off. `kionly` has the ki tools, `none` has nothing (what the model guesses by itself). They ask
whether KI alone answers questions about code for someone who has no checkout (support, a manager, an
agent in another repository).

tasks.json: [{"id", "kind", "cwd", "q", "must": [regex, ...]}]. A task scores the share of `must`
regexes found in the agent's final answer. `--env` is a shell file that exports what the KI server needs
(KI_DATABASE_URL, KI_HOME, KI_PG_SCHEMA, KI_COLLECTION...): the server runs from THIS checkout, so a
change is measured before it is committed. Runs already in run-dir/out are reused (delete them to redo).

Cost of the test itself. The plain arm does not depend on KI: `--plain-from` takes its runs from an
earlier run dir (same tasks, model and cwd), so a KI change costs only the ki arm. Repeats run one round
at a time, and the test stops after a round once the verdict is clear (far from both pass conditions);
only a close call pays for all `--reps` rounds. `--all-reps` always runs them all.

Criterion (default, the plan of 2026-11-30): KI passes when its mean score is not below plain by more
than 0.02 and it costs at most half (sum of per-task medians), or when its mean score is 0.20 higher.
Change it with --max-cost-ratio / --min-score-gain. Exit code: 0 pass, 1 fail, 2 runs missing.

The problem list reads every ki call of the ki arm: which tools, how big the answers, how many came
back empty, what the agent did next (Grep or Read right after a ki answer = it did not trust it or did
not get the answer), guard refusals and other tool errors."""
from __future__ import annotations

import argparse
import builtins
import collections
import json
import os
import re
import shlex
import statistics as st
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

KI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(KI, "bin"))
SUFFIX = ("\n\nAnswer from the code with exact file paths and names. Read only, do not edit anything. "
          "Be complete but concise.")
EMPTY = re.compile(r"\(no (contracts match|symbol matches|matches|results)|no (results|connections|edges) found"
                   r"|^\(none\)|not found\b", re.I | re.M)


def rule() -> str:
    """The rule the KI installer writes into CLAUDE.md, so the bench tests what users get."""
    try:
        from admin import CLAUDE_MD_RULE  # noqa: PLC0415
        return CLAUDE_MD_RULE
    except Exception:  # noqa: BLE001
        return "Ask the `ki` MCP tools before Grep, Glob or a search sub-agent, unless you already know the file."


def write_configs(out: str, env_file: str, guard: str, hooks: str | None = None) -> dict:
    os.makedirs(out, exist_ok=True)
    launcher = os.path.join(out, "ki-mcp.sh")
    with open(launcher, "w") as f:
        f.write("#!/usr/bin/env bash\nset -euo pipefail\n"
                f". {shlex.quote(os.path.abspath(env_file))}\n"
                f"exec {shlex.quote(os.path.join(KI, '.venv', 'bin', 'python'))} {shlex.quote(os.path.join(KI, 'bin', 'ki-mcp'))} \"$@\"\n")
    os.chmod(launcher, 0o755)
    cfg = {"ki": os.path.join(out, "mcp-ki.json"), "plain": os.path.join(out, "mcp-none.json"),
           "guard": os.path.join(out, "guard.json") if guard != "off" else None}
    json.dump({"mcpServers": {"ki": {"command": launcher}}}, open(cfg["ki"], "w"))
    json.dump({"mcpServers": {}}, open(cfg["plain"], "w"))
    if guard != "off":
        hooks = hooks or os.path.join(KI, "skills", "ki", "install")
        conf = {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"python3 {hooks}/ki-reminder.py"}]}]}
        if guard == "on":   # wired like the installer does: the script acts per KI_GUARD (soft: after, hard: before)
            for event in ("PostToolUse", "PreToolUse"):
                conf[event] = [{"matcher": "Grep|Glob|Agent|Task",
                                "hooks": [{"type": "command", "command": f"python3 {hooks}/ki-guard.py"}]}]
        json.dump({"hooks": conf}, open(cfg["guard"], "w"))
    return cfg


def kind(arm: str) -> str:
    return arm.split("@", 1)[0]


def run_one(task, arm, rep, a, cfg) -> dict:
    name = f"{task['id']}-{arm}-{rep}.jsonl"
    model = arm.split("@", 1)[1] if "@" in arm else a.model
    if kind(arm) == "plain" and a.plain_from:
        old = os.path.join(a.plain_from, "out", name)
        if os.path.exists(old) and os.path.getsize(old) > 0 and not parse(task, arm, rep, old).get("error"):
            return parse(task, arm, rep, old)
    path = os.path.join(a.out, "out", name)
    if os.path.exists(path) and parse(task, arm, rep, path).get("error"):
        os.remove(path)          # a failed run is run again, not reused
    if not (os.path.exists(path) and os.path.getsize(path) > 0):
        k = kind(arm)
        tools = {"ki": "mcp__ki__*,ToolSearch,Read,Grep,Glob", "kionly": "mcp__ki__*,ToolSearch",
                 "none": "ToolSearch"}.get(k, "ToolSearch,Read,Grep,Glob")
        cmd = ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose",
               "--mcp-config", cfg["ki" if k == "kionly" else "plain" if k == "none" else k],
               "--strict-mcp-config", "--setting-sources", "project,local", "--allowedTools", tools]
        cwd = task["cwd"]
        if k in ("kionly", "none"):
            cmd += ["--disallowedTools", "Read,Grep,Glob,Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent,Task"]
            cwd = os.path.join(a.out, "no-code")
            os.makedirs(cwd, exist_ok=True)
        if k == "kionly":
            cmd += ["--append-system-prompt", "You have no copy of the code: answer from the ki tools alone, "
                    "they read the code for you. " + rule()]
        if k == "ki":
            cmd += ["--append-system-prompt", rule()]
            if cfg["guard"]:
                cmd += ["--settings", cfg["guard"]]
        cmd += ["--", task["q"] + SUFFIX]
        t0 = time.time()
        with open(path, "w") as f:
            subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                           timeout=a.timeout)
        print(f"done {task['id']} {arm} {rep} in {time.time() - t0:.0f}s", flush=True)
    return parse(task, arm, rep, path)


def events(path):
    for line in open(path, errors="replace"):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            yield ev


def calls_of(path):
    """-> [(tool_use dict, is_error, result text)] in call order."""
    order, res = [], {}
    for ev in events(path):
        msg = ev.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for c in msg["content"]:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                order.append(c)
            elif c.get("type") == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = " ".join(x.get("text", "") for x in body if isinstance(x, dict))
                res[c.get("tool_use_id")] = (bool(c.get("is_error")), body or "")
    return [(c, *res.get(c["id"], (False, ""))) for c in order]


def parse(task, arm, rep, path) -> dict:
    result = None
    for ev in events(path):
        if ev.get("type") == "result":
            result = ev
    tools = collections.Counter(c["name"] for c, _, _ in calls_of(path))
    if not result or result.get("is_error"):   # no result, or the CLI failed (login expired, limit hit)
        return {"task": task["id"], "arm": arm, "rep": rep, "error": True,
                "why": (result or {}).get("result", "no result")[:160]}
    u = result.get("usage", {})
    text = result.get("result") or ""
    hits = [m for m in task["must"] if re.search(m, text)]
    return {"task": task["id"], "kind": task.get("kind", ""), "arm": arm, "rep": rep,
            "score": len(hits) / len(task["must"]), "missed": [m for m in task["must"] if m not in hits],
            "cost": result.get("total_cost_usd") or 0.0, "sec": result.get("duration_ms", 0) / 1000,
            "turns": result.get("num_turns"), "tool_calls": sum(tools.values()), "tools": dict(tools),
            "tokens_in": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            + u.get("cache_read_input_tokens", 0), "path": path}


def summary(res, arms, quiet=False) -> dict:
    ok = [x for x in res if not x.get("error")]
    print = (lambda *x, **k: None) if quiet else builtins.print   # noqa: A001
    med = lambda v: st.median(v) if v else 0.0  # noqa: E731
    per = collections.defaultdict(dict)
    print(f"\n{'task':6} {'kind':14} " + "  ".join(f"{a + ' score':>10} {a + ' $':>8}" for a in arms))
    for t in dict.fromkeys(x["task"] for x in ok):
        row = []
        for a in arms:
            xs = [x for x in ok if x["task"] == t and x["arm"] == a]
            if xs:
                per[a][t] = (st.mean(x["score"] for x in xs), med([x["cost"] for x in xs]),
                             med([x["tool_calls"] for x in xs]))
                row.append(f"{per[a][t][0]:10.2f} {per[a][t][1]:8.3f}")
            else:
                row.append(f"{'-':>10} {'-':>8}")
        kind = next(x["kind"] for x in ok if x["task"] == t)
        print(f"{t:6} {kind[:14]:14} " + "  ".join(row))
    tot = {a: {"score": st.mean(v[0] for v in per[a].values()) if per[a] else 0.0,
               "cost": sum(v[1] for v in per[a].values()), "calls": sum(v[2] for v in per[a].values()),
               "tasks": len(per[a])} for a in arms}
    print()
    for a in arms:
        print(f"  {a:6} mean score {tot[a]['score']:.3f}   cost ${tot[a]['cost']:.2f}   tool calls {tot[a]['calls']:.0f}"
              f"   tasks {tot[a]['tasks']}")
    errs = [(x["task"], x["arm"], x["rep"]) for x in res if x.get("error")]
    if errs:
        print(f"  runs with no result ({len(errs)}, left out of the numbers):", errs[:6],
              next((x["why"] for x in res if x.get("error") and x.get("why")), ""))
    return tot


def problems(res, arm: str = "ki") -> None:
    ki_runs = [x for x in res if x["arm"] == arm and not x.get("error")]
    use, sizes, empty, nxt, first, errors = (collections.Counter(), collections.defaultdict(list),
                                            collections.Counter(), collections.Counter(), collections.Counter(), [])
    examples = collections.defaultdict(list)
    for x in ki_runs:
        calls = calls_of(x["path"])
        if calls:
            first[calls[0][0]["name"]] += 1
        for i, (c, err, body) in enumerate(calls):
            name = c["name"]
            if err:
                errors.append((x["task"], name, body[:120].replace("\n", " ")))
            if not name.startswith("mcp__ki"):
                continue
            use[name] += 1
            sizes[name].append(len(body))
            if EMPTY.search(body[:600]):
                empty[name] += 1
                if len(examples[name]) < 5:
                    examples[name].append(json.dumps(c.get("input"), ensure_ascii=False)[:100])
            if i + 1 < len(calls):
                nxt[calls[i + 1][0]["name"]] += 1
    n = len(ki_runs) or 1
    print("\nProblems in the ki arm:")
    print(f"  runs {len(ki_runs)}; first call: " + ", ".join(f"{k} {v}" for k, v in first.most_common(4)))
    for name, k in use.most_common():
        s = sorted(sizes[name])
        print(f"  {name}: {k} calls ({k / n:.1f}/run), answer median {s[len(s) // 2]} chars, max {s[-1]}, "
              f"empty {empty[name]}" + (f"  e.g. {'; '.join(examples[name])}" if examples[name] else ""))
    total_next = sum(nxt.values()) or 1
    print("  next step after a ki answer: " + ", ".join(f"{k} {v} ({v / total_next:.0%})" for k, v in nxt.most_common(6)))
    guard = [e for e in errors if "ki first" in e[2] or "hook error" in e[2]]
    print(f"  guard refusals {len(guard)}; other tool errors {len(errors) - len(guard)}")
    for e in [e for e in errors if e not in guard][:8]:
        print("   ", e)
    unused = {"mcp__ki__graph_affected", "mcp__ki__graph_explain", "mcp__ki__graph_routes",
              "mcp__ki__contracts_search", "mcp__ki__search", "mcp__ki__code_grep"} - set(use)
    if unused:
        print("  never called: " + ", ".join(sorted(unused)))
    misses = collections.Counter()
    for x in res:
        if not x.get("error"):
            for m in x["missed"]:
                misses[(x["task"], x["arm"])] += 1
    worse = sorted({t for t, a in misses if a == "ki"} - {t for t, a in misses if a == "plain"})
    if worse:
        print("  tasks where only the ki arm missed facts: " + ", ".join(worse))


def verdict(tot, a, arm: str = "ki") -> tuple[bool, float, float]:
    gain = tot[arm]["score"] - tot["plain"]["score"]
    ratio = tot[arm]["cost"] / tot["plain"]["cost"] if tot["plain"]["cost"] else float("inf")
    return (gain >= -0.02 and ratio <= a.max_cost_ratio) or gain >= a.min_score_gain, gain, ratio


def clear(tot, a, arm: str = "ki") -> bool:
    """True when more repeats would not flip the verdict: one round of the same 18 questions moved the
    mean score by up to ~0.07 and the cost ratio by up to ~0.2 between rounds (2026-12-01/02 runs)."""
    if not tot[arm]["tasks"] or not tot["plain"]["tasks"]:
        return False
    _, gain, ratio = verdict(tot, a, arm)
    far_gain = abs(gain - a.min_score_gain) > 0.08
    near_cheap = gain >= -0.07 and abs(ratio - a.max_cost_ratio) <= 0.2
    return far_gain and not near_cheap


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tasks", required=True)
    p.add_argument("--env", required=True, help="shell file exporting the KI server environment")
    p.add_argument("--out", required=True)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--model", default="sonnet")
    p.add_argument("--only", default="")
    p.add_argument("--arms", default="plain,ki")
    p.add_argument("--guard", choices=("on", "reminder", "off"), default="on",
                   help="on: reminder + the guard that refuses Grep before ki; reminder: the reminder only; off: no hooks")
    p.add_argument("--hooks", help="folder with ki-guard.py and ki-reminder.py (default: this checkout's skills/ki/install)")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--plain-from", help="earlier run dir whose plain-arm runs are reused (no new plain runs for them)")
    p.add_argument("--all-reps", action="store_true", help="run every repeat even when the verdict is already clear")
    p.add_argument("--max-cost-ratio", type=float, default=0.5)
    p.add_argument("--min-score-gain", type=float, default=0.20)
    a = p.parse_args()
    tasks = json.load(open(a.tasks))
    if a.only:
        keep = set(a.only.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    arms = a.arms.split(",")
    os.makedirs(os.path.join(a.out, "out"), exist_ok=True)
    cfg = write_configs(a.out, a.env, a.guard, a.hooks)
    res = []
    with ThreadPoolExecutor(a.jobs) as ex:
        for r in range(a.reps):
            res += list(ex.map(lambda j: run_one(*j, a, cfg), [(t, arm, r) for t in tasks for arm in arms]))
            others = [x for x in arms if x != "plain"]
            if r + 1 < a.reps and not a.all_reps and "plain" in arms and others:
                tot = summary(res, arms, quiet=True)
                if all(clear(tot, a, x) for x in others):
                    print(f"verdict clear after {r + 1} round(s) of {a.reps}: the rest is not run (--all-reps runs it)")
                    break
    json.dump(res, open(os.path.join(a.out, "results.json"), "w"), ensure_ascii=False, indent=1)
    tot = summary(res, arms)
    for arm in arms:
        if kind(arm) in ("ki", "kionly"):
            if len([x for x in arms if kind(x) in ("ki", "kionly")]) > 1:
                print(f"\n[{arm}]")
            problems(res, arm)
    if "plain" not in arms or not tot["plain"]["tasks"]:
        return 2
    code = 2
    for arm in [x for x in arms if x != "plain"]:
        if not tot[arm]["tasks"]:
            continue
        passed, gain, ratio = verdict(tot, a, arm)
        print(f"\nVERDICT {arm} vs plain: {'PASS' if passed else 'FAIL'}  score {gain:+.3f}  cost x{ratio:.2f}  "
              f"(pass: score >= -0.02 and cost <= x{a.max_cost_ratio}, or score >= +{a.min_score_gain})")
        if arm == "ki" or code == 2:
            code = 0 if passed else 1
    return code


if __name__ == "__main__":
    sys.exit(main())
