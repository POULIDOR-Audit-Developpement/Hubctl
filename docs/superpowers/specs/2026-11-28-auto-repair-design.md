# Design — Auto-réparation du parc POULIDOR (« assistant gardé »)

**Date** : 2026-11-28 · **Dépôt** : hubctl_src · **Branche cible** : `feat/auto-repair`
**Taille** : projet (2 phases) · **Approche choisie** : A — hubctl natif (vs app du parc dédiée, vs timer minimal)

## Intent et pourquoi

Aujourd'hui `hubctl doctor` diagnostique parfaitement le parc (structure `Finding{check, ok,
detail, remedy, info}` — `park_checks.py:53-75`) mais laisse l'exécution des remèdes à
l'humain : l'incident du 28/11/2026 a nécessité une intervention manuelle pour 14 branches
mergées, 7 apps en retard/divergentes et 2 remotes cassés. Objectif : un cycle **planifié**
qui répare seul ce qui est sûr, analyse le reste et **escalade en notification Hub** avec
proposition, validation humaine en un clic. « Assistant gardé » : l'IA ne décide d'aucune
action destructive ; elle motive des propositions.

## Goals / non-goals / anti-goals

- **Goals** : réparation automatique planifiée des remèdes sûrs ; escalade notifiée des cas
  ambigus ; analyse IA locale (phase 2) des cas ambigus, en proposition motivée ; traçabilité
  complète (journal + état consultable + notification) ; zéro nouveau portail à maintenir.
- **Non-goals** : aucune action destructive sans humain (reset --hard, suppression hors
  branches mergées, down d'apps) ; pas de déploiement automatique du Hub/apps (ça reste
  `update`, déclenché depuis l'UI ou le CLI) ; pas d'IA cloud (100 % local) ; pas d'app ni
  d'UI web dédiée ; pas de canal hôte→Hub push (le Hub interroge le daemon, pattern existant).
- **Anti-goals** : une réparation silencieuse (tout doit être journalisé et notifié) ; un
  daemon exécutant des commandes reçues du Hub (risque d'injection) ; une IA avec des outils
  d'écriture.

## Constraints

- hubctl_src : CLI Python, packaging systemd existant sous `hubctl_src/packaging/`
  (sandbox `ProtectSystem=strict`, écriture limitée au parc + `~/.config/hubctl`,
  auth par header `X-Atelier-Token`).
- La structure `Finding` est un contrat partagé avec les pré-checks d'`update` : ne pas la
  casser, l'étendre (champs optionnels seulement).
- `apply_safe_fixes()` garde ses garde-fous actuels : jamais les checks `app.*` en l'état,
  refus des branches non mergées, confirmation interactive sauf `--yes`.
- Le daemon ne doit jamais exécuter une commande libre provenant du réseau : il n'exécute
  que des remèdes issus de SA propre liste de findings (référencés par identifiant).
- Verrou d'exclusion avec `update`/`atelier` : une réparation ne tourne pas pendant un
  update (lock fichier partagé, échec propre si occupé).
- IA 100 % locale : Ollama + `granite3.2:2b` (ou `8b` si GPU ≥ 8 Go) via l'installateur
  existant du `debug_agent` (`hubctl_src/hubctl_cli/debug_agent/installer.py`).

## Approches considérées

| Approche | Résumé | Verdict |
|---|---|---|
| **A. hubctl natif en 2 phases** | `repair` + daemon `--serve` + timer, extension safe-fixes aux apps, IA en phase 2 | **Choisie** — réutilise Finding, apply_safe_fixes, pattern --serve, installateur Ollama existant |
| B. App du parc dédiée | Dashboard complet (historique, boutons) pilotant l'agent hôte | Rejetée : une app de plus à déployer/maintenir ; l'agent hôte hubctl reste nécessaire |
| C. Timer minimal + notifications | `doctor --fix --yes` planifié + notification des restes | Rejetée : remèdes limités au --fix actuel (pas les apps), pas d'analyse IA, à refaire |

## Les décisions (validées par le partenaire)

### Phase 1 — sans IA (livrable immédiat)

1. **CLI** : `hubctl repair` (one-shot : checks → auto-safe → rapport/escalade) et
   `hubctl repair --serve` (daemon HTTP) ; `--dry-run` (flag global existant).
2. **Daemon** : **greffé sur l'agent update existant** (`update_serve.py`, port 8778, unité
   `hubctl-update.service` et header `X-Atelier-Token` **réutilisés** — pas d'unité ni de
   port supplémentaires, décision « my call » : un seul agent hôte à exploiter, couplage
   assumé). Nouveaux endpoints `GET /repair/status` (dernier cycle, findings, actions
   posées/appliquées), `POST /repair/run` (déclenche un cycle), `POST /repair/apply`
   (applique UN remède **par identifiant de finding** de sa propre liste, jamais par
   chaîne de commande), job asynchrone + état JSON (mêmes conventions). **État partagé
   disque** : `~/.config/hubctl/repair/state.json` écrit par le one-shot du timer ET par
   les cycles du daemon — `/repair/status` et `/repair/apply` relisent l'état disque et
   fonctionnent même si le daemon n'a jamais exécuté de cycle lui-même.
3. **Catégories de remèdes** :
   - `auto-safe` (appliqués sans humain, journalisés) :
     * apps « en retard » **propres et fast-forward** (`pull --ff-only`, checkout sans
       modification suivie ; tout untracked en collision de chemin → `needs-approval`) ;
     * méta/submodules (`meta.branch`, `meta.gitlink_clean`, `hub_base.pointer`,
       `hub_base.branches`) **uniquement sur un checkout de DÉPLOIEMENT** (HEAD détaché) ;
       sur un checkout de **développement** (HEAD attaché) → `needs-approval`
       *(« my call » suite builder check #4 : `submodule update` débrancherait silencieusement
       un worktree de dev — l'anti-goal « aucune action destructive sans humain » prime)*.
   - `needs-approval` (escalade en notification, jamais appliqués seuls) : divergence
     locale, remote cassé/mal configuré, `hub_base.env_applied`, `toolchain.compose`,
     app sale (modifications suivies), untracked en collision de chemin.
   - `manual` (notification sans analyse) : tout le reste.
4. **Timer** : `hubctl-repair.service` (one-shot) + `hubctl-repair.timer` systemd,
   quotidien à 04:30 (constante `REPAIR_TIMER_ONELINER` dans packaging, surcharge `.env`
   parc). Le timer lance le one-shot (pas le daemon) ; le daemon reste pour l'UI Hub.
5. **Escalade vers le Hub** : le Hub **interroge** le daemon (`GET /repair/status`, même
   mécanisme que `update/status`) et c'est **le Hub** qui pousse la notification aux admins
   (notifications Hub existantes) : constat, remède proposé, bouton « Appliquer » qui
   appelle `POST /repair/apply` du daemon (token déjà détenu par le Hub pour update).
   → Zéro nouveau credential côté hôte ; pas de push hôte→Hub.
6. **Verrou** *(« my call » suite builder check #3)* : `repair` (one-shot et daemon) prend un
   **lock fichier propre à repair** (anti-concurrence repair↔repair) et fait une
   **détection passive** avant chaque action auto-safe : job update en cours
   (`update_state.json` running) → cycle différé ; **atelier actif sur l'app cible**
   (`.workshop.env` présent) → pull reporté en `needs-approval`. Aucune modification des
   chemins `update`/`atelier` (blast radius zéro sur le chemin critique de release) ; la
   fenêtre de course résiduelle est documentée et non destructive (les pré-checks d'update
   refusent eux-mêmes une app sale).
7. **Traçabilité** : journal JSONL (~/.config/hubctl/repair/history.jsonl : horodatage,
   finding id, catégorie, action, résultat) + `GET /repair/status` + notification résumé
   post-cycle (« 3 réparées, 2 en attente de validation ») **seulement si** quelque chose
   a changé (pas de spam quotidien).

### Phase 2 — IA locale (après Phase 1 en exploitation)

8. **Installation** : `hubctl repair --setup-ai` → appelle l'installateur Ollama du
   debug_agent (`check_ollama`, `run_setup`, modèle `granite3.2:2b`/`8b` selon GPU).
9. **Rôle de l'IA** : pour chaque finding `needs-approval` « analysable » (divergence,
   remote cassé, untracked en collision), l'IA reçoit le finding + contexte via les outils
   MCP read-only du debug_agent (read_file, db_query_select, app_status…) et produit une
   **proposition structurée** (JSON : verdict safe/risky, explication en français, remède
   recommandé parmi ceux connus). La proposition enrichit la notification Hub — l'action
   reste un clic humain. L'IA n'a **aucun** outil d'écriture et ne s'exécute que sur
   machine locale ; timeout et fallback « sans IA » (texte du remedy) si Ollama indisponible.
   **Exécution** *(« my call » suite builder check #5)* : l'analyse tourne **dans le cycle**
   (one-shot du timer et `/repair/run`), pas comme un service permanent. L'IA est un simple
   **client HTTP** du serveur Ollama (`localhost:11434`, installé hors de notre unité par
   l'installateur du debug_agent) → **aucun assouplissement de sandbox requis**
   (`PrivateDevices`/`ReadWritePaths` de l'unité n'impactent ni le GPU d'Ollama ni
   `~/.ollama`, puisqu'on ne touche ni `/dev/*` ni les modèles, uniquement l'API locale).
10. **Limites IA** : budget temps (ex. 2 min/case), ordre fixe des cases, journal de la
    réponse IA dans le history.jsonl.

## Laissé au builder

- Rendu des unités systemd (pattern `@DOCKER_GATEWAY@` existant) + re-rendu au update.
- Vérification : tests unitaires sur la catégorisation des findings (auto-safe/needs-approval)
  et les garde-fous (jamais divergent, jamais reset, jamais dev-checkout en auto-safe) ;
  contract tests env/daemon à l'image des workshop_operations.
- Wording des notifications (français, style parc).

## Périmètre cross-repo *(« my call » suite builder check #2)*

Le projet livre **deux sous-livrables** avec leurs cycles de release propres :
1. **hubctl** (branche `feat/auto-repair`) : `repair` CLI + endpoints `/repair/*` dans
   `update_serve.py` + timer systemd + catégorisation/lock/état + installateur IA (Phase 2).
2. **HUB_base** (branche dédiée, ex. `feat/repair-agent-integration`) : tâche périodique
   asyncio (pattern `periodic_backup_scheduler` dans `main.py`), probe de capacité
   (`GET /repair/status` — 404 → fonctionnalités Hub discrètement absentes), route proxy
   admin `POST /repair/apply`, notifications aux admins, carte UI vue Santé.

**Ordre de déploiement** : hubctl **d'abord** — dégradation gracieuse des deux côtés
(hubctl en avance : le Hub pas encore à jour n'interroge rien ; Hub en avance : probe 404 →
UI masquée, la réparation auto-safe reste active côté hôte). Aucun gate de version dur.

## Hors périmètre

- Déploiement automatique des versions (update) ; création de repos distants (cas du dépôt créé sans remote,
  décision humaine) ; réparation Docker/DB (→ app-workshop-mover) ; secrets (→ vault-manager).
