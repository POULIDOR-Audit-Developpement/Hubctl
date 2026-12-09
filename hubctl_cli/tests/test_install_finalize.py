# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de install_finalize — ce que la finalisation d'une installation fait
sur l'hôte sans docker (livraison 3, tâche 1 du plan « refonte du système de
mise à jour ») : le constat du certificat HTTPS en service (X.509) et la
synchronisation du coffre.

Contrats testés :

- ``cert_trust`` : qui a signé un certificat — la CA de référence (émetteur
  égal à son sujet ET signature vérifiée), lui-même, une autre autorité,
  ``""`` s'il est illisible. C'est l'unique implémentation : la CLI
  (``actions._cert_signed_by_hub``, rattrapage d'une app déjà installée) lui
  délègue ;
- ``certificate_state`` : l'état du verdict — ``ok`` (signé par la CA du
  parc, lue sur disque), ``self_signed``, ``unknown`` (absent, illisible, ou
  d'une autre autorité) ;
- ``sync_vault`` : AU MIEUX — coffre absent ou verrouillé (sans clé locale)
  → ``skipped``, rien n'est lancé ; déverrouillable par la clé locale →
  ``backup_all`` → ``synced`` ; exception → ``failed`` ; sauvegarde qui ne
  rend pas la main → ``failed`` au bout du délai, le JOB ne reste pas
  ``running``. Un avertissement, jamais une exception, et jamais le message
  d'une exception (un secret du coffre ne finit pas dans un verdict) ;
- ``finalize`` : les deux pour une transaction, ``{"cert", "coffre",
  "warnings"}`` — et JAMAIS d'exception.

Isolation : mini-PKI réelle (Ed25519 : instantané). Le coffre est un VRAI
coffre chiffré sous ``tmp_path`` — la garde de ``conftest.py`` éloigne celui
du poste. ``VaultManager.backup_all`` est remplacé sauf quand le test éprouve
la sauvegarde réelle : la vraie lance ``docker exec hub-db pg_dump``.
"""
import datetime
import errno
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID

from hubctl_cli import hub_state
from hubctl_cli import install_finalize as fin
from hubctl_cli import vault_manager as vm
from hubctl_cli.coffre import Vault

PASSWORD = "phrase-de-test-du-coffre"


# ── Mini-PKI réelle ──────────────────────────────────────────────────────────


class _Pki:
    """Une CA (celle du parc), un certificat serveur signé par elle, un
    auto-signé, un certificat signé par une autre CA."""

    def __init__(self):
        self.ca_key = ed25519.Ed25519PrivateKey.generate()
        self.ca_name = self._name("CA du parc de test")
        self.ca_pem = self._pem(self._signed(self.ca_name, self.ca_name,
                                             self.ca_key, self.ca_key, ca=True))
        self.park_signed = self._issue("monapp", self.ca_key, self.ca_name)
        own = ed25519.Ed25519PrivateKey.generate()
        me = self._name("monapp")
        self.self_signed = self._pem(self._signed(me, me, own, own))
        self.other_signed = self._issue("monapp", ed25519.Ed25519PrivateKey.generate(),
                                        self._name("Autre CA"))

    @staticmethod
    def _name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def _signed(self, subject, issuer, subject_key, issuer_key, *, ca=False):
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                   .public_key(subject_key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=365)))
        if ca:
            builder = builder.add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=True)
        return builder.sign(issuer_key, None)

    def _issue(self, cn, issuer_key, issuer_name):
        key = ed25519.Ed25519PrivateKey.generate()
        return self._pem(self._signed(self._name(cn), issuer_name, key, issuer_key))

    @staticmethod
    def _pem(cert):
        return cert.public_bytes(serialization.Encoding.PEM)


# ── Coffres de test ──────────────────────────────────────────────────────────


def _coffre(tmp_path, *, key=True) -> Path:
    """Un VRAI coffre chiffré (vide) sous ``tmp_path`` ; sa clé locale
    (``parc.vault.key``) le déverrouille — ou rien ne le déverrouille."""
    path = tmp_path / "coffre" / "parc.vault.enc"
    path.parent.mkdir(parents=True, exist_ok=True)
    vault = Vault(path)
    assert vault.unlock(PASSWORD)
    vault.save()
    if key:
        vault.store_passphrase(PASSWORD)
    return path


def _spy_backups(monkeypatch, *, never=False):
    """Remplace ``VaultManager.backup_all`` (docker exec hub-db, réplication
    PRA) par un espion qui note ``(chemin du coffre, déverrouillé)`` ; avec
    ``never``, tout appel est une erreur du test."""
    seen = []

    def backup_all(self, *, on_log=None):
        assert not never, "aucune sauvegarde ne devait partir"
        seen.append((self.vault.path, not self.vault.is_locked))
        return {"env": 0, "files": 0, "ca": 0, "db": False, "pra": None}

    monkeypatch.setattr(vm.VaultManager, "backup_all", backup_all)
    return seen


def _write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())


# ── cert_trust : qui a signé ce certificat ───────────────────────────────────


@pytest.mark.parametrize("cert, ca, attendu", [
    ("park_signed", "ca", "hub"),      # émetteur = CA et signature vérifiée
    ("self_signed", "ca", "self"),
    ("other_signed", "ca", "other"),
    ("park_signed", None, "other"),    # sans CA de référence : signé, non vérifié
    ("park_signed", "invalide", "other"),
    ("illisible", "ca", ""),
], ids=["ca-du-parc", "auto-signé", "autre-ca", "sans-ca", "ca-illisible",
        "certificat-illisible"])
def test_cert_trust(cert, ca, attendu):
    pki = _Pki()
    cert_pem = b"pas un certificat" if cert == "illisible" else getattr(pki, cert)
    ca_pem = {"ca": pki.ca_pem, None: None, "invalide": "pas une CA"}[ca]
    assert fin.cert_trust(cert_pem, ca_pem) == attendu


def test_cert_trust_accepts_the_ca_as_text():
    """La CA arrive en octets depuis le disque (le moteur) et en texte depuis
    le Hub (la CLI, rattrapage d'une app installée) : même verdict."""
    pki = _Pki()
    assert fin.cert_trust(pki.park_signed, pki.ca_pem.decode()) == "hub"
    assert fin.cert_trust(pki.self_signed, pki.ca_pem.decode()) == "self"


# ── certificate_state : l'état du verdict ────────────────────────────────────


def test_certificate_state_reads_the_cert_and_the_parc_ca(tmp_path):
    """``ok`` seulement si le certificat est signé par la CA du PARC (lue sur
    disque) ; auto-signé → ``self_signed`` ; absent, illisible, d'une autre
    autorité, ou CA du parc absente → ``unknown``."""
    pki = _Pki()
    ca = tmp_path / "HUB_base" / "certs" / "ca" / "ca.crt"
    cert = tmp_path / "APPS" / "monapp" / "ssl" / "server.crt"
    assert fin.certificate_state(cert, ca) == "unknown"           # absent
    _write(cert, pki.self_signed)
    assert fin.certificate_state(cert, ca) == "self_signed"
    _write(cert, pki.park_signed)
    assert fin.certificate_state(cert, ca) == "unknown"           # CA du parc absente
    assert fin.certificate_state(cert, None) == "unknown"         # pas de CA de référence
    _write(ca, pki.ca_pem)
    assert fin.certificate_state(cert, ca) == "ok"
    _write(cert, pki.other_signed)
    assert fin.certificate_state(cert, ca) == "unknown"           # une autre autorité
    _write(cert, b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    assert fin.certificate_state(cert, ca) == "unknown"           # illisible


# ── sync_vault : au mieux, jamais d'exception ────────────────────────────────


def test_sync_vault_without_vault_is_skipped_and_launches_nothing(tmp_path, monkeypatch):
    _spy_backups(monkeypatch, never=True)
    assert fin.sync_vault(tmp_path / "absent" / "parc.vault.enc") == ("skipped", [])


def test_sync_vault_locked_is_skipped_and_launches_nothing(tmp_path, monkeypatch):
    """Coffre présent, sans clé locale (ou illisible) : on ne force jamais le
    déverrouillage — rien n'est sauvegardé, ce n'est pas une erreur."""
    path = tmp_path / "coffre" / "parc.vault.enc"
    _write(path, b"un coffre qu'aucune cle du poste ne sait decrypter")
    _spy_backups(monkeypatch, never=True)
    assert fin.sync_vault(path) == ("skipped", [])
    path.unlink()
    _coffre(tmp_path, key=False)                    # coffre valide, clé absente
    assert fin.sync_vault(path) == ("skipped", [])


def test_sync_vault_unreadable_vault_is_skipped_and_launches_nothing(tmp_path, monkeypatch):
    """Le déverrouillage lève (coffre corrompu) : passé comme un coffre
    verrouillé — rien n'est lancé, et surtout rien ne remonte."""
    path = _coffre(tmp_path)

    def broken(self):
        raise ValueError("coffre illisible")

    monkeypatch.setattr(Vault, "unlock_stored", broken)
    _spy_backups(monkeypatch, never=True)
    assert fin.sync_vault(path) == ("skipped", [])


def test_sync_vault_unlockable_hands_an_open_vault_to_the_backup(tmp_path, monkeypatch):
    """Coffre présent et déverrouillable par la clé locale : la sauvegarde
    part, sur CE coffre, déverrouillé."""
    path = _coffre(tmp_path)
    seen = _spy_backups(monkeypatch)
    assert fin.sync_vault(path) == ("synced", [])
    assert seen == [(path, True)]


def test_sync_vault_stores_the_installed_app_env(tmp_path, monkeypatch):
    """La vraie sauvegarde, docker en moins : le ``.env`` de l'app qui vient
    d'être installée entre au coffre — c'était le but de l'étape."""
    apps = tmp_path / "APPS"
    _write(apps / "monapp" / ".env",
           "APP_SLUG=monapp\nAPI_PORT=9101\nPOSTGRES_PASSWORD=ne-doit-jamais-fuir\n")
    monkeypatch.setattr(hub_state, "APPS_DIR", apps)
    monkeypatch.setattr(hub_state, "HUB_DIR", tmp_path / "HUB_base")     # pas de Hub ici
    monkeypatch.setattr(vm, "_backup_db", lambda vault, *, on_log=None: False)   # docker exec
    path = _coffre(tmp_path)
    assert fin.sync_vault(path) == ("synced", [])
    vault = Vault(path)
    assert vault.unlock_stored()
    assert vault.get_entry("app:monapp") == {
        "APP_SLUG": "monapp", "API_PORT": "9101",
        "POSTGRES_PASSWORD": "ne-doit-jamais-fuir"}


@pytest.mark.parametrize("error, attendus", [
    (OSError(errno.ENOSPC, "No space left on device"),
     ["OSError", "No space left on device"]),
    (RuntimeError("une panne quelconque"), ["RuntimeError"]),
], ids=["oserror", "autre"])
def test_sync_vault_failure_is_a_warning_with_the_type_only(
        tmp_path, monkeypatch, error, attendus):
    path = _coffre(tmp_path)

    def backup_all(self, *, on_log=None):
        raise error

    monkeypatch.setattr(vm.VaultManager, "backup_all", backup_all)
    status, warnings = fin.sync_vault(path)
    assert status == "failed"
    assert len(warnings) == 1
    for attendu in attendus:
        assert attendu in warnings[0]
    assert "hubctl vault backup" in warnings[0]       # la conduite à tenir


def test_sync_vault_failure_never_quotes_an_exception_message(tmp_path, monkeypatch):
    """Le message d'une exception peut transporter une valeur lue dans un
    ``.env`` : il ne finit jamais dans un verdict (règle « jamais de secret
    dans un journal ») — le type seul est cité."""
    path = _coffre(tmp_path)

    def backup_all(self, *, on_log=None):
        raise RuntimeError("cannot write value 'mot-de-passe-secret-42' of app:monapp")

    monkeypatch.setattr(vm.VaultManager, "backup_all", backup_all)
    _status, warnings = fin.sync_vault(path)
    assert warnings and "mot-de-passe-secret-42" not in " ".join(warnings)
    assert "cannot write" not in " ".join(warnings)


def test_sync_vault_backup_that_never_returns_is_bounded(tmp_path, monkeypatch):
    """La sauvegarde ne rend pas la main (réplication PRA sur un support
    bloqué) : le job ne l'attend pas au-delà du délai — ``failed`` et un
    avertissement, jamais un job resté ``running``."""
    path = _coffre(tmp_path)
    started, release = threading.Event(), threading.Event()

    def stuck(self, *, on_log=None):
        started.set()
        release.wait(30)

    monkeypatch.setattr(vm.VaultManager, "backup_all", stuck)
    try:
        status, warnings = fin.sync_vault(path, timeout=0.3)
        assert started.wait(5)
        assert status == "failed"
        assert len(warnings) == 1 and "0.3" in warnings[0] and "hubctl vault backup" in warnings[0]
    finally:
        release.set()


# ── finalize : la transaction entière, jamais d'exception ────────────────────


def test_finalize_reports_the_cert_and_the_coffre_of_the_transaction(tmp_path, monkeypatch):
    pki = _Pki()
    parc = tmp_path / "parc"
    app = parc / "APPS" / "monapp"
    _write(parc / "HUB_base" / "certs" / "ca" / "ca.crt", pki.ca_pem)
    _write(app / "ssl" / "server.crt", pki.park_signed)
    coffre = _coffre(tmp_path)
    monkeypatch.setattr(hub_state, "vault_path", lambda: coffre)
    seen = _spy_backups(monkeypatch)
    assert fin.finalize(SimpleNamespace(parc_root=parc, app_dir=app)) == {
        "cert": "ok", "coffre": "synced", "warnings": []}
    assert seen == [(coffre, True)]


def test_finalize_never_raises(tmp_path):
    """Transaction mutilée (aucun parc, aucune app) : pas d'exception — le
    verdict a de quoi se faire, l'installation reste réussie."""
    assert fin.finalize(SimpleNamespace(parc_root=None, app_dir=None)) == {
        "cert": "unknown", "coffre": "skipped", "warnings": []}


def test_finalize_survives_a_failing_coffre(tmp_path, monkeypatch):
    coffre = _coffre(tmp_path)
    monkeypatch.setattr(hub_state, "vault_path", lambda: coffre)

    def backup_all(self, *, on_log=None):
        raise PermissionError(errno.EACCES, "Permission non accordée")

    monkeypatch.setattr(vm.VaultManager, "backup_all", backup_all)
    outcome = fin.finalize(SimpleNamespace(parc_root=tmp_path, app_dir=tmp_path / "app"))
    assert outcome["cert"] == "unknown" and outcome["coffre"] == "failed"
    assert len(outcome["warnings"]) == 1 and "Permission non accordée" in outcome["warnings"][0]
