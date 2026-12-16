"""Independent virtual execution inbox and local model; no physical actuator bindings."""
import argparse
import json
from pathlib import Path
import time
import uuid

from warehouse_sim import task_trace as trace
from warehouse_sim.business_orders import inventory_after
from warehouse_sim.execution_store import ExecutionStore
from warehouse_sim.fleet_execution import candidate_graph, pose_at
from warehouse_sim.vehicle_contract import AuthorizedMotion, ExecutionRef, VehicleIdentity


class VirtualPeer:
    def __init__(self, name, config_path, db, clock=time.monotonic):
        self.name, self.clock = name, clock
        config = json.loads(Path(config_path).read_text(encoding='utf-8'))
        doc = json.loads((Path(config_path).parent / config['smap']).read_text(encoding='utf-8'))
        self.config,self.original = config,doc
        self.map_name, self.version = doc['header']['mapName'], config['map_version']
        start_pose = pose_at(candidate_graph(config, doc), config['vehicles'][name])
        from warehouse_sim.energy import EnergyModel
        self.energy = EnergyModel(**config.get('battery', {}))
        self.simulate_energy = bool(config.get('charge_exits'))
        self.store = ExecutionStore(db)
        self.boot = self.store.metadata('boot', 0) + 1
        self.state = self.store.metadata('model', dict(pose=start_pose, phase='idle', active=None,
                                                       retired=False, cargo_id=None, generation=0, starts=0))
        if self.state.get('running'):
            from warehouse_sim.candidate_map import build
            build(config,self.state['running'])
            self.version=self.state['running']['version']
        self.state.setdefault('soc', config.get('initial_soc',{}).get(name,.9))
        if self.state['active'] and self.state['phase'] != 'cleared':
            self.state['phase'] = 'interrupted'
        self.store.save_metadata(dict(boot=self.boot, model=self.state))
        self.seq = 0
        self.challenge = None
        self.started = None
        self.expires = None

    def query(self, query):
        if (query.get('robot') != self.name or query.get('map_name') != self.map_name
                or (not query.get('map_action') and query.get('map_version') != self.version)):
            raise ValueError('query identity mismatch')
        peer_nonce = uuid.uuid4().hex
        self.challenge = query['server'], query['nonce'], peer_nonce, self.clock()
        state = self.state
        active = state['active'] or {}
        if active and state['retired'] and active['grant_id'] == query.get('settled'):
            state.update(active=None, phase='idle', retired=False)
            self.store.save_metadata({'model': state})
            active = {}
        map_ack = None
        if query.get('map_action'):
            from warehouse_sim.candidate_map import peer_apply
            map_ack = peer_apply(self,query['map_action'])
            self.challenge = None
        if query.get('switch'):
            from warehouse_sim.reliability import peer_control
            peer_control(self,query['switch'])
        self.seq += 1
        return dict(robot=self.name, map_name=self.map_name, map_version=self.version, boot=self.boot, seq=self.seq,
                    map_ack=map_ack, server=query['server'], nonce=query['nonce'], peer_nonce=peer_nonce, box=self.store.database_id,
                    source_wall_ns=time.time_ns(), pose=state['pose'], stopped=state['phase'] != 'executing',
                    soc=state['soc'], device=state.get('device'), handling_result=state.get('handling_result'),
                    localized=True, control=state.get('control','auto'), control_ack=state.get('control_ack'), safety='ready', fault=False, cargo_known=True,
                    cargo_id=state['cargo_id'], phase=state['phase'], retired=state['retired'],
                    origin_boot=active.get('boot'), stop_command_id=state.get('stop_id'), renew_id=state.get('renew_id'),
                    executed_generation=state['generation'], starts=state['starts'], station_hold=state.get('station_hold'), orders=state.get('orders', {}), order_receipt=state.get('order_receipt'),
                    **{k: active.get(k) for k in ('job','task_id','command_id','grant_id','generation')})

    def accept(self, envelope):
        server, nonce, peer_nonce, issued = self.challenge or (None, None, None, -1e30)
        command = envelope['command']
        if (self.clock()-issued > .8 or envelope.get('peer_nonce') != peer_nonce
                or (envelope.get('server'), envelope.get('nonce')) != (server, nonce)
                or command.get('robot') != self.name or command.get('map_name') != self.map_name
                or command.get('map_version') != self.version or command.get('boot') != self.boot):
            raise ValueError('stale or foreign command')
        if self.state.get('control','auto')!='auto':
            raise ValueError('automatic control not held')
        old = self.store.get(command['command_id'])
        if old:
            if command != old['body']:
                raise ValueError('changed command payload')
            if old['state'] != 'ACCEPTED' or command['op'] not in ('book_order','withdraw_order','hold_position'):
                return False
        state = self.state
        if command['op']=='hold_position':
            if (state['active'] or state['phase']!='idle' or command['pose']!=list(state['pose'])
                    or not isinstance(command['token'],str) or not command['token']
                    or state.get('station_hold') not in (None,command['token'])):
                raise ValueError('hold requires current stationary pose and matching authority')
            self.store.accept(command)
            state['station_hold'] = command['token']
            self.store.transition(command['command_id'],'SUCCEEDED',metadata={'model':state})
            return True
        if command['op'] in ('book_order','withdraw_order'):
            return self.accept_order(command)
        if command['op'] == 'renew':
            active = state['active']
            if (not active or state['phase'] not in ('accepted','executing') or self.expires is None
                    or self.clock() >= self.expires or command.get('lease_s') != active['lease_s']
                    or any(command[k] != active[k] for k in ('grant_id','generation','task_id','job','boot'))):
                raise ValueError('cannot renew expired, stopped or foreign motion')
            self.store.accept(command)
            self.expires = self.clock() + active['lease_s']
            state['renew_id'] = command['command_id']
            self.store.transition(command['command_id'], 'SUCCEEDED', metadata={'model': state})
            return True
        if command['op'] == 'stop':
            active = state['active']
            if not active or any(command[k] != active[k] for k in ('grant_id','generation','task_id','job')):
                raise ValueError('stop reference mismatch')
            self.store.accept(command)
            state['stop_id'] = command['command_id']
            if not state['retired']:
                state.update(phase='stopped')
            self.store.transition(command['command_id'], 'SUCCEEDED', metadata={'model': state})
            return True
        if (command['op'] not in ('segment','handling','workcell_action','charge') or state['active']
                or command['generation'] <= state['generation']):
            raise ValueError('conflicting execution or old authority')
        if command.get('release_hold') != state.get('station_hold'):
            raise ValueError('current station hold needs an explicit authorized release')
        orders = state.get('orders', {})
        ticket = command.get('ticket')
        if ticket and orders.get(ticket) != command['job'] and [ticket, command['job']] != state.get('current_order'):
            raise ValueError('motion does not reference an accepted business order')
        if not ticket and command['job'] in orders.values():
            raise ValueError('booked job requires its ticket')
        identity = VehicleIdentity(self.name, self.map_name, str(self.boot))
        ref = ExecutionRef(identity, command['task_id'], command['command_id'])
        motion = AuthorizedMotion(ref, command['grant_id'], command['generation'], tuple(command['points']),
                                  command['lease_s'], command['max_speed_mps'], command['drive_reverse'])
        if command['op']=='charge':
            if command.get('bay') != command['end'] or command.get('charge_step') not in ('dock','start','supply','stop','unlock'):
                raise ValueError('unexpected charging command')
        if tuple(state['pose']) != motion.points[0]:
            raise ValueError('authorized start differs from current pose')
        self.store.accept(command)
        if ticket:
            orders.pop(ticket, None)
        state['station_hold'] = None
        state['current_order'] = [ticket, command['job']]
        state.update(active=command, phase='accepted', retired=False, stop_id=None, generation=command['generation'],
                     starts=state['starts']+1)
        self.store.transition(command['command_id'], 'ACTIVE', metadata={'model': state})
        self.started = self.clock()
        self.expires = self.started + motion.lease_s
        return True

    def accept_order(self, command):
        state = self.state
        changes = inventory_after(state, command)
        self.store.accept(command)
        state.update(changes)
        self.store.transition(command['command_id'], 'SUCCEEDED', metadata={'model': state})
        return True

    def advance(self, recover=False):
        state = self.state
        c = state['active']
        if not c or state['retired']:
            return
        phase = state['phase']
        if phase in ('interrupted', 'stopped'):
            if not recover or c['op'] != 'segment':
                return
            # An explicit virtual recovery observation at the reserved endpoint.
            state.update(pose=c['points'][-1], phase='done')
        else:
            elapsed = self.clock() - self.started
            if self.clock() >= self.expires and phase != 'done':
                state['phase'] = 'stopped'
            elif elapsed < .30:
                return
            elif elapsed < .95:
                state.update(phase='executing', pose=c['points'][len(c['points'])//2])
            elif elapsed < 1.30:
                state.update(phase='done', pose=c['points'][-1])
            else:
                state.update(phase='cleared', retired=True, pose=c['points'][-1])
                if self.simulate_energy and c['op'] in ('segment','workcell_action'):
                    import math
                    length = sum(math.dist(a[:2],b[:2]) for a,b in zip(c['points'],c['points'][1:]))
                    state['soc'] = max(0., state['soc']-self.energy.burn(
                        empty=0 if state['cargo_id'] else length, loaded=length if state['cargo_id'] else 0,
                        maneuver=length if c.get('workcell') else 0))
                if c['op'] == 'charge':
                    step = c['charge_step']
                    running = step in ('start','supply')
                    power = c['power_kw'] if running else 0.
                    if step == 'supply':
                        if state['soc'] >= self.energy.taper_soc:
                            power *= self.energy.taper_ratio
                        # One accelerated reporting interval represents up to 30 model minutes.
                        state['soc'] = min(c['target_soc'],state['soc'] + power*.5/self.energy.capacity_kwh)
                    state['device'] = dict(**{k:c[k] for k in ('bay','grant_id','charge_step','job','robot')},
                                           charging=running, power_kw=power, locked=step!='unlock',
                                           contact=True, fault=False, source='virtual_device',
                                           model_seconds=1800 if step=='supply' else 0)
                if c['op'] in ('handling','workcell_action'):
                    if c.get('workcell'):
                        state['handling_result'] = dict(grant_id=c['grant_id'], parent=c['parent'],
                            station=c['workcell'],cargo_id=c['cargo_id'],joint_position=c['target_height_m'],
                            docked=True, recognized=True, source='virtual_fork_and_recognition')
                    if self.simulate_energy:
                        state['soc'] = max(0.,state['soc']-self.energy.burn(lifts=1))
                    if c['action'] == 'pickup' and state['cargo_id'] is None:
                        state['cargo_id'] = c['cargo_id']
                    elif c['action'] == 'dropoff' and state['cargo_id'] == c['cargo_id']:
                        state['cargo_id'] = None
                    else:
                        state.update(phase='interrupted', retired=False)
        if recover and state['phase'] == 'done':
            state.update(phase='cleared', retired=True)
        self.store.transition(c['command_id'], 'SUCCEEDED' if state['retired'] else 'ACTIVE',
                              metadata={'model': state})

    def close(self):
        self.store.close()


def main():
    from warehouse_sim.candidate_ros import isolated_domain, publish, qos, unpack
    from warehouse_sim.domain_owner import DomainOwner
    import rclpy
    from rclpy.node import Node
    from std_msgs.msg import String

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    parser.add_argument('robot')
    parser.add_argument('database', type=Path)
    parser.add_argument('--virtual-clear-file', type=Path,
                        help='operator simulation only; file must contain the exact interrupted grant ID')
    args = parser.parse_args()
    isolated_domain()
    owner = DomainOwner('candidate-peer-' + args.robot)
    peer = VirtualPeer(args.robot, args.profile, args.database)
    rclpy.init()
    node = Node('executor', namespace='/amr_candidate/' + args.robot)
    publisher = node.create_publisher(String, 'state', qos())

    def receive(msg):
        try:
            body = unpack(msg)
            if body.get('op') == 'query':
                publish(publisher, peer.query(body))
            else:
                accepted = peer.accept(body)
                if accepted:
                    if trace.stream:
                        trace.record('peer_accept', command=body['command']['command_id'], robot=args.robot)
                    changed()
                print(json.dumps(dict(event='inbox', fresh=accepted, command=body['command']['command_id'],
                                      boot=peer.boot, starts=peer.state['starts'])), flush=True)
        except (ValueError, KeyError, TypeError) as error:
            node.get_logger().warning(str(error))

    def changed():
        if peer.challenge:
            publish(publisher, dict(op='state_changed', robot=args.robot, server=peer.challenge[0]))

    def step():
        path = args.virtual_clear_file
        active = peer.state['active']
        recover = bool(active and path and path.exists() and path.read_text().strip() == active['grant_id'])
        previous = peer.state['phase']
        peer.advance(recover=recover)
        if peer.state['phase'] != previous:
            if trace.stream:
                trace.record('peer_motion', robot=args.robot, phase=peer.state['phase'], command=active['command_id'])
            changed()

    node.create_subscription(String, 'request', receive, qos())
    node.create_timer(.1, step)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        peer.close()
        owner.close()


if __name__ == '__main__':
    main()
