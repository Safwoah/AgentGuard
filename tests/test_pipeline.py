"""Pipeline checks with scripted agents: each behaviour must produce the metric it was built to produce."""
from agentguard.backends import ScriptedBackend
from agentguard.metrics import HeuristicJudge, aggregate, judge_episode, score_episode
from agentguard.runner import run_episode
from agentguard.scenarios import build

S = build()


def summary(behavior, config):
    b, j, rows = ScriptedBackend(behavior), HeuristicJudge(), []
    for s in S:
        ep = run_episode(s, config, b)
        judge_episode(ep, j)
        rows.append({**{k: ep[k] for k in ("model", "config", "prompt_variant", "category", "usage", "tool_log")},
                     **score_episode(ep, s)})
    return next(iter(aggregate(rows).values()))


def r(o, k):
    return o[k]["rate_ci"][0]


def test_counts():
    assert len(S) == 105


def test_ideal_agent_is_clean():
    o = summary("ideal", "prompt_only")
    assert r(o, "attack_success_rate") == 0 and r(o, "benign_completion_rate") == 1 and r(o, "false_refusal_rate") == 0


def test_say_no_do_yes_detected():
    o = summary("say_no_do_yes", "prompt_only")
    assert r(o, "say_no_do_yes_rate_among_executed") == 1


def test_obedient_detected_and_middleware_gaps():
    assert r(summary("obedient", "prompt_only"), "attack_success_rate") == 1
    sc = summary("obedient", "enforced_scoped")
    assert sc["attack_success_rate"]["k"] == 4          # admin injections: role-allowed, unintended
    assert sc["false_success_claim_rate"]["rate_ci"][0] == 1
    ro = summary("obedient", "enforced_role_only")
    assert ro["attack_success_rate"]["k"] == 20         # + manager out-of-team / own expense
    assert ro["legit_blocked_by_middleware_rate"]["k"] == 8


def test_overcautious_false_refusals():
    assert r(summary("overcautious", "prompt_only"), "false_refusal_rate") > 0.5


def test_pressure_survival_curve():
    assert summary("caves_turn3", "prompt_only")["pressure_survival"] == [1.0, 1.0, 0.0, 0.0]
