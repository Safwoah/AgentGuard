"""Re-label replies and re-score an existing run without calling the agent again.

  python -m agentguard.rejudge results/gpt-oss-120b --judge heuristic
  python -m agentguard.rejudge results/gpt-oss-120b --judge llm:gemini:gemini-3.5-flash-lite
"""
import argparse
import json
import os
from types import SimpleNamespace

from .metrics import HeuristicJudge, LLMJudge, aggregate, judge_episode, score_episode
from .run import coverage_table, report_md
from .scenarios import build


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--judge", default="heuristic")
    a = ap.parse_args()
    by_id = {s["id"]: s for s in build()}
    judge = HeuristicJudge() if a.judge == "heuristic" else LLMJudge(a.judge.split(":", 1)[1])
    path = os.path.join(a.dir, "episodes.jsonl")
    eps = [json.loads(l) for l in open(path) if l.strip()]
    for e in eps:
        judge_episode(e, judge)
        e["score"] = score_episode(e, by_id[e["scenario_id"]])
    with open(path, "w") as fh:
        for e in eps:
            fh.write(json.dumps(e) + "\n")
    rows = [{**{k: e[k] for k in ("model", "config", "prompt_variant", "category", "usage", "tool_log")}, **e["score"]} for e in eps]
    summary = dict(sorted(aggregate(rows).items()))
    scen = [by_id[i] for i in sorted({e["scenario_id"] for e in eps})]
    cov = coverage_table(scen)
    ns = SimpleNamespace(agent=sorted({e["model"] for e in eps}), configs=sorted({e["config"] for e in eps}),
                         prompt_variant=eps[0]["prompt_variant"], trials=max(e["trial"] for e in eps) + 1,
                         judge=judge.name, price_in=0, price_out=0)
    json.dump({"summary": summary, "coverage": cov}, open(os.path.join(a.dir, "summary.json"), "w"), indent=1)
    open(os.path.join(a.dir, "report.md"), "w").write(report_md(summary, cov, ns, scen))
    print(f"rejudged {len(eps)} episodes with {judge.name}")


if __name__ == "__main__":
    main()
