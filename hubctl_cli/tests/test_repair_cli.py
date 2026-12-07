# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de la commande ``hubctl repair`` one-shot (plan auto-repair, Task 3).

Contrats verrouillés : exit code (0 = sain/réparé sans pending, 1 =
pending/échec), ``--dry-run`` global (ordre argparse + rien appliqué + état
disque non modifié), résumé JSON dans ``repair/state.json``.

Vrais dépôts git jetables (pattern ``test_park_checks``) : chaque scénario
monte un parc factice et isole l'état via ``HUBCTL_STATE_DIR``.
"""
import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from hubctl_cli import actions
from hubctl_cli import repair_engine
from hubctl_cli.tests.test_park_checks import (
    _commit,
    _git,
    _init_repo,
    _make_meta_with_submodule,
    _rev_parse,
)
from hubctl_cli.tests.test_repair_engine import _add_app


# ── Parc factice ─────────────────────────────────────────────────────────────


def _make_parc(tmp_path: Path) -> Path:
    """Parc factice sain : méta sur ``main`` + HUB_base submodule aligné."""
    meta, _hub, _origin = _make_meta_with_submodule(tmp_path)
    return meta


def _isolated_state(tmp_path: Path, monkeypatch) -> Path:
    sd = tmp_path / "hubctl-state"
    sd.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(sd))
    return sd


# ── Contrat argparse : --dry-run est GLOBALE ─────────────────────────────────


def test_repair_dry_run_global_contract(tmp_path, monkeypatch):
    """Contrat argparse verrouillé (même convention que
    ``test_dry_run_global_option_contract``) : ``--dry-run`` est une option
    GLOBALE — elle PRÉCÈDE le subcommand « repair » ; l'ordre inverse est
    refusé par argparse (SystemExit 2). Comportement : rien n'est appliqué
    et l'état disque n'est PAS modifié."""
    from hubctl_cli.__main__ import build_parser

    args = build_parser().parse_args(["--dry-run", "repair"])
    assert args.global_dry_run is True
    assert args.command == "repair"
    assert getattr(args, "repair_yes", False) is False

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["repair", "--dry-run"])
    assert exc.value.code == 2  # usage + « unrecognized arguments »

    # comportement : parc avec app en retard — un 1er cycle réel applique le
    # pull, puis un cycle --dry-run n'applique rien et ne touche pas l'état.
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _isolated_state(tmp_path, monkeypatch)

    assert actions.action_repair(console=Console(), parc_root=parc,
                                 apps=["monapp"]) == 0  # 1er cycle : pull
    assert _rev_parse(app, "HEAD") == _rev_parse(origin, "main")
    before = (sd / "repair" / "state.json").read_bytes()

    _commit(origin, "release2.txt", "v3")  # re-retard
    rc = actions.action_repair(console=Console(), parc_root=parc,
                               apps=["monapp"], dry_run=True)
    assert rc == 0  # différé ≠ pending
    assert (sd / "repair" / "state.json").read_bytes() == before, \
        "--dry-run ne modifie pas l'état disque"
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main"), \
        "--dry-run n'applique rien"


# ── Exit codes ───────────────────────────────────────────────────────────────


def test_repair_exit_0_when_healthy(tmp_path, monkeypatch):
    """Parc factice sain → 0 (rien à réparer, aucun pending)."""
    parc = _make_parc(tmp_path)
    sd = _isolated_state(tmp_path, monkeypatch)

    rc = actions.action_repair(console=Console(), parc_root=parc, apps=[])
    assert rc == 0
    state = json.loads((sd / "repair" / "state.json").read_text(encoding="utf-8"))
    assert state["cycle_state"] == "success"
    assert state["counters"]["pending"] == 0


def test_repair_exit_1_with_pending(tmp_path, monkeypatch):
    """App divergente (commit local non poussé) → 1, et le finding attend la
    validation humaine : pending dans l'état disque. Le remède (reset
    --hard) n'est PAS appliqué."""
    parc = _make_parc(tmp_path)
    app, _origin = _add_app(parc, tmp_path)
    _commit(app, "local.txt", "commit local non poussé")
    sd = _isolated_state(tmp_path, monkeypatch)

    rc = actions.action_repair(console=Console(), parc_root=parc,
                               apps=["monapp"])
    assert rc == 1
    head_before = _rev_parse(app, "HEAD")
    state = json.loads((sd / "repair" / "state.json").read_text(encoding="utf-8"))
    assert state["counters"]["pending"] >= 1
    assert any(p["check"] == "app.monapp" for p in state["pending"])
    assert state["applied_ids"] == [], "rien d'auto-safe sur une divergence"
    assert _rev_parse(app, "HEAD") == head_before


def test_repair_refused_while_engine_job_active(tmp_path, monkeypatch, capsys):
    """Bonus (ruling 07/12) : `hubctl repair` one-shot pendant un job du
    moteur (exécutant vivant) → cycle refusé, message clair, code NON NUL,
    état disque ``refused``."""
    from hubctl_cli import engine_journal

    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _isolated_state(tmp_path, monkeypatch)
    journal = engine_journal.journal_root(sd)
    job = engine_journal.create_job(journal, kind="hub", subject="hub",
                                    request={})
    engine_journal.set_state(journal, job["id"], "running")
    (journal / job["id"] / "runner.pid").write_text(f"{os.getpid()}\n")

    rc = actions.action_repair(console=Console(record=True), parc_root=parc,
                               apps=["monapp"])
    assert rc == 1, "le cycle refusé doit sortir avec un code non nul"
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main"), "rien tiré"
    state = repair_engine.read_repair_state(sd)
    assert state["cycle_state"] == "refused"
    assert "job de mise à jour" in state["reason"]


def test_repair_json_summary_in_state(tmp_path, monkeypatch):
    """Le résumé du cycle est lisible en JSON : compteurs + plan + résultats
    + pending + findings restants dans ``repair/state.json``."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")  # en retard → auto-safe
    sd = _isolated_state(tmp_path, monkeypatch)

    rc = actions.action_repair(console=Console(), parc_root=parc,
                               apps=["monapp"])
    assert rc == 0
    state = json.loads((sd / "repair" / "state.json").read_text(encoding="utf-8"))
    assert state["cycle_state"] == "success"
    assert set(state["counters"]) == {"applied", "deferred", "failed",
                                      "pending", "manual", "ok"}
    assert state["counters"]["applied"] == 1
    assert state["counters"]["failed"] == 0
    assert state["counters"]["pending"] == 0
    assert state["applied_ids"]
    assert any(r["kind"] == "pull_ff_only" and r["status"] == "applied"
               for r in state["results"])
    assert "remaining" in state
    assert _rev_parse(app, "HEAD") == _rev_parse(origin, "main")
