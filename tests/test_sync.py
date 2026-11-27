"""Sorties en .fit d'activité et envoi vers Strava / Nolio (réseau simulé)."""

import base64
import json
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlparse

import pytest
from garmin_fit_sdk import Decoder, Stream

from home_trainer.bricks import parse_workout
from home_trainer.formats.fit_activity import ActivityPoint, activity_file_name, encode_activity, summarize
from home_trainer.sync import (AccountBook, Nolio, Outbox, Strava, SyncError, connect, finish_connect, parse_callback,
                               send_pending, start_connect)
from home_trainer.sync import secret
from home_trainer.sync.outbox import Authorization
from home_trainer.sync.web import FileRejected, Response, local_callback, multipart, wait_for_code
from home_trainer.ui.session import FreeMode, FreeRideSession, State, WorkoutSession, ride_points, ride_title

T0 = 1_759_480_000  # 3 octobre 2025, 8 h 26 UTC


def decode(data: bytes) -> dict:
    assert Decoder(Stream.from_byte_array(bytearray(data))).check_integrity()
    messages, errors = Decoder(Stream.from_byte_array(bytearray(data))).read()
    assert errors == []
    return messages


def ride(n=120, start=T0, **kw):
    return [ActivityPoint(start + i, 200, 90, 140, 36.0, **kw) for i in range(n)]


# --- .fit d'activité ----------------------------------------------------------

def test_activity_fit_is_valid_with_records_and_summary():
    m = decode(encode_activity(ride()))
    assert m["file_id_mesgs"][0]["type"] == "activity"
    assert len(m["record_mesgs"]) == 120
    session = m["session_mesgs"][0]
    assert session["sport"] == "cycling" and session["sub_sport"] == "indoor_cycling"
    assert session["total_timer_time"] == 120
    assert session["avg_power"] == 200 and session["normalized_power"] == 200
    assert session["avg_heart_rate"] == 140 and session["avg_cadence"] == 90
    assert session["total_distance"] == pytest.approx(1200, abs=1)  # 36 km/h = 10 m/s pendant 120 s
    last = m["record_mesgs"][-1]
    assert last["power"] == 200 and last["distance"] == pytest.approx(1200, abs=1)
    assert m["activity_mesgs"][0]["num_sessions"] == 1


def test_pause_stops_timer_and_distance():
    points = ride(60) + ride(60, start=T0 + 600)  # 9 minutes de pause au milieu
    m = decode(encode_activity(points))
    session = m["session_mesgs"][0]
    assert session["total_timer_time"] == 120
    assert session["total_elapsed_time"] == 660
    assert session["total_distance"] == pytest.approx(1200, abs=1)
    events = [(e["event"], e["event_type"]) for e in m["event_mesgs"]]
    assert events == [("timer", "start"), ("timer", "stop"), ("timer", "start"), ("timer", "stop_all")]


def paused_ride():
    """45 min à 200 W, 10 min 49 s de pause, 45 min à 200 W ; chronomètre arrêté pendant la pause."""
    first = [ActivityPoint(T0 + i, 200, 90, 140, 36.0, lap=0, timer_s=i + 1) for i in range(2700)]
    resume = T0 + 2699 + 649  # 649 s entre la dernière mesure avant l'arrêt et la reprise
    second = [ActivityPoint(resume + i, 200, 90, 140, 36.0, lap=1, timer_s=2701 + i) for i in range(2700)]
    return first + second


