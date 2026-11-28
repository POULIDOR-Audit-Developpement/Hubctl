# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du moteur d'auto-réparation ``repair_engine`` (plan auto-repair).

Task 1 : catégorisation doctor → auto-safe / needs-approval / manual.
Task 2 : exécution auto-safe, lock, état disque, journal.

Chaque scénario monte de VRAIS dépôts git jetables dans ``tmp_path``
(pattern ``test_park_checks`` : helpers importés, aucun mock git) — un
parc factice = méta sur ``main`` + HUB_base en submodule (HEAD détaché,
l'état d'un déploiement) + apps clonées sous ``APPS/``.
"""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hubctl_cli import repair_engine
from hubctl_cli.park_checks import (
    Finding,
    check_app_repo,
    check_hub_base,
    check_meta_ready,
)
from hubctl_cli.tests.test_park_checks import (
    _commit,
    _git,
    _head_branch,
    _init_repo,
    _make_deployment,
    _make_meta_with_submodule,
    _rev_parse,
)


# ── Parc factice ─────────────────────────────────────────────────────────────


def _make_parc(tmp_path: Path) -> Path:
    """Parc factice sain : méta sur ``main`` (HEAD attaché) + HUB_base en
    submodule aligné (HEAD détaché, l'état d'un déploiement)."""
    meta, _hub, _origin = _make_meta_with_submodule(tmp_path)
    return meta


def _add_app(parc: Path, tmp_path: Path, slug: str = "monapp") -> tuple[Path, Path]:
    """App clonée d'un origin local, propre et à jour → (app, origin)."""
    origin = _init_repo(tmp_path / f"origin_{slug}")
    _commit(origin, "base.txt", "base")
    app = parc / "APPS" / slug
    app.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", str(origin), str(app), cwd=parc)
    return app, origin


def _state_dir(tmp_path: Path) -> Path:
    sd = tmp_path / "hubctl-state"
    sd.mkdir(parents=True, exist_ok=True)
    return sd


# ── Task 1 : table de catégorisation ─────────────────────────────────────────


