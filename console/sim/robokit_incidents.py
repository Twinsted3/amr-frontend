"""One-shot, local controller disturbances triggered by the simulated vehicle's own motion."""
import copy
import time
import re


class Incident:
    KINDS = {
        'empty-lock',
        'loaded-lock',
        'loaded-pressure',
        'location',
        'wrong-token',
        'combined',
        'late-stream',
    }

    def __init__(self, kind):
        self.kind = kind
        self.start = None
        self.restore = None
        self.fired = False
        self.previous = None
        self.first_client = None
        self.until = None
        self.returned = False

    def observe(self, peer):
        # Model an independent protective stop. Do not modify the accepted IDs, actual load or target.
        now = time.monotonic()
        if self.fired:
            if self.restore and now >= self.restore:
                peer.identity['current_map_md5'] = self.token
                peer.reloc_status = self.location
                peer.fork['fork_pressure_actual'] = self.mass
                self.restore = None
                peer.trace_motion('sensor-restored')
            return
        if not peer.moving() or peer.station or not peer.linear_speed:
            return
        if peer.load != (self.kind.startswith('loaded-') or self.kind == 'combined'):
            return
        if self.start is None:
            self.start = now
        if now - self.start < 0.24 or self.kind == 'late-stream' and not self.previous:
            return
        self.fired = True
        self.token = peer.identity['current_map_md5']
        self.location = peer.reloc_status
        self.mass = peer.fork.get('fork_pressure_actual')
        peer.trace_motion('before-' + self.kind)
        peer.history[peer.queue[0]['task_id']] = 3
        peer.linear_speed = 0.0
        if self.kind.endswith('-lock') or self.kind == 'combined':
            if peer.owner:
                peer.note_unlock()
            peer.owner = None
        if self.kind in ('location', 'combined'):
            peer.reloc_status = 0
        if self.kind in ('wrong-token', 'combined'):
            peer.identity['current_map_md5'] = '0' * 32
        if self.kind == 'loaded-pressure':
            peer.fork['fork_pressure_actual'] = 0.0
        if not self.kind.endswith('-lock') and self.kind != 'late-stream':
            self.restore = now + 3.0
        peer.trace_motion('stop-' + self.kind)
        peer.checkpoint(True)

    def delivery(self, peer, address, current):
        """Replay a captured moving sample on a later subscription, preserving its old timestamp and owner."""
        if self.kind != 'late-stream':
            return current
        with peer.lock:
            if not self.fired and peer.moving() and not peer.station and not self.previous:
                self.first_client = address
                self.previous = copy.deepcopy(current)
            if self.fired and self.previous and not self.returned and self.first_client != address:
                now = time.monotonic()
                if not self.until:
                    self.until = now + 1.4
                    peer.trace_motion('replay-begin')
                if now < self.until:
                    return self.previous
                self.returned = True
                peer.trace_motion('replay-ended')
            return current


def incidents(items):
    configured = {}
    for spec in items:
        vehicle, _, kind = spec.partition('=')
        if (
            not re.fullmatch(r'V[1-9][0-9]{0,2}', vehicle)
            or vehicle in configured
            or kind not in Incident.KINDS
        ):
            raise ValueError('按车指定一次中断，例如 V1=loaded-lock。可选 ' + ', '.join(sorted(Incident.KINDS)))
        configured[vehicle] = Incident(kind)
    return configured
