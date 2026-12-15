"""One Chikins exit on Abstract; --preview skips signing."""
import argparse
import sys
from contextlib import closing
from web3 import Web3
from abstract_burn import with_margin
from bot import safe_error
from game import ABI, FLED, first_owned
from settings import CHAIN, GAME, ROOT, load
from storage import local_lock, open_db


def main():
    parser = argparse.ArgumentParser(description="Ручной выход одного яйца")
    parser.add_argument("token", type=int, help="ID яйца для сжигания")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--wait", action="store_true", help="дождаться события сжигания в Abstract")
    args = parser.parse_args()
    token = args.token
    if not 0 <= token < 2**256:
        parser.error("ID яйца должен быть целым числом в диапазоне uint256")
    cfg, env = load()
    wallet = Web3.to_checksum_address(env["EOA_ADDRESS"])
    recipient = Web3.to_checksum_address(env.get("BENEFICIARY") or wallet)
    w3 = Web3(Web3.HTTPProvider(env["ABS_RPC"], request_kwargs={"timeout": 15}, exception_retry_configuration=None))
    if w3.eth.chain_id != CHAIN:
        raise ValueError("RPC должен вести в Abstract Mainnet")
    game = w3.eth.contract(address=GAME, abi=ABI)
    state = ROOT / "state"
    with local_lock(state), closing(open_db(state)) as db:
        nonce = w3.eth.get_transaction_count(wallet, "latest")
        if db.execute("SELECT 1 FROM attempts WHERE wallet=? AND state='pending' AND nonce>=?",
                      (wallet, nonce)).fetchone():
            raise ValueError("У бота есть незавершённая попытка")
        if first_owned(game, wallet, [token]) is None or not game.functions.exitsOpen().call():
            raise ValueError("Проверь владельца и ID яйца, а также открыты ли выходы")
        if nonce != w3.eth.get_transaction_count(wallet, "pending"):
            raise ValueError("У кошелька есть неподтверждённая транзакция")
        value = with_margin(game.functions.quoteFleeTheCoop(token, recipient).call(), cfg.margins[0])
        fee = with_margin(w3.eth.gas_price, cfg.margins[2])
        params = {"from": wallet, "value": value, "maxFeePerGas": fee, "maxPriorityFeePerGas": 0}
        call = game.functions.fleeTheCoop(token, recipient)
        gas = with_margin(call.estimate_gas(params), cfg.margins[1])
        cost = value + gas * fee
        print(f"Яйцо #{token} | Abstract: {wallet} | получатель в Ethereum: {recipient}")
        print(f"Доставка с запасом: {Web3.from_wei(value, 'ether')} ETH; газ до {Web3.from_wei(gas*fee, 'ether')} ETH")
        print(f"Максимальный расход: {Web3.from_wei(cost, 'ether')} ETH")
        if cfg.cap is not None and cost > cfg.cap or cost > w3.eth.get_balance(wallet):
            raise ValueError("Сумма превышает лимит или баланс EOA")
        if args.preview:
            print("Симуляция успешна.")
            return
        account = w3.eth.account.from_key(env["PRIVATE_KEY"])
        if account.address != wallet:
            raise ValueError("Ключ не соответствует EOA_ADDRESS")
        if w3.eth.get_transaction_count(wallet, "pending") != nonce:
            raise ValueError("Nonce изменился. Повтори проверку.")
        tx = call.build_transaction(dict(params, type=2, chainId=CHAIN, nonce=nonce, gas=gas))
        signed = account.sign_transaction(tx)
        h = Web3.to_hex(signed.hash)
        marker = state / f"manual-{wallet}-{nonce}.txt"
        if marker.exists() and marker.read_text().strip() != h:
            raise ValueError(f"Есть предыдущая ручная попытка с этим nonce. Проверь {marker.name}")
        marker.write_text(h)
        print(f"https://abscan.org/tx/{h}\nhttps://layerzeroscan.com/tx/{h}", flush=True)
        returned = w3.eth.send_raw_transaction(signed.raw_transaction)
        if Web3.to_hex(returned) != h:
            raise RuntimeError("RPC вернул неожиданный хеш")
        print(f"RPC принял транзакцию для #{token}, nonce {nonce}.", flush=True)
        if not args.wait:
            return
        receipt = w3.eth.wait_for_transaction_receipt(h, timeout=180, poll_latency=1)
        if receipt.status != 1:
            raise ValueError("Транзакция отменилась. Газ мог быть списан.")
        for log in receipt.logs:
            if (log.address == GAME and len(log.topics) == 4 and Web3.to_hex(log.topics[0]) == FLED
                    and int.from_bytes(log.topics[1], "big") == token):
                print(f"Сожжено #{token}. Блок Abstract {receipt.blockNumber}, номер выхода {int.from_bytes(log.topics[2], 'big')}.")
                return
        raise RuntimeError("Проверь квитанцию: ожидаемое событие не найдено")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Остановлено. Если хеш уже напечатан, проверь его в Abscan.")
    except Exception as exc:
        sys.exit(f"Ошибка: {safe_error(exc)}")
