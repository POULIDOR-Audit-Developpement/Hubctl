# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Point d'entrée du moteur — ``hubctl engine run <job-id>`` (tâche 12 du
plan « refonte du système de mise à jour », spec §6, §8 et §19).

Chaque job tourne dans un SOUS-PROCESSUS neuf lancé par le démon
(``update_serve.engine_spawn``) : le code du job suit toujours le disque
après une bascule — fin du « le démon garde son ancien code ». Ce module
charge TOUT en tête de fichier (aucun import différé dans les modules
``engine_*``, spec §7) : la bascule remplace les fichiers du parc sous les
pieds du job, le code en mémoire ne mélange jamais deux versions.

Passage de témoin (spec §19) : quand un job de mise à jour du Hub a fait
changer le code de hubctl sur disque, il écrit son verdict au journal puis
arrête son démon père — le ``Restart=on-failure`` déjà présent dans
l'unité (INCHANGÉE) relance le code neuf, qui rattache le journal. Le
témoin est déclenché par le JOB, jamais par le démon ; l'ouvrier du démon
ne pose AUCUN timeout global — le job applique ses propres budgets
(``engine_proc.Budgets``), et une coupure est rattrapée par la reprise du
démon au redémarrage (``update_serve.recover_jobs``).

Dispatch par ``kind`` (livraison 2, tâche 11 ; retour manuel : livraison 4,
tâche 1) : ``hub`` pilote la transaction du Hub (``engine_tx.HubTx``), ``app``
celle d'une app (``engine_tx.AppTx`` : mise à jour ou installation selon le
mode de la requête), ``rollback`` le retour manuel d'une mise à jour depuis
le point de restauration conservé du job d'origine (``request.restore_of`` :
Hub ou app selon le kind D'ORIGINE, cf. ``engine_tx.rollback_tx``) — toutes
avec les exécuteurs réels du moteur ; tout autre ``kind`` finit ``failed``.

