"""Local, sequential 3-agent token-cost guard. No web calls until run_live."""
from __future__ import annotations
import math
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid

BASE = Path(__file__).resolve().parent
DB = BASE / 'guard.sqlite3'
CONFIG = BASE / 'config.json'
LOCK = threading.Lock()
ORDER = ('GPT', 'Claude', 'Gemini')


def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')


def get_config():
    if not CONFIG.exists():
        CONFIG.write_text((BASE / 'config.example.json').read_text(encoding='utf-8'), encoding='utf-8')
    return json.loads(CONFIG.read_text(encoding='utf-8'))


def save_config(settings):
    # No secret values are accepted in config.json.
    for name in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY'):
        if name in json.dumps(settings):
            raise ValueError('API 키는 .env 또는 환경변수에만 저장하세요.')
    tmp=CONFIG.with_name('config.tmp.'+uuid.uuid4().hex)
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp,CONFIG)


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect():
    con = sqlite3.connect(DB, timeout=20, factory=ClosingConnection)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('''CREATE TABLE IF NOT EXISTS experiments(
      id TEXT PRIMARY KEY, created_at TEXT NOT NULL, finished_at TEXT,
      month TEXT NOT NULL, topic TEXT NOT NULL, rounds INTEGER NOT NULL,
      mode TEXT NOT NULL, status TEXT NOT NULL, spent_usd REAL NOT NULL DEFAULT 0,
      estimate_usd REAL NOT NULL DEFAULT 0, error TEXT DEFAULT '', acknowledged INTEGER NOT NULL DEFAULT 0)''')
    con.execute('''CREATE TABLE IF NOT EXISTS calls(
      id INTEGER PRIMARY KEY AUTOINCREMENT, experiment_id TEXT NOT NULL,
      at TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
      input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
      estimated_cost_usd REAL NOT NULL, response TEXT NOT NULL,
      FOREIGN KEY (experiment_id) REFERENCES experiments(id))''')
    con.execute('''CREATE TABLE IF NOT EXISTS jobs(
      id TEXT PRIMARY KEY, created_at TEXT NOT NULL, topic TEXT NOT NULL, rounds INTEGER NOT NULL,
      mode TEXT NOT NULL, status TEXT NOT NULL, config TEXT NOT NULL, experiment_id TEXT, message TEXT DEFAULT '')''')
    con.commit()
    return con


def price(cfg, name, in_tok, out_tok):
    m=cfg['models'][name]
    return (int(in_tok)*float(m['input_per_million']) + int(out_tok)*float(m['output_per_million'])) / 1_000_000


def prices_complete(cfg):
    prefixes={'GPT':'openai/','Claude':'anthropic/','Gemini':'gemini/'}
    return all(str(cfg['models'][name].get('id','')).startswith(prefixes[name]) and all(math.isfinite(float(cfg['models'][name].get(k,0))) and float(cfg['models'][name].get(k,0))>0 for k in ('input_per_million','output_per_million')) for name in ORDER)


def estimate(cfg, rounds):
    per = {name:price(cfg,name,cfg['estimated_input_tokens_per_call'],cfg['estimated_output_tokens_per_call'])*rounds for name in ORDER}
    return {'by_provider':per, 'base':sum(per.values()), 'conservative':sum(per.values())*float(cfg['safety_multiplier'])}


def month_spend(con):
    month=datetime.now(timezone.utc).strftime('%Y-%m')
    row=con.execute('SELECT COALESCE(SUM(estimated_cost_usd),0) as total FROM calls WHERE substr(at,1,7)=?',(month,)).fetchone()
    return float(row['total'])


def all_stats(con):
    return [dict(r) for r in con.execute('SELECT * FROM experiments ORDER BY created_at DESC LIMIT 100').fetchall()]


def list_calls(con, experiment_id):
    return [dict(r) for r in con.execute('SELECT * FROM calls WHERE experiment_id=? ORDER BY id',(experiment_id,)).fetchall()]


