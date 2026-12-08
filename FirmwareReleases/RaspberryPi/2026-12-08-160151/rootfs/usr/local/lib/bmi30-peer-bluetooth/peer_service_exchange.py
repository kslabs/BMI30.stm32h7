"""Targeted network metadata over the authenticated Bluetooth service session.

No detector command path, IP bootstrap, credential gossip, RF operation or
automatic connection is introduced here. Private router offers are delegated
to their existing narrowly scoped owner and stay in the encrypted reply/RAM.
"""
from hashlib import sha256
import ast
import math
import re
import time
import uuid


PARENT = 'b144f2041d126d28fea24744fd0edfa061c09f2b9b00cedfd74f56d5fd7635ff'
REQUEST = re.compile(r'[a-f0-9]{32}\Z')
FRESH = 75


def _record(agent, source, packet, transit):
    if (not isinstance(packet, dict) or packet.get('network_exchange_version') != 1
            or not REQUEST.fullmatch(str(packet.get('request_id', '')))):
        raise ValueError('Invalid network exchange')
    record = packet.get('self')
    node = agent.protocol.verify(record)
    ages = packet.get('record_ages')
    if (node.get('id') != source or not isinstance(ages, dict) or set(ages) != {source}
            or type(transit) not in (int, float) or not math.isfinite(transit) or transit < 0):
        raise ValueError('Wrong network exchange identity')
    age = ages[source]
    if (type(age) not in (int, float) or not math.isfinite(age) or age < 0
            or age + transit >= FRESH):
        raise ValueError('Stale network exchange')
    # This is the same signed record enrichment as IP contact, without
    # inventing an IP next hop for a Bluetooth endpoint.
    with agent.lock:
        agent.merge_peer_records([record], {source: age}, transit)
    return node


def _snapshot(agent, request_id):
    with agent.lock:
        own = agent.config['id']
        record = agent.records.records.get(own)
        age = agent.records.ages().get(own)
        if (record is None or type(age) not in (int, float) or not math.isfinite(age)
                or not 0 <= age < FRESH or agent.protocol.verify(record).get('id') != own):
            raise RuntimeError('Local network observation unavailable')
        return dict(network_exchange_version=1, id=own, request_id=request_id,
                    self=record, record_ages={own: age})


def respond(agent, incoming, source, transit):
    import peer_router_offer
    if (incoming.get('_source_id') != source or incoming.get('_request_id') != incoming.get('request_id')
            or incoming.get('target') != agent.config['id'] or source == agent.config['id']):
        raise ValueError('Wrong network exchange binding')
    _record(agent, source, incoming, transit)
    reply = _snapshot(agent, incoming['request_id'])
    return peer_router_offer.respond(agent, incoming, reply, medium='bluetooth')


def poll(agent, session):
    import peer_router_offer
    request_id = uuid.uuid4().hex
    body = _snapshot(agent, request_id)
    body['target'] = session.peer
    asked = peer_router_offer.request(agent, session.endpoint, session.peer, request_id, medium='bluetooth')
    body['router_offer_request'] = asked
    reply, elapsed = session.network_exchange(body, timeout=6)
    if reply.get('id') != session.peer or reply.get('request_id') != request_id:
        raise ValueError('Wrong network exchange reply')
    _record(agent, session.peer, reply, elapsed)
    peer_router_offer.receive(agent, reply, asked, session.endpoint, elapsed, medium='bluetooth')


