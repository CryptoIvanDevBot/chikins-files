def should_answer(cfg, leader, wallet, now, block_time):
    """Решение по последнему выходу целого блока. Время в Unix seconds."""
    if not wallet or leader is None:
        return False
    return (cfg.start <= now < cfg.stop and cfg.start <= block_time < cfg.stop
            and cfg.start <= leader["ts"] < cfg.stop and leader["owner"] != wallet)
