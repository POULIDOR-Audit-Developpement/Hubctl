# hubctl — Menu CLI de pilotage du hub

![version](https://img.shields.io/badge/version-0.9.0-blue)

> 📦 Paquet principal du dépôt [Hubctl](../README.md) — voir le README racine pour la
> vue d'ensemble et la liste des sous-commandes. Ce document détaille le fonctionnement
> interne : menu TUI, atelier, coffre, PRA, garde-fous.

Menu interactif pour piloter le hub POULIDOR depuis le serveur : barre de
chargement réelle (Docker, services, apps, disque), puis menu de pilotage.

## Lancement

```bash
./hubctl                 # barre de chargement + menu
./hubctl --no-anim       # sans animation de chargement
./hubctl --dry-run       # imprime les commandes sans les exécuter
./hubctl --dev           # force le mode DEV (ateliers)
./hubctl --prod          # force le mode PROD
```

Le mode est **auto-détecté** : DEV dès qu'un atelier est actif
(`.workshop.env` dans `APPS/`), PROD sinon — les flags `--dev`/`--prod` (ou
`HUBCTL_MODE`) forcent l'un ou l'autre.

Au premier lancement, le launcher crée le venv `hubctl_src/hubctl_cli/.venv` et
installe les dépendances (`rich`, `cryptography`, `mcp`, `pyyaml`). En l'absence
de terminal interactif (pipe, cron, SSH non interactif), `hubctl` affiche l'état
du hub puis quitte (le menu requiert un TTY).

## Menu

Menu plat, touches différentes selon le mode courant :

| Mode | Touches |
|------|---------|
| **PROD** | `1` Démarrer tout · `2` Arrêter tout · `3` Mettre à jour · `4` Coffre · `5` Installer une application · `0`/`Échap` Quitter |
| **DEV** | `1` Démarrer prod · `2` Arrêter prod · `3` Démarrer dev · `4` Arrêter dev · `5` Mettre à jour · `6` Coffre · `0`/`Échap` Quitter |

Le tableau de bord affiche en permanence les services, le disque, les apps
(version, git, statut) et une alerte `⚠ PRA` si l'emplacement de secours est
absent ou non synchronisé depuis 7+ jours.

## Atelier (workshop)

```bash
./hubctl atelier <app>                  # créer l'atelier, ou menu 4 choix s'il existe
./hubctl atelier <app> --maj            # MAJ atelier : git fetch + checkout origin/main + rebuild -ws
./hubctl atelier <app> --maj --ref R    # idem sur une branche/tag (défaut: main)
./hubctl atelier <app> --prod           # déployer origin/main validé en prod + supprimer l'atelier
./hubctl atelier --close-all          # fermer TOUS les ateliers actifs (confirmation globale O/N)
./hubctl atelier --close-all --yes    # idem, sans confirmation (scriptable)
./hubctl --dry-run atelier <app> --maj  # simuler — --dry-run est un flag GLOBAL (avant le subcommand)
```

- L'atelier teste les montées de version sur le clone de DB (migrations rejouées au boot).
- `--prod` exige que l'atelier ait testé `main` au commit courant d'`origin/main`.
- Rollback git automatique en cas d'échec ; atelier conservé si le déploiement prod échoue.

### Serveur hôte (`atelier --serve`) et service systemd

Mini-serveur HTTP que le Hub proxy pour piloter les ateliers et le coffre :
`GET /health`, `GET /atelier/list`, `POST /atelier/close-all`,
`GET /vault/status`, `POST /vault/backup`. Toute route
sauf `/health` exige le header `X-Atelier-Token` (le vrai garde-fou
d'exposition). Bind `127.0.0.1` par défaut ; `--host` permet de l'ouvrir au
strict nécessaire — ex. la passerelle docker0 (`ip -4 addr show docker0`,
souvent `172.17.0.1`, mais PAS toujours : les pools personnalisés du
daemon, cf. `docker setup-pools`, peuvent la déplacer — ex. `10.200.0.1`)
pour être joignable des conteneurs via `host.docker.internal`, sans être
visible du LAN (c'est le bind de l'unit systemd, cf. `ExecStart` :
placeholder `@DOCKER_GATEWAY@` substitué au rendu par
`docker_pools.docker0_gateway`).

```bash
./hubctl atelier --serve                                        # port 8777, token ~/.config/hubctl/atelier_token
./hubctl atelier --serve --port 8800 --token-file ~/autre_token # variantes
./hubctl atelier --serve --host 172.17.0.1                      # joignable des conteneurs (host-gateway)
```

Installation en service (unit : [`packaging/hubctl-atelier.service`](../packaging/hubctl-atelier.service),
placeholders `@REAL_USER@`/`@PARC_ROOT@` substitués à l'installation —
l'unit livrée ne suppose plus d'utilisateur ni de chemin en dur) :

```bash
# 1. Générer le token UNE seule fois (s'il n'existe pas déjà)
mkdir -p ~/.config/hubctl
[ -s ~/.config/hubctl/atelier_token ] || openssl rand -hex 32 > ~/.config/hubctl/atelier_token
chmod 600 ~/.config/hubctl/atelier_token

# 2. Rappel — le Hub lit le MÊME token depuis son dépôt (copie MANUELLE :
#    HUB_base est un autre dépôt, rien n'est copié automatiquement)
cp ~/.config/hubctl/atelier_token <parc>/HUB_base/secrets/atelier_token

# 3. Prérequis : le venv hubctl_cli/.venv doit exister (créé par n'importe
#    quel lancement de ./hubctl). L'unit, en lecture seule stricte hors
#    coffre (ReadWritePaths), ne peut pas le construire — sans lui, le
#    service échoue en boucle.

# 4. Rendre l'unit (substitution des placeholders) puis l'activer —
#    fait automatiquement par `./hubctl init` ; à la main, depuis hubctl_src :
sed -e "s|@REAL_USER@|$USER|g" \
    -e "s|@PARC_ROOT@|$(cd .. && pwd)|g" \
    packaging/hubctl-atelier.service > /tmp/hubctl-atelier.service
sudo install -m 644 /tmp/hubctl-atelier.service /etc/systemd/system/hubctl-atelier.service
sudo systemctl daemon-reload
sudo systemctl enable --now hubctl-atelier.service
journalctl -u hubctl-atelier -f     # suivi ; si le token est absent,
                                    # le service échoue visiblement (rc 2)
```

L'unit durcit l'exécution (`Restart=on-failure`, `NoNewPrivileges`,
`ProtectSystem=strict`, `PrivateTmp=true`) : le serveur n'écrit QUE dans le
coffre via `POST /vault/backup` — `ReadWritePaths` ouvre l'écriture sur
`hubctl_cli/vault` (parc.vault.enc, `.bak`, artefact dump DB), tout le reste
du système reste en lecture seule ; il lit le token et le code et interroge
Docker via son socket. `./hubctl init` fait l'étape 4 tout seul (ensure
idempotent : rendu + installation si absente, `enable --now` si inactive,
rien si active) et rappelle les commandes à lancer à la main quand aucun TTY
ne permet le sudo.

> **Note** : les anciennes docs référencent les commandes `work`, `ship`,
> `deploy`, multi-slug et `--copy-db`. **Aucune de ces commandes n'est
> exposée dans le parser actuel** — le cycle complet (création, MAJ,
> déploiement prod, suppression) est porté par `atelier` et ses flags.
> Voir le skill `app-workshop-mover` pour le détail du cycle.

Le cycle atelier se pilote en CLI (`./hubctl atelier` et ses flags) ou depuis
l'UI HUB (vue Santé des Applications).

Les opérations s'appuient sur les `Makefile` du parc : `make -C HUB_base …`
(hub central) et `make -C APPS/<nom> …` (apps, y compris pour l'atelier qui
tourne dans le même dossier via un 2e projet compose `-p X-ws`).

### Agent de mise a jour (`update --serve`) et service systemd

Serveur HTTP que le Hub proxy pour le « Centre de mises à jour » :
`GET /health`, `GET /update/status`, `POST /update/run`, `GET /update/job`.
Depuis le moteur transactionnel, c'est lui aussi l'**API de jobs** :
`POST /jobs` (`kind` = `hub` ou `app`), `GET /jobs[/<id>]`,
`GET /jobs/<id>/events`, `/log`, et les transitions d'attente
`POST /jobs/<id>/approve|recheck|resume|cancel` — les routes `/update/*`
sont des adaptateurs pour l'interface actuelle du Hub.
Même auth `X-Atelier-Token` que l'atelier — le token est **réutilisé**
(`~/.config/hubctl/atelier_token`, rien à générer ni copier). Port par
défaut `8778`, bind `127.0.0.1` ; `--host` permet de l'ouvrir au strict
nécessaire — ex. la passerelle docker0 (`ip -4 addr show docker0`,
souvent `172.17.0.1`, mais PAS toujours : les pools personnalisés du
daemon, cf. `docker setup-pools`, peuvent la déplacer — ex. `10.200.0.1`)
pour être joignable des conteneurs via `host.docker.internal`,
sans être visible du LAN. L'unit systemd porte le placeholder
`@DOCKER_GATEWAY@`, substitué au rendu par `docker_pools.docker0_gateway`
(jamais d'IP en dur — un bind sur une IP absente rend le service
injoignable depuis les conteneurs, cf. CHANGELOG 15/11/2026). L'agent met
à jour le PARC ENTIER : ne pas lui passer de cible
(`update <cible> --serve` refuse, code 2 — la cible se passe
à `POST /update/run`) :

```bash
./hubctl update --serve                                       # port 8778, token atelier réutilisé
./hubctl update --serve --host 172.17.0.1                     # joignable des conteneurs (host-gateway)
./hubctl update --serve --port 8800 --token-file ~/autre_token # variantes
```

Installation en service (unit : [`packaging/hubctl-update.service`](../packaging/hubctl-update.service),
placeholders `@REAL_USER@`/`@PARC_ROOT@` substitués à l'installation,
même recette que l'atelier) — fait automatiquement par `./hubctl init` ;
à la main, depuis hubctl_src :

```bash
sed -e "s|@REAL_USER@|$USER|g" \
    -e "s|@PARC_ROOT@|$(cd .. && pwd)|g" \
    packaging/hubctl-update.service > /tmp/hubctl-update.service
sudo install -m 644 /tmp/hubctl-update.service /etc/systemd/system/hubctl-update.service
sudo systemctl daemon-reload
sudo systemctl enable --now hubctl-update.service
journalctl -u hubctl-update -f      # suivi ; si le token est absent,
                                    # le service échoue visiblement (rc 2)
```

L'unit durcit l'exécution comme l'atelier (`Restart=on-failure`,
`NoNewPrivileges`, `ProtectSystem=strict`, `PrivateTmp=true`), mais son
`ReadWritePaths` est plus large : git écrivent dans tout le parc
(méta, sous-modules, apps) et le journal des jobs vit dans
`~/.config/hubctl/journal/<id>/` (`job.json`, `events.jsonl`, `plan.json`,
`logs/`, `restore/`). Prérequis identique : le venv `hubctl_cli/.venv` doit exister avant
l'activation (créé par n'importe quel lancement de `./hubctl`).

