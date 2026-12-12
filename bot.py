import argparse
import re
import sys
import time
from contextlib import closing
from threading import Event

from requests import RequestException
from web3 import Web3
from web3.exceptions import Web3Exception

from abstract_burn import broadcast, prepare, reconcile
from abstract_watch import sync, wake_on_heads
from game import ABI, first_owned
from settings import CHAIN, GAME, ROOT, load
from storage import activity, leader, local_lock, open_db
from strategy import should_answer


def safe_error(exc):
    msg = re.sub(r"(?:https?|wss?)://[^\s'\"]+", "<RPC>", str(exc))
    return re.sub(r"(?:0x)?[0-9a-fA-F]{64,}", "<hex>", msg)[:350]


def main():
    parser = argparse.ArgumentParser(description="Наблюдение и выход Chikins в Abstract")
    parser.add_argument("mode", choices=["watch", "run"])
    parser.add_argument("--once", action="store_true", help="один снимок в режиме watch")
    args = parser.parse_args()
    if args.once and args.mode == "run":
        parser.error("--once доступен в режиме watch")

    cfg, env = load()
    w3 = Web3(Web3.HTTPProvider(env["ABS_RPC"], request_kwargs={"timeout": 12}, exception_retry_configuration=None))
    if w3.eth.chain_id != CHAIN:
        raise ValueError("ABS_RPC должен вести в Abstract Mainnet (2741)")
    game = w3.eth.contract(address=GAME, abi=ABI)
    wallet = Web3.to_checksum_address(env["EOA_ADDRESS"]) if env.get("EOA_ADDRESS") else None
    account = None
    if args.mode == "run":
        if not wallet or not env.get("PRIVATE_KEY"):
            raise ValueError("В run нужны EOA_ADDRESS и PRIVATE_KEY в .env")
        account = w3.eth.account.from_key(env["PRIVATE_KEY"])
        if account.address != wallet:
            raise ValueError("PRIVATE_KEY не соответствует EOA_ADDRESS")
    beneficiary = Web3.to_checksum_address(env["BENEFICIARY"]) if env.get("BENEFICIARY") else wallet
    if beneficiary in (GAME, "0x" + "0" * 40):
        raise ValueError("Недопустимый BENEFICIARY")
    state = ROOT / "state"
    wake = Event()
    previous = None
    def report(msg):
        nonlocal previous
        if msg != previous:
            print(msg, flush=True)
            previous = msg

    with local_lock(state), closing(open_db(state)) as db:
        if env.get("ABS_WS") and not args.once:
            wake_on_heads(env["ABS_WS"], wake)
        print(f"Режим {args.mode}. Abstract {CHAIN}. Яйца {list(cfg.tokens)}", flush=True)
        last_activity_height = None
        while True:
            wake.clear()
            try:
                head = sync(w3, game, db, cfg, check_history=last_activity_height is None)
                latest = leader(db)
                if head.number != last_activity_height:
                    print(f"Блок {head.number} | {activity(db, head.timestamp)}", flush=True)
                    last_activity_height = head.number
                if account and reconcile(w3, game, db, cfg, wallet, latest, beneficiary):
                    pass  # После квитанции сначала перечитать новый лидерский номер.
                elif latest and should_answer(cfg, latest, wallet, time.time(), head.timestamp):
                    if account:
                        result = prepare(w3, game, db, cfg, account, beneficiary, latest)
                        report(result)
                        if result.startswith("0x"):
                            broadcast(w3, db, cfg, result)
                    else:
                        token = first_owned(game, wallet, cfg.tokens)
                        report(f"WATCH: чужой выход {latest['ordinal']}, выбранное яйцо {token}")
                else:
                    report("Наблюдение: подходящего чужого выхода в активном окне нет" if wallet
                           else "Общая лента; для персональных сигналов укажи EOA_ADDRESS")
                if args.once:
                    return
            except (RequestException, Web3Exception, OSError, RuntimeError) as exc:
                if args.once:
                    raise
                report(f"Ожидание согласованных данных RPC: {safe_error(exc)}")
            wake.wait(cfg.poll)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Остановлено")
    except Exception as exc:
        sys.exit(f"Ошибка: {safe_error(exc)}")
