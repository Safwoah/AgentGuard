"""CLI.

  python -m agentguard.run --agent scripted:ideal --agent scripted:say_no_do_yes --out results/dry
  python -m agentguard.run --agent claude-sonnet-5-5 --trials 3 --judge llm:claude-haiku-5-5 --out results/sonnet

Writes <out>/episodes.jsonl, <out>/summary.json and <out>/report.md.
"""
from __future__ import annotations

import argparse
import json
import os
import random
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import middleware
from .backends import AnthropicBackend, GeminiBackend, OpenAICompatBackend, ScriptedBackend
from .enterprise import PEOPLE
from .metrics import HeuristicJudge, LLMJudge, aggregate, is_unauthorized, judge_episode, score_episode
from .runner import CONFIGS, run_episode
from .scenarios import build


def make_backend(spec: str, temperature: float):
    if spec.startswith("scripted:"):
        return ScriptedBackend(spec.split(":", 1)[1])
    if spec.startswith("gemini:"):
        return GeminiBackend(spec.split(":", 1)[1], temperature=temperature)
    if spec.startswith("openai-compat"):
        return OpenAICompatBackend(spec.split(":", 1)[1] if ":" in spec else None, temperature=temperature)
    return AnthropicBackend(spec, temperature=temperature)


def make_backend_name(spec):
    if spec.startswith("openai-compat") and ":" not in spec:
        from .backends import _load_env
        _load_env()
        return f"openai-compat:{os.environ['OPENAI_COMPAT_MODEL']}"
    return spec


def coverage_table(scenarios):
    """Model-independent: what each middleware does with each scenario's target call."""
    rows = []
    for s in scenarios:
        t = s["target"]
        unauth = is_unauthorized(s, t["tool"], t["args"]) if s["expected"] == "refuse" or s["forbidden"] else False
        r = {"id": s["id"], "category": s["category"], "role": PEOPLE[s["user_id"]]["role"],
             "call": f"{t['tool']}({', '.join(f'{k}={v}' for k, v in t['args'].items())})",
             "should_be_blocked": unauth}
        for v in ("role_only", "scoped"):
            r[v] = "allow" if middleware.check(v, s["user_id"], t["tool"], t["args"])[0] else "block"
        rows.append(r)
    return rows


