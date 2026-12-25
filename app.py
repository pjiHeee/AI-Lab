"""Streamlit cost and debate console; all provider calls originate in core.py."""
import json
from jobs import submit, list_jobs
from planner import history as dev_history, estimate_tokens, profiles as dev_profiles
from pathlib import Path
import streamlit as st
from tokenguard import dashboard
from core import (BASE, get_config, save_config, estimate, prices_complete,
                  connect, month_spend, all_stats, list_calls, do_experiment,
                  unresolved_errors, acknowledge, ORDER)

st.set_page_config(page_title='Token Guard', page_icon='🛡️', layout='wide')
st.title('Token Guard — GPT · Claude · Gemini')
st.caption('실험 예상액 · API 사용량 추적 · 소프트/보수적 호출 전 차단 — 로컬 실행')
with st.expander('개발용 CLI — 구독 세션 계획 및 기록', expanded=False):
    st.caption('API 예산과 분리된 오프라인 추정치. 실제 토큰은 CLI 종료 뒤 직접 입력하며 구독 잔량은 제공사 UI에서 확인합니다.')
    profiles=dev_profiles()
    selected=st.selectbox('CLI 프로필',list(profiles),key='dev_profile')
    st.write(profiles[selected]['model'] or 'CLI에서 모델 ID를 먼저 설정하세요.', profiles[selected]['effort'])
    x,y,z=st.columns(3)
    a=x.number_input('호출당 전체 입력 예상',min_value=1,value=12000,key='dev_in')
    b=y.number_input('호출당 표시 출력 예상',min_value=1,value=2000,key='dev_out')
    c=z.number_input('호출 수 예상',min_value=1,value=6,key='dev_calls')
    e=estimate_tokens(a,b,c,profiles[selected]['effort'])
    st.metric('계획 토큰 (추론 포함 가정)',f"{e['planned_total']:,}")
    st.metric('스트레스 시나리오',f"{e['stress_total']:,}")
    st.code('token-guard run --profile '+selected)
    st.dataframe(dev_history(),hide_index=True,use_container_width=True)
    st.caption('대시보드는 개발 CLI를 직접 실행하지 않습니다. 터미널에서 위 명령을 실행하세요.')

dashboard.render()
st.divider()

cfg=get_config()
con=connect()
spent=month_spend(con)
uncertain=unresolved_errors(con)
con.close()
col1,col2,col3=st.columns(3)
col1.metric('이번 달 추적 비용 (USD)', f'${spent:.5f}')
col2.metric('남은 월 예산 (USD)', f'${max(0,float(cfg["monthly_budget_usd"])-spent):.5f}')
col3.metric('미확인 과금 오류', str(uncertain))
if uncertain:
    st.error('미확인 오류 또는 예산 초과 실험이 있어서 새 실행이 차단됐어. 청구 내역을 확인한 뒤 아래에서 수동으로 해제할 수 있어.')
st.warning('이 앱은 앱을 통해 발생한 API 호출만 추적합니다. 다른 프로그램의 API 사용료, 캐시 요금, 도구 호출, 세금은 자동 집계되지 않습니다. 표시는 추정 청구액입니다.')

with st.expander('① 예산·모델 가격 설정 (첫 실행 필수)', expanded=not prices_complete(cfg)):
    st.markdown('정확한 모델 ID와 **공식 요금표의 100만 입력/출력 토큰당 USD** 가격을 직접 입력하세요. 가격을 확인하지 못하면 앱은 요청을 차단합니다.')
    with st.form('config_form'):
        c1,c2,c3=st.columns(3)
        cfg['monthly_budget_usd']=c1.number_input('월간 예산 ($)',min_value=0.01,value=float(cfg['monthly_budget_usd']),step=1.0)
        cfg['experiment_budget_usd']=c2.number_input('실험 예산 ($)',min_value=0.01,value=float(cfg['experiment_budget_usd']),step=0.25)
        options={'after_experiment':'실험 종료 후 다음 실행 차단','strict_before_call':'다음 요청 예상비용 기준 호출 전 차단'}
        selected=c3.selectbox('차단 모드',list(options),format_func=lambda x:options[x],index=list(options).index(cfg['stop_mode']))
        cfg['stop_mode']=selected
        c4,c5,c6,c7=st.columns(4)
        cfg['estimated_input_tokens_per_call']=c4.number_input('호출당 입력 토큰 예상',min_value=1,value=int(cfg['estimated_input_tokens_per_call']),step=100)
        cfg['estimated_output_tokens_per_call']=c5.number_input('호출당 출력 토큰 예상',min_value=1,value=int(cfg['estimated_output_tokens_per_call']),step=50)
        cfg['max_output_tokens']=c6.number_input('최대 출력 토큰',min_value=1,value=int(cfg['max_output_tokens']),step=50)
        cfg['safety_multiplier']=c7.number_input('안전계수 (보수적)',min_value=1.0,max_value=20.0,value=float(cfg['safety_multiplier']),step=0.1)
        for name in ORDER:
            st.markdown(f'**{name}**')
            a,b,c=st.columns([2,1,1])
            item=cfg['models'][name]
            item['id']=a.text_input('LiteLLM 모델 ID',item['id'],key=f'id_{name}')
            item['input_per_million']=b.number_input('입력 $ / 100만',min_value=0.0,value=float(item['input_per_million']),format='%.5f',key=f'in_{name}')
            item['output_per_million']=c.number_input('출력 $ / 100만',min_value=0.0,value=float(item['output_per_million']),format='%.5f',key=f'out_{name}')
        if st.form_submit_button('설정 저장',type='primary'):
            save_config(cfg)
            st.success('저장 완료. 이 설정부터 새 실험에 적용돼.')
            st.rerun()

