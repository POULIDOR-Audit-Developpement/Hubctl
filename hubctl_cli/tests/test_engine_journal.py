# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_journal — journal durable des jobs sur disque
(Livraison 1, tâche 2).
"""
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from hubctl_cli import engine_journal as jrn


def test_set_state_and_events_round_trip(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "preparing", step="fetch")
    job2 = jrn.read_job(tmp_path, job["id"])
    assert job2["state"] == "preparing" and job2["step"] == "fetch"
    assert [e["type"] for e in jrn.read_events(tmp_path, job["id"], after=1)] == ["state_changed"]


def test_create_job_refuses_secrets_in_request(tmp_path):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="hub", subject="hub", request={"pat": "ghp_xyz"})


def test_purge_never_removes_a_non_terminal_job(tmp_path):
    old = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, old["id"], "succeeded")
    live = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    removed = jrn.purge_jobs(tmp_path, keep=1)
    assert removed == [old["id"]] and jrn.read_job(tmp_path, live["id"])


def test_truncated_last_event_line_is_ignored(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.append_event(tmp_path, job["id"], "step_started", step="fetch")
    events_file = tmp_path / job["id"] / "events.jsonl"
    with open(events_file, "a", encoding="utf-8") as handle:
        handle.write('{"ts": "x", "seq": 3, "type": "trunc')  # coupure pendant l'écriture
    assert [e["type"] for e in jrn.read_events(tmp_path, job["id"])] == ["job_created", "step_started"]
    assert jrn.read_events(tmp_path, job["id"], after=2) == []


def test_list_jobs_newest_first(tmp_path):
    first = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    second = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    listing = jrn.list_jobs(tmp_path)
    assert [j["id"] for j in listing] == [second["id"], first["id"]]


def test_write_json_atomic_leaves_no_tmp(tmp_path):
    target = tmp_path / "job.json"
    jrn.write_json_atomic(target, {"a": 1})
    jrn.write_json_atomic(target, {"a": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
    assert not list(tmp_path.glob("*.tmp"))


def test_new_job_id_format():
    now = datetime(2026, 12, 7, 10, 15, 0)
    job_id = jrn.new_job_id("hub", "hub", now=now)
    prefix = "20261207-101500-hub-hub-"
    assert job_id.startswith(prefix)
    suffix = job_id.removeprefix(prefix)
    assert len(suffix) == 4 and all(c in "0123456789abcdef" for c in suffix)


def test_state_root_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    assert jrn.state_root() == tmp_path
    monkeypatch.delenv("HUBCTL_STATE_DIR", raising=False)
    assert jrn.state_root() == Path.home() / ".config" / "hubctl"
    assert jrn.journal_root(tmp_path / "etat") == tmp_path / "etat" / "journal"
    assert jrn.work_root(tmp_path / "etat") == tmp_path / "etat" / "work"


def test_terminal_and_active_states():
    assert jrn.is_terminal("succeeded") and jrn.is_terminal("rolled_back")
    assert not jrn.is_terminal("running") and not jrn.is_terminal("queued")
    assert "running" in jrn.ACTIVE_STATES and "queued" not in jrn.ACTIVE_STATES
    assert "cancelled" in jrn.TERMINAL_STATES


def test_read_job_unknown_id_raises(tmp_path):
    with pytest.raises(jrn.JobNotFoundError):
        jrn.read_job(tmp_path, "20990101-000000-hub-hub-dead")


# ── Garde one-shot réparation (bonus, ruling coordonnateur 07/12) ────────────


def _dead_pid() -> int:
    """Un pid certainement mort : sous-processus terminé puis reaped."""
    proc = subprocess.Popen(["true"])
    proc.wait()
    try:
        os.kill(proc.pid, 0)
    except ProcessLookupError:
        return proc.pid
    raise AssertionError("pid réutilisé trop vite : le test est invalide")


def _note_runner(root, job_id: str, pid: int) -> None:
    (root / job_id / "runner.pid").write_text(f"{pid}\n", encoding="utf-8")


def test_has_active_job_true_with_live_runner(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    _note_runner(tmp_path, job["id"], os.getpid())  # pid de test : vivant
    assert jrn.has_active_job(tmp_path) is True


def test_has_active_job_false_with_dead_runner(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    _note_runner(tmp_path, job["id"], _dead_pid())
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_false_without_runner_note(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_ignores_terminal_and_waiting_states(tmp_path):
    done = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, done["id"], "succeeded")
    _note_runner(tmp_path, done["id"], os.getpid())  # terminal : jamais « actif »
    waiting = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, waiting["id"], "awaiting_approval")
    _note_runner(tmp_path, waiting["id"], os.getpid())  # attente ≠ ACTIVE_STATES
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_sees_rolling_back_as_active(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "rolling_back")
    _note_runner(tmp_path, job["id"], os.getpid())
    assert jrn.has_active_job(tmp_path) is True


def test_journal_runner_alive_matches_demon_contract(tmp_path):
    """Le démon (update_serve.runner_alive) et le journal partagent UNE
    seule logique de vivacité — un pid non signalable est vivant."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    _note_runner(tmp_path, job["id"], _dead_pid())
    assert jrn.runner_alive(tmp_path, job["id"]) is False
    _note_runner(tmp_path, job["id"], os.getpid())
    assert jrn.runner_alive(tmp_path, job["id"]) is True
    assert jrn.runner_alive(tmp_path, "job-inconnu") is False