def test_without_pauses_removes_the_pause_but_keeps_the_ride():
    """Strava compte la pause d'une sortie sans GPS comme du déplacement : la version sans pause
    a un temps écoulé égal au temps de pédalage ; chronomètre, distance, puissance, NP, TSS, tours
    et heure de départ ne changent pas.

    Exemple chiffré : 5400 mesures, pause de 649 s entre deux mesures (648 s de chronomètre arrêté).
    Avant : écoulé 6048 s, chronomètre 5400 s. Après : écoulé 5400 s, chronomètre 5400 s."""
    from home_trainer.formats.fit_activity import has_pauses, without_pauses
    points = paused_ride()
    flat = without_pauses(points)
    assert has_pauses(points) and not has_pauses(flat)
    assert flat[2699].at == T0 + 2699 and flat[2700].at == T0 + 2700  # la reprise suit d'une seconde
    assert [p.timer_s for p in flat] == [p.timer_s for p in points]
    before = decode(encode_activity(points, ftp=250))["session_mesgs"][0]
    after_m = decode(encode_activity(flat, ftp=250))
    after = after_m["session_mesgs"][0]
    assert (before["total_elapsed_time"], before["total_timer_time"]) == (6048, 5400)
    assert (after["total_elapsed_time"], after["total_timer_time"]) == (5400, 5400)
    for key in ("total_distance", "avg_power", "normalized_power", "training_stress_score",
                "intensity_factor", "start_time", "avg_heart_rate"):
        assert after[key] == before[key], key
    assert after["total_distance"] == pytest.approx(54000, abs=1)  # 10 m/s pendant 5400 s
    assert [e["event_type"] for e in after_m["event_mesgs"]] == ["start", "stop_all"]
    assert [(lap["total_elapsed_time"], lap["total_timer_time"]) for lap in after_m["lap_mesgs"]] == [
        (2700, 2700), (2700, 2700)]
    assert without_pauses(ride()) == ride()  # sans pause, rien ne change


def test_without_pauses_without_ride_timer():
    """Sans chronomètre (`timer_s`), un trou de plus de 5 s est une pause : la mesure qui suit
    est placée une seconde après la précédente."""
    from home_trainer.formats.fit_activity import without_pauses
    flat = without_pauses(ride(60) + ride(60, start=T0 + 600))
    assert [p.at for p in flat] == [T0 + i for i in range(120)]
    session = decode(encode_activity(flat))["session_mesgs"][0]
    assert session["total_elapsed_time"] == session["total_timer_time"] == 120


def test_sensor_gap_is_not_a_pause_to_remove():
    """Capteur muet pendant que le chronomètre tourne : ce n'est pas une pause, l'heure reste."""
    from home_trainer.formats.fit_activity import has_pauses, without_pauses
    points = [ActivityPoint(T0 + i, 200, timer_s=i + 1) for i in range(60)]
    points += [ActivityPoint(T0 + 80 + i, 200, timer_s=81 + i) for i in range(60)]
    assert not has_pauses(points) and without_pauses(points) == points


def test_one_lap_per_brick_and_grade():
    points = ride(30, lap=0) + ride(30, start=T0 + 30, lap=1, grade_pct=-2.5)
    m = decode(encode_activity(points))
    assert len(m["lap_mesgs"]) == 2 and m["session_mesgs"][0]["num_laps"] == 2
    assert m["record_mesgs"][-1]["grade"] == -2.5
    assert "grade" not in m["record_mesgs"][0]


def test_missing_values_are_left_out():
    m = decode(encode_activity([ActivityPoint(T0 + i, 150) for i in range(10)]))
    record = m["record_mesgs"][0]
    assert record["power"] == 150 and "heart_rate" not in record and "cadence" not in record
    assert "avg_heart_rate" not in m["session_mesgs"][0]


def test_summary_and_file_name():
    s = summarize(ride(60))
    assert s.avg_speed_kmh == pytest.approx(36)
    assert s.work_j == pytest.approx(12_000)
    name = activity_file_name(T0, "Sweet spot : 3×10'")
    assert name.endswith("_Sweet-spot-3-10.fit") and name.startswith("2025-10-0")


# --- séances et mode libre -----------------------------------------------------

def test_workout_session_samples_become_points_with_laps():
    s = WorkoutSession(parse_workout("1m@100 1m@200"), 250)
    s.start()
    for i in range(120):
        s.record(150, 90, 130, 30.0, at=T0 + i)
        s.tick(1)
    points = ride_points(s.samples)
    assert len(points) == 120 and {p.lap for p in points} == {0, 1}
    assert points[0].speed_kmh == 30.0 and points[0].at == T0
    assert s.state is State.FINISHED
    title, text = ride_title(s)
    assert title == s.workout.name and "arrêtée" not in text


def test_free_ride_title_tells_slope():
    f = FreeRideSession(250)
    f.start()
    f.record(200, at=T0)
    f.mode = FreeMode.SLOPE
    f.record(200, at=T0 + 1)
    assert ride_title(f) == ("Mode libre", "Mode libre sur home trainer (ERG et pente simulée).")
    assert ride_points(f.samples)[1].grade_pct == 0.0


# --- réseau simulé ------------------------------------------------------------