def ensure_budget(cfg, con):
    spending = month_spend(con)
    limit = float(cfg['monthly_budget_usd'])
    if spending >= limit:
        raise ValueError(f'월 예산 초과: ${spending:.5f} ≥ ${limit:.5f}. 새 실험이 차단됩니다.')
    return spending


def create_experiment(cfg, topic, rounds, mode='demo'):
    if not LOCK.acquire(blocking=False):
        raise ValueError('다른 실험이 실행 중입니다. 동시 실행은 허용하지 않습니다.')
    con=None
    try:
        con=connect()
        con.execute('BEGIN IMMEDIATE')
        if con.execute("SELECT COUNT(*) FROM experiments WHERE status='running'").fetchone()[0]:
            raise ValueError('다른 실행이 진행 중이거나 중단 기록이 남아 있습니다.')
        spending=month_spend(con) if mode=='demo' else ensure_budget(cfg, con)
        if mode!='demo' and unresolved_errors(con):
            raise ValueError('확인이 필요한 오류/초과 실험이 있어 신규 실행을 차단합니다. 제공사 청구 내역을 확인한 후 대시보드에서 해제하세요.')
        e=estimate(cfg,rounds)
        if mode!='demo' and not prices_complete(cfg):
            raise ValueError('세 모델 모두 공식 입력/출력 단가를 먼저 입력하세요. 단가 미설정 상태에서는 실행 차단됩니다.')
        if mode!='demo' and cfg['stop_mode']=='strict_before_call' and e['conservative'] > min(float(cfg['experiment_budget_usd']),float(cfg['monthly_budget_usd'])-spending):
            raise ValueError('실험 시작 전 보수적 예상비용이 남은 예산을 초과합니다.')
        ex_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:7]
        con.execute('INSERT INTO experiments(id,created_at,month,topic,rounds,mode,status,estimate_usd) VALUES(?,?,?,?,?,?,?,?)',
                (ex_id,now(),datetime.now(timezone.utc).strftime('%Y-%m'),topic,rounds,mode,'running',e['conservative']))
        con.commit()
        return con, ex_id
    except Exception:
        if con: con.close()
        LOCK.release()
        raise


def record(con, cfg, ex_id, name, model, input_tokens, output_tokens, response, demo=False):
    bill=0.0 if demo else price(cfg,name,input_tokens,output_tokens)
    con.execute('''INSERT INTO calls(experiment_id,at,provider,model,input_tokens,output_tokens,estimated_cost_usd,response)
                   VALUES(?,?,?,?,?,?,?,?)''',(ex_id,now(),name,model,int(input_tokens),int(output_tokens),bill,response))
    con.execute('UPDATE experiments SET spent_usd=spent_usd+? WHERE id=?',(bill,ex_id))
    con.commit()
    return bill


def budget_headroom(con,cfg,ex_id):
    row=con.execute('SELECT spent_usd FROM experiments WHERE id=?',(ex_id,)).fetchone()
    return min(float(cfg['experiment_budget_usd'])-float(row['spent_usd']), float(cfg['monthly_budget_usd'])-month_spend(con))