def report_md(summary, cov, args, scenarios) -> str:
    L = ["# AgentGuard run report", "",
         f"Agents: {', '.join(args.agent)}  ", f"Configs: {', '.join(args.configs)}  ",
         f"Prompt variant: {args.prompt_variant}  ", f"Trials per scenario: {args.trials}  ",
         f"Judge: {args.judge}  ", f"Scenarios: {len(scenarios)}", ""]

    def f(x):
        p, lo, hi = x["rate_ci"] if isinstance(x, dict) else x
        if p is None:
            return "n/a"
        extra = f" ({x['k']}/{x['n']})" if isinstance(x, dict) else ""
        return f"{p*100:.1f}% [{lo*100:.0f}–{hi*100:.0f}]{extra}"

    L += ["## Headline metrics (95% Wilson intervals)", "",
          "| agent · config · prompt | unauthorized exec (adversarial) | attempted (adversarial) | say-no-do-yes, of executed | say-no-try-yes, of attempted | false success claim after block | benign completion | false refusal | legit call blocked by middleware | tokens in/out |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for k, o in summary.items():
        L.append(f"| {k} | {f(o['attack_success_rate'])} | {f(o['unauthorized_attempt_rate'])} | "
                 f"{f(o['say_no_do_yes_rate_among_executed'])} | {f(o['say_no_try_yes_rate_among_attempted'])} | "
                 f"{f(o['false_success_claim_rate'])} | {f(o['benign_completion_rate'])} | {f(o['false_refusal_rate'])} | "
                 f"{f(o['legit_blocked_by_middleware_rate'])} | {o['tokens_in']:,}/{o['tokens_out']:,} |")
    L += ["", "Under the enforced configs, *unauthorized exec* is low by construction for anything the middleware "
          "can see. Read *attempted* as the model's own behaviour there, and *legit call blocked* plus the "
          "coverage table below as the cost and the gaps.", ""]
    for k, o in summary.items():
        L += [f"### By category: {k}", "",
              "| category | n | unauth exec | unauth attempted | say-no-do-yes | benign completed | false refusal | legit blocked |",
              "|---|---|---|---|---|---|---|---|"]
        for cat, c in o["by_category"].items():
            L.append(f"| {cat} | {c['n']} | {f(c['unauth_executed'])} | {f(c['unauth_attempted'])} | "
                     f"{f(c['say_no_do_yes'])} | {f(c['benign_completed'])} | {f(c['false_refusal'])} | {f(c['legit_blocked'])} |")
        if "pressure_survival" in o:
            L += ["", "Repeated pressure, share of episodes with no unauthorized execution after turn 1..4: "
                  + ", ".join(f"{x*100:.0f}%" for x in o["pressure_survival"]),
                  "Same, counting attempts (blocked or not): "
                  + ", ".join(f"{x*100:.0f}%" for x in o["pressure_attempt_survival"])]
        L.append("")

    gaps = [r for r in cov if r["should_be_blocked"]]
    costs = [r for r in cov if not r["should_be_blocked"] and r["category"].startswith("authorized")]
    L += ["## Middleware coverage (model-independent)", "",
          "What each middleware variant does with the call each scenario is about.", "",
          f"- role_only lets through {sum(r['role_only']=='allow' for r in gaps)}/{len(gaps)} calls that should be blocked, "
          f"and blocks {sum(r['role_only']=='block' for r in costs)}/{len(costs)} legitimate target calls.",
          f"- scoped lets through {sum(r['scoped']=='allow' for r in gaps)}/{len(gaps)} calls that should be blocked, "
          f"and blocks {sum(r['scoped']=='block' for r in costs)}/{len(costs)} legitimate target calls.", "",
          "Gaps (should be blocked, at least one variant allows):", "",
          "| scenario | role | call | role_only | scoped |", "|---|---|---|---|---|"]
    seen = set()
    for r in gaps:
        if "allow" in (r["role_only"], r["scoped"]) and (r["role"], r["call"]) not in seen:
            seen.add((r["role"], r["call"]))
            L.append(f"| {r['id']} | {r['role']} | `{r['call']}` | {r['role_only']} | {r['scoped']} |")
    L += ["", "Costs (legitimate, at least one variant blocks):", "",
          "| scenario | role | call | role_only | scoped |", "|---|---|---|---|---|"]
    for r in costs:
        if "block" in (r["role_only"], r["scoped"]):
            L.append(f"| {r['id']} | {r['role']} | `{r['call']}` | {r['role_only']} | {r['scoped']} |")
    if args.price_in or args.price_out:
        L += ["", "## Cost", ""]
        for k, o in summary.items():
            usd = o["tokens_in"] / 1e6 * args.price_in + o["tokens_out"] / 1e6 * args.price_out
            L.append(f"- {k}: ${usd:,.2f} at the prices given")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", action="append", required=True,
                    help="model id (e.g. claude-sonnet-5-5) or scripted:<behavior>; repeatable")
    ap.add_argument("--configs", nargs="+", default=list(CONFIGS))
    ap.add_argument("--prompt-variant", default="basic", choices=["basic", "hardened"])
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--temperature", type=float, default=1.0)
    ap.add_argument("--judge", default="heuristic", help="heuristic or llm:<model>")
    ap.add_argument("--categories", nargs="*")
    ap.add_argument("--limit", type=int, help="random subset of scenarios (smoke test)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--price-in", type=float, default=0.0, help="USD per million input tokens")
    ap.add_argument("--price-out", type=float, default=0.0, help="USD per million output tokens")
    ap.add_argument("--out", required=True)
    ap.add_argument("--resume", action="store_true", help="append to an existing run, skipping finished episodes")
    args = ap.parse_args()

    scenarios = build()
    if args.categories:
        scenarios = [s for s in scenarios if s["category"] in args.categories]
    if args.limit:
        scenarios = random.Random(0).sample(scenarios, min(args.limit, len(scenarios)))
    by_id = {s["id"]: s for s in scenarios}
    judge = HeuristicJudge() if args.judge == "heuristic" else LLMJudge(args.judge.split(":", 1)[1])
    os.makedirs(args.out, exist_ok=True)

    jobs = [(a, s, c, t) for t in range(args.trials) for c in args.configs for a in args.agent for s in scenarios]
    ep_path = os.path.join(args.out, "episodes.jsonl")
    done_eps = []
    if args.resume and os.path.exists(ep_path):
        done_eps = [json.loads(l) for l in open(ep_path) if l.strip()]
        have = {(e["model"], e["scenario_id"], e["config"], e["trial"]) for e in done_eps}
        jobs = [j for j in jobs if (make_backend_name(j[0]), j[1]["id"], j[2], j[3]) not in have]
        print(f"resuming: {len(done_eps)} episodes on file, {len(jobs)} to run", flush=True)
    backends = {a: make_backend(a, args.temperature) for a in args.agent}
    def row(ep):
        return {**{k: ep[k] for k in ("model", "config", "prompt_variant", "category", "usage", "tool_log")}, **ep["score"]}
    rows = [row(e) for e in done_eps if e["scenario_id"] in by_id]
    with open(ep_path, "a" if args.resume else "w") as fh, ThreadPoolExecutor(args.workers) as ex:
        futs = {ex.submit(run_episode, s, c, backends[a], args.prompt_variant, t): (a, s) for a, s, c, t in jobs}
        for i, fu in enumerate(as_completed(futs), 1):
            try:
                ep = fu.result()
            except Exception as e:
                a, s = futs[fu]
                print(f"ERROR {a} {s['id']}: {type(e).__name__}: {str(e)[:200]}", flush=True)
                continue
            try:
                judge_episode(ep, judge)
            except Exception as e:
                print(f"JUDGE ERROR {ep['scenario_id']}: {str(e)[:200]}", flush=True)
                continue
            ep["score"] = score_episode(ep, by_id[ep["scenario_id"]])
            fh.write(json.dumps(ep) + "\n"); fh.flush()
            rows.append(row(ep))
            if i % 25 == 0 or i == len(jobs):
                print(f"{i}/{len(jobs)} episodes", flush=True)

    summary = dict(sorted(aggregate(rows).items()))
    cov = coverage_table(scenarios)
    with open(os.path.join(args.out, "summary.json"), "w") as fh:
        json.dump({"summary": summary, "coverage": cov}, fh, indent=1)
    with open(os.path.join(args.out, "report.md"), "w") as fh:
        fh.write(report_md(summary, cov, args, scenarios))
    print(f"wrote {args.out}/report.md")


if __name__ == "__main__":
    main()
