"""Independent TCP payload and physical interlock checks, no controller or scheduling imports."""
import base64
import json
import re
import struct
import zlib
from collections import defaultdict


def check(condition, message):
    if not condition:
        raise ValueError(message)


def decode(event, side):
    data = base64.b64decode(event[side], validate=True)
    magic, version, seq, size, op, request, zero, codec, spare = struct.unpack('>BBHIHHHBB', data[:16])
    response = side == 'tx'
    check(magic == 90 and version in (1, 2) and seq == event['seq'] and size == len(data) - 16
          and op == event['reply' if response else 'op'] and request == (event['op'] if response else 0)
          and not zero and not spare and codec in (0, 1, 2), '透传帧头或序号不符')
    body = data[16:]
    if codec:
        body = zlib.decompress(body, 31 if codec == 1 else 15)
    return json.loads(body) if body else {}


def verify_frames(event):
    op = event['op']
    check((op, event['reply'], event['channel']) in ((6900, 16900, 19210), (1900, 11900, 19204))
          and event['received_ns'] <= event['start_ns'] <= event['sent_ns'], '业务通道或发送时间不符')
    request, reply = decode(event, 'rx'), decode(event, 'tx')
    check(isinstance(reply, dict) and type(reply.get('ret_code', 0)) is int
          and type(event['ret_code']) is int and reply.get('ret_code', 0) == event['ret_code'], '业务返回码不符')
    if op == 6900:
        check(request == {'business_order_v1': event['submitted']}, '未提交完整业务内容')
    else:
        check(request == {} and reply.get('business_receipt_v1') == event['receipt']
              and reply.get('other_business_receipts_v1', []) == event.get('others', []), '回证帧不符')
        rows = [event['receipt'], *event.get('others', [])]
        check(len({r['order']['request'] for r in rows}) == len(rows)
              and len({r['task_id'] for r in rows}) == len(rows)
              and sum(r['state']=='waiting' for r in rows) <= 3, '车端等待记录重复或超限')


