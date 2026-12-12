"""Public Abstract RPC telemetry. No signing or transaction submission."""
import asyncio
import json
import os
import time
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values
from eth_abi import decode
from web3 import Web3
from web3.exceptions import TransactionNotFound
from websockets.asyncio.client import connect

from game import FLED
from settings import CHAIN, GAME

METHODS = {
    Web3.to_hex(Web3.keccak(text=sig)[:4]): (sig.split("(")[0], types)
    for sig, types in [
        ("fleeTheCoop(uint256,address)", ["uint256", "address"]),
        ("fleeTheCoopBatch(uint256[],address)", ["uint256[]", "address"]),
    ]
}
WORKERS = 4
HISTORY = 20000


def output(msg):
    print(datetime.now().astimezone().isoformat(timespec="milliseconds"), msg, flush=True)


def decode_call(tx):
    if (tx.get("to") or "").lower() != GAME.lower():
        return None
    data = Web3.to_hex(tx["input"]) if not isinstance(tx["input"], str) else tx["input"].lower()
    method = METHODS.get(data[:10])
    if not method:
        return None
    name, types = method
    try:
        ids, recipient = decode(types, bytes.fromhex(data[10:]))
    except Exception:
        return None
    return name, [ids] if isinstance(ids, int) else list(ids), recipient


def remember(cache, key, value):
    if key not in cache:
        cache[key] = value
        if len(cache) > HISTORY:
            cache.popitem(last=False)


async def session(url, http):
    async with connect(url, open_timeout=10, max_queue=256) as ws:
        async def send(i, method, params):
            await ws.send(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)))

        await send(1, "eth_chainId", [])
        reply = json.loads(await asyncio.wait_for(ws.recv(), 12))
        if int(reply.get("result") or "0x0", 16) != CHAIN:
            raise ValueError("ABS_WS не подтвердил Abstract Mainnet (2741)")

        requests = {2: ("head", ["newHeads"]), 3: ("log", ["logs", {"address": GAME, "topics": [FLED]}]),
                    4: ("pending", ["newPendingTransactions", True])}
        for i, (_, params) in requests.items():
            await send(i, "eth_subscribe", params)
        subs, seen, known, heads = {}, OrderedDict(), OrderedDict(), OrderedDict()
        stats = Counter()
        queue = asyncio.Queue(512)

        def inspect(h, tx, now):
            call = decode_call(tx)
            if call and tx.get("blockNumber") is None and h not in known:
                remember(known, h, now)
                name, ids, dst = call
                output(f"PENDING {name} яйца={ids} получатель={dst} tx={h}")
                stats["recognized"] += 1

        async def lookup():
            while True:
                h = await queue.get()
                try:
                    for delay in (0, 0.15, 0.5):
                        if delay:
                            await asyncio.sleep(delay)
                        try:
                            tx = await asyncio.to_thread(http.eth.get_transaction, h)
                        except TransactionNotFound:
                            continue
                        inspect(h, tx, time.monotonic())
                        break
                    else:
                        stats["not_found"] += 1
                except Exception:
                    stats["lookup_error"] += 1
                finally:
                    queue.task_done()

        async def report():
            while True:
                await asyncio.sleep(15)
                output(f"Статистика соединения: pending={stats['pending']} heads={stats['head']} "
                       f"распознано={stats['recognized']} сжиганий NFT={stats['log']} "
                       f"очередь={queue.qsize()} пропущено lookup={stats['drop']} "
                       f"нет tx={stats['not_found']} ошибки lookup={stats['lookup_error']}")

        workers = [asyncio.create_task(lookup()) for _ in range(WORKERS)] + [asyncio.create_task(report())]
        try:
            async for raw in ws:
                now = time.monotonic()
                msg = json.loads(raw)
                if "id" in msg:
                    i = msg["id"]
                    label = requests[i][0]
                    if "error" in msg:
                        if i == 4:
                            requests[5] = ("pending", ["newPendingTransactions"])
                            await send(5, "eth_subscribe", requests[5][1])
                            continue
                        output(f"Подписка {label} отклонена RPC (код {msg['error'].get('code')})")
                        if label != "pending":
                            raise ValueError("Для сравнения нужны подписки logs и newHeads")
                    else:
                        subs[msg["result"]] = label
                        output(f"Подписка {label} принята")
                    continue
                params = msg.get("params", {})
                label = subs.get(params.get("subscription"))
                item = params.get("result")
                if not label or item is None:
                    continue
                if label == "pending":
                    stats[label] += 1
                    h = (item if isinstance(item, str) else item["hash"]).lower()
                    if h in seen:
                        continue
                    remember(seen, h, now)
                    if isinstance(item, dict):
                        inspect(h, item, now)
                    elif not queue.full():
                        queue.put_nowait(h)
                    else:
                        stats["drop"] += 1
                elif label == "head":
                    stats[label] += 1
                    remember(heads, item["hash"].lower(), now)
                elif item.get("removed"):
                    output(f"REORG отменён лог {item['transactionHash']}:{item['logIndex']}")
                else:
                    stats[label] += 1
                    h = item["transactionHash"].lower()
                    boundary = min(now, heads.get(item["blockHash"].lower(), now))
                    def lead(cache):
                        return f"{(boundary-cache[h])*1000:+.0f} мс" if h in cache else "нет наблюдения"
                    output(f"MINED блок={int(item['blockNumber'],16)} яйцо={int(item['topics'][1],16)} "
                           f"номер={int(item['topics'][2],16)} tx={h} | опережение хеша: {lead(seen)} "
                           f"| опережение распознанного вызова: {lead(known)}")
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


async def main():
    env = {**os.environ, **dotenv_values(Path(__file__).with_name(".env"), encoding="utf-8-sig")}
    ws = env.get("ABS_WS") or ""
    if not ws.startswith("wss://"):
        raise ValueError("Заполни ABS_WS адресом wss:// для Abstract Mainnet")
    http = Web3(Web3.HTTPProvider(env["ABS_RPC"], request_kwargs={"timeout": 5}, exception_retry_configuration=None))
    if await asyncio.to_thread(lambda: http.eth.chain_id) != CHAIN:
        raise ValueError("ABS_RPC должен вернуть chain ID 2741")
    while True:
        try:
            await session(ws, http)
        except (ValueError, KeyError):
            raise
        except Exception as exc:
            output(f"Связь прервана ({type(exc).__name__}); повтор через 5 с. В этом интервале возможны пропуски.")
        await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        raise SystemExit(str(exc))
