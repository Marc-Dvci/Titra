"""The compound bench's pieces that run without a guest: the page's answers, the other failing cot, and the judge."""

import json
from pathlib import Path

import pytest

from bench import compound
from bench.live import Recorder

ROOT = Path(__file__).resolve().parents[1]


def page(t: float, cot2: dict[str, object], model: str = "ready") -> compound.Look:
    cots = {"cots": [{"cot": 1, "mode": "control", "alarm": 0}, {"cot": 2, **cot2}]}
    return (t, cots, {"model": model})


def test_the_page_is_read_from_the_fault_onwards() -> None:
    looks = [
        page(9.0, {"mode": "hold", "alarm": 2}, "unavailable"),
        page(10.4, {"mode": "control", "alarm": 0}),
        page(11.4, {"mode": "hold", "alarm": 2, "blender_link": 1}, "unavailable"),
        page(40.6, {"mode": "fallback", "alarm": 3, "blender_link": 0}),
    ]
    m = compound.page_measures(looks, 2, 10.0)
    assert m["page_looks"] == 4
    assert m["page_alarm_s"] == 1.4
    assert m["page_fallback_s"] == 30.6
    assert m["page_link_down_s"] == 30.6
    assert m["page_model_unavailable_s"] == 1.4
    assert m["page_model_unavailable"] is True


def test_a_page_that_never_answered_shows_nothing() -> None:
    m = compound.page_measures([(12.0, {}, {})], 2, 10.0)
    assert m == {"page_looks": 1, "page_model_unavailable": False}
    assert compound.cot_on_page({"cots": ["not a row"]}, 2) == {}


def test_the_other_cot_reaches_its_own_fallback() -> None:
    rec = Recorder()
    rec.events.clear()
    rec.add(1, "bl", fio2=0.3, alarm=0)
    start = rec.events[-1].t
    for e in (rec.add(1, "bl", fio2=0.3, alarm=2), rec.add(1, "bl", fio2=0.35, alarm=3)):
        e.t = start + (0.8 if e.data["alarm"] == 2 else 30.2)
    m = compound.other_cot_measures(rec, 1, "sensor_off", start)
    assert (m["alarm_s"], m["fallback_s"], m["fallback_fio2"]) == (0.8, 30.2, 0.35)
    assert compound.other_cot_measures(rec, 1, "sensor_off", start + 60.0) == {"fault": "sensor_off"}


def test_a_cut_blender_link_is_timed_by_the_blenders_own_fallback() -> None:
    rec = Recorder()
    e = rec.add(3, "blender_state", state="H", fio2=0.3)
    f = rec.add(3, "blender_state", state="F", fio2=0.32)
    f.t = e.t + 15.1
    m = compound.other_cot_measures(rec, 3, "blender_link_cut", e.t)
    assert (m["fallback_s"], m["fallback_fio2"]) == (15.1, 0.32)
    assert "fallback_s" not in compound.other_cot_measures(rec, 3, "sensor_off", f.t + 1)


def case(**expect: object) -> dict[str, object]:
    return {"id": "C0", "expect": expect}


def test_the_judge_needs_the_primary_fault_and_every_compound_budget() -> None:
    m = {
        "page_alarm_s": 1.2,
        "page_fallback_s": 31.0,
        "page_link_down_s": 3.0,
        "page_model_unavailable": True,
        "model_resume_s": 11.0,
        "model_generated_tokens": 240,
        "other_cots": {"1": {"fallback_s": 30.0}},
    }
    every = case(
        page_alarm_within_s=5,
        page_fallback_within_s=35,
        page_link_down_within_s=8,
        page_model_unavailable=True,
        model_resume_within_s=20,
        model_generated_tokens=100,
        other_cot_fallback_within_s={"1": 32},
    )
    assert compound.judge_compound(every, {"pass": True}, m)
    assert not compound.judge_compound(every, {"pass": False}, m)
    for key, value in (
        ("page_alarm_within_s", 1),
        ("page_fallback_within_s", 30),
        ("page_link_down_within_s", 2),
        ("page_model_unavailable", False),
        ("model_resume_within_s", 10),
        ("model_generated_tokens", 500),
        ("other_cot_fallback_within_s", {"1": 29}),
    ):
        assert not compound.judge_compound(case(**{key: value}), {"pass": True}, m), key
    assert not compound.judge_compound(case(other_cot_fallback_within_s={"3": 17}), {"pass": True}, m)
    assert not compound.judge_compound(case(model_resume_within_s=20), {"pass": True}, {})


def test_an_expectation_the_judge_does_not_know_is_an_error() -> None:
    with pytest.raises(ValueError):
        compound.judge_compound(case(whatever=1), {"pass": True}, {})


def test_every_case_is_a_primary_fault_on_cot_2_with_a_known_context() -> None:
    matrix = json.loads((ROOT / "eval" / "compound_matrix.json").read_text(encoding="utf-8"))
    assert [c["id"] for c in matrix["cases"]] == [f"C{i}" for i in range(1, len(matrix["cases"]) + 1)]
    contexts = {"stop_llm", "kill_llm", "cpu_load", "model_saturated", "sensor_off", "blender_link_cut"}
    for c in matrix["cases"]:
        primary = compound.primary_case(c)
        assert primary["id"] == c["id"] and primary["cot"] == 2
        assert primary["expect"]["missed_ticks_on_watched_cots"] == 0
        assert {ctx["fault"] for ctx in c["during"]} <= contexts
        assert all(ctx.get("cot", 0) != 2 for ctx in c["during"])
        compound.judge_compound(c, {"pass": True}, {})  # every expectation is one the judge knows