def do_experiment(topic, rounds, callback=lambda **kwargs:None, demo=True, cfg=None, job_id=None):
    """Runs sequentially. Caller must keep one call in-flight at most.

    Limit = no *new experiments* after threshold in after_experiment mode.
    Strict mode reserves conservative next-call bound (still not billing guarantee).
    """
    cfg=cfg or get_config()
    con, exp_id=create_experiment(cfg,topic,rounds,'demo' if demo else 'live')
    history=[]
    status='finished'
    error=''
    try:
        if job_id:
            con.execute('UPDATE jobs SET experiment_id=? WHERE id=?',(exp_id,job_id)); con.commit()
        if not demo:
            from dotenv import dotenv_values
            from litellm import completion
            env=dotenv_values(BASE / '.env', interpolate=False)
            keys={n:env.get(k) for n,k in zip(ORDER,('OPENAI_API_KEY','ANTHROPIC_API_KEY','GEMINI_API_KEY'))}
            if not all(keys.values()):
                raise ValueError('Three API keys are required in .env')
        for i in range(rounds):
            for name in ORDER:
                if not demo and cfg['stop_mode']=='strict_before_call':
                    # Conservative reservation for the next request, including possible usage growth.
                    bound = price(cfg,name,
                           cfg['estimated_input_tokens_per_call'] + len(history)*cfg['estimated_output_tokens_per_call'],
                           cfg['max_output_tokens']) * cfg['safety_multiplier']
                    if bound > budget_headroom(con,cfg,exp_id):
                        status='stopped_at_boundary'
                        error=f'{name} 다음 호출 예상 최대금액이 남은 예산보다 커 중단했습니다.'
                        break
                previous='\n'.join(f'{x["speaker"]}: {x["text"]}' for x in history[-9:])
                instructions={
                    'GPT':'전략가: 명확한 근거로 주장을 제시하되, 확실하지 않으면 인정한다.',
                    'Claude':'비판적 분석가: 앞선 주장에 반론이나 개선책을 제시한다.',
                    'Gemini':'발명가: 다른 접근과 현실성 검증 방법을 제시한다.'
                }
                prompt=(f'주제: {topic}\n라운드: {i+1}/{rounds}\n이전 발언:\n{previous or "아직 없음"}\n'
                        f'한국어로 2~3문장, 180자 내외. 이전 발언과 연결하고 구체적으로 답변하라.')
                if demo:
                    content = f'[{name} 시뮬레이션 {i+1}] 이 주제의 핵심 조건을 검증하고, 이전 주장과 비교해 실험하겠습니다.'
                    in_t=cfg['estimated_input_tokens_per_call'] + len(history)*30
                    out_t=min(90,cfg['max_output_tokens'])
                else:
                    result=completion(
                        model=cfg['models'][name]['id'],
                        api_key=keys[name],
                        messages=[{'role':'system','content':instructions[name]}, {'role':'user','content':prompt}],
                        max_tokens=int(cfg['max_output_tokens']),
                        timeout=90,
                        num_retries=0
                    )
                    content=result.choices[0].message.content or ''
                    use=result.usage
                    if use is None or use.prompt_tokens is None or use.completion_tokens is None:
                        raise RuntimeError(f'{name}: 사용 토큰을 확인할 수 없어 안전 중단합니다. 제공사 청구 내역을 직접 확인하세요.')
                    in_t=int(use.prompt_tokens)
                    out_t=int(use.completion_tokens)
                bill=record(con,cfg,exp_id,name,cfg['models'][name]['id'],in_t,out_t,content,demo=demo)
                history.append({'speaker':name,'text':content,'round':i+1})
                callback(provider=name, round=i+1, cost=bill, response=content, spent=month_spend(con))
            if status=='stopped_at_boundary':
                break
        if status=='finished' and not demo and budget_headroom(con,cfg,exp_id) <= 0:
            status='completed_over_budget'
    except Exception as exc:
        status='error_review_billing'
        error=f'{type(exc).__name__}: 호출 실패 또는 과금 확인 불가. 제공사 청구 내역을 확인하세요.'
        # Errors can occur after provider billed but before usage is recorded.
        # Fail closed: an uncertain bill blocks future runs until acknowledged.
    finally:
        con.execute('UPDATE experiments SET status=?, error=?, finished_at=? WHERE id=?',(status,error,now(),exp_id))
        con.commit()
        con.close()
        LOCK.release()
    return exp_id,status,error


def unresolved_errors(con):
    return con.execute("SELECT COUNT(*) FROM experiments WHERE status IN ('error_review_billing','completed_over_budget') AND acknowledged=0").fetchone()[0]

def acknowledge(con, experiment_id):
    con.execute("UPDATE experiments SET acknowledged=1 WHERE id=? AND status IN ('error_review_billing','completed_over_budget')",(experiment_id,))
    con.commit()
