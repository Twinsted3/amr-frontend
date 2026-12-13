"""Rolling business-order delivery for the integrated station simulator."""
import time
import uuid
from warehouse_sim import task_trace as trace
from warehouse_sim.business_orders import SimOrderInbox, order_command
from warehouse_sim.rolling_plan import PlanWindow, queues


class SimOrders:
    def __init__(self, engine, path, stock, checkpoint=None):
        self.engine = engine
        self.box = SimOrderInbox(path)
        self.stock = stock
        self.checkpoint = checkpoint

    def settle(self):
        fleet = self.engine.fleet
        for name,state in list(self.box.states.items()):
            current = state.get('current_order')
            if current and fleet.jobs[current[1]].state=='DONE':
                self.box.retire(name)

    def deliver(self, commands):
        e=self.engine
        for cmd in commands:
            if cmd['robot'] in e.feedback_unavailable:
                continue
            sent = time.perf_counter_ns()
            self.box.receive(cmd,cmd['robot'],e.vehicle_epoch,e.service.map_name)
            received = time.perf_counter_ns()
            e.service.published(cmd)
            if trace.stream:
                trace.record('sim_order_delivery',job=cmd['job'],robot=cmd['robot'],op=cmd['op'],
                             command=cmd['command_id'],output_ns=sent,receive_ns=received,model=e.tick)
        acks=[]
        def confirm():
            for cmd in commands:
                j=e.fleet.jobs[cmd['job']]
                name=cmd['robot']
                if name in e.feedback_unavailable:
                    continue
                state=self.box.states.get(name,{})
                booked=state.get('orders',{}).get(cmd['ticket'])==j.id
                withdrawn=cmd['ticket'] in state.get('withdrawn_orders',())
                if cmd['op']=='withdraw_order' and withdrawn and not booked:
                    cancel=j.promise['cancel']
                    j.promise={}
                    if cancel:
                        e.fleet.cancel(j.id,now=e.tick)
                    else:
                        e.fleet.release_next(j,'车端已确认撤回，重新排队')
                elif cmd['op']=='book_order' and booked:
                    j.promise['state']='accepted'
                else:
                    raise ValueError('simulated order inventory mismatch')
                acks.append((cmd['task_id'],'goal',cmd['command_id']))
            if self.checkpoint:
                self.checkpoint()
            return None,[],acks
        if any(cmd['robot'] not in e.feedback_unavailable for cmd in commands):
            e.service.apply(confirm, preserve_completed=True)

    def withdraw(self, job, cancel):
        e=self.engine
        def prepare():
            p=job.promise
            if p['state']!='withdrawing':
                p.update(state='withdrawing',cancel=cancel)
                p['command']=order_command(job,job.next_robot,e.vehicle_epoch,e.service.map_name,
                                           'withdraw_order',e.fleet.remaining_stops(job))
            elif p['cancel']!=cancel:
                raise ValueError('another withdrawal is pending')
            if self.checkpoint:
                self.checkpoint()
            return None,[p['command']],[]
        _,commands=e.service.apply(prepare,preserve_completed=True)
        self.deliver(commands)

    def refresh(self, request_ids=()):
        e=self.engine
        self.settle()
        if e.service.fenced or e.fleet.dispatch_paused:
            return
        chains=queues(e.fleet)
        retries=[j.promise['command'] for chain in chains.values() for j in chain
                 if j.promise.get('state') in ('committed','withdrawing')]
        if retries:
            self.deliver(retries)
            chains=queues(e.fleet)
        window=PlanWindow(e.fleet,e.tick,e.feedback_unavailable,e.fleet.rolling_policy)
        # Reconcile already accepted orders before considering another vehicle.
        for name,chain in chains.items():
            for index,j in enumerate(chain):
                if j.promise.get('state')!='accepted' or name in e.feedback_unavailable:
                    continue
                try:
                    window.project(name,chain[:index+1])
                    if not e.fleet.can_book_workstations(j,name):
                        raise ValueError('workstation now held by another vehicle')
                except ValueError:
                    self.withdraw(j,cancel=False)
                    return
        proposals=[]
        occupied=set()
        idle = [robot for name,robot in e.fleet.robots.items()
                if not robot.job and name not in e.feedback_unavailable and not robot.blocked
                and robot.dispatch_state=='enabled' and robot.soc is not None and robot.soc>=e.fleet.low_soc
                and e.tick-robot.seen<=e.fleet.freshness]
        competing = sum(j.state not in ('DONE','FAILED','CANCELLED') and j.kind in ('move','standby','transport')
                        for j in e.fleet.jobs.values()) > 1
        for chain in chains.values():
            for j in chain:
                if j.promise:
                    occupied.update(e.fleet.remaining_stops(j))
        for name,chain in chains.items():
            for i,j in enumerate(chain[:2]):
                if j.promise:
                    continue
                # Leave an unpinned choice to the live matcher while idle capacity can serve competing work.
                if competing and not j.requested_robot and any(e.fleet.vehicle_fits(j,r) for r in idle):
                    break
                if (not e.rolling_admission and e.dispatch_batches and j.id not in e.dispatch_batches[0]
                        and not e.fleet.robots[name].job):
                    break
                stops=e.fleet.remaining_stops(j)
                if j.kind=='transport' and e.cargo.get(j.id,{}).get('location',self.stock.get(j.id))!=j.goals[0]:
                    break
                if set(stops)&occupied or not e.fleet.can_book_workstations(j,name):
                    break
                if any(n!=name and station in stops and not e.fleet.robots[n].job
                       for n,station in e.positions.items()):
                    break
                try:
                    if not window.promise_feasible(name, chain[:i+1]):
                        break
                except ValueError:
                    break
                if e.modeled_tick_seconds and not j.requested_robot:
                    # Limit advance bookings to nearby pickup work on the calibrated freight model.
                    origin=window.origin(name)[0] if i==0 else chain[i-1].goals[-1]
                    if (j.plan['start']-e.tick)*e.modeled_tick_seconds>120 or e.fleet.dispatch_distance(origin,stops[0])>30:
                        break
                if trace.stream:
                    trace.record('order_eligible',job=j.id,robot=name,model=e.tick,at_request=j.id in request_ids)
                proposals.append((name,j,stops))
                occupied.update(stops)
        if not proposals:
            return
        def prepare():
            cmds=[]
            for name,j,stops in proposals:
                j.promise=dict(ticket=uuid.uuid4().hex,state='committed')
                cmd=order_command(j,name,e.vehicle_epoch,e.service.map_name,'book_order',stops)
                j.promise['command']=cmd
                cmds.append(cmd)
            if self.checkpoint:
                self.checkpoint()
            return None,cmds,[]
        _,cmds=e.service.apply(prepare,preserve_completed=True)
        self.deliver(cmds)

    def heads(self):
        return {n:chain[0].id for n,chain in queues(self.engine.fleet).items() if chain[0].promise}

    def check_restored(self, expected):
        if expected and expected!=self.box.identity:
            raise ValueError('order inbox identity changed')
        jobs = self.engine.fleet.jobs
        for name, state in self.box.states.items():
            for ticket, key in state.get('orders', {}).items():
                job = jobs.get(key)
                if not job or job.next_robot != name or job.promise.get('ticket') != ticket:
                    raise ValueError('unmatched vehicle order during restart reconciliation')
            current = state.get('current_order')
            if current:
                job = jobs.get(current[1])
                if not job or job.promise.get('ticket') != current[0] or job.robot != name:
                    raise ValueError('unmatched active vehicle order during restart reconciliation')
        for j in jobs.values():
            if j.state=='QUEUED' and j.promise.get('state')=='accepted':
                inventory=self.box.states.get(j.next_robot,{}).get('orders',{})
                if inventory.get(j.promise['ticket'])!=j.id:
                    raise ValueError('accepted order missing during restart reconciliation')
            elif j.promise and j.state not in ('QUEUED','DONE','FAILED','CANCELLED'):
                current=self.box.states.get(j.robot,{}).get('current_order')
                if current!=[j.promise['ticket'],j.id]:
                    raise ValueError('active order missing during restart reconciliation')
