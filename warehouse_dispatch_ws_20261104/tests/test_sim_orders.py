from pathlib import Path
import sys
import tempfile
import unittest

WS=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(WS/'tools'),str(WS/'src/warehouse_sim'),str(WS.parent/'console'),str(WS.parent)]
from shared_fleet_acceptance import console
from sim.lightweight import LightweightFleet


class SimOrderTests(unittest.TestCase):
    def test_persisted_order_survives_restart_and_withdrawal_never_starts_motion(self):
        with tempfile.TemporaryDirectory() as td, console(10,Path(td),restart=True) as server:
            def send(request):
                app=server.fleet
                code,result=app.command(dict(session=app.session,connection=app.connection_id,request=request))
                self.assertEqual(code,200,result)
                return result
            send(dict(operation='set_rolling_admission',enabled=True))
            request=dict(id='future',type='move',goal='DROP_1')
            reply=send(request)
            self.assertEqual(reply['assignments']['future']['commitment'],'accepted')
            app=server.fleet
            job=app.execution.fleet.jobs['future']
            self.assertEqual(job.promise['state'],'accepted')
            command=job.promise['command'].copy()
            self.assertEqual(app.execution.orders.box.states[command['robot']]['orders'],{job.promise['ticket']:'future'})
            self.assertFalse(app.execution.active)
            send(request)
            self.assertEqual(app.execution.orders.box.db.execute('SELECT count(*) FROM commands').fetchone()[0],1)
            app.close()
            server.fleet=LightweightFleet(server.dispatch,Path(td),10,background=False,resume_db=app.resume_db)
            send(dict(operation='cancel',id='future'))
            engine=server.fleet.execution
            self.assertEqual(engine.fleet.jobs['future'].state,'CANCELLED')
            self.assertIn(command['ticket'],engine.orders.box.states[command['robot']]['withdrawn_orders'])
            self.assertFalse(engine.active)
            with self.assertRaises(ValueError):
                engine.orders.box.receive(dict(command,command_id='late'),command['robot'],engine.vehicle_epoch,engine.service.map_name)

    def test_replay_prepared_order_across_receiver_and_owner_crash_boundaries(self):
        for already_received in (False, True):
            with self.subTest(already_received=already_received), tempfile.TemporaryDirectory() as td, console(10,Path(td),restart=True) as server:
                app = server.fleet
                engine = app.execution
                def interrupt(commands):
                    if already_received:
                        for cmd in commands:
                            engine.orders.box.receive(cmd,cmd['robot'],engine.vehicle_epoch,engine.service.map_name)
                engine.orders.deliver = interrupt
                req=dict(id='replayed',type='move',goal='DROP_1')
                code, result=app.command(dict(session=app.session,connection=app.connection_id,request=req))
                self.assertEqual(code,200,result)
                self.assertEqual(engine.fleet.jobs['replayed'].promise['state'],'committed')
                # Drop both connections at the prepared transaction, without a clean close checkpoint.
                engine.orders.box.db.close()
                engine.service.close()
                server.fleet=LightweightFleet(server.dispatch,Path(td),10,background=False,resume_db=app.resume_db)
                engine=server.fleet.execution
                engine.orders.refresh()
                job=engine.fleet.jobs['replayed']
                self.assertEqual(job.promise['state'],'accepted')
                self.assertEqual(engine.orders.box.db.execute('SELECT COUNT(*) FROM commands').fetchone()[0],1)
                self.assertFalse(engine.active)
                for _ in range(25):
                    server.fleet.step()
                    if job.state=='DONE':
                        break
                self.assertEqual(job.state,'DONE')
                engine.orders.settle()
                self.assertIsNone(engine.orders.box.states[job.robot]['current_order'])

    def test_active_checkpoint_rejects_missing_vehicle_ticket(self):
        with tempfile.TemporaryDirectory() as td, console(10,Path(td),restart=True) as server:
            app=server.fleet
            engine=app.execution
            code,result=app.command(dict(session=app.session,connection=app.connection_id,
                                         request=dict(id='active-proof',type='move',goal='DROP_1')))
            self.assertEqual(code,200,result)
            app.step()
            job=engine.fleet.jobs['active-proof']
            self.assertEqual(job.state,'EXECUTING')
            box=engine.orders.box
            vehicle=box.states[job.robot]
            active=vehicle.pop('current_order')
            try:
                with self.assertRaisesRegex(ValueError,'active order missing'):
                    engine.orders.check_restored(box.identity)
            finally:
                vehicle['current_order']=active
            engine.orders.check_restored(box.identity)

    def test_foreign_epoch_and_map_cannot_book(self):
        with tempfile.TemporaryDirectory() as td, console(10,Path(td)) as server:
            app=server.fleet
            engine=app.execution
            cmd=dict(command_id='wrong',op='book_order',job='unknown',ticket='x',kind='move',stops=['DROP_1'],
                     robot='SIM-002',boot='old',map_name=engine.service.map_name,map_version='old')
            with self.assertRaises(ValueError):
                engine.orders.box.receive(cmd,'SIM-002',engine.vehicle_epoch,engine.service.map_name)
            self.assertFalse(engine.orders.box.states)
