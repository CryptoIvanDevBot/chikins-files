"""EOA on Abstract. One immutable signed transaction per foreign exit decision."""
import time

from web3 import Web3
from web3.exceptions import TransactionNotFound

from game import FLED, first_owned
from settings import CHAIN, GAME
from strategy import should_answer
from storage import checkpoint


def with_margin(value, percent):
    return (value * (100 + percent) + 99) // 100


def still_current(w3, game, cfg, latest, wallet):
    head = w3.eth.get_block("latest")
    return (should_answer(cfg, latest, wallet, time.time(), head.timestamp)
            and game.functions.exitCount().call(block_identifier=head.number) == latest["ordinal"])


def prepare(w3, game, db, cfg, account, beneficiary, leader):
    wallet = account.address
    if db.execute("SELECT 1 FROM attempts WHERE wallet=? AND (cause_guid=? OR state='pending')",
                  (wallet, leader["guid"])).fetchone():
        return "Уже есть попытка для этого выхода или отправка без квитанции"
    if not game.functions.exitsOpen().call():
        return "Контракт закрыл выходы"
    token = first_owned(game, wallet, cfg.tokens)
    if token is None:
        return "На EOA не осталось яиц из token_ids"
    nonce = w3.eth.get_transaction_count(wallet, "pending")
    if w3.eth.get_transaction_count(wallet, "latest") != nonce:
        return "У EOA есть другая ожидающая транзакция"
    quote = game.functions.quoteFleeTheCoop(token, beneficiary).call()
    value = with_margin(quote, cfg.margins[0])
    fee = with_margin(w3.eth.gas_price, cfg.margins[2])
    args = dict(chainId=CHAIN, nonce=nonce, type=2, value=value,
                maxFeePerGas=fee, maxPriorityFeePerGas=0)
    call = game.functions.fleeTheCoop(token, beneficiary)
    # estimate_gas исполняет симуляцию от адреса фактического владельца.
    estimate = call.estimate_gas({"from": wallet, "value": value, "maxFeePerGas": fee, "maxPriorityFeePerGas": 0})
    gas = with_margin(estimate, cfg.margins[1])
    cost = value + gas * fee
    if cfg.cap is not None and cost > cfg.cap:
        return "Котировка превысила max_attempt_eth"
    if w3.eth.get_balance(wallet) < cost:
        return "Недостаточно ETH для msg.value и газа"
    tx = call.build_transaction(dict(args, gas=gas, **{"from": wallet}))
    if not still_current(w3, game, cfg, leader, wallet):
        return "Окно или лидер изменились во время расчёта"
    signed = account.sign_transaction(tx)
    tx_hash = Web3.to_hex(signed.hash)
    with db:
        db.execute("""INSERT INTO attempts(hash,wallet,cause_guid,token,nonce,raw,beneficiary,max_cost,state)
                      VALUES(?,?,?,?,?,?,?,?,'pending')""",
                   (tx_hash, wallet, leader["guid"], token, nonce, bytes(signed.raw_transaction), beneficiary, str(cost)))
    print(f"Подписано #{token}, nonce {nonce}, доставка {Web3.from_wei(value, 'ether')} ETH, "
          f"газ до {gas} × {fee} wei, хеш {tx_hash}", flush=True)
    return tx_hash


def broadcast(w3, db, cfg, tx_hash):
    row = db.execute("SELECT raw FROM attempts WHERE hash=? AND state='pending'", (tx_hash,)).fetchone()
    if row is None or not cfg.start <= time.time() < cfg.stop:
        return
    with db:
        db.execute("UPDATE attempts SET last_send=? WHERE hash=?", (time.time(), tx_hash))
    returned = w3.eth.send_raw_transaction(bytes(row["raw"]))
    if Web3.to_hex(returned) != tx_hash:
        raise RuntimeError("RPC вернул неожиданный хеш")
    print(f"Отправлено в Abstract: {tx_hash}", flush=True)


def reconcile(w3, game, db, cfg, wallet, latest, beneficiary):
    """Вернуть True, если в начале прохода была незавершённая попытка."""
    row = db.execute("SELECT * FROM attempts WHERE wallet=? AND state='pending' ORDER BY nonce LIMIT 1",
                     (wallet,)).fetchone()
    if row is None:
        return False
    tx_hash = row["hash"]
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound:
        receipt = None
    if receipt is not None:
        if receipt.blockNumber > checkpoint(db)["height"] or w3.eth.get_block(receipt.blockNumber).hash != receipt.blockHash:
            return True
        state = "reverted"
        if receipt.status == 1:
            hits = [e for e in receipt.logs if e.address == GAME and len(e.topics) == 4
                    and Web3.to_hex(e.topics[0]) == FLED and int.from_bytes(e.topics[1], "big") == row["token"]]
            if len(hits) != 1:
                raise RuntimeError("Успешная квитанция без ожидаемого FledTheCoop")
            state = "included"
            ordinal = int.from_bytes(hits[0].topics[2], "big")
            print(f"Сожжено #{row['token']} в Abstract, номер выхода {ordinal}, блок {receipt.blockNumber}", flush=True)
        else:
            print(f"Транзакция отменилась: {tx_hash}", flush=True)
        with db:
            db.execute("UPDATE attempts SET state=?, included_block=?, included_hash=? WHERE hash=?",
                       (state, receipt.blockNumber, Web3.to_hex(receipt.blockHash), tx_hash))
        return True

    if w3.eth.get_transaction_count(wallet, "latest") > row["nonce"]:
        # Дождаться, пока сканер прочитает блок, где nonce уже использован.
        cp = checkpoint(db)
        if cp is None or w3.eth.get_transaction_count(wallet, cp["height"]) <= row["nonce"]:
            return True
        if Web3.to_hex(w3.eth.get_block(cp["height"]).hash) != cp["hash"]:
            return True
        # Использованный nonce сам по себе не доказывает сжигание.
        with db:
            db.execute("""UPDATE attempts SET state='nonce_used', included_block=?, included_hash=?
                          WHERE hash=? AND state='pending'""", (cp["height"], cp["hash"], tx_hash))
        print(f"Nonce {row['nonce']} использован. Квитанция {tx_hash} отсутствует. "
              f"Попытка #{row['token']} закрыта без повторной отправки.", flush=True)
        return True
    if not latest or time.time() - row["last_send"] < 8:
        return True
    try:
        w3.eth.get_transaction(tx_hash)
        return True  # узел уже видит транзакцию
    except TransactionNotFound:
        pass
    if not still_current(w3, game, cfg, latest, wallet):
        return True
    # При смене локальных настроек не отправлять ранее сохранённую транзакцию неожиданно.
    if row["token"] not in cfg.tokens:
        return True
    if beneficiary != row["beneficiary"]:
        raise RuntimeError("У сохранённой транзакции другой BENEFICIARY")
    if cfg.cap is not None and int(row["max_cost"]) > cfg.cap:
        return True
    broadcast(w3, db, cfg, tx_hash)
    return True
