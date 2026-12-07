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
import os
import subprocess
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


# ── Task 2 : exécution, lock, état disque, journal ───────────────────────────


def test_lock_refuses_second_run(tmp_path):
    """Lock ``flock`` non bloquant : occupé → ``{"state": "busy"}`` immédiat,
    sans retry et sans rien écrire."""
    import fcntl

    parc = _make_parc(tmp_path)
    sd = _state_dir(tmp_path)
    rdir = sd / "repair"
    rdir.mkdir(parents=True)
    fh = open(rdir / "lock", "w", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        result = repair_engine.run_repair(parc, state_dir=sd)
        assert result == {"state": "busy"}
        assert not (rdir / "state.json").exists(), "rien ne doit être écrit"
        assert not (rdir / "history.jsonl").exists()
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()

    # lock libéré → le cycle passe
    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"


def test_active_engine_job_refuses_the_one_shot_cycle(tmp_path):
    """Bonus (ruling coordonnateur 07/12) : un job du moteur ACTIF (état de
    ``ACTIVE_STATES`` avec ``runner.pid`` vivant) REFUSE le cycle one-shot —
    jamais parallèle à une mise à jour. Message clair, état disque
    ``refused`` ; exécutant mort → le cycle s'exécute normalement."""
    from hubctl_cli import engine_journal

    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")  # app en retard → auto_safe
    sd = _state_dir(tmp_path)
    journal = sd / "journal"
    job = engine_journal.create_job(journal, kind="hub", subject="hub",
                                    request={})
    engine_journal.set_state(journal, job["id"], "running")
    (journal / job["id"] / "runner.pid").write_text(f"{os.getpid()}\n")

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "refused"
    assert "job de mise à jour" in result["reason"]
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main"), "rien tiré"
    state = repair_engine.read_repair_state(sd)
    assert state["cycle_state"] == "refused"
    assert state["reason"] == result["reason"]

    # exécutant mort (job fantôme) → plus rien en course : le cycle passe
    proc = subprocess.Popen(["true"])
    proc.wait()
    (journal / job["id"] / "runner.pid").write_text(f"{proc.pid}\n")
    result2 = repair_engine.run_repair(parc, state_dir=sd)
    assert result2["state"] == "success"
    assert result2["counters"]["applied"] == 1
    assert _rev_parse(app, "HEAD") == _rev_parse(origin, "main")


def test_pull_ff_only_executes_and_records(tmp_path):
    """Vrai repo derrière origin (fast-forward propre) → pull exécuté,
    résultat + id appliqué dans l'état disque, ligne action + résumé cycle
    dans le journal."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _state_dir(tmp_path)

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"
    assert result["counters"]["applied"] == 1
    assert _rev_parse(app, "HEAD") == _rev_parse(origin, "main")

    state = repair_engine.read_repair_state(sd)
    assert state["cycle_state"] == "success"
    assert state["applied_ids"] == result["applied_ids"]
    assert len(state["applied_ids"]) == 1
    assert any(r["kind"] == "pull_ff_only" and r["status"] == "applied"
               for r in state["results"])

    lines = [json.loads(line)
             for line in (sd / "repair" / "history.jsonl")
             .read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(l["type"] == "action" and l["status"] == "applied"
               and l["kind"] == "pull_ff_only" for l in lines)
    assert any(l["type"] == "cycle" and l["cycle_state"] == "success"
               for l in lines)


def test_pull_untracked_collision_falls_back_to_needs_approval(tmp_path):
    """Untracked en collision de chemin pendant un pull auto-safe → échec
    PROPRE (rien écrasé), le finding bascule en needs-approval dans l'état."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    (app / "collision.txt").write_text("travail local non suivi\n")
    _commit(origin, "collision.txt", "même chemin, côté origin")
    sd = _state_dir(tmp_path)

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"  # le cycle lui-même a tenu
    (r,) = [x for x in result["results"] if x["kind"] == "pull_ff_only"]
    assert r["status"] == "failed"
    assert "untracked" in r["reason"].lower()
    assert result["counters"]["failed"] == 1
    # échec propre : HEAD inchangé, fichier local intact
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main")
    assert (app / "collision.txt").read_text() == "travail local non suivi\n"

    state = repair_engine.read_repair_state(sd)
    assert any(p["id"] == r["id"] for p in state["pending"]), \
        "le finding bascule en needs-approval"
    assert state["pending"] and state["applied_ids"] == []


def test_workshop_env_blocks_pull(tmp_path):
    """Atelier actif (``.workshop.env``) → le pull n'est même pas tenté :
    jamais catégorisé auto-safe, pending, app inchangée."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    (app / ".workshop.env").write_text("APP_SLUG=monapp\n")
    sd = _state_dir(tmp_path)

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"
    assert result["counters"]["applied"] == 0
    assert result["results"] == [], "aucune action auto-safe sur un atelier"
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main")

    state = repair_engine.read_repair_state(sd)
    assert any(p["check"] == "app.monapp" for p in state["pending"])


def test_state_and_history_written_atomically(tmp_path):
    """``state.json`` écrit atomiquement (pas de ``.tmp`` orphelin, JSON
    complet) ; ``history.jsonl`` : une ligne JSON par action + résumé cycle."""
    parc = _make_parc(tmp_path)
    _app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _state_dir(tmp_path)

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"

    rdir = sd / "repair"
    state = json.loads((rdir / "state.json").read_text(encoding="utf-8"))
    for key in ("generated_at", "cycle_state", "plan", "results",
                "pending", "applied_ids"):
        assert key in state, f"clé d'état manquante : {key}"
    assert state["cycle_state"] == "success"
    assert state["plan"]["auto_safe"], "le plan est conservé dans l'état"
    assert not [p.name for p in rdir.iterdir() if p.name.endswith(".tmp")], \
        "écriture atomique : aucun .tmp orphelin"

    lines = [json.loads(line)
             for line in (rdir / "history.jsonl")
             .read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "le journal n'est jamais vide après un cycle"
    assert all({"at", "type"} <= set(line) for line in lines)
    assert sum(1 for line in lines if line["type"] == "cycle") == 1


def test_apply_finding_action_whitelist(tmp_path, monkeypatch):
    """``apply_finding_action`` : ne connaît que les actions structurées de
    son propre ``state.json`` — id inconnu (ou payload-commande) refusé,
    id déjà appliqué refusé, id connu non appliqué → exécution."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _state_dir(tmp_path)

    # cycle avec l'exécution différée (mock) : l'action est connue du plan,
    # jamais appliquée — la whitelist reste testable sans job actif
    real_execute = repair_engine._execute_action

    def deferred_only(action, parc_root):
        return repair_engine._result(action, "deferred", "test : différé")

    monkeypatch.setattr(repair_engine, "_execute_action", deferred_only)
    deferred = repair_engine.run_repair(parc, state_dir=sd)
    (action,) = deferred["results"]
    fid = action["id"]
    monkeypatch.setattr(repair_engine, "_execute_action",
                        real_execute)  # la suite applique pour de vrai

    # payload-commande / id inconnu → refus (whitelist, pas d'exécution)
    injected = repair_engine.apply_finding_action("rm -rf / && git push --force",
                                                  parc, state_dir=sd)
    assert injected["applied"] is False
    assert "inconnu" in injected["reason"]
    assert _rev_parse(app, "HEAD") != _rev_parse(origin, "main")

    # id connu, jamais appliqué → OK : le pull s'exécute
    ok = repair_engine.apply_finding_action(fid, parc, state_dir=sd)
    assert ok["applied"] is True
    assert ok["result"]["status"] == "applied"
    assert _rev_parse(app, "HEAD") == _rev_parse(origin, "main")
    state = repair_engine.read_repair_state(sd)
    assert fid in state["applied_ids"]

    # id déjà appliqué → refus
    again = repair_engine.apply_finding_action(fid, parc, state_dir=sd)
    assert again["applied"] is False
    assert "déjà appliqué" in again["reason"]


# ── Minors review (plan 2026-11-28-minor-fixes, Task 1) ──────────────────────


def test_categorize_fetch_ko_uses_shared_constant(tmp_path, monkeypatch):
    """R1 : le wording « fetch origin impossible » vit dans UNE constante
    partagée ``park_checks._DETAIL_FETCH_KO`` — producteur (``check_app_repo``)
    et consommateur (catégorisation repair) la lisent : remplacer la
    constante change les deux comportements (aucune chaîne recopiée)."""
    from hubctl_cli import park_checks

    assert park_checks._DETAIL_FETCH_KO == "fetch origin impossible"

    parc = _make_parc(tmp_path)
    app, _origin = _add_app(parc, tmp_path)
    # remote cassé (chemin inexistant) → fetch en échec au check doctor
    _git("remote", "set-url", "origin",
         str(tmp_path / "origin_absent_inexistant"), cwd=app)

    finding = check_app_repo(app)
    assert finding.ok is False
    assert finding.detail.startswith(park_checks._DETAIL_FETCH_KO), \
        "le check produit son détail DEPUIS la constante"
    plan = repair_engine.categorize([finding], parc)
    assert plan["auto_safe"] == []
    (entry,) = plan["needs_approval"]
    assert entry["check"] == "app.monapp"

    # la constante remplacée : producteur ET consommateur suivent — le même
    # pipeline (check → catégorisation) reste cohérent sous le nouveau
    # wording, preuve qu'ils lisent la MÊME constante et pas deux chaînes
    monkeypatch.setattr(park_checks, "_DETAIL_FETCH_KO", "sonde wording fetch")
    finding2 = check_app_repo(app)
    assert finding2.detail.startswith("sonde wording fetch"), \
        "le détail du check suit la constante"
    plan2 = repair_engine.categorize([finding2], parc)
    assert [e["check"] for e in plan2["needs_approval"]] == ["app.monapp"], \
        "producteur et consommateur changent ENSEMBLE (une seule source)"

    # et l'ANCIEN wording (chaîne copiée en dur côté moteur) n'est plus
    # reconnu : la constante est bien l'unique clé de catégorisation
    vieu_x = Finding(check="app.monapp", ok=False,
                     detail="fetch origin impossible : erreur réseau")
    plan_vieux = repair_engine.categorize([vieu_x], parc)
    assert plan_vieux["needs_approval"] == [], \
        "la catégorisation lit la constante, plus une chaîne copiée en dur"


def test_categorize_app_branch_not_main_is_needs_approval(tmp_path):
    """R2 : app épinglée sur une branche non-main (ancêtre d'origin/main),
    checkout propre → needs_approval (« réalignement manuel »), JAMAIS un
    fast-forward silencieux d'une branche épinglée ; sur ``main`` →
    auto_safe (comportement existant, non régressé)."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")  # origin avance, HEAD local ancêtre
    _git("checkout", "-b", "hotfix-ancien", cwd=app)

    finding = check_app_repo(app)
    assert finding.ok is False
    assert "retard" in finding.detail, \
        "précondition : ancêtre d'origin/main (pas « divergent »)"

    plan = repair_engine.categorize([finding], parc)
    assert plan["auto_safe"] == [], \
        "branche épinglée non main : jamais auto_safe"
    (entry,) = plan["needs_approval"]
    assert entry["id"] == f"{finding.check}:{finding.detail[:64]}"
    assert "branche courante non main" in entry["detail"]
    assert "réalignement manuel" in entry["detail"]

    # non-régression : même app revenue sur main → auto_safe pull_ff_only
    _git("checkout", "main", cwd=app)
    plan_main = repair_engine.categorize([check_app_repo(app)], parc)
    assert plan_main["needs_approval"] == []
    (action,) = plan_main["auto_safe"]
    assert action["kind"] == "pull_ff_only"
    assert action["app"] == "monapp"


def test_cycle_stale_constant_documented_value():
    """Garde d'obsolescence d'un cycle ``running`` : la constante est
    désormais LOCALE au moteur repair (l'ancien couplage avec
    ``update_serve._JOB_STALE_AFTER`` a disparu avec le cycle legacy de
    mise à jour — tâche 14) et garde la même valeur (3900 s) : le
    comportement des cycles ne change pas."""
    assert repair_engine._CYCLE_STALE_AFTER == 3900.0


def test_history_rotates_when_large(tmp_path):
    """R5 : un ``history.jsonl`` > 1 Mo est renommé ``history.jsonl.1``
    avant le prochain append — le journal repart propre, l'historique est
    conservé (rotation, jamais troncature)."""
    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _state_dir(tmp_path)
    rdir = sd / "repair"
    rdir.mkdir(parents=True)
    vieux_journal = "x" * 1_000_001  # > 1_000_000 octets
    (rdir / "history.jsonl").write_text(vieux_journal, encoding="utf-8")

    result = repair_engine.run_repair(parc, state_dir=sd)
    assert result["state"] == "success"

    rotated = rdir / "history.jsonl.1"
    assert rotated.is_file(), "le journal trop gros a été renommé .1"
    assert rotated.read_text(encoding="utf-8") == vieux_journal, \
        "rotation = renommage, l'historique est intact"
    fresh = [line for line in (rdir / "history.jsonl")
             .read_text(encoding="utf-8").splitlines() if line.strip()]
    assert fresh, "le nouveau journal démarre avec le cycle courant"
    assert all({"at", "type"} <= set(json.loads(line)) for line in fresh)
    assert sum(1 for line in fresh
               if json.loads(line)["type"] == "cycle") == 1


def test_daemon_merge_does_not_clobber_fresher_disk_state(tmp_path):
    """R4a : le worker daemon fusionne ``log_path``/``tail`` dans
    ``repair/state.json`` SEULEMENT si l'état disque est toujours celui de
    SON cycle (``generated_at`` vu) — un état plus frais écrit entre-temps
    (one-shot du timer) n'est JAMAIS écrasé."""
    from hubctl_cli import update_serve

    parc = _make_parc(tmp_path)
    app, origin = _add_app(parc, tmp_path)
    _commit(origin, "release.txt", "v2")
    sd = _state_dir(tmp_path)
    log_path = sd / "repair-daemon.log"
    log_path.write_text("## cycle repair (daemon) — parc : x\n"
                        "## verdict : success\n", encoding="utf-8")

    # le cycle réel écrit par le moteur (comme le worker daemon le ferait)
    summary = repair_engine.run_repair(parc, state_dir=sd)
    assert summary["state"] == "success"
    seen = summary["generated_at"]

    # cas nominal : l'état disque est celui vu par le job → fusion posée
    assert update_serve._merge_repair_log(sd, log_path, seen) is True
    state = repair_engine.read_repair_state(sd)
    assert state["log_path"] == str(log_path)
    assert state["tail"] == ["## cycle repair (daemon) — parc : x",
                             "## verdict : success"]

    # un écrivain concurrent (one-shot du timer) écrit un état PLUS FRAIS
    concurrent = {k: v for k, v in repair_engine.read_repair_state(sd).items()
                  if k not in ("log_path", "tail")}
    concurrent["generated_at"] = "2099-01-01T00:00:00+00:00"
    update_serve._write_state(sd / "repair" / "state.json", concurrent)

    assert update_serve._merge_repair_log(sd, log_path, seen) is False, \
        "état disque plus frais : la fusion est refusée"
    state2 = repair_engine.read_repair_state(sd)
    assert state2["generated_at"] == "2099-01-01T00:00:00+00:00"
    assert "log_path" not in state2, "l'état plus frais n'a pas été écrasé"


def test_detached_head_submodule_align_runs_attached_defers(tmp_path):
    """``submodule_align`` : S'EXÉCUTE sur un déploiement (HEAD détaché) ;
    sur un checkout de développement (attaché) → différé, le worktree de
    dev n'est jamais débranché."""
    meta, hub, _hub_origin = _make_deployment(tmp_path)
    recorded = _rev_parse(meta, "HEAD:HUB_base")
    sd = _state_dir(tmp_path)

    # 1) déploiement : dérive du submodule → submodule_align appliqué
    _commit(hub, "drift.txt", "dérive du submodule")
    result = repair_engine.run_repair(meta, state_dir=sd)
    assert any(r["kind"] == "submodule_align" and r["status"] == "applied"
               for r in result["results"])
    assert _rev_parse(hub, "HEAD") == recorded, "réaligné sur le pointeur"
    assert _head_branch(hub) is None, "toujours un déploiement (détaché)"

    # 2) checkout de développement : dérive + HEAD attaché → différé
    _git("checkout", "-b", "dev", cwd=hub)
    _commit(hub, "dev.txt", "travail dev local")
    result2 = repair_engine.run_repair(meta, state_dir=sd)
    assert not any(r["kind"] in ("submodule_align", "checkout_main_meta")
                   for r in result2["results"])
    assert _rev_parse(hub, "HEAD") != recorded, "le dev n'a pas été réaligné"
    state2 = repair_engine.read_repair_state(sd)
    assert any(p["check"] == "hub_base.pointer" for p in state2["pending"])
    assert any(p["check"] == "meta.gitlink_clean" for p in state2["pending"])
