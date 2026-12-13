"""Station IO adapter: actual Gazebo fork joint feedback + simulated cargo ledger.

Cargo identity/ownership is logical station IO, not a pallet contact/mass model.
The supply fixture creates one labelled cargo per transport at its pickup point.
Neither elapsed time nor a scheduler request can complete a handling operation.
"""
import json
import math
import os
from pathlib import Path
import time
import uuid

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
from std_msgs.msg import String, Float64
from sensor_msgs.msg import JointState
from nav_msgs.msg import Odometry
from ament_index_python.packages import get_package_share_directory
from warehouse_sim.execution_store import ExecutionStore
from warehouse_sim.pose_tracker import PoseTracker
from warehouse_sim.domain_owner import DomainOwner
from warehouse_sim.gazebo_map_switch import GazeboMapSwitch, MapSwitchPeer
from warehouse_sim.ap13_scene import selected_scene
from warehouse_sim.workcell import FORK_TOLERANCE_M, station_pose_matches


FORK_JOINT_LIMIT_M = 1.6


class SimActions(Node):
    def __init__(self):
        super().__init__('sim_actions')
        self.declare_parameter('robots', 4)
        self.declare_parameter('database', 'runtime/actions.sqlite3')
        self.names=[f'agv{i:02d}' for i in range(1,int(self.get_parameter('robots').value)+1)]
        self.store=ExecutionStore(self.get_parameter('database').value)
        self.owner=DomainOwner('actions')
        fixture = selected_scene()
        self.path = (Path(fixture['dispatch_smap']) if fixture else
                     Path(get_package_share_directory('warehouse_sim')) / 'maps/warehouse.smap')
        self.map_peer=MapSwitchPeer(GazeboMapSwitch.from_environment(self.path))
        self.install_map(self.map_peer.switch.graph(self.map_peer.version), None, startup=True)
        self.session=uuid.uuid4().hex
        self.tracker=PoseTracker(self,self.names)
        self.joints,self.speeds,self.active={},{},{}
        self.executor_state, self.executor_at = {}, -math.inf
        self.loads=self.store.metadata('loads',{})
        self.cargo=self.store.metadata('cargo',{})
        self.targets={n:None for n in self.names}
        self.outputs={n:self.create_publisher(Float64,f'/{n}/fork_position',1) for n in self.names}
        self.status=self.create_publisher(String,'/warehouse/status',20)
        qos=QoSProfile(depth=1,durability=DurabilityPolicy.TRANSIENT_LOCAL,reliability=ReliabilityPolicy.RELIABLE)
        self.state=self.create_publisher(String,'/warehouse/actions_state',qos)
        self.create_subscription(String,'/warehouse/actions',self.request,20)
        self.create_subscription(String, '/warehouse/executor_state', self.on_executor_state, qos)
        self.subs=[]
        for n in self.names:
            self.subs += [self.create_subscription(JointState,f'/{n}/joint_states',lambda m,n=n:self.joint(n,m),10),
                          self.create_subscription(Odometry,f'/{n}/odom',lambda m,n=n:self.odom(n,m),10)]
        self.create_timer(.1,self.tick)

    def joint(self,name,msg):
        joint=name+'_fork_elevator_joint'
        if joint in msg.name:
            index=msg.name.index(joint)
            if index < len(msg.position) and math.isfinite(msg.position[index]):
                self.joints[name]=(time.monotonic(),msg.position[index])

    def odom(self,name,msg):
        v=msg.twist.twist
        self.speeds[name]=(time.monotonic(),math.hypot(v.linear.x,v.linear.y),abs(v.angular.z))

    def emit(self,event,command,**kw):
        value=dict(event=event,robot=command['robot'],task_id=command['task_id'],command_id=command['command_id'],**kw)
        self.status.publish(String(data=json.dumps(value)))
        return value

    def on_executor_state(self, message):
        self.executor_state = json.loads(message.data)
        self.executor_at = time.monotonic()

    def ready(self, name, command):
        now = time.monotonic()
        reading, speed = self.tracker.read(name), self.speeds.get(name)
        if not (reading and speed and now-speed[0] < 1. and speed[1] < .04 and speed[2] < .08):
            return False
        station = command['goal']
        if station not in self.graph.workcells:
            pos = self.graph.stations[station]['pos']
            return math.hypot(reading[0][0]-pos['x'], reading[0][1]-pos['y']) <= .65
        hold = self.executor_state.get('workcell_holds', {}).get(name, {})
        return (now-self.executor_at < 1. and self.executor_state.get('map_name') == self.map_peer.version
                and hold.get('station') == station and hold.get('cargo_id') == command['cargo_id']
                and hold.get('phase') == 'docked'
                and command['task_id'] == hold['ingress_execution_id'] + ':' + command['action']
                and station_pose_matches(self.graph, station, reading[0]))

    def request(self,msg):
        c={}
        fresh=False
        try:
            c=json.loads(msg.data);n=c['robot'];station=c['goal'];action=c['action'];cargo=c['cargo_id']
            if station not in self.graph.stations or not isinstance(cargo,str) or not cargo:
                raise ValueError('invalid handling command')
            switch = self.map_peer.switch.state()
            if switch['phase'] != 'stable' or c.get('map_name') != self.map_peer.version or switch['active'] != self.map_peer.version:
                raise ValueError('handling map mismatch or switch in progress')
            if action=='stock' and n=='station':
                self.stock(c)
                return
            if n not in self.names or action not in ('pickup','dropoff','cancel'):
                raise ValueError('invalid handling command')
            old,fresh=self.store.accept(c)
            if not fresh:
                if old['result']:self.status.publish(String(data=json.dumps(old['result'])))
                else:self.emit('handling_accepted',c,state=old['state'],duplicate=True)
                return
            if action=='cancel':
                current=self.active.get(n)
                if current and current['command']['task_id']!=c['task_id']:raise ValueError('cancel generation mismatch')
                if current:
                    self.active.pop(n)
                    self.store.transition(current['command']['command_id'],'CANCELLED')
                joint=self.joints.get(n)
                if joint:self.targets[n]=joint[1]
                event=dict(event='cancelled',robot=n,task_id=c['task_id'],command_id=c['command_id'],loaded=bool(self.loads.get(n)),cargo_id=cargo)
                self.store.transition(c['command_id'],'SUCCEEDED',event)
                self.status.publish(String(data=json.dumps(event)))
                return
            profile = self.graph.workcells.get(station)
            if profile and (c.get('workcell') != dict(station=station, cargo_id=cargo)
                    or type(c.get('target_height_m')) not in (int, float)
                    or c['target_height_m'] != profile.fork_height(action)):
                raise ValueError('workcell handling requires an authorized docked transport at the configured fork height')
            if not profile and 'workcell' in c:
                raise ValueError('workcell handling does not match the active map')
            if n in self.active:raise ValueError('handling already active')
            if action=='pickup' and self.loads.get(n):raise ValueError('robot already loaded')
            if action=='dropoff' and self.loads.get(n)!=cargo:raise ValueError('cargo ownership mismatch')
            if action=='pickup' and cargo in self.cargo and self.cargo[cargo] != dict(location=station,origin=station):
                raise ValueError('cargo is not at the confirmed pickup station')
            # Persist ACTIVE before issuing any fork command. Ownership changes
            # only in the atomic terminal transition after measured joint arrival.
            self.store.transition(c['command_id'],'ACTIVE')
            self.active[n]=dict(command=c,started=time.monotonic(),settled=None)
            self.emit('handling_accepted',c)
        except (ValueError,KeyError,TypeError) as e:
            if fresh and c.get('command_id') and self.store.get(c['command_id']) and self.store.get(c['command_id'])['state']=='ACCEPTED':
                event=self.emit('handling_failed',c,reason=str(e));self.store.transition(c['command_id'],'FAILED',event)
            elif c.get('robot') and c.get('task_id') and c.get('command_id'):
                self.emit('handling_command_rejected',c,reason=str(e))
            self.get_logger().error(str(e))

    def stock(self, command):
        record, fresh = self.store.accept(command)
        if not fresh:
            if record['result']:
                self.status.publish(String(data=json.dumps(record['result'])))
            return
        identity, station = command['cargo_id'], command['goal']
        expected = dict(location=station,origin=station)
        previous = command.get('previous_source')
        recorded = self.cargo.get(identity)
        if (identity in self.loads.values() or (recorded and recorded != expected and
                (not previous or recorded != dict(location=previous,origin=previous)))):
            self.store.transition(command['command_id'],'FAILED')
            return
        cargo = {**self.cargo,identity:expected}
        event = dict(event='cargo_at_source', robot='station', station=station, cargo_id=identity,
                     task_id=command['task_id'], command_id=command['command_id'])
        self.store.transition(command['command_id'],'SUCCEEDED',event,dict(cargo=cargo))
        self.cargo = cargo
        self.status.publish(String(data=json.dumps(event)))

    def map_switch_idle(self):
        if self.active or self.loads:
            raise ValueError('仍有装卸动作或载货车辆')

    def install_map(self, graph, stops, *, startup=False):
        root = self.map_peer.switch.root
        if any(profile.pickup_height_m > FORK_JOINT_LIMIT_M for profile in graph.workcells.values()):
            raise ValueError('workcell pickup height exceeds the simulated fork joint limit')
        if not startup and os.environ.get('SIM_MAP_SWITCH_TEST') == 'true' and root and (root / 'fail-actions-once').is_file():
            (root / 'fail-actions-once').unlink()
            raise ValueError('验收注入：装卸执行端拒绝加载')
        self.graph = graph

    def tick(self):
        self.map_peer.update(self.map_switch_idle, self.install_map)
        now=time.monotonic()
        for n,a in list(self.active.items()):
            c=a['command'];joint=self.joints.get(n)
            good=self.ready(n,c) and joint and now-joint[0]<1.
            if now-a['started']>25 or (not good and now-a['started']>3):
                reading=self.tracker.read(n);speed=self.speeds.get(n)
                event=dict(event='handling_failed',robot=n,task_id=c['task_id'],command_id=c['command_id'],reason='station/stopped/joint feedback timeout',diagnostics=dict(joint=joint,pose=reading,speed=speed,age=now-a['started'],target=self.targets[n]))
                self.store.transition(c['command_id'],'FAILED',event)
                self.status.publish(String(data=json.dumps(event)));self.active.pop(n)
                if joint:self.targets[n]=joint[1]
                continue
            if not good:
                a['settled'] = None
                if joint and now-joint[0] < 1.:
                    self.targets[n] = joint[1]
                continue
            profile = self.graph.workcells.get(c['goal'])
            target = profile.fork_height(c['action']) if profile else (.22 if c['action'] == 'pickup' else .0)
            self.targets[n]=target
            if abs(joint[1]-target)<FORK_TOLERANCE_M:
                a['settled']=a['settled'] or now
                if now-a['settled']>.3:
                    loaded=c['action']=='pickup'
                    loads=dict(self.loads);cargo=dict(self.cargo)
                    if loaded:loads[n]=c['cargo_id'];cargo[c['cargo_id']]=dict(location=n,origin=c['goal'])
                    else:loads.pop(n,None);cargo[c['cargo_id']]=dict(location=c['goal'],delivered=True)
                    event=dict(event='handling_done',robot=n,task_id=c['task_id'],command_id=c['command_id'],station=c['goal'],cargo_id=c['cargo_id'],loaded=loaded,joint_position=joint[1],recognized=True,docked=True,feedback_source='gazebo_joint_and_virtual_pallet')
                    self.store.transition(c['command_id'],'SUCCEEDED',event,dict(loads=loads,cargo=cargo))
                    self.loads,self.cargo=loads,cargo
                    self.status.publish(String(data=json.dumps(event)));self.active.pop(n)
            else:a['settled']=None
        for n,p in self.outputs.items():
            if self.targets[n] is None:
                if n not in self.joints:continue
                self.targets[n]=self.joints[n][1]
            # Interrupted actions hold the last observed height rather than
            # completing a lift silently after process restart.
            if n not in self.active and any(r['state']=='INTERRUPTED' and r['body']['robot']==n for r in self.store.records()) and n in self.joints:
                self.targets[n]=self.joints[n][1]
            p.publish(Float64(data=float(self.targets[n])))
        self.state.publish(String(data=json.dumps(dict(session=self.session,database_id=self.store.database_id,
            map_name=self.map_peer.version,map_ack=self.map_peer.ack,active=list(self.active),
            records=self.store.records(),loads=self.loads,cargo=self.cargo,joints={n:v[1] for n,v in self.joints.items()}))))


def main():
    rclpy.init();node=SimActions()
    try:rclpy.spin(node)
    except KeyboardInterrupt:pass
    finally:
        node.store.close();node.destroy_node()
        node.owner.close()
        if rclpy.ok():rclpy.shutdown()