SESSION = '''    def network_exchange(self, payload, timeout=6):
        if not self.network_exchange_capable or not self.manager.enabled():
            raise ConnectionError('Bluetooth network exchange unavailable')
        request_id = payload.get('request_id')
        if (not re.fullmatch(r'[a-f0-9]{32}', str(request_id or ''))
                or payload.get('target') != self.peer):
            raise ValueError('Invalid network exchange request')
        inbox = queue.Queue(maxsize=2)
        started = time.monotonic()
        with self.pending_lock:
            if len(self.pending) >= 8 or request_id in self.pending:
                raise ValueError('Too many Bluetooth requests')
            self.pending[request_id] = inbox

        def wait(kind):
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError('Bluetooth network exchange deadline')
            reply = inbox.get(timeout=remaining)
            if reply.get('kind') != kind or time.monotonic() - started >= timeout:
                raise ValueError('Wrong Bluetooth network exchange reply')
            return reply

        try:
            self.enqueue({'kind':'network-challenge','request_id':request_id})
            grant = wait('network-grant')
            self.enqueue({'kind':'network-exchange','request_id':request_id,'payload':{
                **payload, '_source_id':self.agent.config['id'], '_request_id':request_id,
                '_challenge':grant['token'], '_prepared_elapsed_s':time.monotonic()-started}})
            result = wait('network-result')['reply']
            if (not isinstance(result,dict) or result.get('_source_id') != self.peer
                    or result.get('_request_id') != request_id):
                raise ValueError('Wrong Bluetooth network exchange origin')
            return result, time.monotonic()-started
        finally:
            with self.pending_lock:
                self.pending.pop(request_id,None)

    def network_loop(self):
        while not self.stopped.is_set() and self.manager.enabled():
            if self.network_exchange_capable:
                try:
                    peer_service_exchange.poll(self.agent,self)
                except Exception:
                    pass  # Never log metadata, configuration or private offers.
            self.stopped.wait(15 if self.network_exchange_capable else 1)

'''


DISPATCH = '''        elif kind == 'network-challenge':
            request_id = body.get('request_id','')
            if not self.network_exchange_capable or not re.fullmatch(r'[a-f0-9]{32}',str(request_id)):
                raise ValueError('Invalid Bluetooth network challenge')
            token = self.agent.challenges.issue('network-exchange',8,self.peer)
            self.enqueue({'kind':'network-grant','request_id':request_id,'token':token})
        elif kind == 'network-exchange':
            payload = body.get('payload')
            request_id = body.get('request_id','')
            if (not self.network_exchange_capable or not re.fullmatch(r'[a-f0-9]{32}',str(request_id))
                    or not isinstance(payload,dict) or payload.get('_source_id') != self.peer
                    or payload.get('_request_id') != request_id or payload.get('request_id') != request_id
                    or payload.get('target') != self.agent.config['id']):
                raise ValueError('Wrong Bluetooth network exchange sender')
            try:
                transit = self.agent.accept_rpc(payload,'network-exchange')
            except ChallengeError:
                self.enqueue({'kind':'network-result','request_id':request_id,'reply':{
                    'id':self.agent.config['id'],'request_id':request_id,'ok':False,
                    'error':'Network exchange freshness rejected','_source_id':self.agent.config['id'],
                    '_request_id':request_id}})
                return
            received = time.monotonic()
            if not self.manager.exchange_slots.acquire(blocking=False):
                self.enqueue({'kind':'network-result','request_id':request_id,'reply':{
                    'id':self.agent.config['id'],'request_id':request_id,'ok':False,
                    'error':'Network exchange busy','_source_id':self.agent.config['id'],
                    '_request_id':request_id}})
                return
            def execute_network():
                try:
                    reply = peer_service_exchange.respond(self.agent,payload,self.peer,
                        transit+time.monotonic()-received)
                    if not isinstance(reply,dict):
                        raise ValueError('Invalid network exchange result')
                except Exception:
                    reply = {'id':self.agent.config['id'],'request_id':request_id,
                             'ok':False,'error':'Network exchange unavailable'}
                finally:
                    self.manager.exchange_slots.release()
                if not self.stopped.is_set():
                    self.enqueue({'kind':'network-result','request_id':request_id,'reply':{
                        **reply,'_source_id':self.agent.config['id'],'_request_id':request_id}})
            self.manager.exchange_executor.submit(execute_network)
        elif kind in ('network-grant','network-result'):
            with self.pending_lock:
                inbox = self.pending.get(body.get('request_id'))
                if inbox:
                    inbox.put_nowait(body)
'''