def test_categorize_app_behind_clean_fast_forward_is_auto_safe(tmp_path):
    """App en retard (HEAD ancêtre d'origin/main), checkout propre →
    auto_safe ``pull_ff_only``."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")  # origin avance, l'app reste en c1

    finding = check_app_repo(app)
    assert finding.ok is False, "précondition : l'app est en retard"
    assert "retard" in finding.detail

    plan = repair_engine.categorize([finding], parc)
    assert plan["needs_approval"] == []
    assert plan["manual"] == []
    assert plan["ok"] == 0
    (action,) = plan["auto_safe"]
    assert action["kind"] == "pull_ff_only"
    assert action["app"] == "monapp"
    # id stable = check:detail[:64] — la clé de whiteliste /repair/apply
    assert action["id"] == f"{finding.check}:{finding.detail[:64]}"


def test_categorize_app_divergent_is_needs_approval(tmp_path):
    """Commit local non poussé (HEAD pas ancêtre d'origin/main) → JAMAIS
    auto-safe ; le remède (reset --hard) reste visible pour un humain."""
    parc = _make_parc(tmp_path)
    app, _origin = _add_app(parc, tmp_path)
    _commit(app, "local.txt", "commit local non poussé")

    finding = check_app_repo(app)
    assert finding.ok is False

    plan = repair_engine.categorize([finding], parc)
    assert plan["auto_safe"] == []
    (entry,) = plan["needs_approval"]
    assert entry["check"] == "app.monapp"
    assert entry["id"] == f"{finding.check}:{finding.detail[:64]}"
    assert entry["remedy"] and "reset --hard" in entry["remedy"]


def test_categorize_app_dirty_tracked_is_needs_approval(tmp_path):
    """Modifications suivies non commitées → needs_approval (jamais un pull
    automatique par-dessus du travail local)."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    (app / "base.txt").write_text("travail local non commité\n")

    finding = check_app_repo(app)
    assert finding.ok is False
    assert "modifications locales" in finding.detail

    plan = repair_engine.categorize([finding], parc)
    assert plan["auto_safe"] == []
    (entry,) = plan["needs_approval"]
    assert entry["check"] == "app.monapp"


def test_categorize_app_with_workshop_env_is_needs_approval(tmp_path):
    """``APPS/X/.workshop.env`` présent (atelier actif) → needs_approval :
    le pull nocturne est reporté, jamais appliqué à 04:30."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")  # en retard ET en atelier
    (app / ".workshop.env").write_text("APP_SLUG=monapp\n")

    finding = check_app_repo(app)
    assert finding.ok is False  # le check doctor seul voit « en retard »

    plan = repair_engine.categorize([finding], parc)
    assert plan["auto_safe"] == [], "un atelier actif bloque le pull auto-safe"
    (entry,) = plan["needs_approval"]
    assert entry["check"] == "app.monapp"


def test_categorize_meta_branch_attached_head_is_needs_approval(tmp_path):
    """Méta en checkout de développement (HEAD attaché ≠ main) → JAMAIS
    auto-safe : ``checkout main`` débrancherait un worktree de dev."""
    parc = _make_parc(tmp_path)
    _git("checkout", "-b", "dev", cwd=parc)

    findings = check_meta_ready(parc)
    branch_f = next(f for f in findings if f.check == "meta.branch")
    assert branch_f.ok is False
    assert _head_branch(parc) == "dev", "précondition : HEAD attaché"

    plan = repair_engine.categorize(findings, parc)
    assert plan["auto_safe"] == []
    entry = next(e for e in plan["needs_approval"] if e["check"] == "meta.branch")
    assert entry["remedy"]  # le remède textuel reste pour l'humain


def test_categorize_meta_branch_detached_head_is_auto_safe(tmp_path):
    """Méta en déploiement (HEAD détaché) → auto_safe ``checkout_main_meta``."""
    parc = _make_parc(tmp_path)
    _git("checkout", "--detach", cwd=parc)

    findings = check_meta_ready(parc)
    branch_f = next(f for f in findings if f.check == "meta.branch")
    assert branch_f.ok is False, "précondition : méta pas sur main"
    assert _head_branch(parc) is None, "précondition : HEAD détaché"

    plan = repair_engine.categorize(findings, parc)
    assert plan["needs_approval"] == []
    (action,) = [a for a in plan["auto_safe"] if a["kind"] == "checkout_main_meta"]
    assert action["id"] == f"{branch_f.check}:{branch_f.detail[:64]}"


def test_categorize_hub_base_pointer_detached_only_auto_safe(tmp_path):
    """``hub_base.pointer`` : auto-safe ``submodule_align`` UNIQUEMENT en
    déploiement (HEAD détaché) ; en dev (attaché) → needs_approval."""
    parc, hub, _hub_origin = _make_deployment(tmp_path)
    _commit(hub, "drift.txt", "dérive du submodule")  # HEAD ≠ pointeur méta

    findings = check_hub_base(parc)
    pointer = next(f for f in findings if f.check == "hub_base.pointer")
    assert pointer.ok is False
    assert _head_branch(hub) is None, "précondition : déploiement détaché"

    plan = repair_engine.categorize(findings, parc)
    (action,) = [a for a in plan["auto_safe"] if a["kind"] == "submodule_align"]
    assert action["id"] == f"{pointer.check}:{pointer.detail[:64]}"

    # Même dérive, mais en checkout de développement (HEAD attaché) :
    # `submodule update` débrancherait le worktree de dev → JAMAIS auto-safe.
    _git("checkout", "-b", "dev", cwd=hub)
    plan_dev = repair_engine.categorize(check_hub_base(parc), parc)
    assert not any(a["kind"] == "submodule_align" for a in plan_dev["auto_safe"])
    assert any(e["check"] == "hub_base.pointer" for e in plan_dev["needs_approval"])


def test_categorize_hub_base_branches_always_auto_safe(tmp_path):
    """Suppression de branches mergées : sûre en dev comme en déploiement —
    ``delete_merged_branches`` auto-safe dans les DEUX états de HEAD."""
    parc, hub, _hub_origin = _make_deployment(tmp_path)
    # branche locale mergée restante (posée sur origin/main), en déploiement
    _git("branch", "feature/merged", "origin/main", cwd=hub)

    findings = check_hub_base(parc)
    branches_f = next(f for f in findings if f.check == "hub_base.branches")
    assert branches_f.ok is False
    assert _head_branch(hub) is None, "précondition : déploiement détaché"

    plan = repair_engine.categorize(findings, parc)
    (action,) = [a for a in plan["auto_safe"] if a["kind"] == "delete_merged_branches"]
    assert action["id"] == f"{branches_f.check}:{branches_f.detail[:64]}"

    # même constat en checkout de développement (HEAD attaché sur main)
    _git("checkout", "main", cwd=hub)
    plan_dev = repair_engine.categorize(check_hub_base(parc), parc)
    assert any(a["kind"] == "delete_merged_branches" for a in plan_dev["auto_safe"])


def test_categorize_aligned_origin_dev_is_needs_approval(tmp_path):
    """``hub_base.aligned_origin`` en dev (retard ou divergent) →
    needs_approval : le remède ``reset --hard`` est interdit en nocturne."""
    meta, hub, hub_origin = _make_meta_with_submodule(tmp_path)
    _commit(hub_origin, "release.txt", "release suivante")  # origin avance
    _git("checkout", "main", cwd=hub)  # checkout de développement, en retard

    findings = check_hub_base(meta)
    aligned = next(f for f in findings if f.check == "hub_base.aligned_origin")
    assert aligned.ok is False
    assert "retard" in aligned.detail

    plan = repair_engine.categorize(findings, meta)
    assert plan["auto_safe"] == [], "HUB_base ne se pull jamais tout seul"
    assert any(e["check"] == "hub_base.aligned_origin" for e in plan["needs_approval"])

    # variante divergente : le remède contient reset --hard → jamais auto-safe
    _commit(hub, "local.txt", "travail dev local")
    plan_div = repair_engine.categorize(check_hub_base(meta), meta)
    assert plan_div["auto_safe"] == []
    entry = next(e for e in plan_div["needs_approval"]
                 if e["check"] == "hub_base.aligned_origin")
    assert entry["remedy"] and "reset --hard" in entry["remedy"]


def test_categorize_env_applied_and_toolchain():
    """``hub_base.env_applied`` (info) → needs_approval (escalade) ;
    ``toolchain.compose`` (problème comme info) → manual (notification
    sans analyse)."""
    env_f = Finding(check="hub_base.env_applied", ok=True, info=True,
                    detail=".env modifié après le dernier démarrage")
    tool_f = Finding(check="toolchain.compose", ok=False,
                     detail="compose v2 < 5.7.0",
                     remedy="upgrade docker-compose-plugin")
    tool_info = Finding(check="toolchain.compose", ok=True, info=True,
                        detail="compose ancien, information préventive")
    parc = Path("/parc/fictif")  # ces checks sont catégorisés sans re-test git

    plan = repair_engine.categorize([env_f], parc)
    assert plan["auto_safe"] == []
    assert [e["check"] for e in plan["needs_approval"]] == ["hub_base.env_applied"]
    assert plan["needs_approval"][0]["remedy"] is None

    plan_tool = repair_engine.categorize([tool_f], parc)
    assert plan_tool["auto_safe"] == []
    assert plan_tool["needs_approval"] == []
    assert [e["check"] for e in plan_tool["manual"]] == ["toolchain.compose"]

    plan_info = repair_engine.categorize([tool_info], parc)
    assert [e["check"] for e in plan_info["manual"]] == ["toolchain.compose"]
