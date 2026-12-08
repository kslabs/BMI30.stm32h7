"""Fair admitted Bluetooth dials and payload-free session diagnostics."""
from hashlib import sha256
import re
import select
import time

PARENT='6f98778932a3cda4d19f6705a8aa21452be240b140072ea1f253e49029017504'
PHASES=frozenset({'created','handshake','authenticated','idle','frame','dispatch','writer','closed'})
ERRORS=frozenset({'TimeoutError','ConnectionError','BrokenPipeError','ConnectionResetError',
  'ConnectionAbortedError','EOFError','OSError','ValueError','ChallengeError','RuntimeError','Full','Empty'})
ID=re.compile(r'BMI30-[A-Z0-9-]{1,50}\Z')


def dial_candidates(manager,candidates,last_dial,now):
    """Rejected capacity checks consume neither cooldown nor round-robin turn."""
    items=sorted(candidates.items())[:32]
    if not items:return
    start=getattr(manager,'discovery_cursor',0)%len(items)
    for offset in range(len(items)):
        index=(start+offset)%len(items);address,expected=items[index]
        if now-last_dial.get(address,float('-inf'))<10:continue
        if manager.connect(address,expected) is True:
            last_dial[address]=now
            manager.discovery_cursor=(index+1)%len(items)


def wait_readable(sock,seconds=20):
    """Idle waiting consumes no frame bytes and does not change send timeout."""
    return bool(select.select([sock],[],[],seconds)[0])


def inquiry_seconds(manager):
    with manager.lock:
        return 3 if any(not session.stopped.is_set() for session in manager.links.values()) else 12


def record_close(manager,phase,error,peer=None):
    """Never retain exception text, packet bodies, credentials or stack traces."""
    phase=phase if phase in PHASES else 'closed'
    error_class='None' if error is None else type(error).__name__
    if error_class not in ERRORS and error_class!='None':error_class='OtherError'
    peer=peer if isinstance(peer,str) and ID.fullmatch(peer) else None
    with manager.lock:
        manager.last_session_close=dict(at_mono=time.monotonic(),phase=phase,error_class=error_class,peer=peer)
        counts=getattr(manager,'session_close_counts',{})
        key=phase+':'+error_class
        counts[key]=counts.get(key,0)+1
        manager.session_close_counts=counts


def close_status(manager):
    with manager.lock:
        return dict(last_session_close=getattr(manager,'last_session_close',None),
                    session_close_counts=dict(getattr(manager,'session_close_counts',{})))


def render_bluez(source):
    if not isinstance(source,bytes) or sha256(source).hexdigest()!=PARENT:
        raise ValueError('Unrecognized Bluetooth discovery owner')
    old=b'from bluetooth_transport import SERVICE_UUID, RFCOMM_CHANNEL\n'
    new=old+b'import peer_service_discovery\n'
    before=b'''                    for address, expected in sorted(candidates.items())[:32]:
                        if now - last_dial.get(address, -100) >= 10:
                            last_dial[address] = now
                            manager.connect(address, expected)
'''
    after=b'                    peer_service_discovery.dial_candidates(manager,candidates,last_dial,now)\n'
    inquiry=b'if scanning and now - scan_started >= 12:'
    for needle,replacement in ((old,new),(before,after),
        (inquiry,b'if scanning and now - scan_started >= peer_service_discovery.inquiry_seconds(manager):')):
        if source.count(needle)!=1:raise ValueError('Unexpected Bluetooth discovery scheduling')
        source=source.replace(needle,replacement)
    compile(source,'bluez_service.py','exec')
    return source
