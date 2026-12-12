"""Chikins, Python 3.9+. Set ABS_RPC and ETH_RPC to HTTP(S) endpoints."""
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from statistics import mean
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

GAME = "0xf70dec1aece43579e5ac3b2df4cba56fd8aff65d"
FLED = "0xc413139cc804977fc6d6295f9d7bcefdf4b49e4513981758ee323b5c8b18c1e0"
SETTLED = "0xda990dc64cd1738ba8343977965aa2892984f50f7ced5c50233db3ed022100f7"
FIRST_ABS, FIRST_ETH = 88_690_227, 26_337_642  # first exit on each chain


def rpc(chain, method, params):
    body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()
    req = Request(os.environ[chain], body, {"Content-Type": "application/json"})
    for attempt in range(5):
        try:
            with urlopen(req, timeout=30) as response:
                data = json.load(response)
            if "error" in data:
                raise RuntimeError(f"{chain} {method}: {data['error']}")
            return data["result"]
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 4:
                detail = exc.read(1024).decode(errors="replace")
                raise RuntimeError(f"{chain} {method}: HTTP {exc.code} {detail}") from exc
            delay = exc.headers.get("Retry-After", "")
            time.sleep(int(delay) if delay.isdigit() else 2 ** attempt)
        except (URLError, TimeoutError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def logs(chain, topic, start, end, size):
    while start <= end:
        stop = min(start + size - 1, end)
        query = dict(address=GAME, topics=[topic], fromBlock=hex(start), toBlock=hex(stop))
        try:
            page = rpc(chain, "eth_getLogs", [query])
        except (RuntimeError, HTTPError) as exc:
            message = str(exc).lower()
            limits = ("range", "limit", "too many", "too large", "more than", "size", "413")
            if start == stop or not any(word in message for word in limits):
                raise
            size = max(1, (stop - start + 1) // 2)
            continue
        yield from page
        start = stop + 1


def head(chain, expected_id):
    if int(rpc(chain, "eth_chainId", []), 16) != expected_id:
        raise ValueError(f"{chain}: неверная сеть")
    return rpc(chain, "eth_getBlockByNumber", ["latest", False])


def counter(chain, selector, block):
    return int(rpc(chain, "eth_call", [dict(to=GAME, data=selector), block["number"]]), 16)


@lru_cache(maxsize=None)
def eth_time(block_hash):
    block = rpc("ETH_RPC", "eth_getBlockByHash", [block_hash, False])
    return int(block["timestamp"], 16)


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def main():
    eth = head("ETH_RPC", 1)
    abs_block = head("ABS_RPC", 2741)
    sent, minted = {}, {}
    batches = defaultdict(list)

    for log in logs("ABS_RPC", FLED, FIRST_ABS, int(abs_block["number"], 16), 50_000):
        token, ordinal = (int(t, 16) for t in log["topics"][1:3])
        data = bytes.fromhex(log["data"][2:])  # fee, timestamp, guid
        if len(data) != 96 or ordinal in sent:
            raise ValueError("Некорректный или повторный FledTheCoop")
        sent[ordinal] = (token, data[64:].hex(), int.from_bytes(data[32:64], "big"))
        batches[log["transactionHash"]].append(ordinal)

    for log in logs("ETH_RPC", SETTLED, FIRST_ETH, int(eth["number"], 16), 25_000):
        guid, order, token = log["topics"][1:]
        ordinal = int(order, 16)
        if ordinal in minted or sent.get(ordinal, ())[:2] != (int(token, 16), guid[2:].lower()):
            raise ValueError(f"Расхождение событий для выхода {ordinal}. Проверь свежесть RPC.")
        ts = log.get("blockTimestamp")
        minted[ordinal] = int(ts, 16) if ts else eth_time(log["blockHash"])

    n_sent = counter("ABS_RPC", "0xbb4c31ed", abs_block)       # exitCount()
    n_minted = counter("ETH_RPC", "0xa2107b0b", eth) - 1       # nextOrdinal() - 1
    for events, count in ((sent, n_sent), (minted, n_minted)):
        if set(events) != set(range(1, count + 1)):
            raise ValueError("RPC вернул неполную историю. Средние не рассчитаны.")
    for chain, block in (("ABS_RPC", abs_block), ("ETH_RPC", eth)):
        current = rpc(chain, "eth_getBlockByNumber", [block["number"], False])
        if not current or current["hash"] != block["hash"]:
            raise ValueError("Цепочка изменилась во время чтения. Повтори запуск.")

    rows = []
    for tx, orders in batches.items():
        orders.sort()
        if any(o not in minted for o in orders):
            continue
        start = sent[orders[0]][2]
        end = max(minted[o] for o in orders)
        tokens = ",".join(str(sent[o][0]) for o in orders)
        rows.append((orders[-1], start, end, tokens, tx))
    rows.sort(reverse=True)

    print(f"Блоки ABS / ETH: {int(abs_block['number'], 16)} / {int(eth['number'], 16)}")
    print(f"Яйца: вышли из Abstract — {n_sent}, мигрировали в Ethereum — {n_minted}, в пути — {n_sent - n_minted}.")
    print(f"Транзакции выхода: завершено — {len(rows)}, ожидают полного минта — {len(batches) - len(rows)}.")
    print("Яйца | Abstract UTC | Ethereum UTC | Мин:сек | Транзакция Abstract")
    for _, start, end, tokens, tx in rows[:10]:
        minutes, seconds = divmod(end - start, 60)
        print(f"{tokens} | {utc(start)} | {utc(end)} | {minutes}:{seconds:02d} | {tx}")
    for label, sample in (("10", rows[:10]), ("50", rows[:50]), ("100", rows[:100]), ("все", rows)):
        if sample:
            seconds = mean(end - start for _, start, end, _, _ in sample)
            print(f"Среднее ({label}, n={len(sample)}): {seconds:.1f} с = {seconds / 60:.2f} мин")
        else:
            print(f"Среднее ({label}): нет завершённых переводов")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"Ошибка: {exc}")