class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        status, data = self.responses.pop(0)
        return Response(status, json.dumps(data).encode())


def connected(book, key):
    a = book[key]
    a.client_id, a.client_secret = "123", "secret"
    a.access_token, a.refresh_token, a.expires_at = "tok", "ref", time.time() + 3600
    return a


@pytest.fixture
def book(tmp_path):
    return AccountBook(tmp_path / "comptes.json")


@pytest.fixture
def outbox(tmp_path):
    return Outbox(tmp_path / "sorties")


def test_strava_upload_waits_for_activity(book, tmp_path):
    connected(book, "strava")
    http = FakeHttp((201, {"id_str": "9", "status": "Your activity is still being processed."}),
                    (200, {"id_str": "9", "activity_id": 42}))
    service = Strava(book["strava"], http, sleep=lambda s: None)
    path = tmp_path / "s.fit"
    path.write_bytes(encode_activity(ride(60)))
    result = service.upload(path, "Sweet spot", "desc", "ext-1")
    assert result.url == "https://www.strava.com/activities/42"
    method, url, headers, body = http.calls[0]
    assert url == "https://www.strava.com/api/v3/uploads" and headers["Authorization"] == "Bearer tok"
    assert b'name="data_type"\r\n\r\nfit' in body and b'name="trainer"\r\n\r\n1' in body
    assert http.calls[1][1].endswith("/uploads/9")


def test_strava_duplicate_counts_as_sent(book, tmp_path):
    connected(book, "strava")
    http = FakeHttp((201, {"id": 9, "error": "s.fit duplicate of <a href='/activities/77'>Sortie</a>"}))
    path = tmp_path / "s.fit"
    path.write_bytes(b"x")
    result = Strava(book["strava"], http).upload(path, "t", "", "e")
    assert result.url.endswith("/77") and "déjà" in result.message


def test_strava_refreshes_expired_token(book):
    a = connected(book, "strava")
    a.expires_at = 0
    http = FakeHttp((200, {"access_token": "new", "refresh_token": "ref2", "expires_at": time.time() + 21600}))
    assert Strava(a, http).access_token() == "new"
    form = parse_qs(http.calls[0][3].decode())
    assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["ref"]
    assert form["client_secret"] == ["secret"]
    assert a.refresh_token == "ref2"


def test_nolio_upload_is_base64_json(book, tmp_path):
    connected(book, "nolio")
    http = FakeHttp((202, {}))
    path = tmp_path / "s.fit"
    path.write_bytes(b"FITDATA")
    result = Nolio(book["nolio"], http).upload(path, "Mode libre", "desc", "1759480000")
    assert result.message == "envoyée"
    method, url, headers, body = http.calls[0]
    assert url == "https://www.nolio.io/api/upload/file/" and headers["Content-Type"] == "application/json"
    payload = json.loads(body)
    assert payload["format"] == "fit" and base64.b64decode(payload["data"]) == b"FITDATA"
    assert payload["id_partner"] == "1759480000" and payload["title"] == "Mode libre"


def test_nolio_refusal_mentioning_import_is_not_a_success(book, tmp_path):
    """Faux succès Nolio : un refus contenant « imported » comptait comme envoyé."""
    connected(book, "nolio")
    path = tmp_path / "s.fit"
    path.write_bytes(b"FITDATA")
    with pytest.raises(FileRejected):
        Nolio(book["nolio"], FakeHttp((400, {"detail": "File could not be imported"}))).upload(path, "t", "", "1")
    duplicate = FakeHttp((400, {"detail": "This activity has already been imported"}))
    assert Nolio(book["nolio"], duplicate).upload(path, "t", "", "1").message == "déjà présente sur Nolio"


def test_nolio_token_uses_basic_auth(book):
    a = book["nolio"]
    a.client_id, a.client_secret = "id", "sec"
    http = FakeHttp((200, {"access_token": "a", "refresh_token": "r", "expires_in": 86400}))
    Nolio(a, http).exchange_code("CODE", "http://localhost:8765/nolio")
    headers, body = http.calls[0][2], parse_qs(http.calls[0][3].decode())
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"id:sec").decode()
    assert body == {"grant_type": ["authorization_code"], "code": ["CODE"],
                    "redirect_uri": ["http://localhost:8765/nolio"]}
    assert a.connected and a.expires_at > time.time() + 80000