Retours de :func:`run_job` (contrat du démon) : 0 si ``succeeded``,
3 si ``rolled_back``, 1 sinon ; 2 si le job est inconnu du journal.
"""
import os
import signal
from pathlib import Path

from hubctl_cli import engine_host, engine_journal, engine_proc, engine_tx
from hubctl_cli import hub_state
from hubctl_cli.engine_git import code_fingerprint

PARENT_PID_ENV = "HUBCTL_ENGINE_PARENT_PID"
FINGERPRINT_ENV = "HUBCTL_ENGINE_FINGERPRINT"


def handover() -> None:
    """Passage de témoin au démon (spec §19) — ne lève JAMAIS.

    Si ``HUBCTL_ENGINE_PARENT_PID`` est posé (le job a été lancé par le
    démon) et que l'empreinte du code de hubctl_cli VIVANT sur disque
    (``code_fingerprint`` du dossier de ce module) diffère de
    ``HUBCTL_ENGINE_FINGERPRINT`` (l'empreinte notée par le démon au
    moment du spawn), alors le code a changé sous les pieds du père : le
    job tue son père (SIGKILL) et ``Restart=on-failure`` relance le code
    neuf, qui rattache le journal sur disque. Toute condition manquante
    (hors démon, empreinte de référence absente, pid illisible) ou tout
    échec (ProcessLookupError…) est ignoré : le verdict du job est déjà
    écrit au journal, rien ne doit le masquer.
    """
    try:
        pid_raw = os.environ.get(PARENT_PID_ENV)
        expected = os.environ.get(FINGERPRINT_ENV)
        if not pid_raw or not expected:
            return
        pkg_dir = Path(__file__).resolve().parent
        if code_fingerprint(pkg_dir) == expected:
            return  # code inchangé : le démon continue de servir
        os.kill(int(pid_raw), signal.SIGKILL)
    except (ValueError, OSError):
        return


def run_job(job_id: str, *, state_root: Path | None = None) -> int:
    """Exécute le job ``<job-id>`` du journal (contrat du démon, tâche 12).

    Charge le job (inconnu → 2, sans rien écrire) puis dispatche sur son
    ``kind`` (livraison 2, tâche 11 ; retour manuel : livraison 4) :

    - ``hub`` : la transaction du Hub (``engine_tx.HubTx``), pilotée par
      ``engine_tx.execute`` ;
    - ``app`` : la transaction d'app (``engine_tx.AppTx``), pilotée par
      ``engine_tx.execute_app`` — mise à jour ou installation selon le mode
      de la requête ; une requête sans identité complète finit ``failed``
      (raison ``identity``, message clair) avant toute transaction ;
    - ``rollback`` : le retour manuel d'une mise à jour (livraison 4) — la
      transaction est :class:`HubTx` ou :class:`AppTx` selon le kind du job
      d'origine (``request.restore_of``, résolu par
      ``engine_tx.rollback_tx``) et le pilote ``engine_tx.execute_manual_rollback``
      rejoue le flux de restauration depuis la copie de son point ;
    - tout autre ``kind`` : ``failed`` et retour 1 (cette livraison ne couvre
      que le Hub, les apps et leur retour manuel).

    Les deux transactions reçoivent les exécuteurs réels du moteur et les
    budgets lus dans l'environnement ; le ``dry_run`` demandé voyage dans la
    demande du job (``request``). Toute exception inattendue → ``failed``
    (``rollback_failed`` si l'état était ``rolling_back`` — jamais pour une
    installation, qui n'a pas de retour arrière) avec la cause dans
    ``error`` — le journal reste la source de vérité, jamais une trace
    Python. Au verdict, les durées par étape sont agrégées des événements et
    écrites sans nouvel événement (livraison 5, tâche 6 ; spec §15) — les
    échecs très précoces (``kind`` non géré, requête sans identité) rendent
    la main avant : leurs ``timings`` restent ``{}``, dégradation sobre que
    le front sait rendre.

    Retour : 0 si ``succeeded``, 3 si ``rolled_back``, 1 sinon ; le
    passage de témoin est tenté après l'état terminal.
    """
    # Le démon tourne avec UMask=0077 (unité systemd durcie). Le JOB, lui,
    # crée des fichiers du parc et des images : clones et worktrees de
    # l'espace de travail — dont les images sont construites — et, à
    # l'installation, l'arbre de l'app déplacé dans APPS/. Nés sous 0077,
    # ils arrivaient en 0600 : l'api d'une app y tourne en utilisateur non
    # root et ne pouvait pas lire son propre code (recette VM du 08/12).
    # Umask d'un déploiement fait à la main ; ce qui doit rester privé —
    # le ``.env``, le dump, sa sauvegarde — l'est par un chmod explicite.
    os.umask(0o022)
    base = (Path(state_root) if state_root is not None
            else engine_journal.state_root())
    journal = engine_journal.journal_root(base)
    try:
        job = engine_journal.read_job(journal, job_id)
    except engine_journal.JobNotFoundError:
        return 2
    kind = str(job.get("kind") or "")
    request = dict(job.get("request") or {})
    transaction = {  # kind → (classe de la transaction, pilote du job)
        "hub": (engine_tx.HubTx, engine_tx.execute),
        "app": (engine_tx.AppTx, engine_tx.execute_app),
        "rollback": (engine_tx.rollback_tx, engine_tx.execute_manual_rollback),
    }.get(kind)
    if transaction is None:
        engine_journal.set_state(
            journal, job_id, "failed",
            error=f"kind non géré par cette livraison : {job.get('kind')!r}")
        return 1
    if kind == "app":
        # le moteur ne devine jamais : sans identité complète, aucun dossier
        # d'app n'est même nommé — refus explicite avant la transaction
        problem = engine_tx.app_request_problem(request)
        if problem is not None:
            engine_tx.fail_without_transaction(journal, job_id, problem)
            return 1
    transaction_class, execute = transaction
    install = kind == "app" and engine_tx.is_install_request(request)
    tx = transaction_class(
        parc_root=hub_state.PARC_ROOT,
        state_root=base,
        job=job,
        run=engine_proc.run,
        probe=engine_proc.probe_json,
        host_check=engine_host.host_steps,
        budgets=engine_proc.Budgets.from_env(),
        dry_run=bool(request.get("dry_run")),
    )
    try:
        execute(tx)
    except Exception as error:  # toute exception inattendue : verdict explicite
        # une installation n'a pas de retour arrière : l'échec de son
        # annulation reste un échec d'installation, jamais un état « rollback »
        rolling_back = str(tx.job.get("state")) == "rolling_back"
        state = "rollback_failed" if rolling_back and not install else "failed"
        engine_journal.set_state(journal, job_id, state, error=str(error))
    # les durées par étape, du verdict (livraison 5, tâche 6 ; spec §15) :
    # écrit SANS événement — le state final y est terminal, la passation suit
    engine_journal.record_timings(journal, job_id)
    handover()
    final = str(engine_journal.read_job(journal, job_id).get("state") or "")
    if final == "succeeded":
        return 0
    if final == "rolled_back":
        return 3
    return 1