def prove(job, ticket, events, jobs, batches, accepted, motions, withdrawn, physical):
    key = job['id']
    order = ticket['order']
    req, name, parent = order['request'], order['vehicle'], order['predecessor']
    receipt = ticket['receipt']
    token = receipt['task_id']
    # A confirmed withdrawal retires the original wording. Recheck it
    # against the committed pre-edit snapshot, never the amended target.
    withdrawal = ticket.get('withdrawing', {}) if withdrawn else {}
    original = withdrawal.get('before_spec', job['spec'])
    priority = withdrawal.get('before_priority', job['priority'])
    check(isinstance(token, str) and re.fullmatch('q[0-9a-f]{31}', token)
          and receipt['state'] == 'waiting' and receipt['order'] == order
          and order['job'] == key and order['map_id'] == job['map_id']
          and order['kind'] == job['kind'] and order['priority'] == priority
          and order['pickup'] == original.get('pickup') and order['target'] == original['target']
          and bool(original.get('robot')) == order['pinned']
          and (not order['pinned'] or original['robot'] == name), '业务单与实际提交、原车或回证不符')
    stored = [e for e in events if e['event'] == 'stored' and e['receipt']['state'] == 'waiting']
    check(len(stored) == 1 and stored[0]['receipt'] == receipt, '非唯一车端持久化受理')
    entry = stored[0]
    check(all(e['vehicle'] == name and e['map'] == order['map'] and e['device'] == entry['device']
              for e in events), '车端身份、图版不符')
    writes = [e for e in events if e.get('op') == 6900 and e['submitted'] == order and not e['ret_code']]
    reads = [e for e in events if e.get('op') == 1900 and not e['ret_code'] and e['receipt'] == receipt]
    check(reads and entry['seq'] == receipt['sequence'] and entry['ns'] >= receipt['stored_ns']
          and ticket['intent_ns'] >= job['received_ns'], '缺少独立接单证据')
    if writes:
        write = min(writes, key=lambda e: e['received_ns'])
        check(entry['seq'] == write['seq'] and ticket['intent_ns'] <= write['received_ns']
              <= receipt['stored_ns'] <= entry['ns'] <= write['start_ns'], '实收与落盘先后不符')
    else:
        check(entry.get('rx') and decode(dict(entry, op=6900), 'rx') == {'business_order_v1': order},
              '缺少原始业务写入报文')
    responses = [r for r in reads if r['seq'] == ticket['reply_sequence']
                 and entry['ns'] <= r['received_ns'] <= r['start_ns'] <= ticket['received_ns']]
    check(len(responses) == 1, '找不到与服务器实收匹配的车端 11900')
    answer = responses[0]
    anchor = order['anchor']
    if parent is None:
        check(order['pinned'] and order['condition'] == 'charge' and anchor is None and not entry['pending']
              and not entry['charging'] and not entry['attached'] and entry['station'] == order['origin']
              and entry['soc'] < order['soc'], '未有可用桩时并非指定原车低电停车')
        parent = ticket.get('charging_parent')
        anchor = ticket.get('charge_anchor')
    head = jobs[parent] if parent else {}
    check(token not in entry['pending'], '接单时已夹带运动')
    if ticket.get('queued_after'):
        earlier = [t for t in [head.get('onboard'), *head.get('prior_onboard', [])]
                   if t and t['order']['request'] == ticket['queued_after']]
        check(len(earlier) == 1 and earlier[0]['receipt']['task_id'] == anchor
              and earlier[0]['received_ns'] == ticket['prior_observed_ns'] <= ticket['intent_ns']
              and earlier[0]['order']['target'] == order['origin'] and earlier[0]['order']['vehicle'] == name
              and token in entry['waiting'] and anchor in entry['waiting']
              and len(entry['waiting']) == len(set(entry['waiting'])) <= 3,
              '后单缺少同车前单的真实在队受理号')
    if parent and ticket.get('predecessor_grant'):
        prior = next((batch for batch in batches[parent] if batch['grant'] == ticket['predecessor_grant']
                      and batch['vehicle'] == name and anchor == batch['ids'][0]), None)
        check(prior and prior['accepted_map'] == order['map'] and prior.get('ack')
              and prior['ack_start_ns'] <= ticket.get('parent_wire_ns', ticket['prior_observed_ns']),
              '前序指令未经确认')
        if order['predecessor'] is None:
            check(ticket['received_ns'] <= prior['enter'], '候桩单并未早于实际补能')
        else:
            check(ticket['prior_observed_ns'] <= ticket['intent_ns'], '前序受理时间不符')
    else:
        check(not ticket.get('grant'), '尚无经核实的前序许可即放行')
    condition = order['condition']
    check(condition in ('charge', 'previous_charge', 'previous', 'delivery') and .2 <= order['soc'] <= 1, '等待条件不符')
    if condition == 'previous_charge':
        check(order['pinned'] and order['soc'] <= .90 and head.get('kind') in ('move', 'return', 'transport')
              and head.get('map_id') == order['map_id'] and parent and anchor
              and not entry['charging'] and not entry['attached'] and ticket.get('predecessor_grant'),
              '未核实指定忙车的前单或补能条件')
    elif condition == 'charge':
        check(order['pinned'] and (not head or head['kind'] == 'charge'), '自动选择了需要先充电的车')
    else:
        check(entry['soc'] >= order['soc'] and ticket['level'] >= ticket['required']
              and ticket['required'] >= order['soc'], '车辆电量不足时接单')
    if withdrawn:
        returned = dict(receipt, state='withdrawn')
        check(token not in accepted and not motions.get(token) and not ticket.get('grant')
              and all(b['commit_ns'] >= ticket['withdrawn_ns'] for b in batches[key])
              and sum(e['event'] == 'stored' and e['receipt'] == returned for e in events) == 1
              and any(e.get('reply') == 11900 and e['receipt'] == returned and not e['ret_code']
                      and e['start_ns'] <= ticket['withdrawn_ns'] for e in events), '撤回未回证或仍然发车')
    elif ticket.get('grant'):
        first = batches[key][0]
        accepted_first = accepted[token]
        check(first['ids'][0] == token and first['vehicle'] == name and first['grant'] == ticket['grant']
              and not first['before'] and first['leg'] == 0
              and accepted_first['business'] == dict(receipt, state='released')
              and accepted_first['source'] == order['origin'] and accepted_first['target'] == order['first_goal']
              and accepted_first['map'] == order['map'] and accepted_first['positions'][0] == 2
              and ticket['received_ns'] <= ticket['bound_ns'] <= first['commit_ns']
              <= first['before_send'] <= first['enter'], '业务回证、实际许可及授权首段未绑定')
        check(head['state'] == 'succeeded' and head['vehicle'] == name and head['grant'] == prior['grant']
              and head['complete_ns'] == ticket['completed_prior_ns'] <= ticket['bound_ns']
              and motions[head['segments'][-1]['task_id']]['completed'] <= head['complete_ns']
              and any(first['commit_ns'] <= e['received_ns'] <= e['start_ns'] <= first['before_send']
                      for e in reads), '前单未实完或发车前未再次核对本车队列')
        if condition == 'previous_charge':
            support = ticket.get('charging_parent')
            check(support in jobs and support not in (parent, key), '未找到忙车独立的插充任务')
            charge = jobs[support]
            first_charge = batches[support][0]
            check(charge['state'] == 'succeeded' and charge['kind'] == 'charge' and charge.get('energy')
                  and charge['vehicle'] == first_charge['vehicle'] == name
                  and charge['map_id'] == order['map_id'] and first_charge['accepted_map'] == order['map']
                  and charge['grant'] == ticket['charge_grant'] == first_charge['grant'] != head['grant']
                  and first_charge['ids'][0] == ticket['charge_anchor'] != anchor and first_charge.get('ack')
                  and charge['start'] == head['goals'][-1] and charge['goals'][-1] == order['origin']
                  and ticket['received_ns'] <= head['complete_ns'] <= charge['received_ns']
                  <= first_charge['enter'] <= first_charge['ack_start_ns'] <= ticket['charge_observed_ns']
                  <= motions[charge['segments'][-1]['task_id']]['completed']
                  <= charge['complete_ns'] == ticket['completed_charge_ns'] <= ticket['bound_ns'],
                  '前单与补能任务的顺序、车辆、许可、回证或终态不符')
            head, prior = charge, first_charge
        if head['kind'] == 'charge':
            power = [e for e in physical[name] if e['event'] in ('rpc-6005', 'undocked')
                     and prior['enter'] <= e['ns'] <= head['complete_ns']]
            check(len(power) == 3 and [e['event'] for e in power] == ['rpc-6005', 'rpc-6005', 'undocked'],
                  '缺少本次独立供电、停供或离桩记录')
            on, off, leaving = power
            check(on['charging'] and not off['charging'] and not leaving['charging']
                  and on['contact'] and off['contact'] and not leaving['contact']
                  and on['station'] == off['station'] == head['spec']['target']
                  and on['soc'] < off['soc'] and off['soc'] >= .90 and head['charged_soc'] >= .90
                  and on['ns'] <= head['power_rise_ns'] < off['ns'] <= head['power_off_ns']
                  <= leaving['ns'] <= head['charge_exit_ns'] <= head['complete_ns']
                  and leaving['task_id'] in {m['task_id'] for m in head['segments']},
                  '未经补能、停供、离桩及回位即放行')
        if condition == 'delivery':
            custody = head['custody']
            moved = [r for r in physical[name] if r['station'] == order['pickup']
                     and r['event'] in ('loaded', 'unloaded')
                     and prior['enter'] <= r['ns'] <= job.get('complete_ns', 2**63)]
            check(moved and moved[0]['event'] == 'unloaded' and moved[0]['ns'] <= custody['cleared_ns']
                  and moved[0]['task_id'] in {t for b in batches[parent] for t in b['ids']}
                  and (job['state'] != 'succeeded' or len(moved) >= 2 and moved[1]['event'] == 'loaded'
                       and moved[1]['cargo'] == order['tag'] and moved[1]['task_id'] in first['ids']
                       and moved[1]['ns'] >= first['enter']), '独立取卸动作未证实同托接续')
            check(head['successor'] == key and custody['cleared_ns'] <= head['complete_ns']
                  and custody['holder'] == order['pickup'] and custody['cleared'] == order['origin']
                  and job['from_clearance']['grant'] == head['grant']
                  and custody['tag'] == order['tag'] == job['stock_moves'][0][2]
                  and accepted_first['moves'][-1].get('operation') == 'ForkLoad', '未确认同托、清场与交接')
    else:
        check(not batches[key] and not motions.get(token) and token not in accepted
              and job['state'] == 'queued', '等待时发出了运动任务或无回证终结')
    return dict(kind='11900', vehicle=name, ids=[token], enter=entry['ns'], request=req,
                ack=answer['sent_ns'], ack_start_ns=answer['start_ns'], reply_ns=ticket['received_ns'],
                issued=ticket.get('output_ns'), condition=condition, sequence=entry['seq'],
                confirmed_seq=answer['seq'], original=parent, withdrawn=withdrawn,
                prior_complete_ns=ticket.get('completed_prior_ns'), bound_ns=ticket.get('bound_ns'))


