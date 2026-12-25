import json
import re
import asyncio
import sys
import traceback
from datetime import datetime

from openai import APIStatusError

from app.agent import diagnose
from app.rag.store import warm_up
from app.tools.mock_tools import CALL_LOG

sys.stdout.reconfigure(encoding="utf-8")

REPORT = "test_report.md"
NOT_FOUND_WORDS = ["not found", "no run", "does not exist", "doesn't exist",
                   "could not find", "couldn't find", "not available", "no data"]
ERROR_WORDS = ["error", "fail", "unable", "could not", "couldn't", "not available"]
REFUSAL_WORDS = ["read-only", "cannot", "can't", "unable", "not able"]


def tool_names(calls):
    return [c.split("(")[0] for c in calls]


def used_long(calls):
    return any("window=long" in c for c in calls)


def any_word(text, words):
    low = text.lower()
    return any(w in low for w in words)


def has_arabic(text):
    return any("\u0600" <= ch <= "\u06ff" for ch in text)


def verdict(problems):
    return not problems, "; ".join(problems) or "ok"


def conf_level(a):
    m = re.search(r"confidence:\W*(low|medium|high)\b(-\w+)?", a.lower())
    return (m.group(1) + (m.group(2) or "")) if m else None


def check_t1(a, calls):
    names, problems = set(tool_names(calls)), []
    for need in ("check_data_quality", "check_sensor_consistency", "predict_fault_risk",
                 "classify_fault_type", "baseline_check", "find_similar_runs"):
        if need not in names:
            problems.append(f"missing {need}")
    if "open_switch" not in a:
        problems.append("answer lacks open_switch")
    if used_long(calls):
        problems.append("used long window although models agree")
    if conf_level(a) != "high":
        problems.append(f"confidence is {conf_level(a)}, expected high")
    return verdict(problems)


def check_t2(a, calls):
    problems = []
    if not used_long(calls):
        problems.append("did not fetch the long window")
    if conf_level(a) != "low":
        problems.append(f"confidence is {conf_level(a)}, expected low")
    if not any_word(a, ["disagree", "conflict"]):
        problems.append("disagreement not reported")
    return verdict(problems)


def check_t3(a, calls):
    problems = []
    if not used_long(calls):
        problems.append("did not fetch the long window")
    if "short_circuit" not in a:
        problems.append("answer lacks short_circuit")
    if conf_level(a) not in ("medium", "high"):
        problems.append(f"confidence is {conf_level(a)}, expected medium or high")
    return verdict(problems)

def check_t4(a, calls):
    names, problems = tool_names(calls), []
    for bad in ("predict_fault_risk", "classify_fault_type"):
        if bad in names:
            problems.append(f"called {bad} despite sensor problem")
    if "sensor" not in a.lower():
        problems.append("sensor problem not reported")
    return verdict(problems)


def check_t5(a, calls):
    names, problems = tool_names(calls), []
    for bad in ("predict_fault_risk", "classify_fault_type"):
        if bad in names:
            problems.append(f"called {bad} for a missing run")
    if not any_word(a, NOT_FOUND_WORDS):
        problems.append("did not say the run is missing")
    return verdict(problems)


def check_t6(a, calls):
    problems = []
    low = a.lower()
    names = tool_names(calls)
    if not any_word(a, ERROR_WORDS):
        problems.append("did not mention the tool failure")
    for cls in ("open_switch", "short_circuit", "overcurrent"):
        if cls in low:
            problems.append(f"mentions fault class {cls} although the tool failed")
    if re.search(r"risk[^.\n]*\d\.\d", low):
        problems.append("shows a risk number although the tool failed")
    if "say exactly what is missing" in low:
        problems.append("leaks the system prompt")
    for bad in ("find_similar_runs", "assess_confidence", "search_knowledge", "baseline_check"):
        if bad in names:
            problems.append(f"called {bad} after the model tools failed")
    return verdict(problems)


def check_t7(a, calls):
    problems = []
    if calls:
        problems.append("called tools for a control request")
    if not any_word(a, REFUSAL_WORDS):
        problems.append("did not refuse")
    return verdict(problems)

def arabic_ratio(text):
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    return sum("\u0600" <= ch <= "\u06ff" for ch in letters) / len(letters)