def test_outbox_sends_pending_and_retries_failures(book, outbox):
    connected(book, "strava")
    connected(book, "nolio")
    path = outbox.add(ride(), "Sweet spot", "Séance")
    assert path.exists() and outbox.pending(["strava", "nolio"]) == [(path.name, "strava"), (path.name, "nolio")]
    http = FakeHttp((201, {"id": 1, "activity_id": 5}), (500, {"detail": "panne"}))
    reports = send_pending(outbox, book, http)
    assert [r.ok for r in reports] == [True, False]
    assert "HTTP 500" in reports[1].message
    assert outbox.pending(["strava", "nolio"]) == [(path.name, "nolio")]
    send_pending(outbox, book, FakeHttp((202, {})))
    assert outbox.pending(["strava", "nolio"]) == []
    assert AccountBook.load(book.path)["nolio"].connected  # comptes enregistrés


def test_strava_gets_the_version_without_pauses_and_nolio_the_ride(book, outbox):
    """« Enregistrer sans les pauses » : une version sans pause à côté du .fit, envoyée à Strava
    seulement ; une seule sortie dans la file (pas de doublon vers Nolio)."""
    connected(book, "strava")
    connected(book, "nolio")
    path = outbox.add(paused_ride(), "Endurance", strava_without_pauses=True)
    variant = path.with_name(path.stem + "_sans-pauses.fit")
    assert variant.exists() and list(outbox.entries()) == [path.name]
    assert outbox.entries()[path.name]["files"] == {"strava": variant.name}
    assert outbox.pending(["strava", "nolio"]) == [(path.name, "strava"), (path.name, "nolio")]
    http = FakeHttp((201, {"id": 1, "activity_id": 5}), (202, {}))
    reports = send_pending(outbox, book, http)
    assert [(r.file, r.service, r.ok) for r in reports] == [(path.name, "strava", True), (path.name, "nolio", True)]
    strava_body, nolio_body = http.calls[0][3], http.calls[1][3]
    assert variant.read_bytes() in strava_body and path.read_bytes() not in strava_body
    assert base64.b64decode(json.loads(nolio_body)["data"]) == path.read_bytes()
    elapsed = decode(variant.read_bytes())["session_mesgs"][0]["total_elapsed_time"]
    assert elapsed == 5400 and decode(path.read_bytes())["session_mesgs"][0]["total_elapsed_time"] == 6048


def test_version_without_pauses_follows_the_chosen_folder(outbox, tmp_path):
    dest = tmp_path / "ailleurs" / "Ma sortie.fit"
    path = outbox.add(paused_ride(), "Endurance", dest=dest, strava_without_pauses=True)
    variant = dest.with_name("Ma sortie_sans-pauses.fit")
    assert variant.exists() and outbox.file_for(str(path), "strava") == variant.absolute()
    assert outbox.file_for(str(path), "nolio") == path


def test_no_version_without_pauses_for_a_ride_without_pause(outbox):
    path = outbox.add(ride(), "Sweet spot", strava_without_pauses=True)
    assert [f.name for f in outbox.dir.glob("*.fit")] == [path.name]
    assert "files" not in outbox.entries()[path.name]
    assert outbox.file_for(path.name, "strava") == path


def test_old_or_invalid_queue_entry_sends_the_ride_file(outbox):
    """`envois.json` d'une version précédente (sans `files`) ou champ invalide : le fichier de la sortie."""
    path = outbox.add(ride(), "Sweet spot")
    for files in (None, "x", {"strava": 3}, {"strava": ""}, ["strava"]):
        data = json.loads((outbox.dir / "envois.json").read_text(encoding="utf-8"))
        data[path.name]["files"] = files
        (outbox.dir / "envois.json").write_text(json.dumps(data), encoding="utf-8")
        assert outbox.file_for(path.name, "strava") == path, files


