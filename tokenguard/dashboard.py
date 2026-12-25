"""Streamlit views over measured data only; empty data is shown as empty."""
import pandas as pd
import streamlit as st

from . import db, evaluate

USAGE = """SELECT u.at, u.provider, u.model, t.effort, COALESCE(p.name,'(unknown)') project, s.auth_mode,
  u.input_tokens, u.cached_tokens, u.output_tokens, u.total_tokens
  FROM usage_events u JOIN sessions s ON s.id=u.session_pk
  LEFT JOIN projects p ON p.id=s.project_id
  LEFT JOIN turns t ON t.session_pk=u.session_pk AND t.turn_key=u.turn_key"""


def _frame(con, sql, params=()):
    cursor = con.execute(sql, params)
    return pd.DataFrame(cursor.fetchall(), columns=[c[0] for c in cursor.description])


def _table(frame):
    st.dataframe(frame, hide_index=True, width="stretch")


def usage_overview(con):
    usage = _frame(con, USAGE)
    if usage.empty:
        st.info("수집된 사용량이 아직 없습니다.")
    else:
        period = st.radio("기간 단위", ["일간", "주간", "월간"], horizontal=True, key="tg_period")
        when = pd.to_datetime(usage["at"], utc=True).dt.tz_localize(None)
        usage["period"] = when.dt.to_period({"일간": "D", "주간": "W", "월간": "M"}[period]).astype(str)
        st.bar_chart(usage.pivot_table(index="period", columns="provider", values="total_tokens", aggfunc="sum"))
        for label, column in (("Provider", "provider"), ("모델", "model"), ("추론 강도", "effort"),
                              ("프로젝트", "project"), ("인증 방식(구독/API/unknown)", "auth_mode")):
            st.markdown(f"**{label}별**")
            _table(usage.groupby(column, dropna=False)[["input_tokens", "cached_tokens", "output_tokens",
                                                        "total_tokens"]].sum(min_count=1).reset_index())
    st.markdown("**분석 모델 overhead** (작업 사용량과 별도)")
    _table(_frame(con, """SELECT method, COUNT(*) n, SUM(cache_hit) cache_hits, SUM(input_tokens) input_tokens,
        SUM(output_tokens) output_tokens, SUM(duration_s) seconds FROM task_classifications GROUP BY method"""))
    st.caption("구독 CLI 토큰은 구독 잔량이나 청구액이 아닙니다. API 비용은 아래 기존 API 영역에서 따로 집계합니다. 시각은 UTC.")


def session_history(con):
    sessions = _frame(con, """SELECT s.id, s.provider, s.provider_session_id session, s.started_at, s.ended_at,
        s.imported, COUNT(u.id) observed_calls, SUM(u.total_tokens) total_tokens,
        CASE WHEN COUNT(u.id)=0 THEN 'none' WHEN SUM(u.completeness!='complete')>0 THEN 'partial'
             ELSE 'complete' END completeness
        FROM sessions s LEFT JOIN usage_events u ON u.session_pk=s.id GROUP BY s.id
        ORDER BY s.started_at DESC LIMIT 200""")
    if sessions.empty:
        st.info("세션 기록이 아직 없습니다.")
        return
    sessions["observed_calls"] = sessions["observed_calls"].replace(0, pd.NA)
    _table(sessions.drop(columns="id"))
    labels = {row.id: f"{row.provider} · {row.started_at} · {row.session[:8]}" for row in sessions.itertuples()}
    pk = st.selectbox("상세", list(labels), format_func=labels.get, key="tg_session")
    st.markdown("**Turn**")
    _table(_frame(con, """SELECT t.started_at, t.ended_at, t.model, t.effort, t.status,
        (SELECT SUM(total_tokens) FROM usage_events u WHERE u.session_pk=t.session_pk AND u.turn_key=t.turn_key) tokens,
        (SELECT COUNT(*) FROM tool_events e JOIN sessions s ON s.id=e.session_pk
           WHERE e.session_pk=t.session_pk AND e.turn_key=t.turn_key AND e.kind!='compaction'
           AND (s.provider='claude' OR e.kind IN ('model_tool_call','subagent'))) model_tool_calls,
        (SELECT SUM(tests_passed) FROM tool_events e WHERE e.session_pk=t.session_pk AND e.turn_key=t.turn_key) passed,
        (SELECT SUM(tests_failed) FROM tool_events e WHERE e.session_pk=t.session_pk AND e.turn_key=t.turn_key) failed,
        (SELECT text_masked FROM prompts p WHERE p.session_pk=t.session_pk AND p.turn_key=t.turn_key
           ORDER BY seq LIMIT 1) prompt
        FROM turns t WHERE t.session_pk=? ORDER BY t.started_at""", (int(pk),)))
    st.markdown("**파일** (관찰된 접근만. 셸 명령을 통한 읽기는 알 수 없음)")
    _table(_frame(con, """SELECT path, access, COUNT(*) n, SUM(lines_added) added, SUM(lines_deleted) deleted,
        SUM(read_tokens) read_tokens_est FROM file_events WHERE session_pk=? GROUP BY path, access""", (int(pk),)))
    st.markdown("**Run 결과**")
    _table(_frame(con, """SELECT run_id, profile, status, link_status, completion, satisfaction, followup_requests
        FROM runs WHERE session_pk=?""", (int(pk),)))


def prediction_analytics(con):
    rows = evaluate.recorded(con)
    if not rows:
        st.info("실행 전 예측과 실측이 모두 있는 기록이 아직 없습니다. (가져온 과거 기록은 제외)")
        return
    frame = pd.DataFrame(rows).sort_values("started_at")
    st.line_chart(frame.set_index("started_at")[["predicted_tokens", "actual_tokens"]])
    st.markdown("**시간에 따른 상대 오차**")
    st.line_chart(frame.set_index("started_at")["relative_error"])
    _table(frame[["started_at", "status", "model", "task_type", "predicted_tokens", "actual_tokens",
                  "relative_error", "direction", "prediction_method", "predictor_version", "confidence",
                  "sample_count"]])
    report = evaluate.report(con)
    st.markdown("**완료된 작업의 지표** (P80/P95 coverage는 해당 값을 제시한 예측만)")
    _table(pd.DataFrame({"현재 기록": report["completed"], "v0.3 규칙 기반": report["v03_baseline"]}).T.reset_index())
    st.json({"p80": report["p80"], "p95": report["p95"]})
    for field in ("model", "task_type", "predictor_version", "classification_method"):
        st.markdown(f"**{field}별**")
        _table(pd.DataFrame(report["by_" + field]).T.reset_index())


def render():
    st.header("구독 CLI 사용량 · 예측 (v0.4)")
    overview, history, analytics = st.tabs(["Usage Overview", "Session History", "Prediction Analytics"])
    with db.connect() as con:
        with overview:
            usage_overview(con)
        with history:
            session_history(con)
        with analytics:
            prediction_analytics(con)