Toutes les confirmations sont des **choix** (Oui/Non), pas de la saisie libre.

**Mettre à jour une app** : `./hubctl update app <slug>` (`--yes` hors terminal
interactif) — même moteur et même transaction que le Hub : plan, point de
restauration, bascule courte, porte de santé avec version attendue, retour
arrière base comprise. `./hubctl update apps-scan` donne l'état du parc (apps
gérées, non gérées avec leur raison, atelier actif, arbre suivi modifié) ;
`./hubctl update "*"` fait le Hub puis les apps gérées, en série. Un atelier
actif sur l'app (marqueur `.workshop.env`) refuse la mise à jour avant toute
soumission.

**Ajouter une app** : `./hubctl app install <url-git>` (une commande, l'app
tourne — cf. ci-dessous). La retirer : `./hubctl app remove <slug>`
(compose down -v, backup, dossier supprimé).

## Installer une application (`app install`)

```bash
./hubctl app install git@github.com:exemple/app-exemple.git   # une commande, l'app tourne
./hubctl app install a.git b.git --no-deps --yes              # plusieurs, sans les dépendances, scriptable
```

Pour chaque URL git, dans l'ordre et sans étape cachée :

1. **Prérequis** : Hub sain, Docker joignable, `APPS/` inscriptible ; le dépôt
   doit être conforme au gabarit d'app (`docker-compose.yml`, `.env.example`,
   `Makefile`, `VERSION`) — contrôlé avant toute fiche. Si l'app est déjà
   installée : « déjà installée — `./hubctl update <slug>` », on passe.
