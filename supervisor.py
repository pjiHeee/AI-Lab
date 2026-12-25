"""Starts UI and worker; when either exits, stop the other; no auto retry."""
import subprocess, sys, time
from pathlib import Path
BASE=Path(__file__).resolve().parent
if __name__=='__main__':
    logs=BASE/'logs'; logs.mkdir(exist_ok=True)
    with (logs/'worker.log').open('a',encoding='utf-8') as w, (logs/'ui.log').open('a',encoding='utf-8') as u:
        worker=subprocess.Popen([sys.executable,'-u','worker.py'],cwd=BASE,stdout=w,stderr=w)
        ui=None
        try:
            time.sleep(1)
            if worker.poll() is not None: raise RuntimeError('Worker failed; see logs/worker.log')
            ui=subprocess.Popen([sys.executable,'-m','streamlit','run','app.py','--server.address=127.0.0.1','--server.port=8501','--server.headless=true','--browser.gatherUsageStats=false'],cwd=BASE,stdout=u,stderr=u)
            while worker.poll() is None and ui.poll() is None: time.sleep(1)
        finally:
            for p in (ui,worker):
                if p is not None and p.poll() is None: p.terminate()
            for p in (ui,worker):
                if p is not None:
                    try: p.wait(timeout=5)
                    except subprocess.TimeoutExpired: p.kill(); p.wait()
