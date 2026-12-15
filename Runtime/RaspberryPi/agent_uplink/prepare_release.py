"""Install the boot preparation dependency on both factory and USB-adopted systems."""
import hashlib
from pathlib import Path

HERE=Path(__file__).resolve().parent

def apply(files, root):
    base=root+'project/host/BMI30_Agent/'
    for name in ('systemd/bmi30-agent-prepare.service','systemd/10-bmi30-agent-prepare.conf','install_bootstrap.sh'):
        files[base+name]=(HERE/Path(name).name).read_bytes().replace(b'\r\n',b'\n'), 0o755 if name.endswith('.sh') else 0o644
    script, mode=files[base+'install_bmi30_agent.sh']
    first=script.index(b'install -d -m 0755 /usr/local/share/bmi30-agent ')
    stop=script.index(b'install -m 0644 "$package/systemd/bmi30-agent.service"',first)
    files[base+'install_bmi30_agent.sh']=script[:first]+b'"$package/install_bootstrap.sh"\n'+script[stop:],mode
    roster,mode=files[base+'SHA256SUMS.txt']
    names={line.split('  ',1)[1] for line in roster.decode().splitlines()}
    names.update(('systemd/bmi30-agent-prepare.service','systemd/10-bmi30-agent-prepare.conf','install_bootstrap.sh'))
    files[base+'SHA256SUMS.txt']=''.join(hashlib.sha256(files[base+n][0]).hexdigest()+'  '+n+'\n' for n in sorted(names)).encode(),mode
