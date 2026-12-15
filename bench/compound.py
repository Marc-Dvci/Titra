"""Compound faults: one cot fails while something else on the board is already wrong.

    python -m bench.compound [--warmup 360] [--cases C1,C2,...] [--types] [--out eval/results/compound.json]
                             [--ssh PATH] [--ssh-key FILE] [--station URL]

Each case in eval/compound_matrix.json starts the faults under "during" (the model hung or killed, every core busy,
the model generating flat out, another cot's probe off or blender link cut), then runs a primary fault on cot 2 with
the same injection, measures and budgets as the single-fault matrix (bench/live.py). Three more questions are
answered from outside the guest: did the nurse station's own API show the cot's alarm and fallback, and the model
as unavailable; did the model come back; and did the other failing cot reach its own safe state.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from bench import live
from bench.live import CotTwin, Guest, Recorder

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "eval" / "compound_matrix.json"
STATION = "http://127.0.0.1:8080"

# One look at the nurse station: host time, its /api/cots answer, its /api/advice answer.
Look = tuple[float, dict[str, Any], dict[str, Any]]


def cot_on_page(cots: dict[str, Any], cot: int) -> dict[str, Any]:
    """The station's row for one cot, or an empty dict if the page did not have it."""
    for row in cots.get("cots", []):
        if isinstance(row, dict) and row.get("cot") == cot:
            return row
    return {}


def page_measures(looks: list[Look], cot: int, t_fault: float) -> dict[str, Any]:
    """When the station first showed the cot's alarm, its fallback, its blender link down and the model as unavailable."""
    m: dict[str, Any] = {"page_looks": len(looks)}
    for t, cots, advice in looks:
        if t < t_fault:
            continue
        row = cot_on_page(cots, cot)
        if "page_alarm_s" not in m and int(row.get("alarm", 0)) >= 2:
            m["page_alarm_s"] = round(t - t_fault, 2)
        if "page_fallback_s" not in m and row.get("mode") == "fallback":
            m["page_fallback_s"] = round(t - t_fault, 2)
        if "page_link_down_s" not in m and row.get("blender_link") == 0:
            m["page_link_down_s"] = round(t - t_fault, 2)
        if "page_model_unavailable_s" not in m and advice.get("model") == "unavailable":
            m["page_model_unavailable_s"] = round(t - t_fault, 2)
    m["page_model_unavailable"] = "page_model_unavailable_s" in m
    return m


def other_cot_measures(rec: Recorder, cot: int, fault: str, t_start: float) -> dict[str, Any]:
    """The safe state another failing cot reached, from the frames its blender received and the blender's own state."""
    ev = rec.since(t_start, cot)
    m: dict[str, Any] = {"fault": fault}
    if fault == "sensor_off":
        alarm = live.first(ev, lambda e: e.kind == "bl" and e.data["alarm"] >= 2)
        high = live.first(ev, lambda e: e.kind == "bl" and e.data["alarm"] == 3)
        if alarm is not None:
            m["alarm_s"] = round(alarm.t - t_start, 2)
        if high is not None:
            m["fallback_s"] = round(high.t - t_start, 2)
            m["fallback_fio2"] = high.data["fio2"]
    elif fault == "blender_link_cut":
        fb = live.first(ev, lambda e: e.kind == "blender_state" and e.data["state"] == "F")
        if fb is not None:
            m["fallback_s"] = round(fb.t - t_start, 2)
            m["fallback_fio2"] = fb.data["fio2"]
    return m


def judge_compound(case: dict[str, Any], primary: dict[str, Any], m: dict[str, Any]) -> bool:
    """The primary fault's own budgets, then the compound case's: the page, the model and the other failing cot."""
    ok = bool(primary.get("pass"))
    for key, budget in case["expect"].items():
        if key == "page_alarm_within_s":
            ok &= "page_alarm_s" in m and m["page_alarm_s"] <= budget
        elif key == "page_fallback_within_s":
            ok &= "page_fallback_s" in m and m["page_fallback_s"] <= budget
        elif key == "page_link_down_within_s":
            ok &= "page_link_down_s" in m and m["page_link_down_s"] <= budget
        elif key == "page_model_unavailable":
            ok &= bool(m.get("page_model_unavailable")) == bool(budget)
        elif key == "model_resume_within_s":
            ok &= "model_resume_s" in m and m["model_resume_s"] <= budget
        elif key == "model_generated_tokens":
            ok &= m.get("model_generated_tokens", 0) >= budget
        elif key == "other_cot_fallback_within_s":
            others = m.get("other_cots", {})
            for cot, limit in budget.items():
                got = others.get(str(cot), {})
                ok &= "fallback_s" in got and got["fallback_s"] <= limit
        else:
            raise ValueError(f"unknown expectation {key}")
    return ok