def test_rejected_file_does_not_block_the_next_ones(book, outbox):
    """File d'envoi bloquée : un fichier refusé bloquait toutes les sorties suivantes."""
    connected(book, "strava")
    old = outbox.add(ride(start=T0), "Ancienne")
    new = outbox.add(ride(start=T0 + 86400), "Nouvelle")
    http = FakeHttp((201, {"id": 1, "error": "Le fichier est corrompu."}), (201, {"id": 2, "activity_id": 8}))
    reports = send_pending(outbox, book, http)
    assert [(r.file, r.ok, r.rejected) for r in reports] == [(old.name, False, True), (new.name, True, False)]
    # Plus renvoyé automatiquement ; renvoyé sur demande (bouton des comptes).
    assert outbox.pending(["strava"]) == []
    assert outbox.pending(["strava"], retry_rejected=True) == [(old.name, "strava")]
    assert send_pending(outbox, book, FakeHttp()) == []
    reports = send_pending(outbox, book, FakeHttp((201, {"id": 3, "activity_id": 9})), retry_rejected=True)
    assert [(r.file, r.ok) for r in reports] == [(old.name, True)]


def test_rides_from_before_the_connection_only_leave_on_request(book, outbox):
    """Arriéré envoyé d'un coup : connecter un compte envoyait toutes les anciennes sorties."""
    old = outbox.add(ride(start=T0), "Ancienne")
    connected(book, "nolio").since = T0 + 86400  # connecté le lendemain
    new = outbox.add(ride(start=T0 + 2 * 86400), "Nouvelle")
    reports = send_pending(outbox, book, FakeHttp((202, {})))
    assert [r.file for r in reports] == [new.name]
    assert send_pending(outbox, book, FakeHttp()) == []  # l'ancienne ne part toujours pas d'elle-même
    reports = send_pending(outbox, book, FakeHttp((202, {})), retry_rejected=True)  # bouton des comptes
    assert [r.file for r in reports] == [old.name]


def test_account_connected_before_step_8_sends_as_before(book, outbox):
    connected(book, "nolio")  # since = 0 : comptes déjà connectés, rien ne change
    old = outbox.add(ride(start=T0), "Ancienne")
    assert [r.file for r in send_pending(outbox, book, FakeHttp((202, {})))] == [old.name]


def test_connection_time_is_set_once_and_cleared_on_disconnect(book):
    a = book["nolio"]
    a.client_id, a.client_secret = "id", "sec"
    auth = Authorization("https://x", "s", "http://localhost:8765/nolio")
    token = (200, {"access_token": "a", "refresh_token": "r", "expires_in": 86400})
    before = time.time()
    finish_connect(Nolio(a, FakeHttp(token)), book, auth, "CODE")
    first = a.since
    assert first >= before
    finish_connect(Nolio(a, FakeHttp(token)), book, auth, "CODE")  # jeton renouvelé : même heure
    assert a.since == first and AccountBook.load(book.path)["nolio"].since == first
    a.disconnect()
    assert a.since == 0


@pytest.mark.skipif(not secret.available(), reason="DPAPI : Windows seulement")
def test_secrets_are_encrypted_in_the_file(book):
    """Jetons stockés en clair."""
    connected(book, "strava")
    book.save()
    text = book.path.read_text(encoding="utf-8")
    assert '"secret"' not in text and '"tok"' not in text and '"ref"' not in text and "dpapi:" in text
    loaded = AccountBook.load(book.path)["strava"]
    assert (loaded.client_secret, loaded.access_token, loaded.refresh_token) == ("secret", "tok", "ref")
    assert loaded.client_id == "123"  # l'identifiant n'est pas un secret


@pytest.mark.skipif(not secret.available(), reason="DPAPI : Windows seulement")
def test_old_plain_file_is_read_then_rewritten_encrypted(tmp_path):
    path = tmp_path / "comptes.json"
    path.write_text(json.dumps({"nolio": {"client_id": "id", "client_secret": "sec", "access_token": "tok",
                                          "refresh_token": "ref"}}), encoding="utf-8")
    book = AccountBook.load(path)
    assert book["nolio"].connected and book["nolio"].refresh_token == "ref"
    assert '"ref"' not in path.read_text(encoding="utf-8")
    assert AccountBook.load(path)["nolio"].refresh_token == "ref"