2. **Dépendances d'abord** (`depends.yaml` → `depends_on: [{slug, note}]`) :
   chaque dépendance absente du parc est installée avant l'app, dans l'ordre
   déclaré, une seule fois, **chacune par son propre job**. Son URL est résolue
   au registre du Hub (`git_repo_url`, jeton admin). Introuvable, cycle, ou
   dépendance en échec : l'app n'est pas installée, les apps suivantes
   continuent. `--no-deps` les ignore avec un avertissement.
3. **Côté Hub** : ports alloués (`POST /api/apps/allocate-ports`), puis fiche
   **créée et approuvée** au registre (`POST /api/apps/`, puis approbation) —
   AVANT le job : le moteur ne parle jamais au Hub. Une entrée déjà présente
   n'est jamais recréée ; un rejet d'administrateur n'est jamais modifié.
4. **Côté moteur** — un job d'installation (`kind=app`, `mode=install`) :
   clone de la source par HTTPS sur l'URL normalisée (le PAT hôte sert aux
   dépôts privés), `.env` généré depuis `.env.example` — **les secrets sont
   générés par le moteur, jamais demandés ni affichés** —, `APP_VERSION`
   aligné sur `VERSION`, images du socle garanties (construites localement si
   absentes), build, démarrage, porte de santé sur la version attendue. Le
   plan est affiché, puis confirmé.