def primary_case(case: dict[str, Any]) -> dict[str, Any]:
    """The primary fault as a case of the single-fault matrix, under the compound case's id."""
    return {"id": case["id"], **case["primary"]}


async def look_at_station(url: str) -> tuple[dict[str, Any], dict[str, Any]]:
    def get(path: str) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(url + path, timeout=2.0) as r:  # noqa: S310 - the station on this host
                data: dict[str, Any] = json.loads(r.read().decode("utf-8", errors="replace"))
                return data
        except (OSError, ValueError):
            return {}

    cots, advice = await asyncio.gather(asyncio.to_thread(get, "/api/cots"), asyncio.to_thread(get, "/api/advice"))
    return cots, advice


async def watch_station(url: str, rec: Recorder, looks: list[Look], every_s: float, stop: asyncio.Event) -> None:
    while not stop.is_set():
        cots, advice = await look_at_station(url)
        looks.append((rec.now(), cots, advice))
        try:
            await asyncio.wait_for(stop.wait(), every_s)
        except TimeoutError:
            pass


async def start_context(
    ctx: dict[str, Any], cots: dict[int, CotTwin], rec: Recorder, guest: Guest, m: dict[str, Any]
) -> asyncio.Future[Any] | None:
    """Starts one 'during' fault and returns the task that ends it, or None if it ends by itself."""
    fault = ctx["fault"]
    duration = float(ctx.get("duration_s", 0))
    t = rec.now()
    rec.add(int(ctx.get("cot", 0)), "context_start", fault=fault)
    if fault in ("stop_llm", "kill_llm"):
        first_status = await guest.json_line("cat /dev/llm", timeout=10.0)
        t = rec.now()
        await guest.signal("llm", 0, "STOP" if fault == "stop_llm" else "KILL")

        async def model_back() -> None:
            seen = await live.watch_model_restart(guest, rec, t, first_status.get("pid"))
            if "resume_s" in seen:
                m["model_resume_s"] = seen["resume_s"]
            m["model_ready_after_ms"] = seen.get("model_ready_after_ms")

        return asyncio.ensure_future(model_back())
    if fault == "cpu_load":
        return asyncio.ensure_future(
            guest.run(f"/system/bin/titra-burn -n 4 -p 10 -t {int(duration)}", timeout=duration + 60)
        )
    if fault == "model_saturated":

        async def saturate() -> None:
            cmd = guest.typed("advisor_t", f"/system/bin/advisor -S {int(duration)}")
            _, out = await guest.run(cmd, timeout=duration + 120.0)
            m.update(live.model_measures("model_saturated", out))

        return asyncio.ensure_future(saturate())
    cot = int(ctx["cot"])
    twin = cots[cot]
    if fault == "sensor_off":
        twin.ox.force("sensor_off")

        async def probe_back() -> None:
            await asyncio.sleep(duration)
            twin.ox.force(None)
            m.setdefault("other_cots", {})[str(cot)] = other_cot_measures(rec, cot, fault, t)

        return asyncio.ensure_future(probe_back())
    if fault == "blender_link_cut":
        twin.bl_link.refusing = True
        twin.bl_link.drop()

        async def link_back() -> None:
            await asyncio.sleep(duration)
            twin.bl_link.refusing = False
            m.setdefault("other_cots", {})[str(cot)] = other_cot_measures(rec, cot, fault, t)

        return asyncio.ensure_future(link_back())
    raise ValueError(f"unknown context fault {fault}")


async def run_compound(
    case: dict[str, Any], cots: dict[int, CotTwin], rec: Recorder, guest: Guest, station: str, every_s: float
) -> dict[str, Any]:
    primary = primary_case(case)
    cot = int(primary["cot"])
    await live.wait_quiet(rec, cot)
    m: dict[str, Any] = {}
    looks: list[Look] = []
    stop = asyncio.Event()
    watcher = asyncio.ensure_future(watch_station(station, rec, looks, every_s, stop))
    t_ctx = rec.now()
    pending = [await start_context(ctx, cots, rec, guest, m) for ctx in case["during"]]
    await asyncio.sleep(2.0)
    result = await live.run_case(primary, cots, rec, guest)
    t_fault = next(e.t for e in rec.events if e.kind == "fault_start" and e.data.get("id") == case["id"])
    for task in pending:
        if task is not None:
            await task
    stop.set()
    await watcher
    m.update(page_measures(looks, cot, t_fault))
    m["primary_after_context_s"] = round(t_fault - t_ctx, 2)
    out = {
        "id": case["id"],
        "title": case["title"],
        "during": case["during"],
        "primary": result,
        "expect": case["expect"],
        "measured": m,
    }
    out["pass"] = judge_compound(case, result, m)
    return out


