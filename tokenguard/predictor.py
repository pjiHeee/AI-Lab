"""Statistical first-turn prediction. Only data that existed before the prediction
time is used. Cold-start numbers are assumptions, not measurements."""
import json
import math
from datetime import datetime, timezone

from . import db

VERSION = "stat-1"
BUCKET_FILES = {"none": 0, "small": 3, "medium": 10, "large": 25}
CALLS = {1: 3, 2: 5, 3: 8, 4: 14, 5: 22}
OUTPUT_PER_CALL = {"minimal": 250, "low": 300, "default": 600, "medium": 600, "high": 1100, "xhigh": 2000, "max": 3500}
# First-call context observed on this machine (Codex 0.180.0, Claude Code 2.1.358); it changes with configuration.
BASE_CONTEXT = {"codex": 14000, "claude": 45000}


def features(provider, model, effort, labels, summary, prompt_tokens, cli_version=None):
    files = summary.get("analyzed_files") or 0
    return {"provider": provider, "model": model, "effort": effort, "task_type": labels["task_type"],
            "complexity": labels["complexity"], "reads_bucket": labels["expected_file_reads_bucket"],
            "tests": labels["requires_tests"], "debugging": labels["requires_debugging"],
            "prompt_tokens": prompt_tokens, "code_tokens": summary.get("code_tokens_est", 0),
            "avg_file_tokens": int((summary.get("text_tokens_est", 0) / files) if files else 0),
            "project_id": summary.get("project_id"), "cli_version": cli_version}


def cold_start(f):
    calls = CALLS[f["complexity"]]
    reads = min(BUCKET_FILES[f["reads_bucket"]] * min(f["avg_file_tokens"] or 1500, 6000), 150000,
                max(f["code_tokens"], 2000) * 2)
    # Read content accumulates over the turn, so on average half of it is re-sent per call.
    inp = int(calls * (BASE_CONTEXT[f["provider"]] + f["prompt_tokens"] + reads / 2))
    out = int(calls * OUTPUT_PER_CALL[f["effort"]])
    return inp, out


def _model_family(model):
    text = (model or "").lower()
    return next((alias for alias in ("opus", "sonnet", "haiku", "fable") if alias in text), text)


def similarity(a, b):
    """Weighted share of matching features, over the features both sides have."""
    checks = [
        (3, "model", lambda x, y: float(_model_family(x) == _model_family(y))),
        (1, "effort", lambda x, y: float(x == y)),
        (2, "task_type", lambda x, y: float(x == y)),
        (2, "complexity", lambda x, y: 1 - abs(x - y) / 4),
        (2, "project_id", lambda x, y: float(x == y)),
        (1, "code_tokens", lambda x, y: max(0, 1 - abs(math.log10(x + 1) - math.log10(y + 1)))),
        (1, "reads_bucket", lambda x, y: float(x == y)),
        (1, "prompt_tokens", lambda x, y: max(0, 1 - abs(math.log10(x + 1) - math.log10(y + 1)))),
        (.5, "tests", lambda x, y: float(x == y)),
        (.5, "debugging", lambda x, y: float(x == y)),
        (.5, "cli_version", lambda x, y: float(x == y)),
    ]
    available = score = 0
    for weight, key, match in checks:
        if a.get(key) is not None and b.get(key) is not None:
            available += weight
            score += weight * match(a[key], b[key])
    return score / available if available >= 4 else 0.0


def quantile(pairs, q):
    """Weighted quantile of (value, weight) pairs."""
    pairs = sorted(pairs)
    target = q * sum(w for _, w in pairs)
    running = 0
    for value, weight in pairs:
        running += weight
        if running >= target - 1e-12:
            return value
    return pairs[-1][0]


def turn_usage(con, session_pk, turn_key):
    from .ingest import family
    pks = family(con, session_pk)
    marks = ",".join("?" * len(pks))
    row = con.execute(f"""SELECT COUNT(*) calls, SUM(input_tokens) i, SUM(output_tokens) o, SUM(total_tokens) t,
        SUM(completeness!='complete') partial FROM usage_events WHERE turn_key=? AND session_pk IN ({marks})""",
                      (turn_key, *pks)).fetchone()
    return None if not row["calls"] or row["partial"] else dict(row)


def samples(con, before=None):
    """First turn of every run, plus the first turn of imported sessions, with measured usage."""
    before = before or "9999"
    rows = con.execute("""SELECT t.*, s.provider, s.project_id, s.cli_version, s.imported FROM turns t
        JOIN sessions s ON s.id=t.session_pk WHERE s.parent_session_id IS NULL AND t.started_at IS NOT NULL
        ORDER BY t.started_at, t.id""").fetchall()
    seen, result = set(), []
    for row in rows:
        group = row["run_id"] or (f"session:{row['session_pk']}" if row["imported"] else None)
        if not group or group in seen:
            continue
        seen.add(group)
        if (row["ended_at"] or row["started_at"]) >= before:
            continue
        usage = turn_usage(con, row["session_pk"], row["turn_key"])
        if not usage:
            continue
        stored = None
        if row["run_id"]:
            stored = con.execute("SELECT features, total_tokens, method FROM predictions WHERE run_id=? AND "
                                 "scope='turn' ORDER BY id LIMIT 1", (row["run_id"],)).fetchone()
        if stored:
            feats = json.loads(stored["features"])
        else:
            prompt = con.execute("SELECT tokens_est FROM prompts WHERE session_pk=? AND turn_key=? ORDER BY seq",
                                 (row["session_pk"], row["turn_key"])).fetchone()
            feats = {"provider": row["provider"], "model": row["model"], "effort": row["effort"],
                     "project_id": row["project_id"], "cli_version": row["cli_version"],
                     "prompt_tokens": prompt[0] if prompt else None}
        # What really ran (e.g. after /model) describes past samples; `features` stays as predicted.
        observed = dict(feats, model=row["model"] or feats.get("model"), effort=row["effort"] or feats.get("effort"))
        result.append({"observed": observed, "run_id": row["run_id"], "session_pk": row["session_pk"], "turn_key": row["turn_key"],
                       "started_at": row["started_at"], "status": row["status"], "features": feats,
                       "duration_s": row["duration_ms"] / 1000 if row["duration_ms"] else None,
                       "actual": usage["t"], "input": usage["i"], "output": usage["o"], "calls": usage["calls"]})
    return result


