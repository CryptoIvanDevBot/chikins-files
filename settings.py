import os
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values
from web3 import Web3

ROOT = Path(__file__).resolve().parent
CHAIN = 2741
GAME = Web3.to_checksum_address("0xf70dec1aece43579e5ac3b2df4cba56fd8aff65d")
FIRST_EXIT_BLOCK = 88_690_227


@dataclass(frozen=True)
class Settings:
    start: int
    stop: int
    tokens: tuple
    poll: float
    page: int
    history: int
    margins: tuple
    cap: int | None


def load():
    with (ROOT / "config.toml").open("rb") as f:
        cfg = tomllib.load(f)
    env = {**os.environ, **dotenv_values(ROOT / ".env", encoding="utf-8-sig")}
    s, n, fees = cfg["strategy"], cfg["network"], cfg["fees"]
    start, stop = s["start"], s["stop"]
    if not all(isinstance(d, datetime) and d.utcoffset() is not None for d in (start, stop)) or start >= stop:
        raise ValueError("Проверь start и stop, часовой пояс обязателен")
    tokens = tuple(s["token_ids"])
    if not tokens or any(type(t) is not int or not 1 <= t <= 3333 for t in tokens) or len(set(tokens)) != len(tokens):
        raise ValueError("Нужны уникальные token_ids в диапазоне 1…3333")
    margins = tuple(fees[k] for k in ("delivery_margin_percent", "gas_limit_margin_percent", "gas_price_margin_percent"))
    if any(type(x) is not int or x < 0 for x in margins):
        raise ValueError("Надбавки должны быть целыми неотрицательными процентами")
    if n["poll_seconds"] <= 0 or n["page_blocks"] < 1 or n["history_minutes"] < 1:
        raise ValueError("Интервалы и размер страницы должны быть положительными")
    cap = Web3.to_wei(fees["max_attempt_eth"], "ether") if "max_attempt_eth" in fees else None
    if cap is not None and cap <= 0:
        raise ValueError("max_attempt_eth должен быть положительным")
    return Settings(int(start.timestamp()), int(stop.timestamp()), tokens, n["poll_seconds"],
                    n["page_blocks"], n["history_minutes"] * 60, margins, cap), env
