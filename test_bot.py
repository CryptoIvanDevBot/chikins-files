"""Локальные проверки с тестовым EOA и имитацией RPC. В сеть не обращаются."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from eth_account import Account
from hexbytes import HexBytes
from web3 import Web3
from web3.exceptions import TransactionNotFound

from abstract_burn import prepare, reconcile
from abstract_watch import decode_exits
from game import FLED, TRANSFER, ZERO
from settings import GAME, Settings
from storage import open_db, rewind
from strategy import should_answer


class BotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = open_db(Path(tmp.name))
        self.addCleanup(self.db.close)
        self.account = Account.create()
        self.wallet = self.account.address
        self.peer = Web3.to_checksum_address("0x" + "17" * 20)
        self.cfg = Settings(100, 200, (1,), 1, 200, 900, (3, 15, 10), None)
        self.latest = dict(ordinal=10, ts=150, owner=self.peer, guid="test-guid")
        self.block_hash = HexBytes("0x" + "11" * 32)
        self.w3, self.game = Mock(), Mock()
        self.w3.eth.get_block.return_value = SimpleNamespace(timestamp=150, number=12, hash=self.block_hash)
        self.w3.eth.get_transaction_count.return_value = 5
        self.w3.eth.get_balance.return_value = 10**18
        self.w3.eth.gas_price = 100
        self.w3.eth.get_transaction_receipt.side_effect = TransactionNotFound("mock")
        self.w3.eth.get_transaction.side_effect = TransactionNotFound("mock")
        fn = self.game.functions
        fn.exitCount().call.return_value = 10
        fn.exitsOpen().call.return_value = True
        fn.ownerOf(1).call.return_value = self.wallet
        fn.quoteFleeTheCoop(1, self.wallet).call.return_value = 1000
        burn = fn.fleeTheCoop(1, self.wallet)
        burn.estimate_gas.return_value = 100000
        burn.build_transaction.side_effect = lambda fields: dict(fields, to=GAME, data=b'')
        self.db.execute("INSERT INTO checkpoints VALUES(12,?,10)", (Web3.to_hex(self.block_hash),))
        self.db.commit()
        self.clock = patch("abstract_burn.time.time", return_value=150)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_spent_nonce_without_receipt(self):
        args = self.w3, self.game, self.db, self.cfg
        prepare(*args, self.account, self.wallet, self.latest)
        self.w3.eth.get_transaction_count.side_effect = lambda addr, block: 6 if block == "latest" else 5
        reconcile(*args, self.wallet, self.latest, self.wallet)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone()[0], "pending")
        self.w3.eth.get_transaction_count.side_effect = None
        self.w3.eth.get_transaction_count.return_value = 6
        reconcile(*args, self.wallet, self.latest, self.wallet)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone()[0], "nonce_used")
        self.assertFalse(reconcile(*args, self.wallet, self.latest, self.wallet))
        self.w3.eth.send_raw_transaction.assert_not_called()
        rewind(self.db, 11)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone()[0], "pending")

    def test_decision(self):
        self.assertTrue(should_answer(self.cfg, self.latest, self.wallet, 150, 150))
        for now, ts, owner in [(99, 150, self.peer), (200, 150, self.peer),
                               (150, 99, self.peer), (150, 150, self.wallet)]:
            self.assertFalse(should_answer(self.cfg, dict(self.latest, ts=ts, owner=owner), self.wallet, now, 150))

    def test_uncertain_broadcast_reuses_signed_bytes(self):
        args = (self.w3, self.game, self.db, self.cfg)
        tx_hash = prepare(*args, self.account, self.wallet, self.latest)
        # Повторный запуск подготовки не создаёт вторую подпись.
        prepare(*args, self.account, self.wallet, self.latest)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)
        self.w3.eth.send_raw_transaction.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            reconcile(*args, self.wallet, self.latest, self.wallet)
        raw = self.w3.eth.send_raw_transaction.call_args.args[0]
        self.assertEqual(Web3.to_hex(Web3.keccak(raw)), tx_hash)
        self.assertEqual(Account.recover_transaction(raw), self.wallet)
        self.clock.stop()
        with patch("abstract_burn.time.time", return_value=170):
            self.w3.eth.send_raw_transaction.side_effect = lambda data: Web3.keccak(data)
            reconcile(*args, self.wallet, self.latest, self.wallet)
        self.assertEqual(self.w3.eth.send_raw_transaction.call_args.args[0], raw)
        self.clock.start()
        event = SimpleNamespace(address=GAME, topics=[HexBytes(FLED), (1).to_bytes(32), (11).to_bytes(32), ZERO])
        self.w3.eth.get_transaction_receipt.side_effect = None
        self.w3.eth.get_transaction_receipt.return_value = SimpleNamespace(
            status=1, blockNumber=12, blockHash=self.block_hash, logs=[event])
        reconcile(*args, self.wallet, self.latest, self.wallet)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone()[0], "included")
        rewind(self.db, 11)
        self.assertEqual(self.db.execute("SELECT state FROM attempts").fetchone()[0], "pending")

    def test_newer_foreign_exit_during_quote(self):
        self.game.functions.exitCount().call.return_value = 11
        prepare(self.w3, self.game, self.db, self.cfg, self.account, self.wallet, self.latest)
        self.assertIsNone(self.db.execute("SELECT * FROM attempts").fetchone())
        self.w3.eth.send_raw_transaction.assert_not_called()

    def test_batch_and_separate_beneficiary(self):
        def word(n):
            return n.to_bytes(32, "big")
        wallet_topic = word(int(self.wallet, 16))
        peer_topic = word(int(self.peer, 16))
        receipt_logs, records = [], []
        for i, token in enumerate((5, 6)):
            receipt_logs.append(SimpleNamespace(address=GAME, topics=[HexBytes(TRANSFER), wallet_topic, ZERO, word(token)]))
            records.append(SimpleNamespace(transactionHash=self.block_hash, blockHash=self.block_hash,
                blockNumber=12, logIndex=i, topics=[HexBytes(FLED), word(token), word(10 + i), peer_topic],
                data=word(0) + word(150) + word(7)))
        self.w3.eth.get_transaction_receipt.side_effect = None
        self.w3.eth.get_transaction_receipt.return_value = SimpleNamespace(blockHash=self.block_hash, logs=receipt_logs)
        events = decode_exits(self.w3, list(reversed(records)))
        self.assertEqual([e[:4] for e in events], [(10, 5, self.wallet, self.peer), (11, 6, self.wallet, self.peer)])
        self.w3.eth.get_transaction_receipt.assert_called_once()


if __name__ == "__main__":
    unittest.main()