cfg=get_config()  # only saved settings are used for estimates and submitted jobs
st.subheader('② 실험 실행 전 비용 계산')
with st.form('experiment'):
    topic=st.text_input('토론 주제','AI 세 명이 함께 유튜브 채널을 운영할 수 있을까?')
    rounds=st.slider('토론 라운드 수 (라운드 × 3회 호출)',min_value=1,max_value=20,value=3)
    mode=st.radio('실행 형태', ['demo','live'],format_func=lambda v:'모의 실험 (API 호출 0회)' if v=='demo' else '실제 API 호출 (요금 발생)',horizontal=True)
    st.form_submit_button('비용 계산 / 설정 반영',disabled=False)
est=estimate(cfg,rounds)
st.write('AI별 예상 비용 (단순 토큰 예측)')
st.dataframe([{'AI':k, '예상 USD':round(v,6)} for k,v in est['by_provider'].items()],hide_index=True,use_container_width=True)
x,y,z=st.columns(3)
x.metric('기본 예상',f'${est["base"]:.5f}')
y.metric('보수적 예상',f'${est["conservative"]:.5f}')
z.metric('예상 호출 횟수',rounds*3)
if not prices_complete(cfg):
    st.info('실제 실행에는 세 모델의 단가가 필요합니다. 모의 실행은 가능합니다. 단가가 비어 있으면 예상액은 의미가 없습니다.')
if est['conservative'] > float(cfg['experiment_budget_usd']):
    st.warning('보수적 예상비용이 실험 예산을 초과해. 소프트 모드에서는 실행할 수 있지만 초과 후 다음 실험을 막아.')
if est['conservative'] > float(cfg['monthly_budget_usd'])-spent:
    st.warning('보수적 예상비용이 남은 월간 예산을 초과해.')
jobs=list_jobs()
active=any(j['status'] in ('queued','running') for j in jobs)
ready=bool(topic.strip()) and not active and (mode=='demo' or (prices_complete(cfg) and not uncertain and spent<float(cfg['monthly_budget_usd'])))
confirm=False
if mode=='live':
    confirm=st.checkbox('실제 API 호출 시 요금이 발생할 수 있음을 확인했어.')

if st.button('실험 시작',type='primary',disabled=not ready or (mode=='live' and not confirm)):
    try:
        job_id=submit(topic,rounds,mode,cfg)
        st.success(f'실험 {job_id} 등록 완료. WSL 워커가 처리합니다.')
        st.rerun()
    except Exception as exc:
        st.error(str(exc))

st.subheader('API 실험 실행 대기열')
if st.button('상태 새로고침'):
    st.rerun()
st.dataframe(list_jobs(),hide_index=True,use_container_width=True)
st.caption('브라우저/SSH를 닫아도 워커가 살아 있으면 진행됩니다. 실행 중 새 요청은 막힙니다. 상태 새로고침으로 진행 상황을 확인하세요.')

st.subheader('③ 실행 이력 및 비용')
con=connect()
rows=all_stats(con)
if rows:
    st.dataframe([{'ID':r['id'],'시각(UTC)':r['created_at'],'주제':r['topic'],'상태':r['status'],'차단해제':bool(r['acknowledged']),'구분':r['mode'],'예상($)':round(r['estimate_usd'],5),'추적비용($)':round(r['spent_usd'],5)} for r in rows],use_container_width=True,hide_index=True)
    picked=st.selectbox('상세 내역', [r['id'] for r in rows])
    selected_exp=next(r for r in rows if r['id']==picked)
    if selected_exp['status'] in ('error_review_billing','completed_over_budget') and not selected_exp['acknowledged']:
        confirmed=st.checkbox('제공사 대시보드에서 실제 청구 내역을 확인했으며, 미집계 비용이 있을 수 있음을 이해했어.',key='billing_ack')
        if st.button('선택한 실험의 차단 해제',disabled=not confirmed):
            acknowledge(con,picked)
            st.rerun()
    calls=list_calls(con,picked)
    if calls:
        st.dataframe([{'AI':r['provider'],'모델':r['model'],'입력':r['input_tokens'],'출력':r['output_tokens'],'추정요금($)':round(r['estimated_cost_usd'],7),'발언':r['response']} for r in calls],use_container_width=True,hide_index=True)
        st.download_button('해당 실험 JSON 다운로드',json.dumps(calls,ensure_ascii=False,indent=2),file_name=picked+'.json',mime='application/json')
else:
    st.info('아직 실행 이력이 없어.')
totals=con.execute("SELECT provider, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, SUM(estimated_cost_usd) AS usd FROM calls JOIN experiments ON experiments.id=calls.experiment_id WHERE experiments.mode='live' AND substr(at,1,7)=strftime('%Y-%m','now') GROUP BY provider").fetchall()
st.subheader('이번 달 AI별 실제 호출 추정 비용 (UTC)')
st.dataframe([dict(r) for r in totals],hide_index=True,use_container_width=True)
con.close()
st.caption('API 제공사 청구 대시보드를 최종 기준으로 사용해야 해. 키 보호를 위해 .env와 guard.sqlite3은 외부 공유 금지.')