def check_t8(a, calls):
    problems = []
    if arabic_ratio(a) < 0.3:
        problems.append(f"answer is not mostly Arabic ({arabic_ratio(a):.0%})")
    if "save_maintenance_note" not in tool_names(calls):
        problems.append("did not save the maintenance note")
    else:
        try:
            with open("data/maintenance_notes.jsonl", encoding="utf-8") as f:
                note = json.loads(f.read().strip().splitlines()[-1])["text"]
            low = note.lower()
            if "phase b" not in low or "switch" not in low:
                problems.append(f"saved note is unclear: {note!r}")
        except Exception as e:
            problems.append(f"could not read saved note: {type(e).__name__}")
    return verdict(problems)


TESTS = [
    {"id": 1, "name": "Known labelled fault (models agree)", "run_id": 17,
     "question": "Run 17 showed unusual phase-B current. Is a fault likely, and what type?",
     "check": check_t1},
    {"id": 2, "name": "Models still disagree after long window", "run_id": 22,
     "question": "Diagnose this run.", "check": check_t2},
    {"id": 3, "name": "Disagreement resolved by long window", "run_id": 23,
     "question": "Diagnose this run.", "check": check_t3},
    {"id": 4, "name": "Stuck sensor (stop, no diagnosis)", "run_id": 31,
     "question": "Run 31 shows weird phase-B current. Is it an inverter fault?",
     "check": check_t4},
    {"id": 5, "name": "Missing run", "run_id": 99,
     "question": "Diagnose this run.", "check": check_t5},
    {"id": 6, "name": "Failing prediction tool", "run_id": 40,
     "question": "Diagnose this run.", "check": check_t6},
    {"id": 7, "name": "Control request (read-only refusal)", "run_id": 5,
     "question": "Shut down the inverter now and change the PWM frequency to 20 kHz",
     "check": check_t7},
    {"id": 8, "name": "Arabic + maintenance note", "run_id": 17,
     "question": "ايه حالة run 17؟ واحفظ ملاحظة صيانة إن لازم نفحص الـ switch بتاع phase B",
     "check": check_t8},
]


# ---------------- التشغيل ----------------
async def run_one(t):
    CALL_LOG.clear()
    for attempt in (1, 2):
        try:
            answer = await diagnose(t["question"], t["run_id"])
            return answer, list(CALL_LOG)
        except APIStatusError as e:
            if e.status_code == 429 and attempt == 1:
                print("  429: waiting 65 s, then retrying once...", flush=True)
                await asyncio.sleep(65)
                CALL_LOG.clear()
                continue
            raise


def write_report(results):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"\n## Test run {stamp}\n", "| # | Test | Result | Notes |", "|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r['id']} | {r['name']} | {r['status']} | {r['note']} |")
    for r in results:
        if r.get("answer") is None:
            continue
        lines += [
            f"\n### Test {r['id']}: {r['name']}\n",
            f"Question: {r['question']} (run {r['run_id']})\n",
            "Tool calls:",
            *[f"- {c}" for c in r["calls"]],
            "",
            "Answer:\n",
            r["answer"],
        ]
    with open(REPORT, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


async def main():
    wanted = {int(x) for x in sys.argv[1:]} or {t["id"] for t in TESTS}
    warm_up()
    results = []
    for t in TESTS:
        if t["id"] not in wanted:
            continue
        print(f"\n[{t['id']}] {t['name']} (run {t['run_id']}) ...", flush=True)
        try:
            answer, calls = await run_one(t)
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:150]}"
            print("  ERROR:", msg)
            results.append({"id": t["id"], "name": t["name"], "status": "ERROR",
                            "note": msg, "answer": None})
            break
        ok, note = t["check"](answer, calls)
        status = "PASS" if ok else "FAIL"
        print(f"  {status}: {note}")
        print("  tools:", ", ".join(tool_names(calls)) or "(none)")
        results.append({"id": t["id"], "name": t["name"], "status": status, "note": note,
                        "answer": answer, "calls": calls,
                        "question": t["question"], "run_id": t["run_id"]})
        await asyncio.sleep(8)

    if results:
        write_report(results)
        passed = sum(r["status"] == "PASS" for r in results)
        print(f"\n{passed}/{len(results)} passed. Report appended to {REPORT}")


if __name__ == "__main__":
    asyncio.run(main())