def business_receipts(records, jobs, batches, accepted, motions, physical, errors):
    groups, results, tokens = defaultdict(list), {}, set()
    for e in records:
        try:
            if e['event'] == 'wire':
                verify_frames(e)
            order = e.get('submitted') or (e.get('receipt') or {}).get('order')
            if order and not e.get('ret_code'):
                groups[order['request']].append(e)
                if e.get('reply') == 11900:
                    for receipt in e.get('others', []):
                        groups[receipt['order']['request']].append(dict(e, receipt=receipt))
        except (KeyError, ValueError, TypeError, struct.error, zlib.error) as exc:
            errors.append([e.get('vehicle'), '车端收单原始证据错误', str(exc)])
    # The vehicle can receive a higher-priority job from a later CSV
    # row first. Reconstruct the dependency order from its receipt chain.
    def rank(item):
        job = item[1]
        rows = list(job.get('prior_onboard', []))
        if job.get('onboard'):
            rows.append(job['onboard'])
        return min((t.get('chain_index', 0) for t in rows), default=0)
    for key, job in sorted(jobs.items(), key=rank):
        tickets = list(job.get('prior_onboard', []))
        if job.get('onboard'):
            tickets.append(job['onboard'])
        for ticket in tickets:
            try:
                proof = prove(job, ticket, groups.pop(ticket['order']['request'], []),
                              jobs, batches, accepted, motions, ticket is not job.get('onboard'), physical)
                if ticket.get('queued_after'):
                    check(ticket['order']['anchor'] in tokens, '前单接单证据链不完整')
                check(proof['ids'][0] not in tokens, '业务首段号重复')
                tokens.add(proof['ids'][0])
                results.setdefault(key, proof)
            except (KeyError, TypeError, ValueError, IndexError, struct.error, zlib.error) as exc:
                errors.append([key, '接单和执行未闭环', str(exc)])
    for req in groups:
        errors.append([req, '未关联的车端订单'])
    for token, event in accepted.items():
        if (event.get('business') or token.startswith('q')) and token not in tokens:
            errors.append([token, '未经持久化受理即发车'])
    return results
