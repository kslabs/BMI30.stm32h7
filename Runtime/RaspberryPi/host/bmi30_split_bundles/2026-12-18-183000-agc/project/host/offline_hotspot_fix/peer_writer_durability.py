"""Bound frame writes and coalesce the replaceable Bluetooth state lane."""
from hashlib import sha256

PARENT='7e9f80578d24be89e4610fcd0105458d7a483454b2fe03dc3bde3f7bad41ae70'


def render(source:bytes)->bytes:
    if not isinstance(source,bytes) or sha256(source).hexdigest()!=PARENT:
        raise ValueError('Unrecognized final Bluetooth writer owner')
    before=b'            write_frame(self.sock, self.agent.protocol.seal(packet))\n'
    after=b'''            # A positive timeout on this duplicate keeps the original reader's
            # three-second timeout and nonblocking descriptor mode unchanged.
            # Never retry a failed send: an encrypted frame may be partial.
            with self.sock.dup() as writer:
                writer.settimeout(12)
                write_frame(writer, self.agent.protocol.seal(packet))
'''
    if source.count(before)!=1:
        raise ValueError('Unexpected Bluetooth frame write boundary')
    result=source.replace(before,after)
    initial=b'    def writer(self):\n        last_probe = -10\n'
    if result.count(initial)!=1:raise ValueError('Unexpected Bluetooth writer clock boundary')
    result=result.replace(initial,initial+b'        last_group = -10\n')
    snapshots=b'''                subscriber = self.subscriber
                if subscriber and time.monotonic() - subscriber[1] < 4:
                    for event in self.agent.group.hub.after(self.revision, 0):
                        packet = self.agent.group.packet(subscriber[0], snapshot=event['packet'], revision=event['revision'])
                        if packet:
                            self.send({'kind': 'group', 'packet': packet})
                        self.revision = event['revision']
'''
    bounded=b'''                subscriber = self.subscriber
                if (subscriber and time.monotonic() - subscriber[1] < 4
                        and time.monotonic() - last_group >= .5):
                    events = self.agent.group.hub.after(self.revision, 0)
                    if events:
                        # These are replaceable current-state snapshots; explicit
                        # commands/results retain their FIFO outbox above.
                        event = events[-1]
                        packet = self.agent.group.packet(subscriber[0], snapshot=event['packet'], revision=event['revision'])
                        self.revision = event['revision']
                        if packet:
                            self.send({'kind': 'group', 'packet': packet})
                        last_group = time.monotonic()
'''
    if result.count(snapshots)!=1:raise ValueError('Unexpected Bluetooth state snapshot boundary')
    result=result.replace(snapshots,bounded)
    for before,after in (
      (b'len(self.connecting) >= 2',b'len(self.connecting) >= 1'),
      (b'                sock.settimeout(3)\n                sock.connect((address, RFCOMM_CHANNEL))',
       b'                sock.settimeout(12)\n                sock.connect((address, RFCOMM_CHANNEL))')):
        if result.count(before)!=1:raise ValueError('Unexpected Bluetooth outgoing connection boundary')
        result=result.replace(before,after)
    compile(result,'bluetooth_transport.py','exec')
    return result
