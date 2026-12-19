"""Install the system networking component from the selected release utilities."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

PARENT = '00a473f01c4bbcb97e039e4231d0a98622ab8d9bb98a58eee722fdac322a7af0'

def install(source, directory=Path('/opt/bmi30-network')):
    def replace(path, data):
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            temp = Path(out.name)
            try:
                os.fchmod(out.fileno(), 0o644)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    policy = directory/'policy.py'
    helper = directory/'router_priority.py'
    new = (source/'router_policy_v2.py').read_bytes()
    lib = (source/'router_priority.py').read_bytes()
    compile(new, str(policy), 'exec')
    compile(lib, str(helper), 'exec')
    old = policy.read_bytes()
    if helper.exists() and helper.read_bytes() != lib:
        raise RuntimeError('Unexpected installed router priority module')
    if old == new and helper.is_file():
        return
    if hashlib.sha256(old).hexdigest() != PARENT:
        raise RuntimeError('Unexpected routing policy version')
    backup = directory/'policy.before-router-priority'
    if backup.exists() and backup.read_bytes() != old:
        raise RuntimeError('Unexpected routing policy backup')
    replace(backup, old)
    replace(helper, lib)
    replace(policy, new)
    try:
        subprocess.run(['systemctl','restart','bmi30-network'],check=True,timeout=45)
        subprocess.run(['systemctl','is-active','--quiet','bmi30-network'],check=True)
    except Exception:
        replace(policy, old)
        subprocess.run(['systemctl','restart','bmi30-network'],check=True,timeout=45)
        raise

if __name__ == '__main__':
    install(Path(__file__).resolve().parent)