def _recency(started_at, now_):
    age = (now_ - datetime.fromisoformat(started_at.replace("Z", "+00:00"))).total_seconds() / 86400
    return 0.5 ** (max(age, 0) / 30)


def predict(con, f, before=None, history=None):
    before = before or db.now()
    history = samples(con, before) if history is None else [x for x in history if x["started_at"] < before]
    now_ = datetime.fromisoformat(before.replace("Z", "+00:00")).astimezone(timezone.utc)
    similar = []
    for x in history:
        if x["observed"].get("provider") != f["provider"] or x["status"] != "completed":
            continue
        score = similarity(f, x["observed"])
        if score >= 0.5:
            similar.append((x, score * _recency(x["started_at"], now_)))
    inp, out = cold_start(f)
    raw_total = inp + out
    # Calibrate the cold-start rule with its own past errors for this provider and model.
    ratios = [x["actual"] / x["observed"]["raw_total"] for x in history
              if x["observed"].get("raw_total") and x["observed"].get("provider") == f["provider"]
              and _model_family(x["observed"].get("model")) == _model_family(f["model"]) and x["status"] == "completed"]
    factor = min(4.0, max(0.25, quantile([(r, 1) for r in ratios], .5))) if len(ratios) >= 3 else 1.0
    inp, out = int(inp * factor), int(out * factor)
    result = {"method": "cold_start_calibrated" if factor != 1.0 else "cold_start", "input": inp, "output": out,
              "total": inp + out, "p80": None, "p95": None, "low": (inp + out) // 2, "high": (inp + out) * 3,
              "calls": None, "duration_s": None, "confidence": "low", "samples": len(similar),
              "raw_total": raw_total, "version": VERSION}
    if not similar:
        return result
    totals = [(x["actual"], w) for x, w in similar]
    n = len(similar)
    share = min(1.0, n / 5)
    total = int(share * quantile(totals, .5) + (1 - share) * result["total"])
    out_share = quantile([(x["output"] / x["actual"], w) for x, w in similar if x["actual"]] or [(0.05, 1)], .5)
    result.update(total=total, output=int(total * out_share), method="historical" if n >= 5 else "blend")
    result["input"] = total - result["output"]
    result["confidence"] = "high" if n >= 30 else "medium" if n >= 5 else "low"
    if n >= 3:
        result["calls"] = quantile([(x["calls"], w) for x, w in similar], .5)
        timed = [(x["duration_s"], w) for x, w in similar if x["duration_s"]]
        result["duration_s"] = quantile(timed, .5) if len(timed) >= 3 else None
    if n >= 10:
        result["p80"] = max(total, quantile(totals, .8))
    if n >= 30:
        result["p95"] = max(result["p80"], quantile(totals, .95))
    if n >= 5:
        result["low"] = min(total, quantile(totals, .2))
        result["high"] = max(total, quantile(totals, .95 if n >= 30 else .9))
    return result


def run_scenario(con, f, turn_prediction, before=None):
    """Planning scenario for the whole run; the number of follow-ups is unknowable up front."""
    before = before or db.now()
    ratios = []
    for x in samples(con, before):
        if not x["run_id"] or x["features"].get("provider") != f["provider"]:
            continue
        run = con.execute("SELECT ended_at FROM runs WHERE run_id=?", (x["run_id"],)).fetchone()
        if not run or not run[0] or run[0] >= before:
            continue
        total = con.execute("SELECT SUM(total_tokens) FROM usage_events WHERE run_id=?", (x["run_id"],)).fetchone()[0]
        if total:
            ratios.append((max(1.0, total / x["actual"]), 1))
    base = turn_prediction["total"]
    if len(ratios) >= 5:
        return {"total": int(base * quantile(ratios, .5)), "low": base, "high": int(base * quantile(ratios, .9)),
                "samples": len(ratios), "method": "run_ratio_history"}
    return {"total": base * 2, "low": base, "high": base * 4, "samples": len(ratios),
            "method": "run_ratio_assumption"}


def save(con, run_id, scope, f, p):
    stored = dict(f, raw_total=p.get("raw_total"))
    db.insert(con, "predictions", {
        "run_id": run_id, "created_at": db.now(), "scope": scope, "method": p["method"], "predictor_version": VERSION,
        "input_tokens": p.get("input"), "output_tokens": p.get("output"), "total_tokens": p["total"],
        "low_tokens": p.get("low"), "high_tokens": p.get("high"), "p80_tokens": p.get("p80"),
        "p95_tokens": p.get("p95"), "model_calls": p.get("calls"), "duration_s": p.get("duration_s"),
        "confidence": p.get("confidence", "low"), "sample_count": p["samples"], "features": json.dumps(stored)})
