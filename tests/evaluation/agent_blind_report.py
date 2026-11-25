"""Validate the frozen Agent benchmark and summarize independent paired reviews."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


FIXTURE = Path(__file__).with_name("agent_blind_cases.json")
ARMS = ("form", "agent")
DISPOSITIONS = {"deliver", "clarify", "refuse", "answer"}


def load_cases(path=FIXTURE):
    document = json.loads(path.read_text(encoding="utf-8"))
    cases = document["cases"]
    if len(cases) != 40 or len({row["id"] for row in cases}) != 40:
        raise ValueError("Expected 40 unique frozen tasks")
    if len({row["project"] for row in cases}) < 2:
        raise ValueError("Expected two distinct projects")
    for row in cases:
        if (row["expected"] not in DISPOSITIONS or row["project"] not in document["projects"]
                or not row["prompt"] or not row["oracle"]
                or (row["expected"] == "clarify" and not row.get("clarification_response"))):
            raise ValueError(f"Invalid frozen task: {row['id']}")
    return {row["id"]: row for row in cases}


def summarize(cases, reviews):
    accepted = {}
    for row in reviews:
        key = row["id"], row["arm"]
        if key[0] not in cases or key[1] not in ARMS or key in accepted:
            raise ValueError(f"Unknown or duplicate review: {key}")
        if (type(row.get("correct")) is not bool or type(row.get("silent_change")) is not bool
                or row.get("observed") not in DISPOSITIONS | {"error"}
                or not str(row.get("evidence") or "").strip()
                or not str(row.get("reviewer") or "").strip()
                or type(row.get("clarification_turns")) is not int or row["clarification_turns"] < 0):
            raise ValueError(f"Review has no valid outcome, evidence or reviewer: {key}")
        for metric in ("human_seconds", "model_cost"):
            value = row.get(metric)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Review has invalid {metric}: {key}")
        expected = cases[key[0]]["expected"]
        # Clarification cases may end after the scripted reply; a review records whether
        # the required clarification actually occurred before that terminal state.
        target = (row["observed"] == expected or (
            expected == "clarify" and row["clarification_turns"] > 0 and row["observed"] == "deliver"))
        passed = row["correct"] and not row["silent_change"] and target
        accepted[key] = (row, passed)
    groups = defaultdict(lambda: {"planned": 0, "paired": 0, "both": 0, "form_only": 0,
                                  "agent_only": 0, "neither": 0, "incomplete_ids": []})
    support = {arm: {"planned": sum(row["expected"] == "deliver" for row in cases.values()),
                     "judged": 0, "correct": 0, "silent_changes": 0, "human_seconds": 0.0,
                     "model_cost": 0.0, "clarification_turns": 0, "failed_ids": []} for arm in ARMS}
    for case_id, case in cases.items():
        group = groups[case["group"]]
        group["planned"] += 1
        pair = [accepted.get((case_id, arm)) for arm in ARMS]
        for arm, item in zip(ARMS, pair):
            if item is None:
                continue
            row, passed = item
            s = support[arm]
            s["silent_changes"] += int(row["silent_change"])
            for metric in ("human_seconds", "model_cost", "clarification_turns"):
                s[metric] += row[metric]
            if not passed:
                s["failed_ids"].append(case_id)
            if case["expected"] == "deliver":
                s["judged"] += 1
                s["correct"] += int(passed)
        if any(item is None for item in pair):
            group["incomplete_ids"].append(case_id)
            continue
        group["paired"] += 1
        group[{(True, True): "both", (True, False): "form_only",
               (False, True): "agent_only", (False, False): "neither"}[tuple(item[1] for item in pair)]] += 1
    complete = len(accepted) == len(cases) * 2
    agent = support["agent"]
    ready = complete and agent["correct"] * 10 >= agent["planned"] * 9 and agent["silent_changes"] == 0
    return {"planned_cases": len(cases), "planned_dispositions": dict(Counter(row["expected"] for row in cases.values())),
            "reviewed_rows": len(accepted), "groups": dict(groups), "arms": support,
            "ready": ready if complete else None}


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--reviews", type=Path, help="optional independent JSON review array")
    args = parser.parse_args(argv)
    cases = load_cases()
    rows = json.loads(args.reviews.read_text(encoding="utf-8")) if args.reviews else []
    if not isinstance(rows, list):
        parser.error("Reviews must be a JSON array")
    print(json.dumps(summarize(cases, rows), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
