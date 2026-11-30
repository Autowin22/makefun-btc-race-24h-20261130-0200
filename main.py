import os
import sys
import math

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

closes = []
lots = []
cycles = []
prev_pos_qty = 0
pending_order = None
last_trade_seq = -999_999
scheduled_rebuy_seq = None


def calc_avg_cost(lots_list):
    tot_q = sum(l['qty'] for l in lots_list)
    if tot_q == 0:
        return 0.0
    tot_c = sum(l['qty'] * l['cost'] for l in lots_list)
    return float(tot_c) / tot_q


def on_batch(state, batch):
    global closes, lots, cycles, prev_pos_qty, pending_order, last_trade_seq, scheduled_rebuy_seq

    # 0. Append close
    seq = state.seq
    close = state.close("CBBTC")
    if close is not None:
        closes.append(close)

    # 1. Process position delta from previous order
    pos = state.positions.get("CBBTC")
    curr_pos_qty = pos.qty if pos else 0
    delta = curr_pos_qty - prev_pos_qty

    if pending_order is not None:
        if delta > 0:
            lot = {
                'qty': delta,
                'cost': pending_order['cost'],
                'bar_index': pending_order['seq'],
                'cycle': None
            }
            lots.append(lot)
            last_trade_seq = seq
            ptype = pending_order['type']
            if ptype == 'roll_rebuy':
                cycle = {
                    'lots': [lot],
                    'phase': 'hold',
                    'avg_cost': float(lot['cost']),
                    'start_seq': pending_order['seq']
                }
                lot['cycle'] = cycle
                cycles.append(cycle)
            elif ptype == 'cycle_buy':
                cycle = pending_order['cycle']
                lot['cycle'] = cycle
                cycle['lots'].append(lot)
                if len(cycle['lots']) == 4:
                    cycle['phase'] = 'hold'
                    cycle['avg_cost'] = calc_avg_cost(cycle['lots'])
        elif delta < 0:
            ptype = pending_order['type']
            if ptype == 'roll_sell':
                lot = pending_order['lot']
                if lot in lots:
                    lots.remove(lot)
                cycle = lot.get('cycle')
                if cycle is not None and cycle in cycles:
                    if lot in cycle['lots']:
                        cycle['lots'].remove(lot)
                    if cycle['phase'] != 'buy' and len(cycle['lots']) == 0:
                        if cycle in cycles:
                            cycles.remove(cycle)
            elif ptype == 'cycle_sell':
                sell_lots = pending_order['lots']
                for lot in sell_lots:
                    if lot in lots:
                        lots.remove(lot)
                    cycle_obj = lot.get('cycle')
                    if cycle_obj is not None and cycle_obj in cycles:
                        if lot in cycle_obj['lots']:
                            cycle_obj['lots'].remove(lot)
                cycle = pending_order['cycle']
                phase = pending_order['phase']
                if phase == 'sell_half':
                    cycle['phase'] = 'hold2'
                elif phase == 'sell_all':
                    if cycle in cycles:
                        cycles.remove(cycle)
                if cycle in cycles and len(cycle['lots']) == 0 and cycle['phase'] != 'buy':
                    cycles.remove(cycle)
            last_trade_seq = seq
        elif delta == 0:
            print(f"WARNING: order {pending_order['type']} at seq {pending_order['seq']} rejected (delta == 0)", file=sys.stderr)

    prev_pos_qty = curr_pos_qty
    pending_order = None

    # 2. Warmup & close check
    if seq < 30 or state.warming_up or close is None:
        return []

    cash = state.cash

    # 3. Phase updates for cycles in 'hold'/'hold2'
    for cycle in cycles:
        if cycle['phase'] in ('hold', 'hold2'):
            avg_cost = cycle['avg_cost']
            start_seq = cycle['start_seq']
            chg = (close / avg_cost - 1.0) * 10000.0
            if cycle['phase'] == 'hold':
                if chg >= 55.0:
                    cycle['phase'] = 'sell_half'
                elif chg <= -60.0 or (seq - start_seq) >= 240:
                    cycle['phase'] = 'sell_all'
            elif cycle['phase'] == 'hold2':
                if chg >= 100.0 or chg <= -60.0 or (seq - start_seq) >= 240:
                    cycle['phase'] = 'sell_all'

    # 4. Scheduled roll rebuy (BEFORE cycle buys)
    if scheduled_rebuy_seq is not None and seq >= scheduled_rebuy_seq:
        if cash >= 105_000_000:
            order = {"side": "buy", "symbol": "CBBTC", "notional_quote_units": 105_000_000, "max_slippage_bps": 100}
            pending_order = {'type': 'roll_rebuy', 'cost': close, 'seq': seq}
            scheduled_rebuy_seq = None
            return [order]
        else:
            scheduled_rebuy_seq = None

    # 5. Cycle buys
    for cycle in cycles:
        if cycle['phase'] == 'buy' and len(cycle['lots']) < 4:
            if cash < 105_000_000:
                if len(cycle['lots']) > 0:
                    cycle['phase'] = 'hold'
                    cycle['avg_cost'] = calc_avg_cost(cycle['lots'])
                    cycle['start_seq'] = seq
                else:
                    if cycle in cycles:
                        cycles.remove(cycle)
                continue
            else:
                order = {"side": "buy", "symbol": "CBBTC", "notional_quote_units": 105_000_000, "max_slippage_bps": 100}
                pending_order = {'type': 'cycle_buy', 'cost': close, 'seq': seq, 'cycle': cycle}
                return [order]

    # 6. Cycle sells
    for cycle in cycles:
        if cycle['phase'] in ('sell_half', 'sell_all') and len(cycle['lots']) > 0:
            sorted_lots = sorted(cycle['lots'], key=lambda l: l['bar_index'])
            n = len(sorted_lots)
            if cycle['phase'] == 'sell_half':
                num_to_sell = (n + 1) // 2
                sell_lots = sorted_lots[:num_to_sell]
            else:
                sell_lots = sorted_lots

            sell_qty = sum(l['qty'] for l in sell_lots)
            if state.value("CBBTC", sell_qty) < 100_000_000:
                continue

            order = {"side": "sell", "symbol": "CBBTC", "qty": sell_qty, "max_slippage_bps": 100}
            pending_order = {
                'type': 'cycle_sell',
                'cost': close,
                'seq': seq,
                'cycle': cycle,
                'phase': cycle['phase'],
                'lots': sell_lots
            }
            return [order]

    # 7. New cycle (SIGNAL-BAR ENTRY)
    open_cycles_count = sum(1 for c in cycles if c['phase'] in ('buy', 'hold', 'hold2'))
    if open_cycles_count < 3 and cash >= 105_000_000 and len(closes) >= 31:
        r5 = math.log(close / closes[-6]) * 10000.0
        r30 = math.log(close / closes[-31]) * 10000.0
        if r5 <= -18.0 and not (r30 < -40.0):
            new_cycle = {'lots': [], 'phase': 'buy', 'avg_cost': 0.0, 'start_seq': seq}
            cycles.append(new_cycle)
            order = {"side": "buy", "symbol": "CBBTC", "notional_quote_units": 105_000_000, "max_slippage_bps": 100}
            pending_order = {'type': 'cycle_buy', 'cost': close, 'seq': seq, 'cycle': new_cycle}
            return [order]

    # 8. Roll sell
    if scheduled_rebuy_seq is None and len(lots) >= 2:
        rg = 15 if (seq - last_trade_seq) > 120 else 40
        if (seq - last_trade_seq) >= rg:
            eligible_lot = None
            for lot in sorted(lots, key=lambda l: l['bar_index']):
                if state.value("CBBTC", lot['qty']) >= 100_000_000:
                    eligible_lot = lot
                    break
            if eligible_lot is not None:
                order = {"side": "sell", "symbol": "CBBTC", "qty": eligible_lot['qty'], "max_slippage_bps": 100}
                scheduled_rebuy_seq = seq + 3
                pending_order = {
                    'type': 'roll_sell',
                    'cost': close,
                    'seq': seq,
                    'lot': eligible_lot,
                    'cycle': eligible_lot.get('cycle')
                }
                return [order]

    # 9. Otherwise return []
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
