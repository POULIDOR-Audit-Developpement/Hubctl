# Hubctl — Pilotage du parc POULIDOR

![version](https://img.shields.io/badge/version-0.33.3-blue)

Outil unique d'administration du parc : **TUI interactive** (dashboard, menus, coffre)
et **CLI non-interactive** pour le déploiement, la mise à jour, les ateliers de
développement, le coffre de secrets et la disaster recovery.

**Stack :** Python 3 + Rich · venv auto-géré par le launcher · aucune installation
manuelle

---

## Ce que fait hubctl

- **Pilotage centralisé** — démarrer/arrêter/mettre à jour le Hub et toutes les apps
  (`make -C` sous le capot), retour arrière d'une mise à jour (`rollback`),
  dashboard temps réel : services, disque, apps (version,
  git, statut), alerte PRA.
- **Ateliers de développement** — bac à sable par app : 2e projet compose `<slug>-ws`
  avec clone de la DB prod, test de montées de version (`--maj`), déploiement validé en
  prod (`--prod`), rollback git automatique en cas d'échec.
- **Coffre chiffré** — secrets du parc (Fernet + scrypt), passphrase auto-générée et
  mémorisée, rotation, réplication PRA automatique.
- **Disaster recovery** — park export/restore chiffré, kit PRA (coffre + snapshot du
  Hub) et assistant de restauration sur serveur neuf.
- **Socle** — build local des images HUBsocle et surveillance du drift de la flotte.
- **Extras** — agent de debug IA (Granite/Ollama), gestion VPN WireGuard, trousseau de
  clés JWT du Hub.

## Place dans le parc

```mermaid
flowchart LR
    hubctl["hubctl"] -->|"init · update · atelier"| HUB["Hub (HUB_base)"]
    hubctl -->|"start/stop/update"| APPS["Apps (APPS/)"]
    hubctl -->|"socle build · socle status"| SOCLE["HUBsocle"]
    hubctl -->|"coffre · PRA"| VAULT[("Coffre chiffré")]
```

Dépôts voisins : [POULIDOR](https://github.com/poulidor-hub/POULIDOR)
(méta-repo, héberge le symlink `./hubctl`) ·
[HUB_base](https://github.com/poulidor-hub/HUB) ·
[HUBsocle](https://github.com/poulidor-hub/HUBsocle)

## Installation autonome

Prérequis : **Python 3.11+** et **git** — le launcher (`./hubctl`) crée
lui-même le venv et installe les dépendances au premier lancement.

hubctl s'utilise **à la racine d'un déploiement POULIDOR**, avec le layout du
parc : `HUB_base/` (Hub central) et `APPS/` (applications) voisins du dépôt
`hubctl_src` :

```text
<parc>/
├── HUB_base/       # Hub central (SSO, API)
├── APPS/           # Applications en production
└── hubctl_src/     # ce dépôt — launcher ./hubctl (ou symlink du méta-repo)
```

L'arborescence complète (méta-repo, socle, ateliers) est décrite dans le README
du méta-repo [POULIDOR](https://github.com/poulidor-hub/POULIDOR).

## Mise à jour d'un déploiement

hubctl est consommé par les déploiements via le méta-repo
[POULIDOR](https://github.com/poulidor-hub/POULIDOR) (sous-module) : la mise à jour
d'un déploiement passe par sa racine — `git fetch upstream && git merge --ff-only
upstream/main && git submodule update --init --recursive` — ce dépôt public étant en
lecture seule pour les clients (GitHub le garantit).

## Démarrage

```bash
./hubctl                 # barre de chargement + TUI (venv créé au premier lancement)
./hubctl --dry-run       # imprime les commandes sans les exécuter
./hubctl --dev / --prod  # forcer le mode (auto-détecté sinon)
```

### Sous-commandes CLI

| Commande | Rôle |
|---|---|
| `start [all\|prod\|dev]` | Démarrer le Hub et/ou les apps |
| `stop [all\|prod\|dev]` | Tout arrêter |
| `restart` | Recharger la configuration (`.env`) et relancer le Hub et les apps actives — par recreate (un simple `restart` ne relit pas le `.env`) |
| `doctor [--fix]` | État du parc : méta, pointeurs des composants, apps. ℹ = information, rien à faire ; ✗ = problème avec son remède. Sur un déploiement (composant au gitlink du méta), « mise à jour disponible » est une information : la mise à jour passe par le méta d'abord |
| `repair [--yes]` | **Auto-réparation** : catégorise les findings du doctor, applique les remèdes sûrs (branches mergées, submodules sur déploiement, apps propres en fast-forward), laisse les cas ambigus en « pending » (état + journal dans `~/.config/hubctl/repair/`). Planifié chaque nuit à 04:30 (`hubctl-repair.timer`) ; l'agent update expose `GET /repair/status` et `POST /repair/run|apply` pour le Hub |
| `uninstall [--yes] [--force]` | **Désinstallation hubctl** par niveaux confirmés : unités systemd (`disable --now` + rm, incl. runner CI si présent), état `~/.config/hubctl/`, marker shell (`~/.bashrc` + `~/.config/poulidor/`). Refus si conteneurs Hub actifs (sauf `--force`). **Jamais** les volumes docker (données) ni `/etc/docker/daemon.json` — purge volontaire : `scripts/parc-docker-maintenance.sh` ; suppression complète du Hub : `sudo ./install.sh --uninstall` |
| `update hub [--yes]` | **Mise à jour du Hub par le moteur transactionnel** (livraison 1) : plan affiché puis approbation — fetch HTTPS+PAT sur la source configurée (`--set-source`), build dans un espace de travail, étapes hôte détectées avant toute modification (`blocked_host_step` + consigne `sudo ./install.sh`), point de restauration (images + base + `.env`), bascule courte, porte de santé avec version attendue, retour arrière automatique base comprise. Journal : `~/.config/hubctl/journal/<id>/`. Codes : 0 succès, 3 retour arrière, 2 refus d'approbation, 4 moteur injoignable ou ancien démon. `--dry-run` s'arrête au plan. Les apps : `update app` (livraison 2), même moteur |
| `update --set-source <url> [--set-source-pat-stdin]` / `--show-source` | Source des mises à jour (défaut : l'`origin` du méta vivant, normalisé HTTPS ; PAT en `~/.config/hubctl/update_source.pat`, 0600 — sert au méta **et** aux dépôts d'apps privés/forks, rien n'est envoyé à un dépôt public) |
| `update app <slug> [--yes]`, `update <slug> [<slug>…]`, `update "*"` | **Mise à jour des apps par le moteur transactionnel** (livraison 2) : slug résolu à la soumission en dossier réel, projet compose réel et source ; plan affiché puis approbation ; même transaction que le Hub (point de restauration, bascule courte, porte de santé avec version attendue, retour arrière base comprise). `*`/`all` = Hub puis apps gérées, en série. L'ancien chemin (git pull + rebuild) est retiré |
| `update apps-scan` | Rapport d'adoption du parc, en lecture seule : apps gérées, non gérées avec leur raison, atelier actif, arbre suivi modifié |
| `rollback <app\|hub> [--confirm]` | **Retour arrière d'une mise à jour** (livraison 5) : le même parcours que `update` — résumé avant confirmation (origine, version retrouvée, point de restauration), texte réglementaire de perte de données, suivi en direct, verdict détaillé. Refuse sans point de restauration conservé (remède affiché) ; en cas d'échec, la procédure manuelle complète est affichée ; après un retour réussi, le point d'origine est conservé jusqu'à la prochaine mise à jour réussie |
| `atelier <app> [--maj] [--prod]` | Cycle atelier d'une app (créer, tester, déployer) |
| `atelier --close-all [--yes]` | Fermer TOUS les ateliers actifs (confirmation globale ; `--yes` pour scripter) |
| `init [--force]` | Bootstrap du Hub (.env, démarrage, health check). Relançable sans risque : si le `.env` existe déjà, `init` **reprend** (rien n'est régénéré, aucun prompt) ; `--force` régénère le `.env` (avertissement explicite) |
| `export` / `restore <archive>` | Archive chiffrée du parc complet / restauration |
| `pra-restore [kit]` | Restauration PRA sur serveur neuf (assistant) |
| `vault <backup\|restore\|status\|export\|import\|app>` | Coffre de secrets |
| `jwt <keys\|rotate\|revoke\|cleanup>` | Trousseau de clés JWT du Hub (v0.9.0, HUB_base ≥ 3.59.0) |
| `app install <url-git>… [--no-deps] [--yes]` | Installer une application (et ses dépendances) : fiche approuvée au Hub, puis un job d'installation du moteur (clone, `.env` généré — secrets produits par le moteur —, socle, build, démarrage, porte de santé, puis — dans le job — certificat de la CA du Hub et coffre) ; la CLI affiche le verdict |
| `app remove <slug> [--yes] [--dry-run]` | Supprimer une app du parc : `compose down -v`, backup tar.gz, dossier retiré (`--yes` requis en non-interactif) |
| `socle <build\|status>` | Images HUBsocle + drift `APP_SOCLE_VERSION` |
| `vpn <sync\|status\|on\|off>` | WireGuard |
| `debug [app]` | Agent de debug IA (Granite/Ollama) |

Sans sous-commande (TTY requis) : lancement de la TUI. En l'absence de terminal
interactif (cron, pipe), hubctl affiche l'état du hub puis quitte.

## Tests

Depuis un clone frais, avec un venv dédié (l'extra `dev` apporte pytest) :

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e hubctl_cli[dev]
pytest hubctl_cli/tests -q
```

## Pour aller plus loin

- **[`hubctl_cli/README.md`](hubctl_cli/README.md)** — détail complet : menu TUI, atelier,
  coffre, kit PRA, garde-fous, raccourcis clavier
- [`CHANGELOG.md`](CHANGELOG.md) — historique des versions

---

Distribué sous licence [AGPL-3.0](LICENSE) (GNU Affero General Public License v3).