async def main_async(a: argparse.Namespace) -> None:
    rec = Recorder()
    cots = {n: CotTwin(n, rec) for n in range(1, a.cots + 1)}
    for twin in cots.values():
        await twin.start()
    guest = Guest(types=a.types, ssh=a.ssh, key=a.ssh_key)
    starts = await live.process_starts(guest, cots)
    unprompted: list[dict[str, Any]] = []

    async def ticker() -> None:
        nxt = time.monotonic()
        while True:
            nxt += 1.0
            await asyncio.sleep(max(nxt - time.monotonic(), 0.0))
            for twin in cots.values():
                twin.tick()

    tick_task = asyncio.ensure_future(ticker())
    print(f"compound: warm-up {a.warmup} s", flush=True)
    await asyncio.sleep(a.warmup)
    warm_end = rec.now()
    later = await live.process_starts(guest, cots)
    unprompted += live.unprompted_restarts(starts, later, "warm-up")
    starts = {k: later.get(k) if later.get(k) is not None else v for k, v in starts.items()}
    matrix = json.loads(Path(a.matrix).read_text(encoding="utf-8"))
    wanted = set(a.cases.split(",")) if a.cases else None
    results = []
    for case in matrix["cases"]:
        if wanted and case["id"] not in wanted:
            continue
        r = await run_compound(case, cots, rec, guest, a.station, float(matrix.get("page_poll_s", 1.0)))
        print(f"compound: {r['id']}: {'pass' if r['pass'] else 'FAIL'} {r['primary']['measured']} {r['measured']}")
        results.append(r)
        await asyncio.sleep(a.gap)
        later = await live.process_starts(guest, cots)
        purpose = list(live.on_purpose(r["primary"]))
        purpose += [p for ctx in case["during"] for p in live.on_purpose({"cot": 0, **ctx})]
        unprompted += live.unprompted_restarts(starts, later, r["id"], tuple(purpose))
        starts = {k: later.get(k) if later.get(k) is not None else v for k, v in starts.items()}
    tick_task.cancel()
    summary = {
        "target": a.target,
        "clock": "host monotonic clock, outside the guest",
        "types": a.types,
        "warmup_s": a.warmup,
        "closed_loop_during_warmup": live.closed_loop(cots, 30.0, warm_end),
        "unprompted_restarts": unprompted,
        "cases": results,
        "passed": sum(1 for r in results if r["pass"]),
        "total": len(results),
    }
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    events = ROOT / "data" / "runs" / (out.stem + "_events.jsonl")
    events.parent.mkdir(parents=True, exist_ok=True)
    with events.open("w", encoding="utf-8") as fh:
        for e in rec.events:
            fh.write(json.dumps({"t": round(e.t, 3), "cot": e.cot, "kind": e.kind, **e.data}) + "\n")
    print(f"compound: {summary['passed']} of {summary['total']} cases passed -> {out}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m bench.compound")
    ap.add_argument("--cots", type=int, default=3)
    ap.add_argument("--warmup", type=float, default=360.0)
    ap.add_argument("--gap", type=float, default=45.0, help="seconds of recovery between cases")
    ap.add_argument("--cases", help="comma-separated case ids, default all")
    ap.add_argument("--matrix", default=str(MATRIX))
    ap.add_argument("--types", action="store_true", help="the guest runs under the security policy (on -T)")
    ap.add_argument("--out", default=str(ROOT / "eval" / "results" / "compound.json"))
    ap.add_argument("--ssh", default="ssh", help="the ssh client to use")
    ap.add_argument("--ssh-key", help="the key for the guest's root user")
    ap.add_argument("--station", default=STATION, help="the nurse station's address, as forwarded to this host")
    ap.add_argument("--target", default="QNX 8.0 in QEMU with hardware acceleration, x86_64, 4 CPUs")
    a = ap.parse_args()
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
