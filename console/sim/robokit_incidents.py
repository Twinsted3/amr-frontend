"""One-shot, local controller disturbances triggered by the simulated vehicle's own motion."""
import copy
from datetime import datetime, timedelta
import threading
import time
import re


class Incident:
    KINDS = {
        'empty-lock',
        'empty-failure',
        'loaded-failure',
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

    def before_query(self, peer, op):
        pass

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
        if self.kind.endswith('-failure'):
            return  # The controller stops on its next physical waypoint.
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


class ClockIncident:
    """Only the controller's outgoing clock changes. Keep host and vehicle physics untouched."""

    KINDS = {'clock-back', 'clock-frozen', 'clock-lock'}

    def __init__(self, kind):
        self.kind = kind
        self.reads = 0
        self.start = None
        self.shifted = threading.Event()
        self.frozen = None
        self.done = False
        self.lost = False

    def before_query(self, peer, op):
        if op != 1004 or self.start is not None:
            return
        # First position query verifies location. Delay the second one's reply
        # so a simultaneous stale push can actually reach the subscribed client.
        with peer.lock:
            if not peer.station or peer.reloc_status != 1:
                return
            self.reads += 1
            if self.reads != 2:
                return
            self.start = time.monotonic()
            peer.trace_motion('clock-shift')
        self.shifted.wait(0.28)
        time.sleep(0.04)

    def observe(self, peer):
        if (
            self.kind == 'clock-lock'
            and self.start is not None
            and not self.lost
            and not self.done
            and peer.owner
            and time.monotonic() - self.start >= 0.19
        ):
            peer.note_unlock()
            peer.owner = None
            self.lost = True
            peer.trace_motion('clock-lost-lock')

    def delivery(self, peer, address, current):
        if self.start is None or self.done:
            return current
        elapsed = time.monotonic() - self.start
        if elapsed >= (1.45 if self.kind == 'clock-frozen' else 0.38):
            if self.frozen is not None:
                with peer.lock:
                    peer.trace_motion('clock-restored')
                self.frozen = None
            self.done = True
            return current
        stamp = (datetime.fromisoformat(current['create_on']) - timedelta(seconds=0.62)).isoformat(
            timespec='milliseconds'
        )
        self.frozen = self.frozen or stamp
        self.shifted.set()
        return dict(current, create_on=self.frozen if self.kind == 'clock-frozen' else stamp)


def incidents(items):
    configured = {}
    kinds = Incident.KINDS | ClockIncident.KINDS
    for spec in items:
        vehicle, _, kind = spec.partition('=')
        if not re.fullmatch(r'V[1-9][0-9]{0,2}', vehicle) or vehicle in configured or kind not in kinds:
            raise ValueError('按车指定一次中断，例如 V1=loaded-lock。可选 ' + ', '.join(sorted(kinds)))
        configured[vehicle] = ClockIncident(kind) if kind in ClockIncident.KINDS else Incident(kind)
    return configured
