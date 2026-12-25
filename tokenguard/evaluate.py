"""Prediction accuracy: recorded pre-run predictions vs actuals, and a time-ordered replay."""
from . import predictor

TERMINAL = ("completed", "cancelled")


def recorded(con):
    """One row per run whose first-turn prediction has a measured actual. Imported history is excluded."""
    rows = []
    for x in predictor.samples(con):
        if not x["run_id"]:
            continue
        p = con.execute("SELECT * FROM predictions WHERE run_id=? AND scope='turn' ORDER BY id LIMIT 1",
                        (x["run_id"],)).fetchone()
        if not p:
            continue
        run = con.execute("SELECT baseline_v03, completion FROM runs WHERE run_id=?", (x["run_id"],)).fetchone()
        cls = con.execute("SELECT method FROM task_classifications WHERE run_id=? ORDER BY id LIMIT 1",
                          (x["run_id"],)).fetchone()
        error = p["total_tokens"] - x["actual"]
        rows.append({
            "run_id": x["run_id"], "started_at": x["started_at"], "status": x["status"],
            "completion": run["completion"] if run else "unknown", "model": x["features"].get("model"),
            "task_type": x["features"].get("task_type"), "predicted_tokens": p["total_tokens"],
            "actual_tokens": x["actual"], "absolute_error": abs(error),
            "relative_error": abs(error) / x["actual"] if x["actual"] else None,
            "direction": "over" if error > 0 else "under" if error < 0 else "exact",
            "prediction_method": p["method"], "predictor_version": p["predictor_version"],
            "confidence": p["confidence"], "sample_count": p["sample_count"], "p80": p["p80_tokens"],
            "p95": p["p95_tokens"], "baseline_v03": run["baseline_v03"] if run else None,
            "classification_method": cls[0] if cls else None})
    return rows


def metrics(pairs):
    """pairs: (predicted, actual)."""
    if not pairs:
        return {"n": 0}
    errors = sorted(abs(p - a) for p, a in pairs)
    mid = len(errors) // 2
    return {"n": len(pairs), "mae": sum(errors) / len(errors),
            "wape": sum(errors) / sum(a for _, a in pairs),
            "median_ae": errors[mid] if len(errors) % 2 else (errors[mid - 1] + errors[mid]) / 2,
            "over_rate": sum(p > a for p, a in pairs) / len(pairs),
            "under_rate": sum(p < a for p, a in pairs) / len(pairs)}


def coverage(rows, key):
    have = [r for r in rows if r[key] is not None]
    return {"n": len(have), "coverage": sum(r["actual_tokens"] <= r[key] for r in have) / len(have) if have else None}


def report(con):
    rows = recorded(con)
    completed = [r for r in rows if r["status"] == "completed"]
    result = {"completed": metrics([(r["predicted_tokens"], r["actual_tokens"]) for r in completed]),
              "cancelled_or_unknown": metrics([(r["predicted_tokens"], r["actual_tokens"])
                                               for r in rows if r["status"] != "completed"]),
              "v03_baseline": metrics([(r["baseline_v03"], r["actual_tokens"]) for r in completed
                                       if r["baseline_v03"]]),
              "p80": coverage(completed, "p80"), "p95": coverage(completed, "p95")}
    for field in ("model", "task_type", "predictor_version", "classification_method"):
        result["by_" + field] = {
            str(value): metrics([(r["predicted_tokens"], r["actual_tokens"]) for r in completed if r[field] == value])
            for value in {r[field] for r in completed}}
    # Replay: each sample is predicted only from samples that had finished before it started.
    history = predictor.samples(con)
    replay = []
    for x in history:
        f = x["features"]
        if x["status"] == "completed" and f.get("complexity") and f.get("effort") in predictor.OUTPUT_PER_CALL:
            guess = predictor.predict(con, f, before=x["started_at"])
            replay.append((guess["total"], x["actual"]))
    result["replay_current_predictor"] = metrics(replay)
    overhead = con.execute("""SELECT method, COUNT(*) n, SUM(cache_hit) cache_hits, SUM(total_tokens) tokens,
        SUM(duration_s) seconds FROM task_classifications GROUP BY method""").fetchall()
    result["classifier_overhead"] = [dict(r) for r in overhead]
    work = con.execute("SELECT SUM(total_tokens) FROM usage_events WHERE run_id IS NOT NULL").fetchone()[0]
    spent = sum(r["tokens"] or 0 for r in result["classifier_overhead"])
    result["overhead_vs_work"] = spent / work if work else None
    return result
