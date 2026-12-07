# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine.py — point d'entrée ``hubctl engine run <job-id>`` et
passage de témoin (tâche 12 du plan « refonte du système de mise à jour »).

Contrats testés :
- AUCUN import différé dans les modules ``engine_*.py`` (spec §7) : la
  bascule remplace les fichiers du parc sous les pieds du job — le code
  en mémoire ne doit jamais mélanger deux versions ;
- :func:`hubctl_cli.engine.handover` : quand le code de hubctl a changé
  sous les pieds du démon (empreinte ≠ ``HUBCTL_ENGINE_FINGERPRINT``), le
  job tue son père (``HUBCTL_ENGINE_PARENT_PID``) — le ``Restart=
  on-failure`` de l'unité INCHANGÉE relance le code neuf, qui rattache le
  journal (spec §19). Le témoin n'est passé QUE par le job, jamais par le
  démon, et :func:`handover` ne lève JAMAIS ;
- :func:`hubctl_cli.engine.run_job` : job inconnu → 2 (jamais d'état
  écrit) ; ``kind`` ≠ ``hub`` → ``failed`` + 1 ; toute exception
  inattendue → ``failed`` (``rollback_failed`` si l'état était
  ``rolling_back``) avec la cause dans ``error``.
"""
import ast
from pathlib import Path

from hubctl_cli import engine
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_tx as txmod


# ── Aucun import différé (spec §7) ──────────────────────────────────────────


def test_engine_modules_have_no_deferred_imports():
    pkg = Path(engine.__file__).parent
    for path in sorted(pkg.glob("engine*.py")):
        tree = ast.parse(path.read_text())
        offenders = [n.lineno for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for s in ast.walk(n) if isinstance(s, (ast.Import, ast.ImportFrom))]
        assert offenders == [], f"{path.name}: imports différés lignes {offenders}"


# ── Passage de témoin (spec §19, déclenché par le JOB) ──────────────────────


def test_handover_kills_parent_only_when_code_changed(monkeypatch, tmp_path):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "4242")
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "same")
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "same")
    engine.handover()                                   # code inchangé → rien
    assert kills == []
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()
    assert kills == [4242]


def test_handover_without_parent_env_does_nothing(monkeypatch):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.delenv("HUBCTL_ENGINE_PARENT_PID", raising=False)
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "other")
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()  # lancé à la main (hors démon) : aucun père à tuer
    assert kills == []


def test_handover_without_fingerprint_env_does_nothing(monkeypatch):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "4242")
    monkeypatch.delenv("HUBCTL_ENGINE_FINGERPRINT", raising=False)
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()  # pas d'empreinte de référence : aucun kill
    assert kills == []


def test_handover_never_raises(monkeypatch):
    """Pid illisible, lecture impossible… : le passage de témoin ne lève
    JAMAIS — le verdict du job est déjà écrit, rien ne doit le masquer."""
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "pas-un-pid")
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "other")
    engine.handover()  # int() invalide → ignoré


# ── run_job — charge le job et pilote la transaction ────────────────────────


def test_run_job_unknown_id_returns_2(tmp_path):
    assert engine.run_job("20990101-000000-hub-hub-dead", state_root=tmp_path) == 2


def test_run_job_wrong_kind_marks_failed(tmp_path):
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="app", subject="monapp", request={})
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == "failed"
    assert "app" in str(final.get("error"))


def test_run_job_unexpected_exception_marks_failed(monkeypatch, tmp_path):
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="hub", subject="hub", request={})

    def boom(_tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(txmod, "execute", boom)
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == "failed"
    assert "boom" in str(final.get("error"))


def test_run_job_exception_during_rollback_marks_rollback_failed(monkeypatch, tmp_path):
    """Exception inattendue alors que l'état était ``rolling_back`` →
    ``rollback_failed`` (le point de restauration reste consultable)."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="hub", subject="hub", request={})
    jrn.set_state(journal, job["id"], "rolling_back",
                  verdict={"detail": "porte de santé non passée"},
                  error="porte de santé non passée")

    def boom(_tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(txmod, "execute", boom)
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    assert jrn.read_job(journal, job["id"])["state"] == "rollback_failed"
