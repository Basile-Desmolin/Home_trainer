"""Sorties enregistrées et leur envoi : chaque sortie terminée devient un .fit dans le
dossier des sorties, puis part vers les comptes connectés ; un envoi raté (pas de
réseau, appli fermée trop tôt) est retenté au lancement suivant.

Le dossier est `sorties` dans le dossier de configuration (variable
HOME_TRAINER_RIDES pour un autre) ; `envois.json` y note, pour chaque fichier,
où il est parti.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..config import config_dir
from ..formats.fit_activity import ActivityPoint, activity_file_name, has_pauses, without_pauses, write_activity
from .accounts import SERVICES, AccountBook
from .services import Service, open_service
from .web import (CALLBACK_PORT, FileRejected, Http, SyncError, local_callback, parse_callback, urllib_http,
                  wait_for_code)

log = logging.getLogger(__name__)

STATUS_FILE = "envois.json"
NO_PAUSE_SUFFIX = "_sans-pauses"  # version d'une sortie sans ses pauses, pour Strava


def default_dir() -> Path:
    override = os.environ.get("HOME_TRAINER_RIDES")
    return Path(override) if override else config_dir() / "sorties"


@dataclass(frozen=True)
class SendReport:
    file: str
    service: str
    ok: bool
    message: str
    url: str | None = None
    rejected: bool = False  # refus du fichier lui-même : plus d'envoi automatique, le compte reste utilisable

    def __str__(self) -> str:
        label = {"strava": "Strava", "nolio": "Nolio"}.get(self.service, self.service)
        return f"{label} : {self.message}" if self.ok else self.message


class Outbox:
    def __init__(self, directory: Path | str | None = None) -> None:
        self.dir = Path(directory) if directory is not None else default_dir()
        self._lock = threading.Lock()

    # --- état des envois -------------------------------------------------

    def _read(self) -> dict:
        try:
            data = json.loads((self.dir / STATUS_FILE).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("état des envois illisible : %s", e)
            return {}

    def _write(self, data: dict) -> None:
        path = self.dir / STATUS_FILE
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def entries(self) -> dict:
        with self._lock:
            return self._read()

    # --- sorties ---------------------------------------------------------

    def add(self, points: list[ActivityPoint], title: str, description: str = "",
            dest: Path | str | None = None, ftp: float | None = None, hr_max: float | None = None,
            strava_without_pauses: bool = False) -> Path:
        """Enregistre la sortie en .fit et la met en attente d'envoi.

        Sans `dest`, le fichier prend un nom libre dans le dossier des sorties ; avec, il
        est écrit là (remplacé s'il existe) et envoyé depuis là. `ftp` et `hr_max` (profil) : FTP,
        TSS, IF et FC max écrits dans le .fit.

        `strava_without_pauses`, si la sortie a des pauses : une seconde version sans les pauses
        (`without_pauses`) est écrite à côté (nom suivi de `NO_PAUSE_SUFFIX`) et c'est elle que reçoit
        Strava ; les autres services reçoivent l'original. Ce n'est pas une sortie de plus dans la file."""
        start = min(p.at for p in points)
        if dest is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self.dir / activity_file_name(start, title)
            n = 2
            while path.exists():
                path = path.with_name(f"{path.stem.rsplit('~', 1)[0]}~{n}.fit")
                n += 1
        else:
            path = Path(dest).absolute()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.dir.mkdir(parents=True, exist_ok=True)  # pour envois.json
        write_activity(points, path, ftp=ftp, hr_max=hr_max)
        # Nolio attend un identifiant unique par sortie : l'heure de départ convient.
        entry = {"title": title, "description": description, "external_id": str(int(start)), "sent": {}}
        if strava_without_pauses and has_pauses(points):
            variant = path.with_name(f"{path.stem}{NO_PAUSE_SUFFIX}.fit")
            write_activity(without_pauses(points), variant, ftp=ftp, hr_max=hr_max)
            entry["files"] = {"strava": self._key(variant)}
        with self._lock:
            data = self._read()
            data[self._key(path)] = entry
            self._write(data)
        return path

    def _key(self, path: Path) -> str:
        """Nom d'un fichier dans `envois.json` : son nom dans le dossier des sorties, sinon son chemin
        complet (dossier / chemin absolu = ce chemin)."""
        return path.name if path.parent == self.dir.absolute() else str(path)

    def file_for(self, name: str, service: str) -> Path:
        """Fichier à envoyer à `service` pour la sortie `name` : sa version propre à ce service
        (Strava : sans les pauses) si elle existe dans l'entrée, sinon le fichier de la sortie.
        Une entrée d'une version précédente, sans `files`, ou un champ invalide : le fichier de la sortie."""
        files = self.entries().get(name, {}).get("files")
        own = files.get(service) if isinstance(files, dict) else None
        return self.dir / (own if isinstance(own, str) and own else name)

    def pending(self, services: list[str], retry_rejected: bool = False,
                since: dict[str, float] | None = None) -> list[tuple[str, str]]:
        """(fichier, service) pas encore envoyés, des plus anciens aux plus récents.

        Un fichier refusé par le service n'en fait partie qu'avec `retry_rejected` (envoi demandé).
        `since` (service → heure de connexion) : une sortie commencée avant n'en fait pas partie."""
        out = []
        for name, entry in sorted(self.entries().items()):
            sent = entry.get("sent", {})
            if not (self.dir / name).exists():
                continue
            out += [(name, s) for s in services if not sent.get(s, {}).get("ok")
                    and (retry_rejected or not sent.get(s, {}).get("rejected"))
                    and _start(entry) >= (since or {}).get(s, 0.0)]
        return out

    def mark(self, report: SendReport) -> None:
        with self._lock:
            data = self._read()
            entry = data.setdefault(report.file, {"title": Path(report.file).stem, "sent": {}})
            entry.setdefault("sent", {})[report.service] = {"ok": report.ok, "message": report.message,
                                                            "url": report.url, "rejected": report.rejected}
            self._write(data)

    def send(self, name: str, service: Service) -> SendReport:
        entry = self.entries().get(name, {})
        try:
            result = service.upload(self.file_for(name, service.key), entry.get("title") or Path(name).stem,
                                    entry.get("description", ""), entry.get("external_id") or Path(name).stem)
            report = SendReport(name, service.key, True, result.message, result.url)
        except FileRejected as e:
            report = SendReport(name, service.key, False, str(e), rejected=True)
        except SyncError as e:
            report = SendReport(name, service.key, False, str(e))
        except OSError as e:
            report = SendReport(name, service.key, False, f"{service.label} : fichier illisible ({e})",
                                rejected=True)
        self.mark(report)
        return report


def _start(entry: dict) -> float:
    """Heure de départ d'une sortie de la file (son identifiant pour Nolio) ; 0 si inconnue."""
    try:
        return float(entry.get("external_id") or 0)
    except (TypeError, ValueError):
        return 0.0


def auto_services(book: AccountBook) -> list[str]:
    return [s for s in SERVICES if book[s].connected and book[s].auto]


def connection_times(book: AccountBook) -> dict[str, float]:
    """Heure de connexion de chaque compte : l'envoi automatique ne prend pas les sorties d'avant."""
    return {s: book[s].since for s in SERVICES}


def send_pending(outbox: Outbox, book: AccountBook, http: Http = urllib_http,
                 only: str | None = None, retry_rejected: bool = False) -> list[SendReport]:
    """Envoie tout ce qui attend vers les comptes connectés en envoi automatique.

    Les jetons renouvelés sont enregistrés après chaque fichier (et même si l'envoi
    s'interrompt). Un compte qui échoue (réseau, accès refusé) n'est pas retenté pour
    les fichiers suivants de ce passage ; un fichier refusé n'arrête pas les suivants,
    et n'est renvoyé qu'avec `retry_rejected` (envoi demandé par l'utilisateur). Les
    sorties d'avant la connexion d'un compte ne partent aussi que sur demande.
    """
    services = {s: open_service(s, book[s], http) for s in auto_services(book)}
    reports, failed = [], set()
    since = None if retry_rejected else connection_times(book)
    try:
        for name, key in outbox.pending(list(services), retry_rejected, since):
            if key in failed or (only is not None and name != only):
                continue
            report = outbox.send(name, services[key])
            book.save()  # jeton peut-être renouvelé pendant cet envoi
            reports.append(report)
            if not report.ok and not report.rejected:
                failed.add(key)
    finally:
        if services:
            book.save()
    return reports


@dataclass(frozen=True)
class Authorization:
    """Connexion OAuth en cours : page d'accord à ouvrir, et où la réponse reviendra."""

    url: str
    state: str
    redirect_uri: str

    @property
    def local(self) -> tuple[int, str] | None:
        """(port, chemin) quand la réponse revient sur http://localhost ; None : adresse à recopier."""
        return local_callback(self.redirect_uri)


def start_connect(service: Service, port: int = CALLBACK_PORT) -> Authorization:
    if not service.account.configured:
        raise SyncError(f"{service.label} : saisissez d'abord l'identifiant et le secret de votre appli API")
    state = secrets.token_urlsafe(16)
    redirect = service.redirect_uri(port)
    return Authorization(service.authorize_url(redirect, state), state, redirect)


def finish_connect(service: Service, book: AccountBook, auth: Authorization, code: str) -> None:
    """Échange le code contre les jetons et les garde, avec l'heure de connexion."""
    try:
        service.exchange_code(code, auth.redirect_uri)
    except SyncError as e:
        raise SyncError(f"{e} (URL de rappel envoyée : {auth.redirect_uri}, elle doit être exactement "
                        f"celle déclarée chez {service.label})") from e
    if not service.account.since:
        service.account.since = time.time()
    book.save()


def connect(service: Service, book: AccountBook, open_browser: Callable[[str], object],
            port: int = CALLBACK_PORT, timeout_s: float = 300, cancel: threading.Event | None = None,
            paste: Callable[[], str | None] | None = None) -> None:
    """Connexion OAuth : ouvre la page d'accord du service, attend la réponse et garde les jetons.

    Avec une URL de rappel http://localhost, la réponse arrive d'elle-même ; sinon (https…),
    `paste` rend l'adresse de la page affichée après l'accord, recopiée par l'utilisateur.
    """
    auth = start_connect(service, port)
    local = auth.local
    if local is None:
        if paste is None:
            raise SyncError(f"{service.label} : URL de rappel {auth.redirect_uri} non prise en charge")
        open_browser(auth.url)
        pasted = paste()
        if not pasted:
            raise SyncError("connexion annulée")
        code = parse_callback(pasted, auth.state)
    else:
        code = wait_for_code(local[1], auth.state, local[0], timeout_s, ready=lambda: open_browser(auth.url),
                             cancel=cancel)
    finish_connect(service, book, auth, code)
