# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Finalisation d'une installation d'app — ce que le moteur fait sur l'hôte
SANS docker : le constat du certificat HTTPS en service et la synchronisation
du coffre (livraison 3, tâche 1 du plan « refonte du système de mise à jour »).

Module autonome (stdlib + ``cryptography``), importé EN TÊTE du moteur
(``engine_tx``) comme de la CLI (``actions``) : une seule implémentation,
aucun import différé. Les modules ``engine*.py`` restent en stdlib et ne
connaissent pas le coffre — la lecture X.509 et ``vault_manager`` vivent ici.

- :func:`cert_trust` : qui a signé un certificat — la CA de référence
  (émetteur égal à son sujet ET signature vérifiée), lui-même, une autre
  autorité, ``""`` s'il est illisible ;
- :func:`certificate_state` : l'état du certificat d'une app tel que le
  verdict le rangera — ``ok`` (signé par la CA du parc, lue sur disque : le
  moteur n'appelle jamais le Hub), ``self_signed``, ``unknown`` (absent,
  illisible, ou d'une autre autorité) ;
- :func:`sync_vault` : le coffre du parc reçoit l'état courant, AU MIEUX —
  absent ou verrouillé : passé (``skipped``), rien n'est lancé ; une erreur
  ou une sauvegarde qui ne rend pas la main : ``failed``. Un avertissement,
  jamais une exception ;
- :func:`finalize` : les deux pour une transaction, sous la forme que le
  verdict attend — ``{"cert", "coffre", "warnings"}`` — et JAMAIS
  d'exception : l'installation est faite, l'app tourne.

Aucun secret ne remonte : un avertissement cite le type d'une exception et,
pour une ``OSError``, la raison du système — jamais le message d'une
exception, qui peut transporter une valeur lue dans un ``.env``.
"""

import threading
from collections.abc import Callable
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ed448, ed25519

from hubctl_cli import hub_state
from hubctl_cli.coffre import Vault
from hubctl_cli.vault_manager import VaultManager

# États du verdict d'une installation (``job["verdict"]["finalize"]``).
CERT_OK = "ok"
CERT_SELF_SIGNED = "self_signed"
CERT_UNKNOWN = "unknown"
COFFRE_SYNCED = "synced"
COFFRE_SKIPPED = "skipped"
COFFRE_FAILED = "failed"

# La consigne quand le coffre n'a pas pu être synchronisé.
COFFRE_REMEDIATION = "hubctl vault backup"

# La CA racine du parc, sur disque : celle que le Hub sert à /api/pki/ca.crt
# (``./certs:/code/certs`` de son compose) et qui signe les apps (cert_sync).
_HUB_DIRNAME = "HUB_base"
_CA_RELPATH = ("certs", "ca", "ca.crt")
_CERT_RELPATH = ("ssl", "server.crt")

# Secondes d'attente de la sauvegarde du coffre. Toute étape d'un job a un
# budget : celle-ci lance un ``pg_dump`` (30 s, pris en charge par
# ``vault_manager``) puis la réplication PRA — une copie de fichiers qui peut
# durer, sur un support lent. Au-delà, le job écrira son verdict sans
# l'attendre : jamais un job resté ``running`` sur une étape « au mieux ».
VAULT_TIMEOUT = 600.0


# ── Le certificat ────────────────────────────────────────────────────────────


def _signed_by(cert: x509.Certificate, ca: x509.Certificate) -> bool:
    """Vrai si la signature de ``cert`` se vérifie avec la clé publique de
    ``ca`` — Ed25519/Ed448 (signature « pure » : pas de paramètres ni de
    condensat négociés) et les autres schémas (RSA, ECDSA…)."""
    public = ca.public_key()
    try:
        if isinstance(public, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
            public.verify(cert.signature, cert.tbs_certificate_bytes)
        else:
            public.verify(cert.signature, cert.tbs_certificate_bytes,
                          cert.signature_algorithm_parameters,
                          cert.signature_hash_algorithm)
        return True
    except Exception:
        return False


def cert_trust(cert_pem: bytes, ca_pem: str | bytes | None) -> str:
    """``"hub"`` si le certificat est signé par la CA de référence (émetteur
    égal au sujet de la CA et signature vérifiée), ``"self"`` s'il est
    auto-signé, ``"other"`` signé par ailleurs, ``""`` s'il est illisible.
    Sans CA de référence : ``"other"`` dès que l'émetteur diffère du sujet
    (signé, mais non vérifié)."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except (ValueError, TypeError):
        return ""
    issuer, subject = cert.issuer.rfc4514_string(), cert.subject.rfc4514_string()
    if ca_pem:
        try:
            ca = x509.load_pem_x509_certificate(
                ca_pem.encode("utf-8") if isinstance(ca_pem, str) else ca_pem)
        except (ValueError, TypeError):
            ca = None
        if ca is not None and issuer == ca.subject.rfc4514_string() \
                and _signed_by(cert, ca):
            return "hub"
    return "self" if issuer == subject else "other"


def certificate_state(cert_path: Path, ca_path: Path | None = None) -> str:
    """L'état du certificat ``cert_path`` pour le verdict d'une installation :
    ``"ok"`` s'il est signé par la CA ``ca_path`` (signature vérifiée),
    ``"self_signed"``, ``"unknown"`` s'il est absent, illisible, ou signé par
    une autre autorité — ou si la CA de référence est absente ou illisible
    (on ne conclut pas sans elle)."""
    try:
        cert_pem = Path(cert_path).read_bytes()
        ca_pem = None
        if ca_path is not None:
            try:
                ca_pem = Path(ca_path).read_bytes()
            except OSError:
                ca_pem = None                     # CA du parc absente : pas de preuve
        trust = cert_trust(cert_pem, ca_pem)
    except Exception:
        return CERT_UNKNOWN
    return {"hub": CERT_OK, "self": CERT_SELF_SIGNED}.get(trust, CERT_UNKNOWN)


# ── Le coffre ────────────────────────────────────────────────────────────────


def _within(timeout: float, action: Callable[[], object]) -> tuple[bool, str | None]:
    """Joue ``action`` dans un thread démon et l'attend au plus ``timeout``
    secondes : ``(True, None)`` si elle a rendu la main, ``(False, None)`` si
    elle tournait encore (l'appelant ne l'attend plus : le thread disparaît
    avec le processus du job), ``(False, cause)`` si elle a levé.

    La cause cite le type de l'exception et, pour une ``OSError``, la raison
    du système — jamais son message : il peut transporter une valeur lue dans
    un ``.env``, et un verdict finit dans ``job.json``."""
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            action()
        except Exception as error:                # le type seul : cf. docstring
            cause = type(error).__name__
            if isinstance(error, OSError) and error.strerror:
                cause += f" : {error.strerror}"
            outcome["cause"] = cause
        else:
            outcome["done"] = True

    thread = threading.Thread(target=run, name="install-finalize-coffre", daemon=True)
    thread.start()
    thread.join(max(0.0, float(timeout)))
    if "cause" in outcome:
        return False, str(outcome["cause"])
    return bool(outcome.get("done")), None


def sync_vault(vault_path: Path, *,
               timeout: float = VAULT_TIMEOUT) -> tuple[str, list[str]]:
    """Le coffre ``vault_path`` reçoit l'état courant du parc (tous ses
    ``.env`` — dont celui de l'app qui vient d'être installée —, la CA, la
    base du Hub), AU MIEUX : ``(statut, avertissements)``.

    - coffre absent : ``skipped`` — installation fraîche, il naît à la
      première ouverture du menu Coffre ;
    - présent mais que la clé locale (``parc.vault.key``, rôle « sauvegarde »
      du coffre) ne déverrouille pas : ``skipped`` — on ne force jamais le
      déverrouillage ; dans les deux cas rien n'est lancé ;
    - déverrouillé : ``VaultManager.backup_all()`` → ``synced`` ; une
      exception → ``failed`` ;
    - la sauvegarde tournait encore après ``timeout`` secondes → ``failed`` :
      le job ne l'attend pas plus.

    Jamais d'exception : l'app est installée, le verdict dit ce qu'il en est.
    """
    path = Path(vault_path)
    try:
        if not path.exists():
            return COFFRE_SKIPPED, []
        vault = Vault(path)
        if not vault.unlock_stored() or vault.is_locked:
            return COFFRE_SKIPPED, []
    except Exception:
        return COFFRE_SKIPPED, []
    done, cause = _within(timeout, lambda: VaultManager(vault).backup_all())
    if done:
        return COFFRE_SYNCED, []
    if cause:
        return COFFRE_FAILED, [
            f"la sauvegarde du coffre a échoué ({cause}) — l'app est installée ; "
            f"resynchronisez le coffre ({COFFRE_REMEDIATION})"]
    return COFFRE_FAILED, [
        f"la sauvegarde du coffre n'était pas terminée après {float(timeout):g} s — "
        f"le job ne l'attend plus ; vérifiez le coffre et resynchronisez-le "
        f"si besoin ({COFFRE_REMEDIATION})"]


# ── La transaction ───────────────────────────────────────────────────────────


def finalize(tx) -> dict:
    """Le constat de la finalisation d'une installation pour la transaction
    ``tx`` (``parc_root``, ``app_dir``) : l'état du certificat HTTPS en
    service (``ssl/server.crt`` de l'app, vérifié contre la CA du parc) et le
    coffre du parc (``hub_state.vault_path()``). Retour
    ``{"cert": …, "coffre": …, "warnings": […]}`` — les avertissements sont
    ceux du coffre ; le moteur forme ceux du certificat, qui sait lui seul
    s'il a relancé l'api. Les deux constats sont indépendants, et JAMAIS une
    exception ne remonte : l'app est installée, le verdict dit ce qu'il en
    est."""
    try:
        parc = Path(tx.parc_root)
        cert = certificate_state(
            Path(tx.app_dir).joinpath(*_CERT_RELPATH),
            parc.joinpath(_HUB_DIRNAME, *_CA_RELPATH))
    except Exception:
        cert = CERT_UNKNOWN
    try:
        coffre, warnings = sync_vault(hub_state.vault_path())
    except Exception as error:                  # filet : sync_vault ne lève pas
        coffre = COFFRE_FAILED
        warnings = [f"la finalisation du coffre a été interrompue "
                    f"({type(error).__name__}) — l'app est installée ; "
                    f"vérifiez le coffre ({COFFRE_REMEDIATION})"]
    return {"cert": cert, "coffre": coffre, "warnings": warnings}
