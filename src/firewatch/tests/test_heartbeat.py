"""Latido de los workers: lo que decide el healthcheck de Docker."""

import os
import time

from firewatch import heartbeat


def test_a_recent_beat_is_healthy_and_a_stale_one_is_not(tmp_path, monkeypatch):
    path = tmp_path / "beat"
    monkeypatch.setenv("FIREWATCH_HEARTBEAT", str(path))

    assert heartbeat.main(["--interval-minutes", "30"]) == 1  # nunca latió
    heartbeat.beat()
    assert heartbeat.main(["--interval-minutes", "30"]) == 0

    # 30 min de intervalo toleran 75 min: un ciclo perdido sí, dos no.
    old = time.time() - 76 * 60
    os.utime(path, (old, old))
    assert heartbeat.main(["--interval-minutes", "30"]) == 1


def test_without_the_variable_beat_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.delenv("FIREWATCH_HEARTBEAT", raising=False)
    monkeypatch.chdir(tmp_path)
    heartbeat.beat()
    assert list(tmp_path.iterdir()) == []
