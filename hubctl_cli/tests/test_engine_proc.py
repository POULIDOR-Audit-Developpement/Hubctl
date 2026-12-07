# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_proc — exécuteur par groupe de processus, rédaction,
porte de santé et budgets (Livraison 1, tâche 1).
"""
import os
import time

from hubctl_cli import engine_proc as proc


def _pid_dead_within(pid: int, *, seconds: float) -> bool:
    """Vrai quand os.kill(pid, 0) lève ProcessLookupError avant le délai."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_runner_redacts_secrets_in_log(tmp_path):
    log = tmp_path / "x.log"
    r = proc.run(["bash", "-c", "echo token=$SECRET; echo fini >&2"], log_path=log,
                 env={"SECRET": "ghpXYZ123", "PATH": os.environ["PATH"]},
                 secrets=("ghpXYZ123",))
    text = log.read_text()
    assert r.returncode == 0 and "ghpXYZ123" not in text and "token=***" in text


def test_run_timeout_kills_the_whole_process_group(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    r = proc.run(["bash", "-c", f"sleep 30 & echo $! > {pidfile}; wait"],
                 log_path=tmp_path / "x.log", timeout=1.0)
    assert r.timed_out and r.returncode is None
    pid = int(pidfile.read_text())
    assert _pid_dead_within(pid, seconds=3.0)   # os.kill(pid, 0) lève ProcessLookupError


def test_run_writes_stdout_and_stderr_to_log(tmp_path):
    log = tmp_path / "x.log"
    r = proc.run(["bash", "-c", "echo sur_stdout; echo sur_stderr >&2"], log_path=log)
    assert r.returncode == 0
    text = log.read_text()
    assert "sur_stdout" in text and "sur_stderr" in text


def test_run_missing_binary_returns_127(tmp_path):
    r = proc.run(["binaire-absent-hubctl-xyz"], log_path=tmp_path / "x.log")
    assert r.returncode == 127 and not r.timed_out


def test_run_streams_stdout_to_file(tmp_path):
    out = tmp_path / "dump.bin"
    log = tmp_path / "x.log"
    r = proc.run(["bash", "-c", "printf 'octets bruts\\n'; echo err >&2"],
                 log_path=log, stdout_path=out)
    assert r.returncode == 0
    assert out.read_bytes() == b"octets bruts\n"
    text = log.read_text()
    assert "err" in text and "octets bruts" not in text


def test_health_gate_requires_stable_count():
    calls = []

    def always_healthy(url, *, timeout=0.0):
        calls.append(url)
        return {"status": "healthy", "version": "3.101.0"}

    r = proc.health_gate("http://sonde", expected_version="3.101.0",
                         probe=always_healthy, sleep=lambda _s: None,
                         clock=lambda: len(calls) * 1.0)
    assert r.ok is True
    assert len(calls) == 3          # exactement stable_count sondes saines


def test_health_gate_two_healthy_probes_are_not_enough():
    calls = []

    def flaky(url, *, timeout=0.0):
        calls.append(1)
        if len(calls) <= 2:
            return {"status": "healthy", "version": "3.101.0"}
        return {"status": "unhealthy", "version": "3.101.0"}

    r = proc.health_gate("http://sonde", expected_version="3.101.0", max_wait=50.0,
                         probe=flaky, sleep=lambda _s: None,
                         clock=lambda: len(calls) * 1.0)
    assert r.ok is False            # 2 sondes saines consécutives n'ouvrent pas la porte


def test_health_gate_version_mismatch_is_not_ok():
    calls = []

    def wrong_version(url, *, timeout=0.0):
        calls.append(1)
        return {"status": "healthy", "version": "3.100.0"}

    r = proc.health_gate("http://sonde", expected_version="3.101.0", max_wait=20.0,
                         probe=wrong_version, sleep=lambda _s: None,
                         clock=lambda: len(calls) * 1.0)
    assert r.ok is False
    assert "3.100.0" in r.detail and "3.101.0" in r.detail


def test_health_gate_gives_up_after_max_wait():
    now = {"t": 0.0}

    def clock():
        return now["t"]

    def advance(seconds):
        now["t"] += seconds

    def probe(url, *, timeout=0.0):
        return None                 # jamais sain

    r = proc.health_gate("http://sonde", max_wait=30.0, probe=probe,
                         sleep=advance, clock=clock)
    assert r.ok is False
    assert now["t"] >= 30.0         # horloge factice : le plafond est bien atteint


def test_budgets_from_env():
    b = proc.Budgets.from_env({"HUBCTL_ENGINE_BUDGET_BUILD": "120",
                               "HUBCTL_ENGINE_BUDGET_HEALTH": "pas-un-nombre"})
    assert b == proc.Budgets(fetch=600.0, build=120.0, up=300.0,
                             health=300.0, dump=600.0, host_check=60.0)
    assert proc.Budgets.from_env({}) == proc.Budgets()
