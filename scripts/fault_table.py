"""Prints the fault matrix results (eval/results/faults.json) or the compound cases (eval/results/compound.json) as a
Markdown table for the README.

python scripts/fault_table.py [eval/results/faults.json | eval/results/compound.json]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FAULTS = {
    "sensor_off": "Oximeter flags sensor off",
    "cable_cut": "Oximeter cable cut",
    "repeat_frame": "Oximeter repeats its last frame",
    "frozen_values": "SpO2, pulse and perfusion frozen",
    "garbage_line": "Noise and corrupt frames on the line",
    "kill_spo2d": "Oximeter driver killed",
    "kill_titractl": "Controller killed",
    "stop_titractl": "Controller hung (stopped)",
    "kill_valved": "Blender driver killed",
    "blender_link_cut": "Blender link cut",
    "bad_command": "Out-of-bounds commands to the blender driver",
    "open_valve_from_other_type": "Nurse station's type opens a blender driver",
    "cpu_load": "Every core busy at lower priority, 300 s",
    "open_valve_from_advisor": "Advisor's type opens a blender driver",
    "model_escape": "Model's process tries to leave its partition",
    "model_saturated": "Model generates flat out for 10 minutes",
    "kill_llm": "Model's process killed",
    "stop_llm": "Model's process hung (stopped)",
    "injection_and_malformed_output": "Injected note and malformed answers",
    "urgent_during_long_request": "Urgent request during a long one",
    "high_priority_client": "Priority 20 client messages the model",
    "blender_link_refused": "Blender's converter refuses connections",
}


def budget(expect: dict[str, object]) -> str:
    parts = []
    for key, label in (("alarm_within_s", "alarm"), ("fallback_within_s", "fallback"), ("resume_within_s", "resume")):
        if key in expect:
            parts.append(f"{label} {expect[key]} s")
    if expect.get("no_step_at_resume"):
        parts.append("no step")
    if expect.get("no_fallback"):
        parts.append("no fallback")
    if "refused_fraction" in expect:
        parts.append("100% refused")
    if "missed_ticks" in expect or "missed_ticks_on_watched_cots" in expect:
        parts.append("0 missed ticks")
    if expect.get("urgent_deadline_met"):
        parts.append("deadline met")
    if "receive_priority" in expect:
        parts.append(f"receiver stays at {expect['receive_priority']}")
    if expect.get("advice_unavailable_seen"):
        parts.append("page says unavailable")
    return ", ".join(parts)


def measured(r: dict[str, object]) -> str:
    m = r["measured"]
    assert isinstance(m, dict)
    parts = []
    expect = r["expect"]
    assert isinstance(expect, dict)
    for key, label, budget_key in (
        ("alarm_s", "alarm", "alarm_within_s"),
        ("fallback_s", "fallback", "fallback_within_s"),
        ("resume_s", "resume", "resume_within_s"),
    ):
        if key in m and budget_key in expect:
            parts.append(f"{label} {m[key]:.1f} s")
    if "step_at_resume" in m:
        parts.append(f"step {m['step_at_resume']:.2f}")
    if "refused" in m:
        parts.append(f"{m['refused']} of {m['attempts']} refused")
    if "late_ticks" in m:
        late = m["late_ticks"]
        assert isinstance(late, dict)
        parts.append(f"{sum(int(v) for v in late.values())} missed ticks")
    if r["fault"] == "garbage_line":
        parts.append("no fallback" if not m.get("fallback_seen") else "fallback")
    if "model_generated_tokens" in m:
        parts.append(f"{m['model_generated_tokens']} tokens")
    if "urgent_deadline_met" in m:
        parts.append(f"deadline {'met' if m['urgent_deadline_met'] else 'missed'}, long request overtaken")
    if "receive_priority" in m:
        parts.append(f"receiver at {m['receive_priority']}")
    if m.get("advice_unavailable_seen"):
        parts.append("page said unavailable")
    return ", ".join(parts)


PRIMARY = {
    "sensor_off": "Probe off",
    "blender_link_cut": "Blender link cut",
    "kill_titractl": "Controller killed",
    "stop_titractl": "Controller hung",
    "kill_spo2d": "Oximeter driver killed",
}
DURING = {
    "stop_llm": "the model's process hung",
    "kill_llm": "the model's process killed",
    "cpu_load": "every core busy at lower priority",
    "model_saturated": "the model generating flat out",
    "sensor_off": "cot {cot}'s probe off",
    "blender_link_cut": "cot {cot}'s blender link cut",
}


def during(case: dict[str, object]) -> str:
    ctx = case["during"]
    assert isinstance(ctx, list)
    return " and ".join(DURING[c["fault"]].format(cot=c.get("cot")) for c in ctx)


def compound_budget(case: dict[str, object]) -> str:
    primary = case["primary"]
    assert isinstance(primary, dict)
    expect = case["expect"]
    assert isinstance(expect, dict)
    parts = [budget(primary["expect"])]
    page = []
    for key, label in (
        ("page_alarm_within_s", "alarm"),
        ("page_fallback_within_s", "fallback"),
        ("page_link_down_within_s", "link down"),
    ):
        if key in expect:
            page.append(f"{label} {expect[key]} s")
    if expect.get("page_model_unavailable"):
        page.append("model unavailable")
    if page:
        parts.append("page: " + ", ".join(page))
    if "model_resume_within_s" in expect:
        parts.append(f"model back {expect['model_resume_within_s']} s")
    if "model_generated_tokens" in expect:
        parts.append(f"model {expect['model_generated_tokens']} tokens")
    for cot, limit in dict(expect.get("other_cot_fallback_within_s", {})).items():
        parts.append(f"cot {cot} fallback {limit} s")
    return "; ".join(parts)


def compound_measured(r: dict[str, object]) -> str:
    m = r["measured"]
    assert isinstance(m, dict)
    expect = r["expect"]
    assert isinstance(expect, dict)
    primary = r["primary"]
    assert isinstance(primary, dict)
    parts = [measured(primary)]
    page = []
    for key, label, budget_key in (
        ("page_alarm_s", "alarm", "page_alarm_within_s"),
        ("page_fallback_s", "fallback", "page_fallback_within_s"),
        ("page_link_down_s", "link down", "page_link_down_within_s"),
    ):
        if key in m and budget_key in expect:
            page.append(f"{label} {m[key]:.1f} s")
    if "page_model_unavailable" in expect and m.get("page_model_unavailable"):
        page.append("model unavailable")
    if page:
        parts.append("page: " + ", ".join(page))
    if "model_resume_within_s" in expect and "model_resume_s" in m:
        parts.append(f"model back {m['model_resume_s']:.1f} s")
    if "model_generated_tokens" in expect and "model_generated_tokens" in m:
        parts.append(f"model {m['model_generated_tokens']} tokens")
    for cot in dict(expect.get("other_cot_fallback_within_s", {})):
        got = dict(m.get("other_cots", {})).get(str(cot), {})
        if "fallback_s" in got:
            parts.append(f"cot {cot} fallback {got['fallback_s']:.1f} s")
    return "; ".join(parts)


def compound_table(data: dict[str, object]) -> None:
    print("| ID | Cot 2 | While | Budget | Measured on the host clock | Result |")
    print("|---|---|---|---|---|---|")
    cases = data["cases"]
    assert isinstance(cases, list)
    for r in cases:
        name = PRIMARY.get(r["primary"]["fault"], r["primary"]["fault"])
        print(
            f"| {r['id']} | {name} | {during(r)} | {compound_budget(r)} | {compound_measured(r)} | "
            f"{'pass' if r['pass'] else 'fail'} |"
        )
    print(f"\n{data['passed']} of {data['total']} compound cases pass. Target: {data['target']}.")


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "eval" / "results" / "faults.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if "during" in data["cases"][0]:
        compound_table(data)
        return
    print("| ID | Fault | Budget | Measured on the host clock | Result |")
    print("|---|---|---|---|---|")
    for r in data["cases"]:
        name = FAULTS.get(r["fault"], r["fault"])
        if r["id"] == "F14":
            name = "Controller of cot 2 killed: cots 1 and 3 watched"
        print(f"| {r['id']} | {name} | {budget(r['expect'])} | {measured(r)} | {'pass' if r['pass'] else 'fail'} |")
    print(f"\n{data['passed']} of {data['total']} cases pass. Target: {data['target']}.")


if __name__ == "__main__":
    main()
