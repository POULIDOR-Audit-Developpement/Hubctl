# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_journal — journal durable des jobs sur disque
(Livraison 1, tâche 2).
"""
import json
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
