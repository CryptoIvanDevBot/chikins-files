from collections import defaultdict
from datetime import datetime
from threading import Event, Thread

from web3 import Web3
from web3.exceptions import Web3RPCError
from game import FLED, TRANSFER, ZERO
from settings import FIRST_EXIT_BLOCK, GAME
from storage import checkpoint, rewind


def wake_on_heads(url, wake):
    """WS только будит основной цикл. Курсор и факты проверяются через HTTP."""
    import json
    from websockets.sync.client import connect

    def listen():
        while True:
            try:
                with connect(url, open_timeout=8) as ws:
                    ws.send(json.dumps(dict(jsonrpc="2.0", id=1, method="eth_subscribe", params=["newHeads"])))
                    reply = json.loads(ws.recv(timeout=10))
                    if not reply.get("result"):
                        raise ValueError("RPC rejected eth_subscribe")
                    for msg in ws:
                        if json.loads(msg).get("method") == "eth_subscription":
                            wake.set()
            except Exception:
                Event().wait(5)

    Thread(target=listen, name="newHeads", daemon=True).start()


def first_at(w3, end, timestamp):
    low, high = min(FIRST_EXIT_BLOCK, end), end + 1
    while low < high:
        mid = (low + high) // 2
        if w3.eth.get_block(mid).timestamp < timestamp:
            low = mid + 1
        else:
            high = mid
    return low


def decode_exits(w3, records):
    owners = {}
    events = []
    for log in sorted(records, key=lambda x: (x.blockNumber, x.logIndex)):
        tx = Web3.to_hex(log.transactionHash)
        if tx not in owners:
            receipt = w3.eth.get_transaction_receipt(tx)
            if receipt.blockHash != log.blockHash:
                raise RuntimeError("Сменился блок квитанции")
            burned = {}
            for entry in receipt.logs:
                t = entry.topics
                if (entry.address == GAME and len(t) == 4 and Web3.to_hex(t[0]) == TRANSFER
                        and bytes(t[2]) == ZERO):
                    burned[int.from_bytes(t[3], "big")] = Web3.to_checksum_address(bytes(t[1])[-20:])
            owners[tx] = burned
        _, tok, order, dst = log.topics
        token = int.from_bytes(tok, "big")
        data = bytes(log.data)
        if len(data) != 96 or token not in owners[tx]:
            raise RuntimeError("FledTheCoop не совпал с событием сжигания ERC-721")
        events.append((int.from_bytes(order, "big"), token, owners[tx][token],
                       Web3.to_checksum_address(bytes(dst)[-20:]), int.from_bytes(data[32:64], "big"),
                       log.blockNumber, tx, Web3.to_hex(data[64:])))
    return events


def sync(w3, game, db, cfg, check_history=False):
    head = w3.eth.get_block("latest")
    cp = checkpoint(db)
    if cp and head.number < cp["height"]:
        raise RuntimeError("RPC отстаёт от сохранённой высоты")
    while cp:
        if Web3.to_hex(w3.eth.get_block(cp["height"]).hash) == cp["hash"]:
            break
        rewind(db, cp["height"] - 1)
        cp = checkpoint(db)
    # При старте в середине окна учесть чужого лидера с начала окна.
    since = head.timestamp - max(cfg.history, 900)
    if cfg.start <= head.timestamp < cfg.stop:
        since = min(since, cfg.start)
    if check_history and cp:
        first_saved = db.execute("SELECT min(height) FROM checkpoints").fetchone()[0]
        if first_saved >= FIRST_EXIT_BLOCK and w3.eth.get_block(first_saved).timestamp >= since:
            # TOML мог измениться между запусками; расширить историю, сохранить попытки.
            with db:
                db.execute("DELETE FROM checkpoints")
                db.execute("DELETE FROM exits")
            cp = None
    if cp is None:
        first = first_at(w3, head.number, since)
        anchor = w3.eth.get_block(max(0, first - 1))
        count = game.functions.exitCount().call(block_identifier=anchor.number)
        with db:
            db.execute("INSERT INTO checkpoints VALUES(?,?,?)",
                       (anchor.number, Web3.to_hex(anchor.hash), count))
        cp = checkpoint(db)
    height, old_count = cp["height"], cp["exits"]
    size = cfg.page
    while height < head.number:
        end = min(height + size, head.number)
        block = head if end == head.number else w3.eth.get_block(end)
        try:
            records = w3.eth.get_logs(dict(address=GAME, topics=[FLED], fromBlock=height+1, toBlock=end))
        except Web3RPCError as exc:
            if end == height + 1 or not any(k in str(exc).lower() for k in ("range", "limit", "too many", "size")):
                raise
            size = max(1, (end - height) // 2)
            continue
        events = decode_exits(w3, records)
        count = game.functions.exitCount().call(block_identifier=end)
        if [e[0] for e in events] != list(range(old_count + 1, count + 1)):
            raise RuntimeError("RPC вернул неполные события, повторяем чтение")
        if w3.eth.get_block(end).hash != block.hash or Web3.to_hex(w3.eth.get_block(height).hash) != cp["hash"]:
            raise RuntimeError("Изменилась цепочка во время чтения")
        with db:
            db.executemany("INSERT INTO exits VALUES(?,?,?,?,?,?,?,?)", events)
            db.execute("INSERT INTO checkpoints VALUES(?,?,?)", (end, Web3.to_hex(block.hash), count))
        groups = defaultdict(list)
        for event in events:
            groups[event[6]].append(event)
        for tx, group in groups.items():
            tokens = [e[1] for e in group]
            owners = ", ".join(sorted({e[2] for e in group}))
            ts = datetime.fromtimestamp(group[-1][4]).astimezone().isoformat(timespec="seconds")
            print(f"{ts} | владелец {owners} | яйца {tokens} | номера {group[0][0]}…{group[-1][0]} | {tx}", flush=True)
        height, old_count, cp = end, count, checkpoint(db)
    return head