def render_bluetooth(source: bytes) -> bytes:
    if not isinstance(source, bytes) or sha256(source).hexdigest() != PARENT:
        raise ValueError('Unrecognized 213000 Bluetooth service owner')
    edits = (
        (b'from protocol import encode, MAX_PACKET, ID\n',
         b'from protocol import encode, MAX_PACKET, ID\nimport peer_service_exchange\nimport peer_service_discovery\n'),
        (b'        self.session_id = None\n',
         b"        self.session_id = None\n        self.network_exchange_capable = False\n        self.phase = 'created'\n"),
        (b'    def handshake(self):\n',
         b"    def handshake(self):\n        self.phase = 'handshake'\n"),
        (b'        self.session_id = hashlib.sha256(encode(ordered)).hexdigest()\n',
         b"        self.session_id = hashlib.sha256(encode(ordered)).hexdigest()\n        self.phase = 'authenticated'\n"),
        (b'    def rpc(self, payload, timeout=6):\n', SESSION.encode()+b'    def rpc(self, payload, timeout=6):\n'),
        (b'            self.agent.wan_receive(self, body)\n',
         b"            self.network_exchange_capable = type(body.get('network_exchange_version')) is int and body['network_exchange_version'] == 1\n"
         b'            self.agent.wan_receive(self, body)\n'),
        (b"        elif kind == 'challenge':\n", DISPATCH.encode()+b"        elif kind == 'challenge':\n"),
        (b'self.send(self.agent.wan_probe(self, token))',
         b'self.send(dict(self.agent.wan_probe(self, token), network_exchange_version=1))'),
        (b'            writer.start()\n',
         b"            writer.start()\n            threading.Thread(target=self.network_loop,name='bmi30-bt-network',daemon=True).start()\n"),
        (b'        self.command_slots = threading.BoundedSemaphore(2)\n',
         b'        self.command_slots = threading.BoundedSemaphore(2)\n'
         b'        self.exchange_slots = threading.BoundedSemaphore(1)\n'
         b"        self.exchange_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1,thread_name_prefix='bmi30-bt-network')\n"),
        (b'''            while not self.stopped.is_set():
                self.dispatch(self.receive())
''',b'''            while not self.stopped.is_set():
                self.phase = 'idle'
                if not peer_service_discovery.wait_readable(self.sock,20):
                    raise TimeoutError('Bluetooth idle deadline exceeded')
                self.phase = 'frame'
                body = self.receive()
                self.phase = 'dispatch'
                self.dispatch(body)
'''),
        (b'''        except Exception:
            self.close()

    def run(self):''',b'''        except Exception as error:
            self.close(error,'writer')

    def run(self):'''),
        (b'''        except Exception:
            pass  # Never log frames, configuration or keys.
        finally:
            self.close()
''',b'''        except Exception as error:
            self.close(error,self.phase)
        finally:
            self.close()
'''),
        (b'''    def close(self):
        self.stopped.set()
''',b'''    def close(self,error=None,phase=None):
        with self.manager.lock:
            if not self.stopped.is_set():
                peer_service_discovery.record_close(self.manager,phase or self.phase,error,self.peer)
                self.stopped.set()
'''),
        (b"'error': self.error,\n                    'peers':",b"'error': self.error, **peer_service_discovery.close_status(self),\n                    'peers':"),
    )
    for before, after in edits:
        if source.count(before) != 1:
            raise ValueError('Unexpected Bluetooth network exchange integration')
        source = source.replace(before, after)
    # Admission is observable by the discovery scheduler. A rejected or failed
    # thread start must not consume this candidate's turn/cooldown.
    tree=ast.parse(source)
    owner=next(node for node in tree.body if isinstance(node,ast.ClassDef) and node.name=='Manager')
    method=next(node for node in owner.body if isinstance(node,ast.FunctionDef) and node.name=='connect')
    start,end=method.lineno,method.end_lineno
    for node in ast.walk(method):
        if isinstance(node,ast.Return) and node.value is None:node.value=ast.Constant(False)
    last=method.body.pop()
    if not isinstance(last,ast.Expr) or not isinstance(last.value,ast.Call) or not isinstance(last.value.func,ast.Attribute) or last.value.func.attr!='start':
        raise ValueError('Unknown Bluetooth dial admission boundary')
    worker=last.value.func.value
    method.body+=ast.parse('''worker = None
try:
    worker.start()
except RuntimeError:
    with self.lock:
        self.connecting.discard(address)
    return False
return True
''').body
    method.body[-3].targets=[ast.Name(id='worker',ctx=ast.Store())]
    method.body[-3].value=worker
    ast.fix_missing_locations(method)
    lines=source.decode().splitlines(keepends=True)
    lines[start-1:end]=[''.join('    '+line+'\n' for line in ast.unparse(method).splitlines())]
    source=''.join(lines).encode()
    compile(source, 'bluetooth_transport.py', 'exec')
    return source
