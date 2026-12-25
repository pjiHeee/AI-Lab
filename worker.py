"""Separate Windows worker; does not depend on browser or SSH session."""
import socket, time
from jobs import recover, run_one

if __name__=='__main__':
    with socket.socket() as lock:
        if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):
            lock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        lock.bind(('127.0.0.1',18502))
        lock.listen(1)
        recover()
        print('Worker ready',flush=True)
        while True:
            if not run_one(): time.sleep(1)