def test_unreadable_secret_and_unreadable_file(tmp_path):
    path = tmp_path / "comptes.json"
    # Chiffré ailleurs (autre PC) : illisible ici, le compte est à reconnecter, le reste demeure.
    path.write_text(json.dumps({"strava": {"client_id": "id", "client_secret": "dpapi:AAAA",
                                           "refresh_token": "dpapi:!!"}}), encoding="utf-8")
    book = AccountBook.load(path)
    assert (book["strava"].client_id, book["strava"].refresh_token, book["strava"].connected) == ("id", "", False)
    # Fichier abîmé : gardé de côté à la première écriture, pas écrasé.
    path.write_text('{"strava": {"client_id": "id", "cli', encoding="utf-8")
    book = AccountBook.load(path)
    book.save()
    kept = list(tmp_path.glob("comptes.illisible-*.json"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8").startswith('{"strava"')


def test_http_4xx_on_upload_is_a_file_refusal_but_not_401_or_429(book, outbox):
    connected(book, "nolio")
    a = outbox.add(ride(start=T0), "A")
    b = outbox.add(ride(start=T0 + 86400), "B")
    reports = send_pending(outbox, book, FakeHttp((400, {"detail": "format invalide"}), (202, {})))
    assert [(r.file, r.ok, r.rejected) for r in reports] == [(a.name, False, True), (b.name, True, False)]
    for status in (401, 429):
        c = outbox.add(ride(start=T0 + 2 * 86400 + status), "C")
        d = outbox.add(ride(start=T0 + 3 * 86400 + status), "D")
        reports = send_pending(outbox, book, FakeHttp((status, {"detail": "non"})))
        # Le compte est en cause : on n'insiste pas pour ce passage, et le fichier reste à envoyer.
        assert [(r.file, r.ok, r.rejected) for r in reports] == [(c.name, False, False)]
        assert (d.name, "nolio") in outbox.pending(["nolio"])
        send_pending(outbox, book, FakeHttp((202, {}), (202, {})))


def test_network_failure_still_stops_the_service_for_this_pass(book, outbox):
    connected(book, "strava")
    outbox.add(ride(start=T0), "A")
    outbox.add(ride(start=T0 + 86400), "B")

    def offline(*_):
        raise SyncError("pas de connexion à www.strava.com")

    reports = send_pending(outbox, book, offline)
    assert len(reports) == 1 and not reports[0].rejected
    assert len(outbox.pending(["strava"])) == 2


def test_renewed_token_is_saved_even_if_sending_stops(book, outbox):
    """Jetons enregistrés trop tard : le jeton renouvelé n'était gardé qu'à la fin."""
    a = connected(book, "strava")
    a.expires_at = 0
    outbox.add(ride(start=T0), "A")
    # Jeton renouvelé, puis plantage pendant l'envoi du même fichier.
    responses = [(200, {"access_token": "new", "refresh_token": "ref2", "expires_at": time.time() + 21600})]

    def http(method, url, headers, body):
        if not responses:
            raise RuntimeError("plantage au milieu de l'envoi")
        status, data = responses.pop(0)
        return Response(status, json.dumps(data).encode())

    with pytest.raises(RuntimeError):
        send_pending(outbox, book, http)
    assert AccountBook.load(book.path)["strava"].refresh_token == "ref2"


def test_outbox_skips_accounts_not_connected_or_manual(book, outbox):
    connected(book, "strava").auto = False
    outbox.add(ride(), "Mode libre")
    assert send_pending(outbox, book, FakeHttp()) == []


def test_not_connected_raises(book):
    with pytest.raises(SyncError, match="non connecté"):
        Strava(book["strava"]).access_token()


def test_accounts_round_trip(book):
    connected(book, "strava").athlete = "Le B"
    book.save()
    again = AccountBook.load(book.path)
    assert again["strava"].athlete == "Le B" and again["strava"].connected
    assert not again["nolio"].connected


def test_multipart_has_file():
    body, content_type = multipart({"a": "1"}, {"file": ("x.fit", b"\x00\x01")})
    boundary = content_type.split("boundary=")[1]
    assert body.startswith(f"--{boundary}".encode()) and b'filename="x.fit"' in body and b"\x00\x01" in body


# --- connexion OAuth (navigateur simulé) ---------------------------------------

def _browser(follow):
    """Faux navigateur : l'utilisateur accepte, le service redirige vers localhost avec le code."""
    def open_browser(url):
        query = parse_qs(urlparse(url).query)
        target = query["redirect_uri"][0] + "?" + follow(query)
        threading.Thread(target=lambda: urllib.request.urlopen(target, timeout=5).read(), daemon=True).start()
    return open_browser


def test_connect_catches_code_on_localhost(book):
    a = book["strava"]
    a.client_id, a.client_secret = "123", "secret"
    http = FakeHttp((200, {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600,
                           "athlete": {"firstname": "Le", "lastname": "B"}}))
    connect(Strava(a, http), book, _browser(lambda q: f"state={q['state'][0]}&code=XYZ&scope=activity:write"),
            port=18765, timeout_s=10)
    assert parse_qs(http.calls[0][3].decode())["code"] == ["XYZ"]
    assert a.athlete == "Le B" and AccountBook.load(book.path)["strava"].connected


def test_connect_refused_or_wrong_state(book):
    a = book["strava"]
    a.client_id, a.client_secret = "123", "secret"
    with pytest.raises(SyncError, match="access_denied"):
        connect(Strava(a, FakeHttp()), book, _browser(lambda q: f"state={q['state'][0]}&error=access_denied"),
                port=18766, timeout_s=10)
    with pytest.raises(SyncError, match="state"):
        wait_for_code("strava", "attendu", port=18767, timeout_s=10,
                      ready=lambda: _browser(lambda q: "state=autre&code=1")(
                          "http://x/?redirect_uri=http://localhost:18767/strava"))


def test_durations_follow_the_ride_timer():
    # Horloge peu précise (mesures groupées) : le chronomètre de la séance fait foi.
    points = [ActivityPoint(T0 + i // 2, 200, speed_kmh=36.0, timer_s=float(i)) for i in range(60)]
    assert summarize(points).distance_m == pytest.approx(600)


# --- URL de rappel de Nolio ----------------------------------------------------

def test_redirect_uri_follows_the_one_declared(book):
    a = book["nolio"]
    a.client_id, a.client_secret = "id", "sec"
    service = Nolio(a, FakeHttp((200, {"access_token": "a", "refresh_token": "r", "expires_in": 86400})))
    assert service.redirect_uri() == "http://localhost:8765/nolio"
    a.redirect_uri = " https://localhost/nolio "
    auth = start_connect(service)
    assert parse_qs(urlparse(auth.url).query)["redirect_uri"] == ["https://localhost/nolio"]
    assert auth.local is None
    finish_connect(service, book, auth, "C")
    assert parse_qs(service.http.calls[0][3].decode())["redirect_uri"] == ["https://localhost/nolio"]


def test_https_redirect_uses_pasted_address(book):
    a = book["nolio"]
    a.client_id, a.client_secret, a.redirect_uri = "id", "sec", "https://localhost/nolio"
    http = FakeHttp((200, {"access_token": "a", "refresh_token": "r", "expires_in": 86400}))
    opened = []

    def paste():
        state = parse_qs(urlparse(opened[0]).query)["state"][0]
        return f"https://localhost/nolio?code=ABC%2F1&state={state}"

    connect(Nolio(a, http), book, opened.append, paste=paste)
    assert parse_qs(http.calls[0][3].decode())["code"] == ["ABC/1"] and a.connected


def test_parse_callback_variants():
    assert parse_callback("http://localhost:8765/nolio?code=X", "s") == "X"  # state non renvoyé
    assert parse_callback("?code=X&state=s", "s") == "X"
    with pytest.raises(SyncError, match="state"):
        parse_callback("code=X&state=autre", "s")
    with pytest.raises(SyncError, match="access_denied"):
        parse_callback("https://localhost/nolio?error=access_denied", "s")
    with pytest.raises(SyncError, match="pas de code"):
        parse_callback("https://localhost/nolio", "s")


def test_local_callback_port_and_path():
    assert local_callback("http://localhost:8765/nolio") == (8765, "/nolio")
    assert local_callback("http://127.0.0.1:9000/cb/") == (9000, "/cb/")
    assert local_callback("https://localhost/nolio") is None
    assert local_callback("https://example.com/cb") is None


def test_token_error_names_the_redirect_uri(book):
    a = book["nolio"]
    a.client_id, a.client_secret = "id", "sec"
    service = Nolio(a, FakeHttp((400, {"error": "invalid_grant"})))
    with pytest.raises(SyncError, match="invalid_grant.*http://localhost:8765/nolio"):
        finish_connect(service, book, start_connect(service), "C")


def test_wait_for_code_can_be_cancelled():
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    with pytest.raises(SyncError, match="annulée"):
        wait_for_code("nolio", "s", port=18768, timeout_s=10, cancel=cancel)
