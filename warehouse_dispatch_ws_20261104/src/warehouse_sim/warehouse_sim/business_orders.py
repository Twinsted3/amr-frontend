"""Business tickets are durable work orders, separate from movement authority."""
import json
import sqlite3
import uuid


def order_command(job, robot, boot, version, operation, stops):
    identity = uuid.uuid4().hex
    return dict(op=operation, command_id=identity, task_id=identity, job=job.id, robot=robot,
                boot=boot, map_version=version, ticket=job.promise['ticket'], kind=job.kind, stops=list(stops))


def inventory_after(state, command):
    """Validate one order against the vehicle's own inventory before recording a receipt."""
    ticket, job = command['ticket'], command['job']
    if not all(isinstance(value, str) and value for value in (ticket, job)):
        raise ValueError('invalid business order identity')
    orders = dict(state.get('orders', {}))
    retired = set(state.get('withdrawn_orders', ()))
    if command['op'] == 'book_order':
        if (ticket in retired or orders.get(ticket, job) != job or
                any(t != ticket and other == job for t, other in orders.items()) or
                len(orders) >= 5 and ticket not in orders or
                not command.get('stops') or command['kind'] not in ('move','standby','transport')):
            raise ValueError('conflicting, obsolete or invalid future business order')
        orders[ticket] = job
    elif command['op'] == 'withdraw_order':
        if state.get('current_order') == [ticket, job] or orders.get(ticket, job) != job:
            raise ValueError('cannot withdraw an activated or foreign order')
        orders.pop(ticket, None)
        retired.add(ticket)
    else:
        raise ValueError('unsupported order operation')
    return dict(orders=orders, withdrawn_orders=sorted(retired), order_receipt=command['command_id'])


class SimOrderInbox:
    """One local database, addressed vehicle inventories, independent from the dispatch journal."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS inventory(robot TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS identity(value TEXT PRIMARY KEY);
        """)
        row = self.db.execute('SELECT value FROM identity').fetchone()
        self.identity = row[0] if row else uuid.uuid4().hex
        if not row:
            with self.db:
                self.db.execute('INSERT INTO identity VALUES(?)',(self.identity,))
        self.states = {n:json.loads(body) for n,body in self.db.execute('SELECT robot,body FROM inventory')}

    def persist(self, name, state):
        self.db.execute('INSERT INTO inventory VALUES(?,?) ON CONFLICT(robot) DO UPDATE SET body=excluded.body',
                        (name,json.dumps(state,separators=(',',':'))))

    def receive(self, cmd, robot, epoch, map_name):
        if (cmd['robot'],cmd['boot'],cmd['map_name'],cmd['map_version']) != (robot,epoch,map_name,map_name):
            raise ValueError('stale or foreign simulated order')
        key=cmd['command_id']
        row=self.db.execute('SELECT body FROM commands WHERE id=?',(key,)).fetchone()
        if row:
            if json.loads(row[0])!=cmd:
                raise ValueError('changed order command')
            return
        state=dict(self.states.get(robot,{}))
        state.update(inventory_after(state,cmd))
        with self.db:
            self.db.execute('INSERT INTO commands VALUES(?,?)',(key,json.dumps(cmd,separators=(',',':'))))
            self.persist(robot,state)
        self.states[robot]=state

    def activate(self, robot, ticket, job):
        state=dict(self.states.get(robot,{}))
        if state.get('current_order')==[ticket,job]:
            return
        if state.get('current_order') or state.get('orders',{}).get(ticket)!=job:
            raise ValueError('missing ticket or previous order still active')
        orders=dict(state['orders'])
        del orders[ticket]
        state.update(orders=orders,current_order=[ticket,job])
        with self.db:
            self.persist(robot,state)
        self.states[robot]=state

    def retire(self, robot):
        state=dict(self.states[robot],current_order=None)
        with self.db:
            self.persist(robot,state)
        self.states[robot]=state
