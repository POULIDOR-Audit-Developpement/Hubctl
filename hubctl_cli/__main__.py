# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from __future__ import annotations
import argparse
import sys
from pathlib import Path

from rich.console import Console
from rich.text import Text

from hubctl_cli import actions, animation, atelier_serve, engine, menu, update_serve
from hubctl_cli.actions import (
    action_start_all, action_stop_all, action_restart, action_update_all, action_update,
    action_atelier, action_atelier_close_all, action_bootstrap, action_vpn,
    action_doctor, action_repair, action_uninstall, action_app_install, action_app_remove,
    action_apps_scan, action_rollback,
)
from hubctl_cli.canvas import Canvas
from hubctl_cli.coffre import Vault
from hubctl_cli.vault_manager import (
    VaultManager, restore_all, export_vault, import_vault,
    app_list, app_set_url,
)
from hubctl_cli import hub_state, keys
from hubctl_cli.park_export import export_park
from hubctl_cli.park_restore import restore_park


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hubctl", description="Menu CLI de pilotage du hub POULIDOR.")
    p.add_argument("--no-anim", action="store_true", help="Desactiver l'animation de chargement.")
    p.add_argument("--dry-run", action="store_true", dest="global_dry_run",
                   help="Imprimer les commandes sans les executer.")

    devprod = p.add_mutually_exclusive_group()
    devprod.add_argument("--dev", action="store_true", dest="dev", help="Forcer le mode DEV")
    devprod.add_argument("--prod", action="store_true", dest="prod", help="Forcer le mode PROD")

    sub = p.add_subparsers(dest="command", help="Commandes")

    # start — demarrer tout
    start_parser = sub.add_parser("start", help="Demarrer le Hub et/ou les apps")
    start_parser.add_argument("target", nargs="?", default="all",
                              choices=["all", "prod", "dev"])

    # restart — recharger la configuration (recreate) et relancer
    sub.add_parser("restart",
                   help="Recharger la configuration (.env) et relancer le Hub et les apps actives "
                        "(recreate : un simple restart ne relit pas le .env)")

    # stop — arreter tout
    stop_parser = sub.add_parser("stop", help="Arreter toutes les apps et le Hub")
    stop_parser.add_argument("target", nargs="?", default="all",
                             choices=["all", "prod", "dev"])

    # update — mise à jour ciblée
    update_parser = sub.add_parser(
        "update",
        help="Mise à jour ciblée par le moteur de jobs : hub, app <slug>, "
             "plusieurs apps, tout (\"*\"/all), ou apps-scan (adoption du parc)",
        description=(
            "Mise à jour ciblée — un seul chemin de code : le moteur de jobs.\n"
            "\n"
            "Formes :\n"
            "  hubctl update hub                  # Hub seul\n"
            "  hubctl update app <slug> [--yes]   # une app (slug APP_SLUG)\n"
            "  hubctl update <slug> [<slug>…]     # plusieurs apps, l'une après l'autre\n"
            "  hubctl update hub <slug>           # le Hub, puis les apps\n"
            "  hubctl update \"*\"                  # Hub + toutes les apps gérées (alias : all)\n"
            "  hubctl update apps-scan            # rapport d'adoption du parc (lecture seule)\n"
            "\n"
            "--dry-run est une option globale de hubctl (avant la commande)."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    update_parser.add_argument("targets", nargs="*", metavar="CIBLE",
                               help='hub | app <slug> | <slug app> | "*" ou all '
                                    '(Hub + toutes les apps gérées) | apps-scan')
    update_parser.add_argument("--serve", action="store_true", dest="update_serve", default=False,
                               help="Lancer le serveur hôte de mise à jour (bind 127.0.0.1 par défaut, cf. --host) : "
                                    "GET /health, GET /update/status, POST /update/run, "
                                    "GET /update/job")
    update_parser.add_argument("--port", type=int, dest="update_port", default=8778, metavar="PORT",
                               help="Avec --serve : port d'écoute (défaut : 8778)")
    update_parser.add_argument("--host", dest="update_host", default="127.0.0.1", metavar="HOST",
                               help="Avec --serve : interface d'écoute (défaut : 127.0.0.1). "
                                    "Ex : la passerelle docker0 (ip -4 addr show docker0 — PAS "
                                    "toujours 172.17.0.1, cf. pools du daemon) pour être joignable "
                                    "des conteneurs via host.docker.internal, sans exposition LAN")
    update_parser.add_argument("--token-file", type=Path, dest="update_token_file", default=None,
                               metavar="CHEMIN",
                               help="Avec --serve : fichier du token d'auth X-Atelier-Token "
                                    "(défaut : ~/.config/hubctl/atelier_token)")
    # Tâche 15 : `update hub` devient client du moteur ; la source des
    # mises à jour se configure sur l'hôte en attendant le réglage côté
    # Hub (livraison 4). Le PAT ne va JAMAIS dans argv ni dans un journal.
    update_parser.add_argument("--yes", dest="update_yes", action="store_true", default=False,
                               help="Approuver le plan sans confirmation interactive "
                                    "(requis hors terminal interactif)")
    update_parser.add_argument("--set-source", dest="update_set_source", default=None, metavar="URL",
                               help="Sans cible : enregistrer la source des mises à jour "
                                    "(update_source.json sous ~/.config/hubctl) — "
                                    "défaut : origin du méta vivant, en HTTPS")
    update_parser.add_argument("--set-source-pat-stdin", dest="update_set_source_pat_stdin",
                               action="store_true", default=False,
                               help="Avec --set-source : lire le PAT sur stdin "
                                    "(update_source.pat, mode 0600 — jamais en argv ni en journal)")
    update_parser.add_argument("--show-source", dest="update_show_source", action="store_true",
                               default=False,
                               help="Sans cible : afficher la source configurée "
                                    "(la valeur du PAT n'est jamais affichée)")

    # rollback — retour manuel (livraison 5, tâche 5) : depuis le dernier
    # point de restauration conservé, le même moteur que le centre (spec
    # §13). Sans --confirm : les pertes seulement, rien n'est soumis.
    rollback_parser = sub.add_parser(
        "rollback",
        help="Retour manuel d'un sujet (hub ou app) depuis son dernier "
             "point de restauration conservé — exige --confirm",
        description=(
            "Retour manuel — le même moteur que le centre de mises à jour.\n"
            "\n"
            "Formes :\n"
            "  hubctl rollback hub               [--confirm] [--yes]\n"
            "  hubctl rollback <slug>            [--confirm] [--yes]\n"
            "\n"
            "L'origine (dernière mise à jour réussie avec point conservé) est "
            "lue dans le journal du démon ; sans --confirm, la commande "
            "n'affiche que les pertes (§13) et ne soumet rien."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    rollback_parser.add_argument("target", metavar="CIBLE",
                                 help="hub | <slug de l'app>")
    rollback_parser.add_argument("--confirm", dest="rollback_confirm",
                                 action="store_true", default=False,
                                 help="Confirmer le retour arrière (sans lui, "
                                      "la commande affiche les pertes et ne "
                                      "soumet rien)")
    rollback_parser.add_argument("--yes", dest="rollback_yes",
                                 action="store_true", default=False,
                                 help="Parité avec update : un retour manuel "
                                      "n'attend jamais d'approbation du "
                                      "moteur")

    # engine — point d'entrée INTERNE du moteur de jobs (tâche 12) : le
    # démon lance chaque job dans un sous-processus neuf `hubctl engine
    # run <id>` — pas un flux utilisateur, aucune page d'aide détaillée.
    engine_parser = sub.add_parser(
        "engine",
        help="Point d'entrée interne du moteur de jobs (usage interne)")
    engine_sub = engine_parser.add_subparsers(dest="engine_command")
    engine_run_parser = engine_sub.add_parser(
        "run",
        help="Exécute le job <job-id> du journal (soumis par le démon update)")
    engine_run_parser.add_argument("job_id", metavar="JOB_ID",
                                   help="Identifiant du job (~/.config/hubctl/journal/<id>/)")

    # doctor — diagnostic des clones du parc
    doctor_parser = sub.add_parser(
        "doctor",
        help="Diagnostic des clones (méta, HUB_base, apps) : divergences, saleté git")
    doctor_parser.add_argument("--fix", dest="doctor_fix", action="store_true",
                               help="Appliquer les remèdes sûrs (réalignement HUB_base, "
                                    "branches mergées)")
    doctor_parser.add_argument("--yes", dest="doctor_yes", action="store_true",
                               help="Appliquer sans confirmation interactive")

    # repair — auto-réparation one-shot du parc (bloc cloné de doctor)
    repair_parser = sub.add_parser(
        "repair",
        help="Auto-reparation du parc : applique les remedes sures du doctor "
             "(pull fast-forward des apps propres, branches mergees, "
             "submodules en deploiement), journalise le reste en attente")
    repair_parser.add_argument("--yes", dest="repair_yes", action="store_true",
                               help="Appliquer sans confirmation interactive")

    # uninstall — retrait de la dette système (bloc cloné de doctor/repair)
    uninstall_parser = sub.add_parser(
        "uninstall",
        help="Retirer la dette systeme de l'installation : unites systemd, "
             "etat ~/.config/hubctl, marker shell — JAMAIS les volumes/DB "
             "docker (export/backup recommande avant : hubctl vault backup_all)",
        description="Retire la dette systeme par niveaux : --units (unites "
                    "systemd), --state (etat ~/.config/hubctl), --shell "
                    "(marker bashrc) — sans drapeau de niveau : les 3 "
                    "niveaux. JAMAIS les volumes/DB docker.")
    uninstall_parser.add_argument("--yes", dest="uninstall_yes", action="store_true",
                                  help="Appliquer sans confirmation interactive "
                                       "(ne court-circuite PAS la garde "
                                       "conteneurs Hub actifs)")
    uninstall_parser.add_argument("--units", dest="uninstall_units", action="store_true",
                                  help="Ne traiter que les unites systemd "
                                       "(hubctl-atelier/update/repair + timer, "
                                       "runners CI)")
    uninstall_parser.add_argument("--state", dest="uninstall_state", action="store_true",
                                  help="Ne traiter que l'etat ~/.config/hubctl")
    uninstall_parser.add_argument("--shell", dest="uninstall_shell", action="store_true",
                                  help="Ne traiter que le marker shell (~/.bashrc "
                                       "+ ~/.config/poulidor/parc.sh)")
    uninstall_parser.add_argument("--force", dest="uninstall_force", action="store_true",
                                  help="Forcer malgre des conteneurs Hub actifs "
                                       "(hubctl refuse la desinstallation a chaud)")

    # atelier
    atelier_parser = sub.add_parser(
        "atelier", help="Creer, mettre a jour, deployer en prod ou supprimer l'atelier d'une app")
    atelier_parser.add_argument("app", nargs="?", default=None,
                                help="Slug de l'app (omettre avec --close-all)")
    majprod = atelier_parser.add_mutually_exclusive_group()
    majprod.add_argument("--maj", action="store_true", dest="atelier_maj", default=False,
                         help="Mettre a jour l'atelier : git fetch + checkout + rebuild -ws")
    majprod.add_argument("--prod", action="store_true", dest="atelier_prod", default=False,
                         help="Deployer origin/main en prod puis supprimer l'atelier")
    majprod.add_argument("--close-all", action="store_true", dest="atelier_close_all", default=False,
                         help="Fermer TOUS les ateliers actifs (confirmation globale, ou --yes pour scripter)")
    majprod.add_argument("--serve", action="store_true", dest="atelier_serve", default=False,
                         help="Lancer le mini-serveur hôte atelier (bind 127.0.0.1 par défaut, cf. --host) : "
                              "GET /health, GET /atelier/list, POST /atelier/close-all, "
                              "GET /vault/status, POST /vault/backup")
    atelier_parser.add_argument("--port", type=int, dest="atelier_port", default=8777, metavar="PORT",
                                help="Avec --serve : port d'écoute (défaut : 8777)")
    atelier_parser.add_argument("--host", dest="atelier_host", default="127.0.0.1", metavar="HOST",
                                help="Avec --serve : interface d'écoute (défaut : 127.0.0.1). "
                                     "Ex : la passerelle docker0 (ip -4 addr show docker0 — PAS "
                                     "toujours 172.17.0.1, cf. pools du daemon) pour être joignable "
                                     "des conteneurs via host.docker.internal, sans exposition LAN")
    atelier_parser.add_argument("--token-file", type=Path, dest="atelier_token_file", default=None,
                                metavar="CHEMIN",
                                help="Avec --serve : fichier du token d'auth X-Atelier-Token "
                                     "(défaut : ~/.config/hubctl/atelier_token)")
    atelier_parser.add_argument("--yes", action="store_true", dest="atelier_yes", default=False,
                                help="Sans confirmation interactive : fermeture (--close-all) "
                                     "ou montage du groupe atelier")
    atelier_parser.add_argument("--solo", action="store_true", dest="atelier_solo", default=False,
                                help="Montage mono-app historique : ne monter QUE l'app demandee, "
                                     "sans la bulle de dependances (sans --solo : groupe complet)")
    atelier_parser.add_argument("--ref", default=None, metavar="REF",
                                help="Branche ou tag a tester avec --maj (defaut: main)")

    # init — bootstrap
    init_parser = sub.add_parser(
        "init",
        help="Bootstrap automatique du Hub (genere .env, demarre, verifie la sante) ; relancable : reprend une install existante (sans --force, le .env est conserve)",
        description=(
            "Bootstrap du Hub, relançable sans risque. Si le .env est absent : installation "
            "complète (secrets générés, démarrage, santé). S'il existe déjà : reprise — init "
            "reprend l'installation en conservant le .env tel quel (aucun prompt, aucun secret "
            "régénéré) et remonte la pile. Avec --force : régénère le .env (mots de passe, "
            "clé Fernet) après un avertissement explicite."))
    init_parser.add_argument("--force", action="store_true",
                             help="Régénère le .env existant de zéro (avertissement explicite : les personnalisations et les secrets qu'il porte sont perdus)")

    # export — export parc
    export_parser = sub.add_parser("export", help="Exporter tout le parc dans une archive tar.gz")
    export_parser.add_argument("--app", default=None, help="Exporter une seule app (slug)")
    export_parser.add_argument("--no-encrypt", action="store_true",
                               help="Produire une archive tar.gz non chiffree (legacy, secrets en clair)")
    export_parser.add_argument("--passphrase-stdin", action="store_true",
                               help="Lire la passphrase d'archive depuis stdin (CI/DR)")

    # restore — restore parc
    restore_parser = sub.add_parser("restore", help="Restaurer le parc depuis une archive (Hub vierge uniquement)")
    restore_parser.add_argument("archive", help="Chemin vers l'archive park-*.tar.gz")
    restore_parser.add_argument("--passphrase-stdin", action="store_true",
                                help="Lire la passphrase d'archive depuis stdin (CI/DR)")

    # pra-restore — assistant PRA
    pra_parser = sub.add_parser(
        "pra-restore",
        help="Restauration PRA depuis un kit (coffre + dernier snapshot)")
    pra_parser.add_argument("kit", nargs="?", default=None,
                            help="Chemin du kit PRA (scan auto si omis)")
    pra_parser.add_argument("--snapshot", default=None,
                            help="Nom ou chemin du snapshot à restaurer (défaut: plus récent du kit)")
    pra_parser.add_argument("--apps", default=None,
                            help="all | none | slugs CSV (défaut: interactif). Scriptable : "
                                 "ADMIN_PASSWORD=… ./hubctl pra-restore ~/kit --yes --force --apps all")
    pra_parser.add_argument("--admin-user", default=None,
                            help="Login admin pour la réinjection (défaut: ADMIN_USERNAME/.env/admin)")
    pra_parser.add_argument("--yes", action="store_true", help="Saute les confirmations")
    pra_parser.add_argument("--force", action="store_true",
                            help="Autoriser même sur un parc non vide (re-PRA)")
    pra_parser.add_argument("--dry-run", action="store_true",
                            help="Afficher le plan sans rien exécuter")

    # debug
    debug_parser = sub.add_parser("debug", help="Agent de debug Granite/Ollama")
    debug_parser.add_argument("app", nargs="?", default=None, help="Application cible")
    debug_parser.add_argument("--rw", action="store_true", help="Mode semi-auto")
    debug_parser.add_argument("--setup", action="store_true", help="Installer Ollama et Granite")
    debug_parser.add_argument("--model", choices=["8b", "2b"], default=None, help="Forcer le modele")
    debug_parser.add_argument("--off", action="store_true", help="Desactiver l'agent")
    debug_parser.add_argument("--status", action="store_true", help="Verifier la disponibilite")

    # vpn
    vpn_parser = sub.add_parser("vpn", help="Gestion WireGuard (sync, status, on, off)")
    vpn_parser.add_argument("action", choices=["sync", "status", "on", "off"], help="Action VPN")

    # vault
    vault_parser = sub.add_parser("vault", help="Gestion du coffre chiffre")
    vault_sub = vault_parser.add_subparsers(dest="vault_action")
    vault_sub.add_parser("backup", help="Synchroniser et sauvegarder le coffre")
    vault_sub.add_parser("restore", help="Restaurer les .env depuis le coffre")
    vault_sub.add_parser("status", help="Verifier les divergences")
    vault_export_parser = vault_sub.add_parser("export", help="Exporter le coffre")
    vault_export_parser.add_argument("dest", help="Chemin de destination")
    vault_import_parser = vault_sub.add_parser("import", help="Importer un coffre")
    vault_import_parser.add_argument("src", help="Chemin source")

    vault_app = vault_sub.add_parser("app", help="Apps dans le coffre")
    app_sub = vault_app.add_subparsers(dest="app_action")
    app_sub.add_parser("list", help="Lister les apps avec git_url et version")
    set_url = app_sub.add_parser("set-url", help="Modifier le git URL d'une app")
    set_url.add_argument("slug")
    set_url.add_argument("url")

    # jwt — trousseau de clés JWT
    jwt_parser = sub.add_parser("jwt", help="Trousseau de clés JWT (rotation, révocation)")
    jwt_sub = jwt_parser.add_subparsers(dest="jwt_action")
    jwt_sub.add_parser("keys", help="Lister le trousseau")
    jwt_sub.add_parser("rotate", help="Rotater la clé de signature (overlap 24 h)")
    jwt_revoke = jwt_sub.add_parser("revoke", help="Révoquer une clé (mode compromission)")
    jwt_revoke.add_argument("--kid", required=True)
    jwt_cleanup = jwt_sub.add_parser("cleanup", help="Supprimer les PEM archivés/révoqués anciens")
    jwt_cleanup.add_argument("--older-than-months", type=int, default=12)

    # app — installation/suppression d'une application du parc (une commande,
    # l'app tourne). Aide entièrement en français : -h/--help est redéfini
    # (texte argparse par défaut en anglais).
    def _aide_fr(parser):
        parser.add_argument("-h", "--help", action="help", default=argparse.SUPPRESS,
                            help="afficher ce message d'aide et quitter")

    app_parser = sub.add_parser(
        "app", add_help=False, help="Installer ou supprimer une application du parc",
        description="Commandes relatives aux applications du parc :\n"
                    "  hubctl app install <url-git>…\n"
                    "  hubctl app remove <slug>")
    _aide_fr(app_parser)
    app_sub = app_parser.add_subparsers(dest="app_command", metavar="COMMANDE")
    install_parser = app_sub.add_parser(
        "install", add_help=False,
        help="Installer une application et ses dépendances par le moteur de mise à "
             "jour : fiche approuvée, job d'installation, certificat",
        description=(
            "Installation d'une application du parc en une commande.\n\n"
            "Pour chaque URL git, dans cet ordre :\n"
            "1. Côté Hub : ports alloués, puis fiche créée et approuvée au registre "
            "du Hub.\n"
            "2. Côté moteur : un job du moteur de mise à jour — clone de la source, "
            ".env généré (secrets générés par le moteur, jamais demandés ni "
            "affichés), images du socle garanties, construction, démarrage, porte de "
            "santé. Le plan est affiché, puis confirmé.\n"
            "3. Toujours dans le job, après la porte de santé : certificat signé "
            "par la CA du Hub (relance de l'api puis du frontend), "
            "synchronisation du coffre — au mieux : un échec de cette "
            "finalisation est un avertissement au verdict, l'app reste "
            "installée.\n\n"
            "Les dépendances déclarées dans depends.yaml sont installées d'abord, "
            "chacun par son propre job (leur URL est résolue au registre du Hub, "
            "jeton admin).\n\n"
            "Mot de passe admin du Hub : HUBCTL_ADMIN_PASSWORD, sinon ADMIN_PASSWORD "
            "de HUB_base/.env, sinon saisie masquée (terminal interactif). Sans mot de "
            "passe, l'installation s'arrête avant toute fiche.\n\n"
            "--dry-run (option globale : hubctl --dry-run app install …) : simulation "
            "pure — aucun clone, aucune fiche, aucun job.\n\n"
            "Un échec après le démarrage défait l'installation (conteneurs arrêtés, "
            "volumes conservés, dossier retiré) : il n'y a pas d'état antérieur à "
            "restaurer."),
        epilog=(
            "Code de sortie : 0 si toutes les apps demandées répondent ; 1 échec "
            "(Hub, job ou dépendance) ; 2 confirmation refusée ; 4 moteur injoignable "
            "(ou ancien démon)."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _aide_fr(install_parser)
    install_parser.add_argument(
        "urls", nargs="+", metavar="URL_GIT",
        help="URL git de l'app à installer (plusieurs possibles)")
    install_parser.add_argument(
        "--no-deps", dest="no_deps", action="store_true",
        help="Ne pas installer les dépendances déclarées dans depends.yaml (avertissement)")
    install_parser.add_argument(
        "--yes", dest="install_yes", action="store_true",
        help="Aucune confirmation (défaut effectif sans terminal interactif)")

    remove_parser = app_sub.add_parser(
        "remove", add_help=False,
        help="Supprimer une app du parc : backup, compose down -v, dossier retiré",
        description=(
            "Suppression d'une application du parc.\n\n"
            "Plan : docker compose down -v (conteneurs + volumes), backup tar.gz du "
            "dossier dans backups/ du parc (best-effort), suppression du dossier "
            "APPS/<slug>.\n\n"
            "Confirmation interactive [O/n] en terminal interactif ; en non-interactif "
            "(script, cron, pipe) --yes est requis — sans lui la commande refuse de "
            "rien faire. --dry-run affiche le plan sans rien exécuter.\n\n"
            "Code de sortie : 0 si l'app est supprimée (ou plan simulé), 1 sinon."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _aide_fr(remove_parser)
    remove_parser.add_argument(
        "slug", metavar="SLUG",
        help="Slug de l'app à supprimer (dossier APPS/<slug>)")
    remove_parser.add_argument(
        "--yes", dest="remove_yes", action="store_true",
        help="Supprimer sans confirmation (requis en non-interactif)")
    remove_parser.add_argument(
        "--dry-run", dest="remove_dry_run", action="store_true",
        help="Afficher le plan sans rien exécuter")

    # socle — build local des images de base, statut flotte
    socle_parser = sub.add_parser("socle", help="Socle HUBsocle : build des images de base, statut flotte")
    socle_sub = socle_parser.add_subparsers(dest="socle_cmd")
    socle_build_p = socle_sub.add_parser("build", help="Construire les images poulidor/socle-{api,web} (local)")
    socle_build_p.add_argument("--force", action="store_true", help="Reconstruire même si le tag existe")
    socle_sub.add_parser("status", help="Version socle par app (drift flotte)")

    # docker — daemon : pools d'adresses (F14, anti-saturation networks)
    docker_parser = sub.add_parser(
        "docker", help="Daemon Docker : pools d'adresses (anti-saturation networks)")
    docker_sub = docker_parser.add_subparsers(dest="docker_cmd")
    docker_setup_p = docker_sub.add_parser(
        "setup-pools", help="Configurer default-address-pools dans /etc/docker/daemon.json")
    docker_setup_p.add_argument("--yes", action="store_true", help="Appliquer sans confirmation")
    docker_sub.add_parser("check", help="Vérifier si les pools recommandés sont en place")

    return p


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _tty_password_prompt():
    """Saisie masquée du mot de passe admin du Hub (terminal interactif uniquement).

    Retourne le callable attendu par `action_app_install(prompt_password=…)`. Le
    mot de passe n'est ni mémorisé, ni écrit, ni journalisé — il ne sert qu'au
    login, et une saisie vide laisse l'app « en attente d'approbation ».
    """
    import getpass
    return lambda: getpass.getpass(
        "🔑 Mot de passe admin du Hub — approuve l'app (vide : laisser en attente) : ")


def _tty_confirm(message: str) -> bool:
    """Confirmation en terminal interactif (Entrée = oui). Entrée fermée → non."""
    try:
        answer = input(f"{message} : ").strip().lower()
    except EOFError:
        return False
    return answer in ("", "o", "oui", "y", "yes")


def _update_mode(args) -> str:
    """Mode pour `update` : EXPLICITE uniquement (plan Task 4 + revue I4).

    Jamais l'auto-détection atelier : un `.workshop.env` résiduel ne doit
    pas basculer un Hub de prod en `up-dev`. Défaut : prod.
    """
    import os
    if getattr(args, "dev", False):
        return "dev"
    if getattr(args, "prod", False):
        return "prod"
    env = os.environ.get("HUBCTL_MODE", "").lower()
    if env in ("dev", "prod"):
        return env
    return "prod"


def _resolve_mode(args) -> str:
    import os
    from hubctl_cli.hub_state import auto_detect_mode, set_mode
    if getattr(args, "dev", False):
        mode = "dev"
    elif getattr(args, "prod", False):
        mode = "prod"
    elif os.environ.get("HUBCTL_MODE", "").lower() in ("dev", "prod"):
        mode = os.environ["HUBCTL_MODE"].lower()
    else:
        mode = auto_detect_mode()
    set_mode(mode)
    return mode


def _print_update_usage(console) -> None:
    """`hubctl update` sans cible : affiche l'usage, n'exécute rien."""
    console.print("[yellow]hubctl update requiert au moins une cible — rien n'a été exécuté.[/yellow]")
    console.print("[bold]Usage :[/bold]")
    console.print("  hubctl update hub               # Hub seul (moteur de jobs)")
    console.print("  hubctl update app <slug>        # une app (slug APP_SLUG), par le moteur")
    console.print("  hubctl update monapp autreapp   # plusieurs cibles, l'une après l'autre")
    console.print("  hubctl update hub monapp        # le Hub, puis les apps")
    console.print('  hubctl update "*"               # Hub + toutes les apps gérées (alias : all)')
    console.print("  hubctl update apps-scan         # rapport d'adoption du parc (lecture seule)")


def _poll_quit() -> bool:
    k = keys.read_key(sys.stdin.fileno(), timeout=0.5)
    if k is None:
        return False
    if isinstance(k, (keys.KeyEsc, keys.KeyCtrlC)):
        return True
    return False


def _unlock_vault_cli(vault, console) -> bool:
    """Déverrouille le coffre pour `hubctl vault …` : clé locale d'abord,
    puis saisie manuelle (3 essais, migration de la clé au succès)."""
    from getpass import getpass
    if not vault.is_locked:
        return True
    if vault.unlock_stored():
        return True
    for attempt in range(3):
        pw = getpass("🔐 Passphrase du coffre : ")
        if vault.unlock(pw):
            try:
                vault.store_passphrase(pw)
            except OSError:
                pass  # non bloquant
            return True
        console.print("[red]Passphrase incorrecte.[/red]" if attempt < 2 else "")
    console.print("[red]❌ 3 tentatives echouees. Abandon.[/red]")
    return False


def _run(args) -> int:
    interactive = _interactive()
    global_dry_run = getattr(args, "global_dry_run", False)

    # ── Commandes non-interactives ──

    if args.command == "export":
        try:
            passphrase = None
            if not args.no_encrypt:
                if args.passphrase_stdin:
                    passphrase = sys.stdin.readline().rstrip("\n")
                    if not passphrase:
                        print("❌ Passphrase vide recue sur stdin. Refus de produire "
                              "une archive 'chiffree' par une passphrase vide.")
                        return 1
                elif sys.stdin.isatty():
                    import getpass
                    passphrase = getpass.getpass("🔐 Passphrase d'archive : ")
                    confirm = getpass.getpass("🔐 Confirmer : ")
                    if passphrase != confirm:
                        print("❌ Les passphrases ne correspondent pas.")
                        return 1
                else:
                    print("❌ Aucune passphrase fournie. Utilisez --passphrase-stdin "
                          "ou --no-encrypt pour une archive en clair.")
                    return 1
            export_park(app_slug=args.app, encrypt=not args.no_encrypt, passphrase=passphrase)
            return 0
        except Exception as e:
            print(f"❌ export a echoue : {e}")
            return 1

    if args.command == "restore":
        try:
            passphrase = None
            if args.passphrase_stdin:
                passphrase = sys.stdin.readline().rstrip("\n")
            return 0 if restore_park(args.archive, passphrase=passphrase) else 1
        except Exception as e:
            print(f"❌ restore a échoué : {e}")
            return 1

    if args.command == "pra-restore":
        from hubctl_cli import pra_restore
        try:
            return pra_restore.run_pra_restore(
                kit=args.kit, snapshot=args.snapshot, apps=args.apps,
                admin_user=args.admin_user, yes=args.yes,
                force=args.force, dry_run=args.dry_run or global_dry_run)
        except SystemExit as e:
            if isinstance(e.code, str):
                print(e.code)
            return e.code if isinstance(e.code, int) else 1
        except KeyboardInterrupt:
            print("\n❌ Interrompu.")
            return 130
        except Exception as e:
            print(f"❌ pra-restore a échoué : {e}")
            return 1

    if args.command == "debug":
        from hubctl_cli.debug_agent import run_debug
        return run_debug(args)

    if args.command == "init":
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            return action_bootstrap(console, force=args.force, dry_run=global_dry_run)
        except Exception as e:
            print(f"❌ init a echoue : {e}")
            return 1

    if args.command == "start":
        from rich.console import Console as RichConsole
        console = RichConsole()
        _resolve_mode(args)
        try:
            action_start_all(console=console, target=args.target, dry_run=global_dry_run)
            return 0
        except Exception as e:
            print(f"❌ start a echoue : {e}")
            return 1

    if args.command == "stop":
        from rich.console import Console as RichConsole
        console = RichConsole()
        _resolve_mode(args)
        try:
            action_stop_all(console=console, target=args.target, dry_run=global_dry_run)
            return 0
        except Exception as e:
            print(f"❌ stop a echoue : {e}")
            return 1

    if args.command == "restart":
        from rich.console import Console as RichConsole
        console = RichConsole()
        _resolve_mode(args)
        try:
            rc = action_restart(console=console, dry_run=global_dry_run)
            return 0 if rc == 0 else 1
        except Exception as e:
            print(f"❌ restart a echoue : {e}")
            return 1

    if args.command == "update":
        from rich.console import Console as RichConsole
        console = RichConsole()
        if args.update_serve:
            # Serveur hôte « Centre de mises à jour » (spec §4.1) : gère le
            # parc entier — pas de cible, pas de _update_mode (la collecte
            # et le job n'ont pas besoin du mode).
            if args.targets:
                # Même ruling que `atelier --serve` sans slug d'app : la
                # cible se passe à POST /update/run, pas au lancement.
                print("❌ --serve ne prend pas de cible "
                      "(l'agent met a jour le parc entier via POST /update/run).")
                return 2
            try:
                return update_serve.serve(port=args.update_port,
                                          token_file=args.update_token_file,
                                          host=args.update_host)
            except Exception as e:
                print(f"❌ update --serve a echoue : {e}")
                return 1
        # Plan unification updates (revue I4) : mode explicite uniquement,
        # jamais l'auto-détection atelier pour une mise à jour.
        if (args.update_set_source or args.update_show_source
                or args.update_set_source_pat_stdin):
            # Tâche 15, spec §10 : la source se configure sur l'hôte — sans
            # cible (la mise à jour, elle, passe par le moteur).
            if args.targets:
                print("❌ --set-source/--show-source ne prennent pas de cible.")
                return 2
            return actions.action_update_source(
                console=console, url=args.update_set_source,
                pat_stdin=args.update_set_source_pat_stdin,
                show=args.update_show_source)
        hub_state.set_mode(_update_mode(args))
        try:
            targets = list(args.targets or [])
            # Formes de la livraison 2 : « apps-scan » (rapport d'adoption) et
            # « app <slug> » ne sont des mots-clé qu'en TÊTE de commande — un
            # slug ne peut pas les ouvrir (mots réservés).
            if targets[:1] == ["apps-scan"]:
                if len(targets) > 1:
                    print("❌ usage : hubctl update apps-scan — sans autre cible.")
                    return 2
                return action_apps_scan(console=console)
            if targets[:1] == ["app"]:
                if len(targets) == 1:
                    print("❌ usage : hubctl update app <slug> — le slug de l'app manque "
                          "(hubctl update apps-scan les liste).")
                    return 2
                if len(targets) > 2:
                    print("❌ usage : hubctl update app <slug> — une seule app par "
                          "commande (plusieurs : hubctl update <slug> <slug>).")
                    return 2
                targets = [targets[1]]
            if not targets:
                _print_update_usage(console)
                return 1
            return action_update(console=console, targets=targets,
                                 dry_run=global_dry_run, yes=args.update_yes)
        except Exception as e:
            print(f"❌ update a echoue : {e}")
            return 1

    if args.command == "rollback":
        # Retour manuel (livraison 5) : même UX que update — la cible est
        # résolue, l'origine lue dans le journal du démon, la soumission
        # gardée par --confirm (aucun prompt en plus, ruling 4).
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            return action_rollback(console, target=args.target,
                                   confirm=args.rollback_confirm,
                                   yes=args.rollback_yes)
        except Exception as e:
            print(f"❌ rollback a echoue : {e}")
            return 1

    if args.command == "doctor":
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            return action_doctor(console=console, fix=args.doctor_fix,
                                 assume_yes=args.doctor_yes)
        except Exception as e:
            print(f"❌ doctor a échoué : {e}")
            return 1

    if args.command == "repair":
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            return action_repair(console=console, assume_yes=args.repair_yes,
                                 dry_run=global_dry_run)
        except Exception as e:
            print(f"❌ repair a échoué : {e}")
            return 1

    if args.command == "uninstall":
        from rich.console import Console as RichConsole
        console = RichConsole()
        levels = [name for name, selected in (
            ("units", args.uninstall_units),
            ("state", args.uninstall_state),
            ("shell", args.uninstall_shell),
        ) if selected] or None  # aucun drapeau → les 3 niveaux
        try:
            return action_uninstall(console=console,
                                    assume_yes=args.uninstall_yes,
                                    force=args.uninstall_force,
                                    levels=levels, dry_run=global_dry_run)
        except Exception as e:
            print(f"❌ uninstall a échoué : {e}")
            return 1

    if args.command == "atelier":
        from rich.console import Console as RichConsole
        console = RichConsole()
        if args.atelier_serve:
            # Le serveur gère TOUS les ateliers : pas de slug, pas de
            # _resolve_mode (collect_ateliers n'a pas besoin du mode).
            if args.app is not None:
                print("❌ --serve ne prend pas de slug d'app "
                      "(le serveur liste et ferme tous les ateliers).")
                return 2
            try:
                return atelier_serve.serve(port=args.atelier_port,
                                           token_file=args.atelier_token_file,
                                           host=args.atelier_host)
            except Exception as e:
                print(f"❌ atelier --serve a echoue : {e}")
                return 1
        _resolve_mode(args)
        if args.atelier_close_all:
            if args.app is not None:
                print("❌ --close-all ne prend pas de slug d'app (elle agit sur tous les ateliers).")
                return 2
            try:
                return action_atelier_close_all(console=console, dry_run=global_dry_run,
                                                oui=args.atelier_yes)
            except Exception as e:
                print(f"❌ atelier --close-all a echoue : {e}")
                return 1
        if args.app is None:
            print("❌ precisez un slug d'app, ou --close-all pour fermer tous les ateliers actifs.")
            return 2
        try:
            rc = action_atelier(console=console, app_slug=args.app, dry_run=global_dry_run,
                                maj=args.atelier_maj, prod=args.atelier_prod, ref=args.ref,
                                solo=args.atelier_solo, oui=args.atelier_yes)
            # Chemin création-groupe : rc du montage (0 ok / 1 échec / 2 refusé).
            # None (menu, --maj, --prod, --solo) → 0, comportement historique.
            return rc if isinstance(rc, int) else 0
        except Exception as e:
            print(f"❌ atelier a echoue : {e}")
            return 1

    if args.command == "vpn":
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            action_vpn(console=console, subcmd=args.action, dry_run=global_dry_run)
            return 0
        except Exception as e:
            print(f"❌ vpn a echoue : {e}")
            return 1

    if args.command == "vault":
        from rich.console import Console as RichConsole
        console = RichConsole()
        try:
            vault_path = hub_state.vault_path()
            vault = Vault(vault_path)
            vault_mgr = VaultManager(vault)

            # Déverrouiller le coffre si nécessaire (clé locale d'abord)
            if not _unlock_vault_cli(vault, console):
                return 1

            if args.vault_action == "backup":
                summary = vault_mgr.backup_all(on_log=lambda msg: console.print(msg))
                msg = f"Coffre sauvegarde : {summary['env']} .env, {summary['files']} fichiers"
                if summary.get("ca"):
                    msg += f", CA HTTPS incluse ({summary['ca']} fichiers)"
                console.print(f"[green]{msg}[/green]")
                return 0

            elif args.vault_action == "restore":
                restored = restore_all(vault, dry_run=global_dry_run)
                if restored:
                    for r in restored:
                        console.print(f"[green]Restaure : {r}[/green]")
                else:
                    console.print("[dim]Aucune divergence a restaurer.[/dim]")
                return 0

            elif args.vault_action == "status":
                diverged = vault_mgr.check_divergence()
                if diverged:
                    console.print("[yellow]Divergences detectees :[/yellow]")
                    for target in diverged:
                        console.print(f"  • {target}")
                else:
                    console.print("[green]Aucune divergence.[/green]")
                return 0

            elif args.vault_action == "export":
                dest = export_vault(vault, Path(args.dest))
                console.print(f"[green]Coffre exporte vers {dest}[/green]")
                return 0

            elif args.vault_action == "import":
                src = Path(args.src)
                ok = import_vault(vault, src)
                if ok:
                    console.print(f"[green]Coffre importe depuis {src}[/green]")
                    return 0
                else:
                    console.print(f"[red]Fichier source introuvable : {src}[/red]")
                    return 1

            elif args.vault_action == "app":
                if args.app_action == "list":
                    for app in app_list(vault):
                        print(f"{app['slug']:30s} {app.get('git_url','-') or '-':50s} {app.get('version','-') or '-'}")
                elif args.app_action == "set-url":
                    ok = app_set_url(vault, args.slug, args.url)
                    print("✓ URL mise à jour" if ok else f"✗ App '{args.slug}' non trouvée")
                else:
                    console.print("[red]Action app inconnue.[/red]")
                    return 1
                return 0

            else:
                console.print("[red]Action coffre inconnue.[/red]")
                return 1

        except Exception as e:
            print(f"❌ vault a echoue : {e}")
            return 1

    if args.command == "jwt":
        from hubctl_cli import jwt_keys
        if args.jwt_action == "keys":
            return jwt_keys.run_keys()
        if args.jwt_action == "rotate":
            return jwt_keys.run_rotate()
        if args.jwt_action == "revoke":
            return jwt_keys.run_revoke(args.kid)
        if args.jwt_action == "cleanup":
            return jwt_keys.run_cleanup(args.older_than_months)
        return 0

    if args.command == "app":
        from rich.console import Console as RichConsole
        console = RichConsole()
        if args.app_command == "remove":
            _resolve_mode(args)
            interactive = _interactive()
            try:
                return action_app_remove(
                    console, args.slug, yes=args.remove_yes,
                    dry_run=global_dry_run or args.remove_dry_run,
                    confirm=_tty_confirm if interactive else None)
            except KeyboardInterrupt:
                print("\n❌ Interrompu.")
                return 130
            except Exception as e:
                print(f"❌ app remove a échoué : {e}")
                return 1
        if args.app_command != "install":
            console.print("[yellow]hubctl app requiert une sous-commande — rien n'a été exécuté.[/yellow]")
            console.print("[bold]Usage :[/bold]")
            console.print("  hubctl app install <url-git> [url-git…] [--no-deps] [--yes]")
            console.print("  hubctl app remove <slug> [--yes] [--dry-run]")
            return 2
        _resolve_mode(args)
        # Terminal interactif : confirmation du plan et saisie masquée du mot de
        # passe admin sont possibles (jamais sans TTY : cron, pipe, script).
        interactive = _interactive()
        try:
            return action_app_install(
                console, args.urls,
                no_deps=args.no_deps, yes=args.install_yes or not interactive,
                dry_run=global_dry_run,
                prompt_password=_tty_password_prompt() if interactive else None,
                confirm=_tty_confirm if interactive else None)
        except KeyboardInterrupt:
            print("\n❌ Interrompu.")
            return 130
        except Exception as e:
            print(f"❌ app install a échoué : {e}")
            return 1

    if args.command == "socle":
        from hubctl_cli.socle import socle_build, socle_status
        if args.socle_cmd == "build":
            return socle_build(force=getattr(args, "force", False), dry_run=global_dry_run)
        return socle_status()

    if args.command == "docker":
        from hubctl_cli.docker_pools import check_pools, setup_pools
        from rich.console import Console as _Console
        con = _Console()
        if args.docker_cmd == "check":
            ok = check_pools()
            con.print(
                "[green]✓ Pools d'adresses Docker configurés[/green]"
                if ok
                else "[red]✗ Pools non configurés — hubctl docker setup-pools[/red]"
            )
            return 0 if ok else 1
        return setup_pools(con, yes=getattr(args, "yes", False))

    if args.command == "engine":
        # Sous-commande interne (tâche 12) : le démon soumet chaque job au
        # sous-processus `hubctl engine run <job-id>` ; le code de retour
        # EST le verdict (0 réussi, 3 retour arrière, 1 échec, 2 job
        # inconnu) — le démon n'en dépend pas (état piloté par le job sur
        # disque), il sert aux journaux et au débogage manuel.
        if getattr(args, "engine_command", None) != "run":
            print("❌ hubctl engine requiert : engine run <job-id> (usage interne).")
            return 2
        try:
            return engine.run_job(args.job_id)
        except KeyboardInterrupt:
            print("\n❌ Interrompu.")
            return 130
        except Exception as e:
            print(f"❌ engine run a échoué : {e}")
            return 1

    # ── TUI (pas de sous-commande ou flags seuls) ──

    skip_anim = args.no_anim or not interactive

    canvas = Canvas(title="HUBCTL · POULIDOR", target_cols=100, target_rows=30)

    if not interactive:
        console = Console()
        animation.preload_with_bar(console, animate=False)
        console.print(menu._status_banner())
        console.print("[yellow]Mode non interactif : menu indisponible (un terminal TTY est requis).[/yellow]")
        return 0

    try:
        canvas.open()

        from hubctl_cli.actions import cleanup_orphan_tests
        cleanup_orphan_tests()

        while canvas.is_too_small:
            canvas.render(None)
            if _poll_quit():
                return 0

        try:
            state: dict = {}
            animation.preload_with_bar(canvas, animate=not skip_anim, state_dict=state)
        except KeyboardInterrupt:
            pass

        vault_path = hub_state.vault_path()
        vault = Vault(vault_path)
        vault_mgr = VaultManager(vault)
        menu.install_layout(canvas)
        mode = _resolve_mode(args)
        from rich.console import Console as RichConsole
        if mode == "dev":
            RichConsole().print("[dim]Mode auto-detecte : DEV (ateliers .workshop.env actifs)[/dim]")
        else:
            RichConsole().print("[dim]Mode auto-detecte : PROD (APPS/)[/dim]")
        menu._require_vault(canvas, vault_mgr)
        menu.main_loop(canvas, vault_mgr, initial_state=state)
        return 0

    except (KeyboardInterrupt, EOFError):
        return 130

    finally:
        canvas.close()


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
