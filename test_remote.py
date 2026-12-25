import unittest, tempfile, copy, json, sys, types
from pathlib import Path
from unittest.mock import patch
import core, jobs

class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.addCleanup(patch.stopall)
        patch.object(core,'DB',self.root/'test.sqlite3').start()
        patch.object(core,'BASE',self.root).start()
        (self.root/'.env').write_text('OPENAI_API_KEY=fake\nANTHROPIC_API_KEY=fake\nGEMINI_API_KEY=fake\n')
        self.cfg=json.loads(Path('config.example.json').read_text())
        for m in self.cfg['models'].values(): m.update(input_per_million=10,output_per_million=10)
        self.cfg['estimated_input_tokens_per_call']=10
        self.cfg['estimated_output_tokens_per_call']=10
        self.cfg['max_output_tokens']=10
        self.cfg['safety_multiplier']=1
    def fake(self, inp=1000, out=1000, fail=False):
        mod=types.ModuleType('litellm')
        def completion(**kw):
            if fail: raise RuntimeError('secret fake key must not leak')
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content='test'))],usage=types.SimpleNamespace(prompt_tokens=inp,completion_tokens=out))
        mod.completion=completion
        return patch.dict(sys.modules,{'litellm':mod})
    def test_demo_without_prices(self):
        cfg=copy.deepcopy(self.cfg)
        for m in cfg['models'].values(): m.update(input_per_million=0,output_per_million=0)
        jobs.submit('demo',3,'demo',cfg)
        with self.assertRaises(ValueError): jobs.submit('duplicate',1,'demo',cfg)
        self.assertTrue(jobs.run_one())
        row=jobs.list_jobs()[0]; self.assertEqual(row['status'],'finished')
        with core.connect() as con:
            self.assertEqual(len(core.list_calls(con,row['experiment_id'])),9)
            self.assertEqual(core.month_spend(con),0)
    def test_soft_finish_and_block(self):
        self.cfg['experiment_budget_usd']=.01
        with self.fake():
            jobs.submit('live',2,'live',self.cfg); jobs.run_one()
        row=jobs.list_jobs()[0]; self.assertEqual(row['status'],'completed_over_budget')
        with core.connect() as con: self.assertEqual(len(core.list_calls(con,row['experiment_id'])),6)
        with self.assertRaises(ValueError): jobs.submit('blocked',1,'live',self.cfg)
    def test_strict_stops_outer_loop(self):
        self.cfg['stop_mode']='strict_before_call';self.cfg['experiment_budget_usd']=.005
        with self.fake():
            jobs.submit('strict',3,'live',self.cfg);jobs.run_one()
        row=jobs.list_jobs()[0];self.assertEqual(row['status'],'stopped_at_boundary')
        with core.connect() as con: self.assertEqual(len(core.list_calls(con,row['experiment_id'])),1)
    def test_recovery(self):
        jobs.submit('queued',1,'live',self.cfg)
        con,ex=core.create_experiment(self.cfg,'crashed',1,'live');con.close();core.LOCK.release()
        jobs.recover()
        self.assertEqual(jobs.list_jobs()[0]['status'],'interrupted')
        with self.assertRaises(ValueError): jobs.submit('blocked',1,'live',self.cfg)
    def test_error_no_retry(self):
        with self.fake(fail=True):
            jobs.submit('fail',1,'live',self.cfg);jobs.run_one()
        row=jobs.list_jobs()[0];self.assertEqual(row['status'],'error_review_billing');self.assertNotIn('secret',row['message'])
        with self.assertRaises(ValueError): jobs.submit('blocked',1,'live',self.cfg)
    def test_month_block(self):
        self.cfg['monthly_budget_usd']=.01
        with self.fake():
            jobs.submit('live',1,'live',self.cfg);jobs.run_one()
        with core.connect() as con:
            self.assertAlmostEqual(core.month_spend(con),.06)
            core.acknowledge(con,jobs.list_jobs()[0]['experiment_id'])
        with self.assertRaises(ValueError): jobs.submit('blocked',1,'live',self.cfg)

if __name__=='__main__': unittest.main()