5. **Après le verdict** : **certificat signé par la CA du Hub** (relance de
   l'api, qui déclenche `cert_sync` au démarrage, puis du frontend qui charge
   les certificats), sync du coffre.
6. **Résumé** : app, état au Hub (approuvée), certificat (CA du Hub /
   auto-signé), URL `https://<host>:<port_https>`, et le rappel du certificat
   racine à installer sur les postes
   (`http://<host>:<port_api_hub>/api/pki/ca.crt`).

Un échec **après le démarrage** défait l'installation : conteneurs arrêtés (les
volumes sont conservés), dossier retiré — il n'y a pas d'état antérieur à
restaurer. Ni le certificat ni le coffre ne sont traités sur un job en échec.

**Mot de passe admin du Hub** (approbation) — jamais mémorisé, écrit ni
journalisé : `HUBCTL_ADMIN_PASSWORD`, sinon `ADMIN_PASSWORD` de `HUB_base/.env`
(périmé dès que l'admin l'a changé, ce qui est forcé à la première connexion),
sinon saisie masquée (terminal interactif). Sans mot de passe, l'installation
s'arrête **avant toute fiche** (code 1) : la fiche doit exister et être
approuvée avant le job.

**Confirmations** : en terminal interactif, le plan (l'app et ses dépendances)
est confirmé, puis le plan du job de l'app demandée ; `--yes` les supprime
(défaut effectif sans TTY). Un refus laisse l'app non installée (code 2). Le
menu PROD (touche `5`) demande l'URL, un mot de passe admin facultatif,
confirme, puis suit le même chemin.

**Code de sortie** : 0 si toutes les apps demandées répondent ; 1 échec (Hub,
job ou dépendance) ; 2 confirmation refusée ; 4 moteur injoignable (ou ancien
démon). `--dry-run` (option globale : `./hubctl --dry-run app install …`) est
une simulation pure : aucun clone, aucune fiche, aucun job.

## Raccourcis clavier

| Touche | Où | Action |
|--------|-----|--------|
| **↑↓** | Menu, sous-menus | Naviguer |
| **Entrée** | Partout | Valider |
| **Échap** | Menu principal | Quitter |
| **Échap** | Sous-menu, saisie | Revenir au menu principal |
| **Ctrl-C** | Action en cours | Interrompre et revenir au menu |
| **Ctrl-C** | Menu principal | Rester au menu |

## Coffre

Secrets chiffrés (Fernet) dans `hubctl_cli/vault/parc.vault.enc`. La passphrase
maître est **auto-générée au premier besoin et mémorisée** dans
`hubctl_cli/vault/parc.vault.key` (chmod 0600) : les démarrages suivants
déverrouillent le coffre sans saisie. Rotation possible via le menu
(**Coffre → 🔑 Changer la passphrase**). Sources lues : `HUB_base/.env`,
`APPS/*/.env`, `HUB_base/secrets/`. Synchronisation manuelle, et automatique avant
toute suppression d'app.

## Chargement

Le démarrage affiche une **barre de chargement réelle** (connexion Docker,
services du hub, inventaire des apps, disque, version du hub) ; `--no-anim` la
rend instantanée. Les anciens modules d'intro animée
(`animations/hub_ascii.py`, `animations/fly_to_flock.py`) sont toujours présents
dans le dépôt mais ne sont plus joués au démarrage.

## Garde-fous

- Confirmation pour toute action mutante ; `--dry-run` global.
- Corbeille `hubctl_cli/_trash/` (pas de `rm -rf`), backup `tar.gz` dans
  `hubctl_cli/backups/` avant suppression.
- Garde disque : avertissement < 15 % libre, refus (bypass) < 5 %.

## Tests

Depuis la racine du dépôt, après un clone frais (venv dédié, l'extra `dev`
apporte pytest) :

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e hubctl_cli[dev]
pytest hubctl_cli/tests -q
```

## PRA — Kit de secours et restauration

Le coffre et le dernier snapshot du HUB sont répliqués automatiquement vers un
**emplacement secondaire** (clé USB, 2e disque, montage réseau) à chaque
sauvegarde du coffre — l'emplacement doit être **hors du disque serveur**
(validé automatiquement). Configuration : au premier lancement de hubctl, ou
dans **Coffre → 🔄 Emplacement PRA** (statut, changer, répliquer, retirer).

Contenu du kit : `parc.vault.enc` (+ `.bak`), le dernier
`snapshot_*.tar.zst.enc`, `HUB-PRA-KIT.json` (marqueur) et `PRA-README.txt`.
Le dashboard affiche `⚠ PRA` si l'emplacement est absent ou non synchronisé
depuis 7+ jours.

### Restaurer sur un serveur neuf

```bash
git clone <repo POULIDOR> && cd POULIDOR
./hubctl pra-restore          # assistant interactif (crée le venv au besoin)
```

L'assistant : détecte le kit branché → passphrase du coffre → restaure
secrets/.env → build & start de la stack → injection du snapshot →
attente du restore interne → sélection des apps à rebuilder/réinjecter.
Arguments : `kit` (positionnel, scan auto si omis) ; fanions `--snapshot`,
`--apps all|none|a,b`, `--admin-user`, `--yes`, `--force`, `--dry-run`.

### Restauration scriptable (pipeline)

Les prompts attendent un TTY — en pipeline/cron, stdin est avalé par les
commandes du processus : passer les choix en fanions et variables d'env
(`ADMIN_PASSWORD`/`ADMIN_USERNAME` pour la réinjection des données) :

```bash
# interactif : ./hubctl pra-restore
ADMIN_PASSWORD=… ./hubctl pra-restore ~/kit --yes --force --apps all
```

---

Distribué sous licence [AGPL-3.0](../LICENSE) (GNU Affero General Public License v3).
