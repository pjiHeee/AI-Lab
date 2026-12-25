"""Persistent queue; only one pending or running job. No automatic retries."""
import json, uuid
from core import connect, now, estimate, month_spend, unresolved_errors, prices_complete


def submit(topic, rounds, mode, cfg):
    if not topic.strip() or len(topic)>4000 or not 1<=int(rounds)<=20 or mode not in ('demo','live'):
        raise ValueError('주제(최대 4000자), 라운드(1~20), 모드를 확인하세요.')
    with connect() as con:
        con.execute('BEGIN IMMEDIATE')
        if con.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]:
            raise ValueError('이미 대기 또는 실행 중인 실험이 있습니다.')
        if mode=='live':
            if not prices_complete(cfg) or unresolved_errors(con):
                raise ValueError('모델 가격 미설정 또는 미확인 과금 오류로 차단됐습니다.')
            remaining=float(cfg['monthly_budget_usd'])-month_spend(con)
            if remaining<=0:
                raise ValueError('월 예산 초과.')
            if cfg['stop_mode']=='strict_before_call' and estimate(cfg,rounds)['conservative']>min(remaining,float(cfg['experiment_budget_usd'])):
                raise ValueError('보수적 예상 비용이 잔여 예산을 초과합니다.')
        j=uuid.uuid4().hex[:12]
        con.execute('INSERT INTO jobs(id,created_at,topic,rounds,mode,status,config) VALUES(?,?,?,?,?,?,?)',
            (j,now(),topic,rounds,mode,'queued',json.dumps(cfg)))
    return j


def recover():
    # Called only after the worker obtains its OS-level singleton lock.
    with connect() as con:
        con.execute('BEGIN IMMEDIATE')
        con.execute("UPDATE experiments SET status=CASE WHEN mode='live' THEN 'error_review_billing' ELSE 'interrupted_demo' END, finished_at=?, error='서버 중단: 자동 재시도하지 않습니다.' WHERE status='running'",(now(),))
        con.execute("UPDATE jobs SET status='interrupted', message='서버 재시작: 자동 재시도하지 않습니다.' WHERE status IN ('queued','running')")


def run_one():
    from core import do_experiment
    with connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
        if row is None: return False
        job=dict(row)
        con.execute("UPDATE jobs SET status='running' WHERE id=?",(job['id'],))
    try:
        ex,status,msg=do_experiment(job['topic'],job['rounds'],demo=job['mode']=='demo',cfg=json.loads(job['config']),job_id=job['id'])
    except Exception as exc:
        ex=None;status='blocked';msg=f'{type(exc).__name__}: 실행 시작 실패. 예산·차단 상태를 확인하세요.'
    with connect() as con:
        con.execute('UPDATE jobs SET status=?, message=?, experiment_id=COALESCE(?,experiment_id) WHERE id=?',(status,msg,ex,job['id']))
    return True


def list_jobs():
    with connect() as con:
        return [dict(r) for r in con.execute('SELECT id,created_at,topic,rounds,mode,status,experiment_id,message FROM jobs ORDER BY rowid DESC LIMIT 100')]
