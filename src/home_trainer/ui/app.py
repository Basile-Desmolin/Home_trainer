"""Fenêtre principale : séance complète, temps restant, puissance, cardio, réglage ±1 %,
et mode libre (sans séance : puissance ERG réglée à la main par pas de 5 W,
ou pente simulée par pas de 0,5 % selon le poids saisi à côté de la FTP),
et parcours GPX (la pente de la route suit la distance parcourue).

    home-trainer-gui [seance.erg | parcours.gpx] [--profile Basile] [--ftp 250] [--weight 70] [--bricks "10m@150 3x(4m@105% 2m@55%)"]
                     [--trainer sim|ble|ant] [--trainer-address AA:BB:…] [--trainer-ant-id 12345]
                     [--hr ble|ant|aucun] [--hr-address AA:BB:…] [--hr-ant-id 12345]
                     [--power ble|ant|aucun] [--power-address AA:BB:…] [--power-ant-id 12345]

Avec un capteur de puissance externe (pédales, manivelle), ses watts remplacent ceux du
home trainer à l'écran et dans la sortie, et l'ERG se règle sur sa mesure.

Raccourcis : Espace = démarrer / pause, ↑ ou + = +1 %, ↓ ou − = −1 %,
→ ou N = brique suivante, E = ERG on / off, Ctrl+N = nouvelle séance, Ctrl+O = ouvrir,
Ctrl+E = modifier, Ctrl+S = enregistrer sous, Ctrl+L = mode libre / séance,
Ctrl+G = rouler un parcours GPX,
Ctrl+T = terminer la sortie (format, nom et dossier au choix ; .fit envoyé vers Strava / Nolio).
Pendant une sortie, le PC ne se met pas en veille (Windows), et une vignette au premier plan
(cible, puissance, temps restant) reste visible quand le logiciel passe en arrière-plan.
En mode libre : ↑ ↓ = ±5 W ou ±0,5 %, Page↑ Page↓ = ±25 W ou ±2 %.
Sur un parcours : ↑ ↓ = difficulté ±10 %.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import math
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QElapsedTimer, QEvent, QLocale, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
                               QFormLayout, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMessageBox, QPushButton, QSizePolicy, QSpinBox,
                               QStackedWidget, QToolBar, QToolButton, QVBoxLayout, QWidget)

from ..bricks import BrickSyntaxError, parse_workout
from ..devices import DeviceBook, SavedDevice, ant_ident
from ..formats import FormatError, save_workout
from ..formats.activity_export import write_ride
from ..formats.fit_activity import activity_file_name, has_pauses
from ..gears import VirtualGears
from ..heart_zones import to_power
from ..history import FILE_NAME as HISTORY_FILE, RideHistory
from ..logs import setup_logging
from ..keep_awake import KeepAwake
from ..profiles import (BEEP_BEFORE_CHOICES, CADENCE_ALERT_CHOICES, DEFAULT_BEEP_SOUND, DEFAULT_CADENCE_ALERT_RPM,
                        MAX_BIKE_KG, MIN_BIKE_KG, SPEED_APP, SPEED_TRAINER, Profile, ProfileBook, default_rides_root)
from ..ride_stats import RideSummary, summarize
from ..route import RouteError, load_route
from ..sensors import (BackgroundSensor, HeartRateReading, PowerMatch, PowerMeterReading, SensorState, Slope,
                       Trainer, open_heart_rate_sensor, open_power_meter, open_zwift_click, stop_all)
from ..sensors.trainer import DEFAULT_BIKE_KG
from ..sync import AccountBook, Outbox, auto_services, send_pending
from ..workout import PowerUnit, Segment, Workout
from .accounts import AccountsDialog
from .calibration import CalibrationDialog, can_calibrate
from .chart import ACCENT, CURVES, DEFAULT_CURVES, HEART, MUTED, TEXT, WorkoutChart, hms, zone_color
from .library import Library, LibraryDialog, documents_folder
from .editor import SAVE_FILTERS, WorkoutEditor, _file_name, _filter_for
from .gauges import BrickRing
from .free_ride import BIG_STEP_PCT, BIG_STEP_W, FreeRidePanel
from .heart_rate_mode import ask_heart_rate_mode
from .indicators import Mode, RideView
from .loader import load_workout
from .metric import Metric, MetricGrid, Slot
from .mini import MiniWindow, foreground_window, layout_key as mini_layout_key
from .profiles import choose_profile
from .history import HistoryDialog
from .ride_export import CONTINUE, DISCARD, RideExport, ask_ride_export
from .rescue import (DISCARD as RESCUE_DISCARD, RESCUE_EVERY_S, SAVE as RESCUE_SAVE, RescueFile, RescuedRide,
                     ask_rescued, ask_unsaved, duration_text, find_rescued, remove_file, rescue_dir)
from .power import (SMOOTHING_CHOICES_S, PowerAverage, PowerSource, Reading, SimulatedTrainer, open_power_source,
                    next_speed_kmh)
from .route_ride import RoutePanel
from .theme import (GOOD, OFF, WAIT, ElidedLabel, dot, hint_label, icon, install, keycaps, number_font, pill, set_icon,
                    set_style, SUB_PX, window_scale, zone_index, zone_label)
from .sounds import SOUND_NAMES, BeepPlayer
from .session import (DIFFICULTY_STEP, FREE_STEP_W, GRADE_STEP_PCT, MIN_RIDE_SAMPLES, FreeMode,
                      FreeRideSession, RouteSession, SecondSampler, State, WorkoutSession, brick_summary,
                      ride_points, ride_title)

log = logging.getLogger(__name__)

BEEP_BEFORE_S = 3  # bip et compte à rebours aux 3 dernières secondes d'une brique (réglable : profil)
BEEP_ALWAYS_S = 3  # au-delà de 3 s : un bip au début du compte à rebours, puis aux 3 dernières secondes
CADENCE_ALERT_AFTER_S = 5  # alerte de cadence basse après 5 s sous le seuil (pas pour un coup de pédale)
BRICK_NOTE_S = 8.0  # bilan de la brique finie affiché 8 s
BRICK_NOTE_MIN_S = 5  # pas de bilan pour une brique passée aussitôt (moins de 5 s roulées)

DEFAULT_BRICKS = "10m@50%>75% 3x(8m@90% 3m@55%) 5m@120% 10m@60%>45%"
DEFAULT_FTP = 250
TICK_MS = 200
# Cartes du catalogue d'indicateurs de la séance ; la cible occupe la colonne 1 et l'intensité la ligne 1,
# colonne 2.
WORKOUT_SLOTS = [Slot("power", 0, 0, 64, rows=2), Slot("cadence", 0, 2), Slot("heart", 0, 3),
                 Slot("workout_remaining", 1, 3)]
CLOSE_SEND_WAIT_S = 20  # à la fermeture, temps laissé à l'envoi de la dernière sortie
ICON = Path(__file__).with_name("assets") / "icon.png"
OPEN_FILTER = ("Séances et parcours (*.zwo *.mrc *.erg *.fit *.gpx);;Séances (*.zwo *.mrc *.erg *.fit);;"
               "Parcours GPX (*.gpx);;Tous les fichiers (*)")

def describe_segment(seg: Segment | None, ftp: float, intensity_pct: int = 100) -> str:
    if seg is None:
        return "—"
    duration = "jusqu'au tour" if seg.duration_s is None else hms(seg.duration_s)
    p = seg.step.power
    hr = seg.step.heart_rate
    if hr is not None and seg.low_w is None:  # séance en FC roulée sans ERG
        start, end = seg.target_bpm(0), seg.target_bpm(seg.duration_s or 0)
        target = f"{start:.0f} bpm" if round(start) == round(end) else f"{start:.0f} → {end:.0f} bpm"
    elif p is None or seg.low_w is None:
        target = "libre"
    else:
        k = intensity_pct / 100
        start = (seg.low_w + seg.high_w) / 2 * k
        end = (seg.end_low_w + seg.end_high_w) / 2 * k
        target = f"{start:.0f} W" if round(start) == round(end) else f"{start:.0f} → {end:.0f} W"
        if p.unit is PowerUnit.FTP_PERCENT:
            pct = (p.low + p.high) / 2 * k
            target += f"  ({pct:.0f} % FTP)" if not seg.step.is_ramp else ""
        if hr is not None:
            target += f"  ·  FC {hr.mid:.0f} bpm" if seg.step.heart_rate_end is None else ""
    name = f"  ·  {seg.step.name}" if seg.step.name else ""
    return f"{duration} à {target}{name}"


class _LeaveFieldOnEnter(QObject):
    """Filtre d'une case (FTP, poids) : Entrée ou Échap la valide puis appelle `leave` (le clavier
    revient à la fenêtre ; sans cela la case garde Espace, +, −, E, N et les raccourcis se taisent)."""

    def __init__(self, leave, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._leave = leave

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (API Qt)
        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape):
            obj.interpretText()
            self._leave()  # la case perd le focus : editingFinished part (FTP appliquée)
            return True
        return False


class MainWindow(QMainWindow):
    def __init__(self, workout: Workout, ftp: float = DEFAULT_FTP,
                 source: PowerSource | None = None,
                 heart_rate: BackgroundSensor[HeartRateReading] | None = None,
                 book: DeviceBook | None = None, accounts: AccountBook | None = None,
                 outbox: Outbox | None = None, profiles: ProfileBook | None = None,
                 profile: Profile | None = None,
                 power_meter: BackgroundSensor[PowerMeterReading] | None = None,
                 click: BackgroundSensor | None = None, rescue_dir: Path | str | None = None) -> None:
        super().__init__()
        # Sortie de secours (voir `ui/rescue.py`) ; sans dossier (tests), rien n'est gardé pendant la sortie.
        self.rescue_dir = Path(rescue_dir) if rescue_dir is not None else None
        self._rescues: list[RescueFile] = []  # secours des sorties en cours
        self._kept: set[Path] = set()  # sorties gardées en secours pendant cette session : au prochain lancement
        self._rescued_at = time.monotonic()
        self._proposing = False
        self._closed = False  # fenêtre fermée : plus rien à proposer (proposition différée par QTimer)
        # Tailles des chiffres suivant la fenêtre : facteur recalculé peu après un redimensionnement.
        self.scale = 1.0
        self._scale_timer = QTimer(self)
        self._scale_timer.setSingleShot(True)
        self._scale_timer.setInterval(80)
        self._scale_timer.timeout.connect(self._apply_scale)
        self.ask_rescued = ask_rescued  # sortie retrouvée au lancement (remplaçable dans les tests)
        self.ask_unsaved = ask_unsaved  # ni .fit ni secours : Réessayer / Jeter
        self._keep_in_profile = True  # FTP et poids changés : gardés dans le profil (sauf `--ftp`, `--weight`)
        # Avec un profil, ses comptes et son dossier des sorties remplacent `accounts` et `outbox`.
        self.profiles = profiles if profiles is not None else ProfileBook()
        self.profile: Profile | None = None
        # Sans dossier des sorties (tests), les sorties ne sont ni enregistrées ni envoyées.
        self.accounts = accounts if accounts is not None else AccountBook()
        self.outbox = outbox
        self._sync = _SyncSignals(self)
        self._sync.done.connect(self._sent)
        self._send_thread: threading.Thread | None = None
        self._send_again = False
        self._send_retry = False  # l'envoi en file d'attente retente aussi les fichiers refusés
        # Fenêtre de fin de sortie (remplaçable dans les tests) et derniers choix faits dedans.
        self.ask_ride_export = ask_ride_export
        self.confirm_stop = confirm_stop  # « Recommencer » / « Terminer » en pleine sortie
        self.ask_heart_rate_mode = ask_heart_rate_mode  # séance en FC : sans ERG ou convertie en puissance
        self._hr_to_power = False  # dernier choix fait pour une séance en FC
        self._erg_wanted = True  # ERG voulu (bouton), repris par les séances qui ont des cibles en puissance
        self._export_folder: Path | None = None  # None : dossier des sorties du profil
        self._export_fmt = "fit"
        self._asking = False
        self.keep_awake = KeepAwake()
        self.ftp = ftp
        self.book = book if book is not None else DeviceBook()  # sans fichier : rien n'est mémorisé
        self._remembered: dict[str, tuple] = {}
        self.directory = str(Path.home())  # dernier dossier ouvert ou enregistré
        self.library = Library()  # sans fichier : dossier non mémorisé (voir set_library)
        self.source: PowerSource = source or SimulatedTrainer()
        self.session = WorkoutSession(workout, ftp)
        self.free = FreeRideSession(ftp)
        self.route: RouteSession | None = None
        # Une mesure par seconde de chrono, propre à la sortie en cours (remis à zéro quand elle change).
        self.sampler = SecondSampler()
        self._sampled = None
        self._last_reading = None
        # Puissance affichée : instantanée (0) ou moyenne sur 3, 5, 10, 30 s (choix du profil).
        self.power_average = PowerAverage()
        self.smoothing_s = 0
        # Changement de brique : bip et compte à rebours (son et durée choisis dans le profil), bilan de la
        # brique finie.
        self.brick_beep = True
        self.beep_sound = DEFAULT_BEEP_SOUND
        self.beep_before_s = BEEP_BEFORE_S
        self.beep_last_distinct = True
        self.beeper = BeepPlayer()
        # Alerte de cadence basse : seuil du profil (0 : pas d'alerte), et depuis quand (temps de la sortie)
        # la cadence est sous ce seuil.
        self.cadence_alert_rpm = DEFAULT_CADENCE_ALERT_RPM
        self._cadence_low_since: float | None = None
        self._brick_index: int | None = None  # brique suivie (bilan quand elle change)
        self._brick_note: tuple[str, float] | None = None  # bilan affiché, jusqu'à quand (time.monotonic)
        self._last_beep: tuple[int, int] | None = None  # (brique, seconde) du dernier bip
        self.heart_rate: BackgroundSensor[HeartRateReading] | None = None
        # Capteur de puissance externe : ses watts font foi, et l'ERG du home trainer est corrigé dessus.
        self.power_meter: BackgroundSensor[PowerMeterReading] | None = None
        self.power_match = PowerMatch()
        # Braquets virtuels hors ERG (pignon unique type Zwift Cog), changés au clavier ou au Zwift Click.
        self.gears = VirtualGears()
        self.click: BackgroundSensor | None = None
        # Vitesse calculée par l'application (séance, mode libre) : celle du vélo sur la route à cette
        # puissance, avec son élan (roue libre comprise). Le parcours a la sienne (`RouteSession.speed_kmh`).
        self.road_kmh = 0.0
        self.bike_kg = DEFAULT_BIKE_KG  # poids du vélo (profil)
        # Vitesse calculée (« app ») ou celle du home trainer quand il l'envoie (« trainer ») ; choix du profil.
        self.speed_source = SPEED_APP

        self._build_toolbar()
        self._build_body()
        self._build_shortcuts()
        # Vignette au premier plan quand le logiciel passe en arrière-plan pendant une sortie.
        self.mini = MiniWindow()
        self.mini.clicked.connect(self.bring_back)
        self.mini.changed.connect(self._mini_chosen)  # valeurs choisies par clic droit : gardées dans le profil

        self.clock = QElapsedTimer()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._on_tick)
        self.timer.start(TICK_MS)
        self.clock.start()
        self.load(workout)
        self.set_power_source(self.source)
        self.set_heart_rate_sensor(heart_rate)
        self.set_power_meter(power_meter)
        self.set_click(click)
        if profile is not None:
            self.set_profile(profile)  # envoie aussi les sorties restées en attente
        else:
            self.send_rides()  # sorties restées en attente la dernière fois
            QTimer.singleShot(0, self.propose_rescued)

    # --- construction ----------------------------------------------------

    def _build_toolbar(self) -> None:
        """Bandeau du haut : onglets Séance / Libre / Parcours, Bibliothèque et menu Fichier à gauche ;
        à droite, en pastilles, le home trainer, le capteur de puissance, le cardio, la FTP, le poids et le profil."""
        bar = QToolBar("Bandeau")
        bar.setObjectName("header")
        bar.setMovable(False)
        bar.setFloatable(False)
        bar.setContextMenuPolicy(Qt.PreventContextMenu)
        self.addToolBar(bar)
        if ICON.exists():
            logo = QLabel()
            logo.setObjectName("appName")
            logo.setPixmap(QIcon(str(ICON)).pixmap(28, 28))
            logo.setToolTip("Home trainer")
            bar.addWidget(logo)

        self.tabs: dict[str, QToolButton] = {}
        group = QButtonGroup(self)
        for key, text, slot, tip in (
            ("workout", "Séance", self.leave_free_ride, "La séance chargée"),
            ("free", "Libre", self.enter_free_ride, "Rouler sans séance, consigne réglée à la main (Ctrl+L)"),
            ("route", "Parcours", self.show_route, "Le parcours GPX chargé, sinon en choisir un (Ctrl+G)"),
        ):
            tab = self._header_button(text, tip, "tab")
            tab.setCheckable(True)
            tab.clicked.connect(slot)
            group.addButton(tab)
            bar.addWidget(tab)
            self.tabs[key] = tab
        self.tabs["workout"].setChecked(True)

        actions = {}
        for key, text, shortcut, slot, tip in (
            ("new", "Nouvelle séance…", QKeySequence.New, self._new_workout, "Composer une séance en briques"),
            ("open", "Ouvrir…", QKeySequence.Open, self._open_file,
             "Ouvrir une séance .zwo, .mrc, .erg ou .fit, ou un parcours .gpx"),
            ("route", "Parcours GPX…", QKeySequence("Ctrl+G"), self._open_route,
             "Rouler un parcours .gpx : le home trainer simule la pente de la route"),
            ("edit", "Modifier la séance…", QKeySequence("Ctrl+E"), self._edit_workout,
             "Modifier la séance affichée"),
            ("save", "Enregistrer sous…", QKeySequence.Save, self._save_as,
             "Enregistrer la séance affichée en .zwo, .mrc, .erg ou .fit"),
            ("library", "Bibliothèque…", QKeySequence("Ctrl+B"), self._open_library,
             "Séances du dossier de la bibliothèque : recherche, aperçu, double-clic pour rouler"),
            ("history", "Historique…", QKeySequence("Ctrl+H"), self._open_history,
             "Sorties du profil avec leur bilan, totaux par semaine, forme et records"),
        ):
            action = QAction(text, self)
            action.setShortcut(shortcut)
            action.setToolTip(tip)
            action.triggered.connect(slot)
            self.addAction(action)  # raccourci actif même menu fermé
            actions[key] = action
        library = self._header_button("Bibliothèque", actions["library"].toolTip() + " (Ctrl+B)", "tab")
        library.clicked.connect(self._open_library)
        bar.addWidget(library)
        history = self._header_button("Historique", actions["history"].toolTip() + " (Ctrl+H)", "tab")
        history.clicked.connect(self._open_history)
        bar.addWidget(history)
        menu = QMenu(self)
        for key in ("new", "open", "route", None, "edit", "save"):
            menu.addSeparator() if key is None else menu.addAction(actions[key])
        file_button = self._header_button("Fichier  ▾", "Nouvelle séance, ouvrir, modifier, enregistrer", "tab")
        file_button.setMenu(menu)
        file_button.setPopupMode(QToolButton.InstantPopup)
        bar.addWidget(file_button)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(spacer)

        self.source_label = self._header_button("", TRAINER_TIP, "chip")
        self.source_label.clicked.connect(self._choose_trainer)
        bar.addWidget(self.source_label)
        self.power_chip = self._header_button("", POWER_TIP, "chip")
        self.power_chip.clicked.connect(lambda: self._choose_power_meter())
        # Pastille montrée seulement avec un capteur : il se choisit depuis la pastille du home trainer.
        self.power_chip_action = bar.addWidget(self.power_chip)
        self.click_chip = self._header_button("", CLICK_TIP, "chip")
        self.click_chip.clicked.connect(lambda: self._choose_click())
        # Pastille montrée seulement avec un Click : il se choisit depuis la pastille du home trainer.
        self.click_chip_action = bar.addWidget(self.click_chip)
        self.heart_chip = self._header_button("", HEART_TIP, "chip")
        self.heart_chip.clicked.connect(self._choose_heart_rate)
        bar.addWidget(self.heart_chip)
        self.ftp_box = QSpinBox()
        self.ftp_box.setRange(50, 600)
        self.ftp_box.setSuffix(" W")
        self.ftp_box.setValue(int(self.ftp))
        self.ftp_box.editingFinished.connect(self._ftp_changed)
        bar.addWidget(self._chip_box("FTP", self.ftp_box, "FTP du cycliste : les % FTP des séances en dépendent"))
        self.weight_box = QDoubleSpinBox()
        self.weight_box.setRange(30, 200)
        self.weight_box.setDecimals(1)
        self.weight_box.setSingleStep(0.5)
        self.weight_box.setSuffix(" kg")
        self.weight_box.setLocale(QLocale(QLocale.French))  # « 68,5 kg »
        self.weight_box.setValue(self.free.rider_kg)
        self.weight_box.valueChanged.connect(self._weight_changed)
        bar.addWidget(self._chip_box("Poids", self.weight_box, "Poids du cycliste, pour la pente simulée et la "
                                     "vitesse calculée (le poids du vélo s'ajoute : Profil → Changer de cycliste…)"))
        # Entrée ou Échap valide la case et rend le clavier aux raccourcis (Espace, +, −, E, N…).
        self._field_keys = _LeaveFieldOnEnter(lambda: self.pages.setFocus(), self)
        for box in (self.ftp_box, self.weight_box):
            box.installEventFilter(self._field_keys)
        self.profile_action = QAction("Profil…", self)
        self.profile_action.setToolTip("Changer de cycliste : FTP, poids, comptes Strava / Nolio et sorties")
        self.profile_action.triggered.connect(self._choose_profile)
        profile_menu = QMenu(self)
        change = profile_menu.addAction("Changer de cycliste…")
        change.triggered.connect(self._choose_profile)
        accounts = profile_menu.addAction("Comptes Strava / Nolio…")
        accounts.setToolTip("Comptes vers lesquels envoyer chaque sortie terminée")
        accounts.triggered.connect(self._choose_accounts)
        profile = self._header_button("", "", "chip")
        profile.setDefaultAction(self.profile_action)
        profile.setMenu(profile_menu)
        profile.setPopupMode(QToolButton.InstantPopup)
        bar.addWidget(profile)

    @staticmethod
    def _header_button(text: str, tip: str, kind: str) -> QToolButton:
        button = QToolButton()
        button.setObjectName(kind)
        button.setText(text)
        button.setToolTip(tip)
        button.setFocusPolicy(Qt.NoFocus)
        button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        button.setCursor(Qt.PointingHandCursor)
        return button

    @staticmethod
    def _chip_box(label: str, box: QSpinBox | QDoubleSpinBox, tip: str) -> QWidget:
        """Réglage en pastille : libellé grisé puis valeur modifiable (clavier ou molette)."""
        chip = QWidget()
        chip.setObjectName("chipBox")
        chip.setAttribute(Qt.WA_StyledBackground, True)
        chip.setToolTip(tip)
        row = QHBoxLayout(chip)
        row.setContentsMargins(0, 0, 12, 0)
        row.setSpacing(4)
        row.addWidget(QLabel(label))
        box.setAlignment(Qt.AlignRight)
        box.setMinimumWidth(box.fontMetrics().horizontalAdvance("000,0 kg") + 8)
        row.addWidget(box)
        return chip

    def _build_body(self) -> None:
        self.pages = QStackedWidget()
        # Un clic ailleurs que dans une case reprend le clavier : les raccourcis remarchent. Au lancement,
        # le clavier est là aussi, pas dans la case FTP.
        self.pages.setFocusPolicy(Qt.ClickFocus)
        self.setCentralWidget(self.pages)
        self.pages.setFocus()
        root = QWidget()
        self.pages.addWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(10)

        heading = QHBoxLayout()
        self.title = QLabel()
        self.title.setObjectName("title")
        self.subtitle = QLabel()
        self.subtitle.setObjectName("metricSub")
        heading.addWidget(self.title)
        heading.addWidget(self.subtitle, 1, Qt.AlignBottom)
        layout.addLayout(heading)

        self.workout_grid = grid = MetricGrid(WORKOUT_SLOTS, Mode.WORKOUT)
        self.cards = grid.cards
        self.m_target = Metric("CIBLE", 64, ACCENT)
        self.m_target.setContextMenuPolicy(Qt.CustomContextMenu)
        self.m_target.customContextMenuRequested.connect(self._target_menu)
        self.m_target.setToolTip("Clic droit : bip avant chaque brique")
        self.step_ring = BrickRing(124)
        self.step_ring.setToolTip("Temps restant sur la brique")
        self.m_target.row.addWidget(self.step_ring, 0, Qt.AlignTop)
        self.zone_tag = QLabel()
        self.next_label = ElidedLabel()  # nom de brique parfois long : il ne doit pas élargir la fenêtre
        self.next_label.setObjectName("metricSub")
        tag_row = QHBoxLayout()
        tag_row.addWidget(self.zone_tag)
        tag_row.addStretch(1)
        self.m_target.body.addLayout(tag_row)
        self.m_target.add(self.next_label)
        grid.addWidget(self.m_target, 0, 1, 2, 1)
        grid.addWidget(self._build_intensity(), 1, 2)
        for c, stretch in enumerate((28, 30, 21, 21)):
            grid.setColumnStretch(c, stretch)
        layout.addLayout(grid)

        self.current_label = ElidedLabel()
        self.current_label.setObjectName("current")
        layout.addWidget(self.current_label)

        self.chart = WorkoutChart()
        self.chart.setContextMenuPolicy(Qt.CustomContextMenu)
        self.chart.customContextMenuRequested.connect(lambda pos: self._chart_menu(self.chart, pos))
        self.chart.setToolTip("Clic droit : courbes affichées")
        layout.addWidget(self.chart, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.play_button = QPushButton("Démarrer")
        self.play_button.setObjectName("play")
        self.play_button.clicked.connect(self._toggle)
        self.erg_button = QPushButton("ERG on")
        self.erg_button.setObjectName("erg")
        self.erg_button.setCheckable(True)
        self.erg_button.setChecked(True)
        self.erg_button.setToolTip("ERG on : le home trainer impose la cible.\nERG off : résistance libre, "
                                   "la séance continue et la cible est à suivre à la main (E)")
        self.erg_button.clicked.connect(self.toggle_erg)
        self.next_button = QPushButton("Brique suivante")
        self.next_button.setIcon(icon("next"))
        self.next_button.clicked.connect(self._next_step)
        self.next_button.setToolTip("Raccourci : → ou N\nClic droit : brique précédente (←), recommencer la brique (R)")
        self.next_button.setContextMenuPolicy(Qt.CustomContextMenu)
        self.next_button.customContextMenuRequested.connect(
            lambda pos: self._step_menu().popup(self.next_button.mapToGlobal(pos)))
        self.reset_button = QPushButton("Recommencer")
        self.reset_button.setIcon(icon("restart"))
        self.reset_button.clicked.connect(self.restart_ride)
        self.finish_button = QPushButton("Terminer")
        self.finish_button.setIcon(icon("flag"))
        self.finish_button.setToolTip(FINISH_TIP)
        self.finish_button.clicked.connect(self.finish_ride)
        self.free_button = QPushButton("Mode libre")
        self.free_button.setToolTip("Rouler sans séance en réglant la puissance à la main (Ctrl+L)")
        self.free_button.clicked.connect(self.enter_free_ride)
        for b in (self.play_button, self.erg_button, self.next_button, self.reset_button, self.finish_button, self.free_button):
            b.setFocusPolicy(Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            buttons.addWidget(b)
        # « → brique suivante » : sur le bouton du même nom (infobulle), pour que la ligne tienne en 1 280 px.
        hint = hint_label(keycaps("[Espace] pause   [↑] [↓] ±1 %   [E] ERG   [Maj+↑] [Maj+↓] braquet   [Tab] tour"))
        buttons.addWidget(hint, 1)
        layout.addLayout(buttons)

        self.free_panel = FreeRidePanel()
        self.free_panel.chart.set_session(self.free)
        free_chart = self.free_panel.chart
        free_chart.setContextMenuPolicy(Qt.CustomContextMenu)
        free_chart.customContextMenuRequested.connect(lambda pos: self._chart_menu(free_chart, pos))
        free_chart.setToolTip("Clic droit : courbes affichées")
        self.free_panel.play_button.clicked.connect(self._toggle)
        self.free_panel.reset_button.clicked.connect(self.restart_ride)
        self.free_panel.back_button.clicked.connect(self.leave_free_ride)
        self.free_panel.finish_button.setToolTip(FINISH_TIP)
        self.free_panel.finish_button.clicked.connect(self.finish_ride)
        for b, direction, big in self.free_panel.adjust_buttons:
            b.clicked.connect(lambda _=False, d=direction, big=big: self.nudge_free(d, big))
        for mode, b in self.free_panel.mode_buttons.items():
            b.clicked.connect(lambda _=False, m=mode: self.set_free_mode(m))
        self.pages.addWidget(self.free_panel)

        self.route_panel = RoutePanel()
        for mode, grid in self._grids().items():  # indicateurs choisis par clic droit : gardés dans le profil
            grid.changed.connect(lambda keys, m=mode: self._layout_chosen(m, keys))
            grid.menu_hook = self._card_menu
        self.route_panel.play_button.clicked.connect(self._toggle)
        self.route_panel.reset_button.clicked.connect(self.restart_ride)
        self.route_panel.back_button.clicked.connect(self.leave_free_ride)
        self.route_panel.finish_button.setToolTip(FINISH_TIP)
        self.route_panel.finish_button.clicked.connect(self.finish_ride)
        for b, delta in self.route_panel.difficulty_buttons:
            b.clicked.connect(lambda _=False, d=delta: self.adjust_difficulty(d))
        self.pages.addWidget(self.route_panel)

    def _build_intensity(self) -> QWidget:
        box = QFrame()
        box.setObjectName("metric")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(16, 10, 16, 12)
        layout.setSpacing(4)
        title = QLabel("INTENSITÉ")
        title.setObjectName("metricTitle")
        layout.addWidget(title)
        row = QHBoxLayout()
        self.minus_button = QPushButton("−1")
        self.plus_button = QPushButton("+1")
        self.intensity_label = QLabel("100 %")
        self.intensity_label.setFont(number_font(40))
        self.intensity_label.setAlignment(Qt.AlignCenter)
        for b, delta in ((self.minus_button, -1), (self.plus_button, +1)):
            b.setObjectName("adjust")
            b.setFocusPolicy(Qt.NoFocus)
            b.setToolTip(f"{delta:+d} % sur toute la suite de la séance".replace("-", "−"))
            b.setAutoRepeat(True)  # rester appuyé fait défiler les pourcents
            b.setAutoRepeatDelay(400)
            b.setAutoRepeatInterval(120)
            b.clicked.connect(lambda _=False, d=delta: self.adjust(d))
        row.addWidget(self.minus_button)
        row.addWidget(self.intensity_label, 1)
        row.addWidget(self.plus_button)
        layout.addStretch(1)
        layout.addLayout(row)
        layout.addStretch(1)
        return box

    def _build_shortcuts(self) -> None:
        # ↑ ↓ : ±1 % sur une séance, ±5 W en mode libre ; Page↑ Page↓ : ±5 % ou ±25 W.
        for keys, slot in (((Qt.Key_Space,), self._space),
                           ((Qt.Key_Up, Qt.Key_Plus, Qt.Key_Equal), lambda: self._step(+1)),
                           ((Qt.Key_Down, Qt.Key_Minus), lambda: self._step(-1)),
                           ((Qt.Key_PageUp,), lambda: self._step(+5)),
                           ((Qt.Key_PageDown,), lambda: self._step(-5)),
                           ((Qt.Key_Right, Qt.Key_N), self._next_step),
                           ((Qt.Key_Left,), self.previous_step),
                           ((Qt.Key_R,), self.restart_step)):
            for key in keys:
                QShortcut(QKeySequence(key), self, activated=slot)
        QShortcut(QKeySequence(Qt.Key_E), self, activated=self.toggle_erg)
        QShortcut(QKeySequence(Qt.Key_P), self, activated=self.toggle_free_mode)  # mode libre : ERG ↔ pente
        QShortcut(QKeySequence(Qt.Key_F11), self, activated=self.toggle_full_screen)
        self._was_maximized = False
        # Maj+↑ / Maj+↓ : braquet virtuel plus dur / plus souple, comme les boutons + / − du Zwift Click.
        QShortcut(QKeySequence("Shift+Up"), self, activated=lambda: self.shift_gear(+1))
        QShortcut(QKeySequence("Shift+Down"), self, activated=lambda: self.shift_gear(-1))
        # Tab : nouveau tour (tour manuel dans le .fit). Le raccourci passe avant le passage d'un bouton à
        # l'autre, que la fenêtre n'utilise pas (boutons sans focus clavier).
        QShortcut(QKeySequence(Qt.Key_Tab), self, activated=self.new_lap)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._toggle_free_ride)
        QShortcut(QKeySequence("Ctrl+T"), self, activated=self.finish_ride)

    # --- actions ---------------------------------------------------------

    @property
    def free_ride(self) -> bool:
        """Vrai quand le mode libre est affiché (et c'est lui qui pilote le home trainer)."""
        return self.pages.currentWidget() is self.free_panel

    @property
    def route_ride(self) -> bool:
        """Vrai quand un parcours GPX est affiché (et c'est lui qui pilote le home trainer)."""
        return self.route is not None and self.pages.currentWidget() is self.route_panel

    @property
    def active(self) -> WorkoutSession | FreeRideSession | RouteSession:
        if self.route_ride:
            return self.route
        return self.free if self.free_ride else self.session

    def load(self, workout: Workout, *, end_ride: bool = True) -> None:
        if end_ride:  # la séance en cours, même inachevée, est enregistrée avant d'être remplacée
            self.end_ride(self.session)
        intensity = self.session.intensity_pct
        self.session = WorkoutSession(workout, self.ftp, self.free.rider_kg)
        self.session.bike_kg = self.bike_kg
        self.session.intensity_pct = intensity
        # Sans cible en puissance (séance en FC roulée aux vitesses), pas d'ERG possible.
        self.session.erg = self._erg_wanted and workout.has_power_targets
        self.erg_button.setEnabled(workout.has_power_targets)
        self.chart.set_session(self.session)
        self.title.setText(workout.name)
        count = len(self.session.segments)
        self.subtitle.setText(f"   {hms(self.session.total_s)}  ·  {count} brique{'s' if count > 1 else ''}")
        if not self.free_ride:
            self.setWindowTitle(f"{workout.name} — Home trainer")
        self._refresh()

    def adjust(self, delta: int) -> None:
        self.session.adjust_intensity(delta)
        self._push_target()
        self._refresh()

    def toggle_erg(self) -> None:
        """Séance : ERG on (le home trainer impose la cible) ou off (résistance libre, cible à suivre)."""
        if self.free_ride or self.route_ride or not self.session.workout.has_power_targets:
            return
        self._erg_wanted = self.session.toggle_erg()
        self._push_target()
        self._refresh()

    def nudge_free(self, direction: int, big: bool = False) -> None:
        """Mode libre : un cran de plus (+1) ou de moins (−1), petit ou grand selon le réglage."""
        if self.free.mode is FreeMode.ERG:
            self.free.adjust_target(direction * (BIG_STEP_W if big else FREE_STEP_W))
        else:
            self.free.adjust_grade(direction * (BIG_STEP_PCT if big else GRADE_STEP_PCT))
        self._push_target()
        self._refresh()

    def set_free_mode(self, mode: FreeMode) -> None:
        self.free.mode = mode
        self._push_target()
        self._refresh()

    def adjust_difficulty(self, delta: int) -> None:
        if self.route is not None:
            self.route.adjust_difficulty(delta)
            self._push_target()
            self._refresh()

    def set_session_ftp_weight(self, ftp: float | None = None, weight_kg: float | None = None) -> None:
        """FTP et poids pour cette session seulement (`--ftp`, `--weight`) : le profil ne change pas."""
        self._keep_in_profile = False
        try:
            if ftp:
                self.ftp_box.setValue(int(ftp))
                self._ftp_changed()
            if weight_kg:
                self.weight_box.setValue(weight_kg)
        finally:
            self._keep_in_profile = True

    def _weight_changed(self, kg: float) -> None:
        if self._keep_in_profile and self.profile is not None and self.profile.weight_kg != kg:
            self.profile.weight_kg = kg
            self.profiles.save()
        self.free.rider_kg = kg
        self.session.rider_kg = kg
        if self.route is not None:
            self.route.rider_kg = kg
        self._push_target()
        self._refresh()

    def set_bike_kg(self, kg: float) -> None:
        """Poids du vélo (fiche Profil) : s'ajoute à celui du cycliste pour la pente et la vitesse calculée."""
        self.bike_kg = float(kg)
        self._apply_bike_kg()
        self._push_target()
        self._refresh()

    def _apply_bike_kg(self) -> None:
        for session in (self.session, self.free, self.route):
            if session is not None:
                session.bike_kg = self.bike_kg

    @property
    def gears_apply(self) -> bool:
        """Vrai hors ERG : parcours, mode libre en pente, séance ERG off. Le braquet compte alors."""
        if self.route_ride:
            return True
        if self.free_ride:
            return self.free.mode is FreeMode.SLOPE
        return not self.session.erg

    def shift_gear(self, direction: int) -> None:
        """Braquet virtuel : +1 plus dur, −1 plus souple ; sans effet en ERG (la puissance est imposée)."""
        if not self.gears_apply:
            return
        self.gears.shift(direction)
        self._push_target()
        self._refresh()

    def _step(self, notches: int) -> None:
        if self.route_ride:
            self.adjust_difficulty(DIFFICULTY_STEP if notches > 0 else -DIFFICULTY_STEP)
        elif self.free_ride:
            self.nudge_free(1 if notches > 0 else -1, big=abs(notches) > 1)
        else:
            self.adjust(notches)

    def enter_free_ride(self) -> None:
        """Passe en mode libre ; la séance est mise en pause là où elle en est."""
        if self.free_ride:
            return
        self.active.pause()
        self.pages.setCurrentWidget(self.free_panel)
        self.setWindowTitle("Mode libre — Home trainer")
        self._push_target()
        self._refresh()

    def leave_free_ride(self) -> None:
        """Revient à la séance ; le mode libre ou le parcours est mis en pause (consigne, temps et distance
        sont gardés)."""
        if self.pages.currentIndex() == 0:
            return
        self.active.pause()
        self.pages.setCurrentIndex(0)
        self.setWindowTitle(f"{self.session.workout.name} — Home trainer")
        self._push_target()
        self._refresh()

    def show_route(self) -> None:
        """Revient au parcours chargé (en pause, tel qu'on l'a laissé) ; sans parcours, en propose un."""
        if self.route is None:
            self._open_route()
            self._refresh()  # onglet Parcours décoché si rien n'a été choisi
            return
        if self.route_ride:
            return
        self.active.pause()
        self.pages.setCurrentWidget(self.route_panel)
        self.setWindowTitle(f"{self.route.route.name} — Home trainer")
        self._push_target()
        self._refresh()

    def ride_route(self, route) -> None:
        """Affiche ce parcours, prêt à partir ; ce qui roulait est mis en pause."""
        self.active.pause()
        if self.route is not None:  # le parcours précédent, même inachevé, est enregistré
            self.end_ride(self.route)
        self.route = RouteSession(route, self.ftp, self.weight_box.value())
        self.route.bike_kg = self.bike_kg
        self.route_panel.set_session(self.route)
        self.pages.setCurrentWidget(self.route_panel)
        self.setWindowTitle(f"{route.name} — Home trainer")
        self._push_target()
        self._refresh()

    def _reset_route(self) -> None:
        if self.route is not None:
            old = self.route
            self.ride_route(old.route)
            self.route.difficulty_pct = old.difficulty_pct

    def continue_free(self, workout: WorkoutSession) -> None:
        """Après une séance finie : le mode libre prend la suite, dans le même fichier (même mesures,
        même secours), à la puissance de la dernière brique, en ERG, et démarre aussitôt."""
        if workout.state is not State.FINISHED or workout.exported:
            return
        self.end_ride(self.free)  # le mode libre d'avant, s'il a été roulé, part dans son propre fichier
        last = next((x.target_w for x in reversed(workout.samples) if x.target_w), None)
        old = self.free
        self.free = FreeRideSession(self.ftp, last or old.target_w, old.rider_kg, FreeMode.ERG, old.grade_pct)
        self.free.bike_kg = self.bike_kg
        self.free.continue_from(workout)
        workout.exported = True  # enregistrée avec sa suite, au bouton « Terminer » du mode libre
        self.free_panel.chart.set_session(self.free)
        self.pages.setCurrentWidget(self.free_panel)
        self.setWindowTitle(f"{workout.workout.name} + mode libre — Home trainer")
        self.free.start()
        self.clock.restart()
        self._push_target()
        self._refresh()
        self.statusBar().showMessage("Mode libre : la suite de la séance, enregistrée dans le même fichier "
                                     "au bouton « Terminer »", 10000)

    def toggle_free_mode(self) -> None:
        """Mode libre : ERG ↔ pente (touche P)."""
        if self.free_ride:
            self.set_free_mode(FreeMode.SLOPE if self.free.mode is FreeMode.ERG else FreeMode.ERG)

    def _toggle_free_ride(self) -> None:
        self.leave_free_ride() if self.free_ride else self.enter_free_ride()

    def _reset_free_ride(self) -> None:
        old = self.free
        self.end_ride(old)
        self.free = FreeRideSession(self.ftp, old.target_w, old.rider_kg, old.mode, old.grade_pct)
        self.free.bike_kg = self.bike_kg
        self.free_panel.chart.set_session(self.free)
        self._push_target()
        self._refresh()

    def _toggle(self) -> None:
        if self.route_ride:
            if self.route.state is State.FINISHED:
                self._reset_route()
            self.route.toggle()
            self.clock.restart()
            self._push_target()
            self._refresh()
            return
        if self.free_ride:
            self.free.toggle()
            self.clock.restart()
            self._push_target()
            self._refresh()
            return
        if self.session.state is State.FINISHED:
            self._reset()
        self.session.toggle()
        self.clock.restart()
        self._refresh()

    def _space(self) -> None:
        """Touche Espace : pause et reprise. Séance finie ou parcours arrivé : la relance se confirme
        (un Espace de trop ne repart plus aussitôt sur une nouvelle sortie)."""
        if (not self.free_ride and self.active.state is State.FINISHED and not self.confirm_stop(
                self, "Recommencer", "La sortie est finie. En recommencer une depuis le début ?")):
            return
        self._toggle()

    def _next_step(self) -> None:
        if self.free_ride or self.route_ride:
            return
        self.session.next_step()
        self._push_target()
        self._refresh()

    def previous_step(self) -> None:
        """Brique précédente (←) : rattrape un saut de brique accidentel."""
        if self.free_ride or self.route_ride:
            return
        self.session.previous_step()
        self._last_beep = None  # le compte à rebours de la brique reprise sonne à nouveau
        self._push_target()
        self._refresh()

    def restart_step(self) -> None:
        """Recommencer la brique en cours (R)."""
        if self.free_ride or self.route_ride:
            return
        self.session.restart_step()
        self._last_beep = None
        self._push_target()
        self._refresh()

    def _step_menu(self) -> QMenu:
        """Clic droit sur « Brique suivante » : brique précédente, recommencer la brique."""
        menu = QMenu(self)
        finished = self.session.state is State.FINISHED
        back = menu.addAction(icon("back"), "Brique précédente  (←)")
        back.triggered.connect(self.previous_step)
        again = menu.addAction(icon("restart"), "Recommencer la brique  (R)")
        again.triggered.connect(self.restart_step)
        for action in (back, again):
            action.setEnabled(not finished)
        return menu

    def _reset(self) -> None:
        self.load(self.session.workout)

    def _ride_underway(self) -> bool:
        return self.active.state in (State.RUNNING, State.PAUSED)

    def restart_ride(self) -> None:
        """Bouton « Recommencer » : en pleine sortie, on demande d'abord confirmation."""
        if self._ride_underway() and not self.confirm_stop(
                self, "Recommencer", "Recommencer depuis le début ?\n\n"
                "La sortie en cours s'arrête ; ce qui a déjà été roulé est enregistré."):
            return
        if self.route_ride:
            self._reset_route()
        elif self.free_ride:
            self._reset_free_ride()
        else:
            self._reset()

    def _ftp_changed(self) -> None:
        if self.ftp_box.value() == self.ftp:
            return
        self.ftp = self.ftp_box.value()
        if self._keep_in_profile and self.profile is not None:
            self.profile.ftp = int(self.ftp)
            self.profiles.save()
        self.free.ftp = self.ftp
        if self.route is not None:
            self.route.ftp = self.ftp
        s = self.session
        index, step_elapsed, elapsed, state, samples = (s.index, s.step_elapsed_s, s.elapsed_s,
                                                         s.state, s.samples)
        self.load(s.workout, end_ride=False)
        self.session.exported = s.exported
        self.session.export_asked = s.export_asked
        # Garder l'avancement : seule la conversion % FTP → W change.
        self.session.index, self.session.step_elapsed_s, self.session.elapsed_s = index, step_elapsed, elapsed
        self.session.state, self.session.samples = state, samples
        self.session._changes = s._changes  # briques déjà quittées (dernière seconde d'une brique)
        self._refresh()

    def set_power_source(self, source: PowerSource) -> None:
        """Remplace le home trainer (simulé ou réel) et le démarre."""
        if source is not self.source and isinstance(self.source, Trainer):
            self.source.stop()
        self.source = source
        self._last_reading = None
        self.power_match.reset()  # l'écart avec le capteur est propre à chaque home trainer
        if isinstance(source, Trainer):
            source.start()
        self._push_target()
        self._refresh()

    def _choose_trainer(self) -> None:
        dialog = TrainerDialog(self.book, self, current=self.source,
                               current_name=self._display_name("trainer", self.source),
                               before_calibration=self._pause_for_calibration,
                               choose_power_meter=self._choose_power_meter,
                               power_meter_name=self._power_meter_name(),
                               choose_click=self._choose_click, click_name=self._click_name())
        if dialog.exec() == QDialog.Accepted:
            self.set_power_source(dialog.sensor())

    def _power_meter_name(self) -> str:
        return "aucun" if self.power_meter is None else self._display_name("power", self.power_meter)

    def _pause_for_calibration(self) -> None:
        """La séance se met en pause : pendant la calibration, c'est le home trainer qui mène."""
        if self.active.state is State.RUNNING:
            self.active.pause()
            self._push_target()
            self._refresh()

    def set_heart_rate_sensor(self, sensor: BackgroundSensor[HeartRateReading] | None) -> None:
        """Remplace le capteur cardio (None = aucun) et le démarre."""
        if self.heart_rate is not None:
            self.heart_rate.stop()
        self.heart_rate = sensor
        if sensor is not None:
            sensor.start()
        self._refresh()

    def _choose_heart_rate(self) -> None:
        dialog = HeartRateDialog(self.book, self)
        if dialog.exec() == QDialog.Accepted:
            self.set_heart_rate_sensor(dialog.sensor())

    def set_power_meter(self, sensor: BackgroundSensor[PowerMeterReading] | None) -> None:
        """Remplace le capteur de puissance externe (None = puissance du home trainer) et le démarre."""
        if self.power_meter is not None:
            self.power_meter.stop()
        self.power_meter = sensor
        self.power_match.reset()
        if sensor is not None:
            sensor.start()
        self._push_target()
        self._refresh()

    def set_click(self, sensor: BackgroundSensor | None) -> None:
        """Remplace le Zwift Click (None = aucun) et le démarre."""
        if self.click is not None:
            self.click.stop()
        self.click = sensor
        if sensor is not None:
            sensor.start()
        self._refresh()

    def _click_name(self) -> str:
        return "aucune" if self.click is None else self._display_name("click", self.click)

    def _choose_click(self, parent: QWidget | None = None) -> str:
        """Choix du Zwift Click ; renvoie son nom (« aucune »)."""
        dialog = ClickDialog(self.book, parent or self)
        if dialog.exec() == QDialog.Accepted:
            self.set_click(dialog.sensor())
        return self._click_name()

    def _choose_power_meter(self, parent: QWidget | None = None) -> str:
        """Choix du capteur de puissance ; renvoie son nom (« aucun »)."""
        dialog = PowerMeterDialog(self.book, parent or self)
        if dialog.exec() == QDialog.Accepted:
            self.set_power_meter(dialog.sensor())
        return self._power_meter_name()

    def set_library(self, library: Library) -> None:
        """Bibliothèque des séances : ouvertures et enregistrements partent de son dossier."""
        self.library = library
        if library.ensure_folder():
            self.directory = str(library.folder)

    def _open_library(self) -> None:
        dialog = LibraryDialog(self.library, self.ftp, self)
        accepted = dialog.exec() == QDialog.Accepted
        if self.library.folder.is_dir():
            self.directory = str(self.library.folder)
        if accepted and dialog.chosen_path() is not None:
            self.open_path(str(dialog.chosen_path()))

    def _remember(self, role: str, sensor) -> None:
        """Mémorise l'appareil dès qu'il est connecté (adresse ou numéro découverts à la connexion)."""
        if not isinstance(sensor, BackgroundSensor) or sensor.state is not SensorState.CONNECTED:
            return
        if sensor.device_id is None or sensor.device_kind is None:
            return
        key = (id(sensor), sensor.device_kind, sensor.device_id)
        if self._remembered.get(role) == key:
            return
        self._remembered[role] = key
        self.book.remember(role, sensor.device_kind, sensor.device_id, sensor.name)
        self.book.save()

    def _display_name(self, role: str, sensor) -> str:
        """Nom choisi par l'utilisateur pour cet appareil, sinon celui du pilote."""
        saved = self.book.display_name(role, getattr(sensor, "device_kind", None) or "",
                                       getattr(sensor, "device_id", None))
        return saved or sensor.name

    def closeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        self._closed = True
        self.keep_awake.set(False)
        self.mini.close()
        self.end_ride(self.session, send=False)
        self.end_ride(self.free, send=False)
        if self.route is not None:
            self.end_ride(self.route, send=False)
        # La fenêtre disparaît tout de suite. Les capteurs s'arrêtent ensemble (3 s au plus en
        # tout, au lieu de 3 s chacun, home trainer libéré d'abord), puis l'envoi de la dernière sortie
        # finit en arrière-plan (`CLOSE_SEND_WAIT_S` au plus ; sinon il repart au prochain lancement).
        self.hide()
        stop_all([self.heart_rate, self.power_meter, self.click,
                  self.source if isinstance(self.source, Trainer) else None])
        self.send_rides(wait_s=CLOSE_SEND_WAIT_S)
        super().closeEvent(event)

    def _open_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Ouvrir une séance", self.directory, OPEN_FILTER)
        if path:
            self.open_path(path)

    def _open_route(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Rouler un parcours", self.directory,
                                              "Parcours GPX (*.gpx);;Tous les fichiers (*)")
        if path:
            self.open_path(path)

    def open_path(self, path: str) -> bool:
        if Path(path).suffix.lower() == ".gpx":
            return self.open_route(path)
        warnings: list[str] = []
        try:
            workout = load_workout(path, warnings)
        except Exception as e:  # noqa: BLE001 (tout échec de lecture est montré à l'utilisateur)
            QMessageBox.warning(self, "Lecture impossible", f"{Path(path).name} : {e}")
            return False
        self.directory = str(Path(path).parent)
        if warnings:
            QMessageBox.information(self, "À savoir", "\n".join(warnings))
        if workout.uses_heart_rate and not workout.has_power_targets:
            workout = self._heart_rate_workout(workout)
            if workout is None:
                return False
        self.leave_free_ride()
        self.load(workout)
        return True

    def _heart_rate_workout(self, workout: Workout) -> Workout | None:
        """Séance aux cibles en FC : telle quelle (sans ERG, aux vitesses) ou convertie en puissance
        d'après la FC max du profil (demandée, puis gardée dans le profil). None si l'on renonce."""
        hr_max = self.profile.hr_max if self.profile is not None else None
        choice = self.ask_heart_rate_mode(self, workout.name, hr_max, self._hr_to_power)
        if choice is None:
            return None
        self._hr_to_power = choice.to_power
        if not choice.to_power:
            return workout
        if self.profile is not None and self.profile.hr_max != choice.hr_max:
            self.profile.hr_max = choice.hr_max
            self.profiles.save()
        self._erg_wanted = True  # converties en puissance pour être roulées en ERG
        return to_power(workout, choice.hr_max)

    def open_route(self, path: str) -> bool:
        try:
            route = load_route(path)
        except (RouteError, OSError) as e:
            QMessageBox.warning(self, "Lecture impossible", f"{Path(path).name} : {e}")
            return False
        self.directory = str(Path(path).parent)
        self.ride_route(route)
        return True

    def _new_workout(self) -> None:
        # Une nouvelle séance s'enregistre par défaut dans la bibliothèque.
        if self.library.folder.is_dir():
            self.directory = str(self.library.folder)
        self._open_editor(None)

    def _edit_workout(self) -> None:
        self._open_editor(self.session.workout)

    def _open_editor(self, workout: Workout | None) -> None:
        if self.active.state is State.RUNNING:
            self.active.pause()
            self._push_target()
            self._refresh()
        editor = WorkoutEditor(workout, self.ftp, self, directory=self.directory)
        accepted = editor.exec() == QDialog.Accepted
        self.directory = editor.directory
        if accepted and editor.ftp != self.ftp:  # « Fermer » : la FTP essayée dans l'éditeur est abandonnée
            self.ftp_box.setValue(int(editor.ftp))
            self._ftp_changed()
        result = editor.workout()
        if accepted and result is not None:
            self.leave_free_ride()
            self.load(result)

    def _save_as(self) -> None:
        workout = self.session.workout
        default = Path(self.directory) / _file_name(workout.name)
        path, chosen = QFileDialog.getSaveFileName(self, "Enregistrer la séance", str(default.with_suffix("")),
                                                   ";;".join(SAVE_FILTERS), _filter_for(".zwo"))
        if not path:
            return
        if Path(path).suffix.lower() not in SAVE_FILTERS.values():
            path += SAVE_FILTERS.get(chosen, ".zwo")
        try:
            save_workout(workout, path, ftp=self.ftp)
        except (FormatError, ValueError, OSError) as e:
            QMessageBox.warning(self, "Enregistrement impossible", f"{Path(path).name} : {e}")
            return
        self.directory = str(Path(path).parent)
        self.statusBar().showMessage(f"Enregistrée : {path}", 8000)

    # --- sorties : .fit d'activité et envoi vers Strava / Nolio -------------

    def finish_ride(self) -> None:
        """Bouton « Terminer » : la sortie en cours est enregistrée là où on le choisit et envoyée,
        puis on repart de zéro ; « Annuler » dans la fenêtre ramène à la sortie, en pause.
        En pleine sortie, une confirmation vient d'abord : « Annuler » la laisse continuer."""
        if self._ride_underway() and not self.confirm_stop(
                self, "Terminer", "Terminer la sortie ?\n\nElle s'arrête et passe à l'enregistrement."):
            return
        active = self.active
        if active.state is State.RUNNING:
            active.pause()
            self._push_target()
            self._refresh()
        if len(active.samples) < MIN_RIDE_SAMPLES:
            self.statusBar().showMessage("Rien à enregistrer : la sortie n'a pas commencé", 8000)
        elif not self.save_ride(active):
            return
        if active is self.free:
            self._reset_free_ride()
        elif active is self.route:
            self._reset_route()
        else:
            self._reset()

    def save_ride(self, session: WorkoutSession | FreeRideSession | RouteSession) -> bool:
        """Demande format, nom et dossier puis enregistre ; False si l'utilisateur revient à la sortie."""
        if self.outbox is None or session.exported or len(session.samples) < MIN_RIDE_SAMPLES:
            return True
        title, _ = ride_title(session)
        start = next((x.at for x in session.samples if x.at is not None), time.time())
        default = RideExport(self._export_folder or self.outbox.dir,
                             Path(activity_file_name(start, title)).stem, self._export_fmt)
        summary = self.ride_summary(session)
        history = self.ride_history()
        if history is not None:
            history.mark_records(summary)
        # Séance finie : « Continuer en mode libre » est proposé (la suite ira dans le même fichier).
        can_continue = isinstance(session, WorkoutSession) and session.state is State.FINISHED
        # Avec une pause : « Enregistrer sans les pauses » (version pour Strava) est proposé.
        options = {"can_continue": True} if can_continue else {}
        if has_pauses(ride_points(session.samples)):
            options["has_pauses"] = True
        choice = self.ask_ride_export(self, default, summary, **options)
        if choice is None:
            return False
        if choice == CONTINUE:
            self.continue_free(session)
            return False  # rien d'enregistré : la sortie continue
        if choice == DISCARD:
            session.exported = True
            self._drop_rescue(session)  # jetée volontairement : le secours part aussi
            self.statusBar().showMessage("Sortie non enregistrée", 8000)
            return True
        self._export_fmt = choice.fmt
        self._export_folder = None if Path(choice.folder) == self.outbox.dir else Path(choice.folder)
        return self.end_ride(session, export=choice)  # en cas d'échec, on reste sur la sortie

    def end_ride(self, session: WorkoutSession | FreeRideSession | RouteSession, send: bool = True,
                 export: RideExport | None = None) -> bool:
        """Enregistre la sortie (une seule fois) puis l'envoie aux comptes connectés.

        Sans `export`, en .fit dans le dossier des sorties ; avec, au format, au nom et dans le
        dossier choisis (et, si ce n'est pas un .fit, une copie .fit dans le dossier des sorties
        pour Strava / Nolio). False si l'écriture a échoué.

        Sans `export` (sortie remplacée, changement de profil, fermeture), un échec ne perd rien : la
        sortie est gardée en secours et proposée au prochain lancement ; si même le secours est
        impossible, la fenêtre « Réessayer / Jeter » ne laisse pas d'autre issue."""
        if self.outbox is None or session.exported or len(session.samples) < MIN_RIDE_SAMPLES:
            return True
        session.exported = True
        title, description = ride_title(session)
        points = ride_points(session.samples)
        athlete = {"ftp": self.ftp, "hr_max": self._hr_max()}  # FTP, TSS, IF et FC max dans le .fit
        # « Enregistrer sans les pauses » : la version sans pause va à côté du .fit envoyé (copie .fit
        # du dossier des sorties pour un autre format).
        options = dict(athlete, strava_without_pauses=export is not None and export.strava_without_pauses)
        while True:
            try:
                if export is None:
                    path = self.outbox.add(points, title, description, **athlete)
                elif export.fmt == "fit":
                    path = self.outbox.add(points, title, description, dest=export.path, **options)
                else:
                    export.path.parent.mkdir(parents=True, exist_ok=True)
                    path = write_ride(points, export.path)
                    self.outbox.add(points, title, description, **options)
                break
            except (OSError, ValueError) as e:
                where = export.path if export is not None else self.outbox.dir
                if export is not None:
                    session.exported = False  # on reste sur la sortie : « Terminer » pour réessayer
                    QMessageBox.warning(self, "Sortie non enregistrée", f"{where} : {e}")
                    return False
                if self._keep_in_rescue(session, title, f"{where} : {e}"):
                    return False
        self._drop_rescue(session)
        shown = path.name if path.parent == self.outbox.dir.absolute() else str(path)
        if options["strava_without_pauses"]:
            shown += ", et sa version sans les pauses pour Strava"
        history = self.ride_history()
        if history is not None:
            summary = self.ride_summary(session)
            summary.file = str(Path(path).absolute())
            self._add_to_history(history, summary)
        if not auto_services(self.accounts):
            self.statusBar().showMessage(f"Sortie enregistrée : {shown} (pour l'envoyer vers Strava ou "
                                         f"Nolio, connectez un compte : Profil → Comptes Strava / Nolio…)", 15000)
        else:
            self.statusBar().showMessage(f"Sortie enregistrée : {shown}, envoi en cours…", 15000)
        if send:
            self.send_rides()
        return True

    # --- sortie de secours (ui/rescue.py) ------------------------------------

    def _rescue_for(self, session, create: bool = True) -> RescueFile | None:
        """Secours de cette sortie, reconnue à sa liste de mesures (gardée quand la FTP recrée la séance).
        None sans dossier de secours ou sans dossier des sorties (rien n'est alors enregistré)."""
        if self.rescue_dir is None or self.outbox is None:
            return None
        rescue = next((r for r in self._rescues if r.samples is session.samples), None)
        if rescue is None and create:
            mode = ("parcours" if isinstance(session, RouteSession)
                    else "libre" if isinstance(session, FreeRideSession) else "seance")
            rescue = RescueFile(self.rescue_dir, self.profile.id if self.profile else None, mode, session.samples)
            self._rescues.append(rescue)
        return rescue

    def _save_rescue(self, session) -> None:
        """Ajoute au secours les mesures roulées depuis la dernière fois (toutes les 10 s)."""
        if session.exported or not session.samples:
            return
        rescue = self._rescue_for(session)
        if rescue is None:
            return
        try:
            rescue.write(*ride_title(session))
        except OSError as e:
            log.warning("secours non écrit : %s", e)
            self.statusBar().showMessage(f"Sortie de secours impossible à écrire : {e}", 10000)

    def _drop_rescue(self, session) -> None:
        """Sortie enregistrée ou jetée : son secours est supprimé."""
        rescue = self._rescue_for(session, create=False)
        if rescue is not None:
            rescue.remove()
            self._rescues.remove(rescue)

    def _keep_in_rescue(self, session, title: str, error: str) -> bool:
        """Le .fit n'a pas pu être écrit alors que la sortie va être remplacée : elle est gardée en secours
        (True). Si le secours échoue aussi, « Réessayer » rend False (nouvel essai du .fit) et « Jeter »
        rend True."""
        rescue = self._rescue_for(session)
        if rescue is None:  # sans dossier de secours (tests) : comme avant, la sortie est perdue
            QMessageBox.warning(self, "Sortie non enregistrée", error)
            return True
        try:
            rescue.write(*ride_title(session))
        except OSError as e:
            log.error("sortie ni enregistrée ni gardée en secours : %s ; %s", error, e)
            if self.ask_unsaved(self, title, len(session.samples), f"{error}\nSecours : {e}"):
                return False
            self._drop_rescue(session)
            self.statusBar().showMessage("Sortie jetée", 8000)
            return True
        self._rescues.remove(rescue)  # le fichier reste sur le disque, proposé au prochain lancement
        self._kept.add(rescue.path)
        log.error("sortie non enregistrée, gardée en secours dans %s : %s", rescue.path, error)
        QMessageBox.warning(self, "Sortie non enregistrée",
                            f"La sortie « {title} » ({duration_text(len(session.samples))}) n'a pas pu être "
                            f"enregistrée :\n{error}\n\nElle est gardée et vous sera proposée au prochain lancement.")
        return True

    def propose_rescued(self) -> None:
        """Sorties de secours du profil (plantage, coupure, .fit impossible) : Enregistrer, Plus tard ou Jeter."""
        if self.rescue_dir is None or self.outbox is None or self._proposing or self._closed:
            return
        self._proposing = True
        try:
            skip = {r.path for r in self._rescues} | self._kept  # en cours, ou gardée à l'instant
            for ride in find_rescued(self.rescue_dir, self.profile.id if self.profile else None):
                if ride.path in skip:
                    continue
                choice = self.ask_rescued(self, ride)
                if choice == RESCUE_SAVE:
                    self._save_rescued(ride)
                elif choice == RESCUE_DISCARD:
                    remove_file(ride.path)
                    self.statusBar().showMessage(f"Sortie jetée : {ride.title}", 8000)
        finally:
            self._proposing = False

    def _save_rescued(self, ride: RescuedRide) -> None:
        """Sortie retrouvée : .fit dans le dossier des sorties, historique, envoi ; le secours part ensuite."""
        try:
            path = self.outbox.add(ride_points(ride.samples), ride.title, ride.description,
                                   ftp=self.ftp, hr_max=self._hr_max())
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Sortie non enregistrée", f"{self.outbox.dir} : {e}\n\n"
                                "Elle reste gardée et vous sera proposée au prochain lancement.")
            return
        remove_file(ride.path)
        history = self.ride_history()
        if history is not None:
            summary = summarize(ride.samples, self.ftp, ride.title, ride.start or time.time(), self._hr_max())
            summary.file = str(Path(path).absolute())
            self._add_to_history(history, summary)
        self.statusBar().showMessage(f"Sortie retrouvée enregistrée : {path.name}", 15000)
        self.send_rides()

    def ride_summary(self, session: WorkoutSession | FreeRideSession | RouteSession) -> RideSummary:
        """Bilan de la sortie : chiffres, temps par zone (puissance, et FC avec la FC max du profil),
        meilleures puissances."""
        title, _ = ride_title(session)
        start = next((x.at for x in session.samples if x.at is not None), time.time())
        return summarize(session.samples, self.ftp, title, start, self._hr_max())

    def _hr_max(self) -> int | None:
        return self.profile.hr_max if self.profile is not None else None

    def ride_history(self) -> RideHistory | None:
        """Historique du profil, dans son dossier des sorties (None sans dossier des sorties)."""
        if self.outbox is None:
            return None
        return RideHistory.load(self.outbox.dir / HISTORY_FILE)

    def _add_to_history(self, history: RideHistory, summary: RideSummary) -> None:
        """Ajoute la sortie à l'historique ; prévient si l'historique était illisible ou n'a pas pu
        être écrit (le .fit, lui, est déjà sur le disque)."""
        try:
            history.add(summary)
        except OSError as e:
            QMessageBox.warning(self, "Historique non mis à jour",
                                f"La sortie est enregistrée, mais l'historique n'a pas pu être écrit : {e}")
            return
        if history.problem:
            kept = f"\n\nLe fichier illisible est gardé : {history.set_aside}" if history.set_aside else ""
            QMessageBox.warning(self, "Historique", history.problem + kept)

    def _open_history(self) -> None:
        history = self.ride_history()
        if history is None:
            self.statusBar().showMessage("Pas d'historique : les sorties ne sont pas enregistrées", 8000)
            return
        if history.problem:
            QMessageBox.warning(self, "Historique", history.problem)
        HistoryDialog(history, self.profile.name if self.profile else "", self).exec()

    def _ask_at_end(self, session: WorkoutSession | RouteSession) -> None:
        """Fin de séance ou arrivée du parcours : la fenêtre d'enregistrement s'ouvre d'elle-même, une fois."""
        if self._asking or session.exported or session.export_asked:
            return
        session.export_asked = True
        self._asking = True

        def ask() -> None:
            try:
                self.save_ride(session)
            finally:
                self._asking = False

        QTimer.singleShot(0, ask)  # hors du tic de l'horloge : la fenêtre est modale

    def send_rides(self, wait_s: float = 0, retry_rejected: bool = False) -> None:
        """Envoie en tâche de fond ce qui attend ; `wait_s` > 0 attend la fin (fermeture de l'appli).
        `retry_rejected` (envoi demandé dans Comptes) retente aussi les fichiers refusés une fois."""
        if self.outbox is None or not auto_services(self.accounts):
            return
        if self._send_thread is not None and self._send_thread.is_alive():
            self._send_again = True
            self._send_retry = self._send_retry or retry_rejected
        else:
            outbox, accounts, signals = self.outbox, self.accounts, self._sync

            def work() -> None:
                reports = send_pending(outbox, accounts, retry_rejected=retry_rejected)
                try:
                    signals.done.emit(reports)
                except RuntimeError:  # fenêtre déjà fermée
                    pass

            self._send_thread = threading.Thread(target=work, daemon=True, name="envoi des sorties")
            self._send_thread.start()
        if wait_s > 0:
            deadline = time.monotonic() + wait_s
            while self._send_thread.is_alive() and time.monotonic() < deadline:
                self._send_thread.join(0.2)
            if self._send_again and not self._send_thread.is_alive():
                self._send_again = False
                retry, self._send_retry = self._send_retry, False
                send_pending(self.outbox, self.accounts, retry_rejected=retry)

    def _sent(self, reports: list) -> None:
        if reports:
            text = " · ".join(str(r) for r in reports[-4:])
            failed = [r for r in reports if not r.ok and not r.rejected]
            if failed:
                text += " (nouvel essai au prochain lancement, ou Profil → Comptes Strava / Nolio…)"
            elif any(r.rejected for r in reports):
                text += " (fichier refusé : nouvel essai seulement depuis Profil → Comptes Strava / Nolio…)"
            self.statusBar().showMessage(text, 20000)
        if self._send_again:
            self._send_again = False
            retry, self._send_retry = self._send_retry, False
            self.send_rides(retry_rejected=retry)

    # --- profils -----------------------------------------------------------

    def set_profile(self, profile: Profile) -> None:
        """Roule avec ce profil : sa FTP, son poids, ses comptes et son dossier des sorties.
        Ce qui roulait pour le profil d'avant est enregistré dans ses sorties à lui."""
        changed = self.profile is not None and self.profile.id != profile.id
        if changed:
            for session in (self.session, self.free, self.route):
                if session is not None:
                    session.pause()
                    self.end_ride(session)
        self.profile = profile
        self.accounts = AccountBook.load(self.profiles.accounts_path(profile))
        self.outbox = Outbox(self.profiles.rides_dir(profile))
        self._export_folder = None
        if changed:  # on repart de zéro (rien à enregistrer : c'est déjà fait)
            self._reset_free_ride()
            self._reset_route()
            self.load(self.session.workout)
        self.ftp_box.setValue(int(profile.ftp))
        self._ftp_changed()
        self.weight_box.setValue(profile.weight_kg)
        bike = profile.bike_kg
        self.set_bike_kg(bike if isinstance(bike, (int, float)) and MIN_BIKE_KG <= bike <= MAX_BIKE_KG
                         else DEFAULT_BIKE_KG)
        layouts = profile.layouts if isinstance(profile.layouts, dict) else {}
        for mode, grid in self._grids().items():
            grid.set_keys(layouts.get(mode.value))
        self.mini.set_choices({mode: layouts.get(mini_layout_key(mode)) for mode in Mode})
        self.set_smoothing(profile.power_smoothing_s)
        self.set_speed_source(profile.speed_source)
        self.brick_beep = profile.brick_beep is not False
        self.beep_sound, self.beep_before_s = profile.beep_sound, profile.beep_before_s
        self.beep_last_distinct = profile.beep_last_distinct
        self.beeper.preload(self.beep_sound)  # premier bip à l'heure
        self.cadence_alert_rpm = profile.cadence_alert_rpm
        chosen = profile.chart_curves
        self.set_curves(DEFAULT_CURVES if not isinstance(chosen, list) else chosen)
        self.profile_action.setText(f"Profil : {profile.name}")
        self.statusBar().showMessage(f"Profil : {profile.name}", 5000)
        self.send_rides()
        QTimer.singleShot(0, self.propose_rescued)  # sorties de secours de ce profil, fenêtre affichée

    def _grids(self) -> dict[Mode, MetricGrid]:
        return {Mode.WORKOUT: self.workout_grid, Mode.FREE: self.free_panel.grid, Mode.ROUTE: self.route_panel.grid}

    def new_lap(self) -> None:
        """Touche Tab : ouvre un nouveau tour dans la sortie en cours (tour manuel du .fit)."""
        active = self.active
        if active.state is State.RUNNING and active.new_lap():
            self.statusBar().showMessage(f"Nouveau tour : tour {active.stats.tour_number + 1}", 3000)
        else:
            self.statusBar().showMessage("Nouveau tour : seulement pendant la sortie, après au moins une seconde",
                                         3000)
        self._refresh()

    def _card_menu(self, key: str, menu: QMenu) -> None:
        """Menu du clic droit sur une carte : lissage de la puissance (cartes puissance et W/kg), origine de la
        vitesse (carte vitesse, et carte cadence qui la montre quand la carte vitesse n'est pas à l'écran)."""
        if key in ("speed", "cadence"):
            self._speed_menu(menu)
        if key == "cadence":
            self._cadence_menu(menu)
        if key not in ("power", "watts_per_kg"):
            return
        sub = menu.addMenu("Puissance affichée")
        for seconds in SMOOTHING_CHOICES_S:
            action = sub.addAction("Instantanée" if seconds == 0 else f"Moyenne sur {seconds} s")
            action.setCheckable(True)
            action.setChecked(seconds == self.smoothing_s)
            action.triggered.connect(lambda _=False, s=seconds: self.set_smoothing(s))

    def _speed_menu(self, menu: QMenu) -> None:
        sub = menu.addMenu("Vitesse")
        sent = getattr(self._last_reading, "speed_kmh", None) is not None
        choices = ((SPEED_APP, "Calculée par l'application (puissance, poids, pente)"),
                   (SPEED_TRAINER, "Celle du home trainer" + ("" if sent else " (non envoyée : vitesse calculée)")))
        for source, text in choices:
            action = sub.addAction(text)
            action.setCheckable(True)
            action.setChecked(source == self.speed_source)
            action.triggered.connect(lambda _=False, s=source: self.set_speed_source(s))
        if self.route_ride:
            sub.addSeparator()
            note = sub.addAction("Parcours : toujours la vitesse calculée (la distance en dépend)")
            note.setEnabled(False)

    def set_smoothing(self, seconds: int) -> None:
        """Puissance affichée : instantanée (0) ou moyenne sur `seconds` ; gardé dans le profil."""
        self.smoothing_s = seconds if seconds in SMOOTHING_CHOICES_S else 0
        if self.profile is not None and self.profile.power_smoothing_s != self.smoothing_s:
            self.profile.power_smoothing_s = self.smoothing_s
            self.profiles.save()
        self._refresh()

    def _layout_chosen(self, mode: Mode, keys: list[str] | None) -> None:
        """Indicateurs d'un écran choisis par clic droit (None : disposition d'origine)."""
        self._save_layout(mode.value, keys)
        self._refresh()

    def _mini_chosen(self, mode: Mode, keys: list[str] | None) -> None:
        """Valeurs de la vignette choisies par clic droit, pour un mode (None : valeurs d'origine)."""
        self._save_layout(mini_layout_key(mode), keys)
        self._refresh_mini()

    def _save_layout(self, name: str, keys: list[str] | None) -> None:
        if self.profile is None:
            return
        if not isinstance(self.profile.layouts, dict):
            self.profile.layouts = {}
        if keys is None:
            self.profile.layouts.pop(name, None)
        else:
            self.profile.layouts[name] = keys
        self.profiles.save()

    def _choose_profile(self) -> None:
        profile = choose_profile(self.profiles, self.profile, self)
        if profile is not None:
            self.set_profile(profile)

    def _choose_accounts(self) -> None:
        outbox = self.outbox if self.outbox is not None else Outbox()
        dialog = AccountsDialog(self.accounts, outbox, self)
        dialog.send_requested.connect(lambda retry: self.send_rides(retry_rejected=retry))
        dialog.exec()

    # --- boucle ----------------------------------------------------------

    def _on_tick(self) -> None:
        # En nanosecondes : `restart()` rend des millisecondes tronquées (~0,5 ms perdue par tic).
        dt = self.clock.nsecsElapsed() / 1e9
        self.clock.restart()
        if self.click is not None:
            for direction in self.click.take_shifts():
                self.shift_gear(direction)
        active = self.active
        if active is not self._sampled:
            if self._sampled is not None:  # la sortie quittée : ses dernières secondes vont au secours
                self._save_rescue(self._sampled)
            self.sampler.reset()
            self._sampled = active
            self.road_kmh = 0.0
        started_s = active.elapsed_s
        active.tick(dt)
        self._push_target()
        running = active.state is State.RUNNING
        # Un vrai home trainer est lu en permanence (échauffement, pause) ; le simulateur seulement en séance.
        reading = self.source.read(dt) if running or isinstance(self.source, Trainer) else None
        reading = self._with_power_meter(reading, dt)
        self._last_reading = reading
        self.power_average.feed(dt, reading.power_w if reading is not None else None)
        if active.elapsed_s > started_s:  # chrono avancé (y compris au tic qui termine la séance)
            # Sans mesure (signal perdu), la puissance compte pour 0 : le vélo continue en roue libre.
            power = reading.power_w if reading is not None else 0.0
            self.road_kmh = next_speed_kmh(self.road_kmh, dt, power, self._road_slope())
            self._record_seconds(active, started_s, reading)
        else:
            if not running:  # à l'arrêt (prêt, pause, fin)
                self.road_kmh = 0.0
            self.sampler.pause()
        now = time.monotonic()
        if now - self._rescued_at >= RESCUE_EVERY_S:
            self._rescued_at = now
            self._save_rescue(active)
        if running:
            if active is self.route:  # sans mesure (signal perdu) : roue libre, la vitesse n'est pas figée
                active.ride(dt, reading.power_w if reading is not None else 0.0)
                if active.state is State.FINISHED:
                    self._push_target()  # arrivée : résistance libre
        self._watch_cadence(active, reading)
        if active is self.session:
            self._watch_brick()
        for session in (self.session, self.route):  # fin de séance ou arrivée : fenêtre d'enregistrement
            if session is not None and session.state is State.FINISHED:
                self._ask_at_end(session)
        # Pas de veille tant qu'une sortie est en cours, même en pause.
        self.keep_awake.set(running or (active.state is State.PAUSED and bool(active.samples)))
        # Fenêtre réduite : rien n'est à l'écran, l'affichage attend. L'enregistrement, le
        # secours et la vignette continuent ; la fenêtre rouverte est remise à jour aussitôt (`changeEvent`).
        if not self.isMinimized():
            self._refresh()
        self._refresh_mini()

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self._scale_timer.start()  # une fois le redimensionnement fini, pas à chaque pixel

    def _apply_scale(self) -> None:
        """Chiffres à l'échelle de la fenêtre : cartes des trois écrans, anneau, intensité, consignes."""
        scale = window_scale(self.width(), self.height())
        if scale == self.scale:
            return
        self.scale = scale
        for grid in self._grids().values():
            grid.scale = scale  # les cartes recréées par un choix au clic droit gardent l'échelle
        for card in self.findChildren(Metric):
            card.set_scale(scale)
        self.step_ring.set_scale(scale)
        for label, size in ((self.intensity_label, 40), (self.free_panel.target_label, 84),
                            (self.route_panel.grade_label, 72)):
            label.setFont(number_font(round(size * scale)))
        self._refresh()

    def toggle_full_screen(self) -> None:
        """F11 : plein écran, et retour à la fenêtre d'avant (F11 ou Échap)."""
        if self.isFullScreen():
            self.showMaximized() if self._was_maximized else self.showNormal()
        else:
            self._was_maximized = self.isMaximized()
            self.showFullScreen()

    def keyPressEvent(self, event) -> None:  # noqa: N802 (API Qt)
        # Échap ne sort du plein écran que si personne d'autre ne l'a pris (case de saisie, menu).
        if event.key() == Qt.Key_Escape and self.isFullScreen():
            self.toggle_full_screen()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and not self.isMinimized():
            # Différé d'un tour : la fenêtre peut changer d'état pendant sa construction.
            QTimer.singleShot(0, lambda: None if self._closed or self.isMinimized() else self._refresh())

    def _watch_cadence(self, active, reading) -> None:
        """Alerte de cadence basse : en roulant, cadence mesurée sous le seuil. Une cadence de 0 (roue
        libre, arrêt de pédalage) ou absente ne compte pas et remet l'alerte à zéro."""
        cadence = getattr(reading, "cadence_rpm", None)
        low = (self.cadence_alert_rpm > 0 and active.state is State.RUNNING and cadence is not None
               and 0 < cadence < self.cadence_alert_rpm)
        if not low:
            self._cadence_low_since = None
        elif self._cadence_low_since is None or self._cadence_low_since > active.elapsed_s:
            self._cadence_low_since = active.elapsed_s

    def cadence_low(self) -> int | None:
        """Seuil de l'alerte si la cadence est sous ce seuil depuis `CADENCE_ALERT_AFTER_S`, sinon None."""
        since = self._cadence_low_since
        if since is None or self.active.elapsed_s - since < CADENCE_ALERT_AFTER_S:
            return None
        return self.cadence_alert_rpm

    def set_cadence_alert(self, rpm: int) -> None:
        """Seuil de l'alerte de cadence basse (0 : pas d'alerte) ; gardé dans le profil."""
        self.cadence_alert_rpm = rpm if rpm in CADENCE_ALERT_CHOICES else DEFAULT_CADENCE_ALERT_RPM
        self._cadence_low_since = None
        if self.profile is not None and self.profile.cadence_alert_rpm != self.cadence_alert_rpm:
            self.profile.cadence_alert_rpm = self.cadence_alert_rpm
            self.profiles.save()
        self._refresh()

    def _cadence_menu(self, menu: QMenu) -> None:
        sub = menu.addMenu("Alerte de cadence basse")
        for rpm in CADENCE_ALERT_CHOICES:
            action = sub.addAction("Pas d'alerte" if rpm == 0 else f"Sous {rpm} tr/min")
            action.setCheckable(True)
            action.setChecked(rpm == self.cadence_alert_rpm)
            action.triggered.connect(lambda _=False, r=rpm: self.set_cadence_alert(r))

    def _watch_brick(self) -> None:
        """Séance : bip avant la fin d'une brique (`beep_before_s` ; au-delà de 3 s, un bip au début du
        compte à rebours puis aux 3 dernières secondes), bilan de la brique quand elle change."""
        s = self.session
        if self._brick_index is None or s.index < self._brick_index:  # première brique, séance recommencée
            self._brick_index = s.index
        if s.index != self._brick_index:
            summary = brick_summary(s.samples, self._brick_index)
            self._brick_index = s.index
            if summary is not None and summary.seconds >= BRICK_NOTE_MIN_S:
                self._brick_note = (summary.text(), time.monotonic() + BRICK_NOTE_S)
        second = self._countdown_s()
        if second is not None:
            key = (s.index, second)
            if key != self._last_beep:
                self._last_beep = key
                if self.brick_beep and (second <= BEEP_ALWAYS_S or second == self.beep_before_s):
                    self._beep(last=second == 1)

    def _beep(self, last: bool = False) -> None:
        self.beeper.play(self.beep_sound, last, self.beep_last_distinct)

    def _countdown_s(self) -> int | None:
        """Secondes avant la brique suivante (… 3, 2, 1) pendant la séance, sinon None."""
        s = self.session
        remaining = s.step_remaining_s
        if s.state is State.RUNNING and remaining is not None and 0 < remaining <= self.beep_before_s:
            return math.ceil(remaining)
        return None

    def set_brick_beep(self, on: bool) -> None:
        self.brick_beep = on
        self._save_beep()

    def set_beep(self, sound: str | None = None, before_s: int | None = None,
                 last_distinct: bool | None = None) -> None:
        """Son, durée du compte à rebours, son distinct à la dernière seconde : gardés dans le profil."""
        if sound in SOUND_NAMES:
            self.beep_sound = sound
            self.beeper.preload(sound)
        if before_s in BEEP_BEFORE_CHOICES:
            self.beep_before_s = before_s
        if last_distinct is not None:
            self.beep_last_distinct = last_distinct
        self._save_beep()

    def _save_beep(self) -> None:
        p = self.profile
        if p is None:
            return
        chosen = (self.brick_beep, self.beep_sound, self.beep_before_s, self.beep_last_distinct)
        if (p.brick_beep, p.beep_sound, p.beep_before_s, p.beep_last_distinct) != chosen:
            p.brick_beep, p.beep_sound, p.beep_before_s, p.beep_last_distinct = chosen
            self.profiles.save()

    def curves(self) -> set[str]:
        return set(self.chart.curves)

    def set_curves(self, curves) -> None:
        """Courbes affichées en plus de la puissance (séance et mode libre) ; gardé dans le profil."""
        curves = {key for key in curves if key in CURVES}
        for chart in (self.chart, self.free_panel.chart):
            chart.curves = set(curves)
            chart.update()
        if self.profile is not None:
            saved = None if curves == DEFAULT_CURVES else sorted(curves)
            if self.profile.chart_curves != saved:
                self.profile.chart_curves = saved
                self.profiles.save()

    def _curves_menu(self) -> QMenu:
        menu = QMenu(self)
        for key, (name, _color, _unit, _smooth) in CURVES.items():
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(key in self.chart.curves)
            action.toggled.connect(lambda on, k=key: self.set_curves(self.curves() | {k} if on
                                                                     else self.curves() - {k}))
        return menu

    def _chart_menu(self, chart: QWidget, pos) -> None:
        self._curves_menu().popup(chart.mapToGlobal(pos))

    def _beep_menu(self) -> QMenu:
        """Bip avant chaque brique : marche, son, durée du compte à rebours, son de la dernière seconde."""
        menu = QMenu(self)
        action = menu.addAction(f"Bip {self.beep_before_s} s avant chaque brique")
        action.setCheckable(True)
        action.setChecked(self.brick_beep)
        action.toggled.connect(self.set_brick_beep)
        sounds = menu.addMenu("Son du bip")
        group = QActionGroup(sounds)
        for key, name in SOUND_NAMES.items():
            choice = sounds.addAction(name)
            choice.setCheckable(True)
            choice.setChecked(key == self.beep_sound)
            group.addAction(choice)
            choice.triggered.connect(lambda _=False, k=key: (self.set_beep(sound=k), self._beep()))
        durations = menu.addMenu("Compte à rebours")
        group = QActionGroup(durations)
        for seconds in BEEP_BEFORE_CHOICES:
            choice = durations.addAction(f"{seconds} s avant la brique suivante")
            choice.setCheckable(True)
            choice.setChecked(seconds == self.beep_before_s)
            group.addAction(choice)
            choice.triggered.connect(lambda _=False, s=seconds: self.set_beep(before_s=s))
        last = menu.addAction("Son distinct à la dernière seconde")
        last.setCheckable(True)
        last.setChecked(self.beep_last_distinct)
        last.setEnabled(self.beep_sound != "windows")
        last.toggled.connect(lambda on: self.set_beep(last_distinct=on))
        menu.addSeparator()
        menu.addAction("Écouter le bip").triggered.connect(lambda: self._beep())
        menu.addAction("Écouter la dernière seconde").triggered.connect(lambda: self._beep(last=True))
        return menu

    def _target_menu(self, pos) -> None:
        """Clic droit sur la carte cible de la séance : bip avant chaque brique."""
        self._beep_menu().popup(self.m_target.mapToGlobal(pos))

    def _record_seconds(self, active, started_s: float, reading) -> None:
        """Enregistre les secondes de chrono complétées pendant ce tic (moyennes de la seconde)."""
        if reading is None:
            seconds = self.sampler.feed(started_s, active.elapsed_s, None)
        else:
            seconds = self.sampler.feed(started_s, active.elapsed_s, reading.power_w, reading.cadence_rpm,
                                        self._speed(reading), getattr(reading, "balance_left_pct", None))
        if not seconds:
            return
        heart = self.heart_rate.latest() if self.heart_rate is not None else None
        bpm = heart.bpm if heart is not None and heart.bpm > 0 else None  # 0 : ceinture qui décroche
        for s in seconds:
            active.record(s.power_w, s.cadence_rpm, bpm, s.speed_kmh, at=s.at, t=s.t,
                          balance_left_pct=s.balance_left_pct)

    def _with_power_meter(self, reading, dt: float):
        """Avec un capteur de puissance qui répond, ses watts (et sa cadence s'il la donne) remplacent
        ceux du home trainer ; l'écart entre les deux sert à corriger l'ERG (voir `_push_target`)."""
        meter = self.power_meter.latest() if self.power_meter is not None else None
        if meter is None:
            return reading  # capteur muet : on garde la puissance du home trainer plutôt que rien
        if reading is None:
            return Reading(meter.power_w, meter.cadence_rpm, balance_left_pct=meter.balance_left_pct)
        if isinstance(self.source, Trainer):  # le simulateur n'a pas d'écart à mesurer
            self.power_match.update(dt, reading.power_w, meter.power_w)
        cadence = meter.cadence_rpm if meter.cadence_rpm is not None else reading.cadence_rpm
        # L'équilibre ne vient que du capteur : un home trainer ne mesure que la puissance totale.
        return dataclasses.replace(reading, power_w=meter.power_w, cadence_rpm=cadence,
                                   balance_left_pct=meter.balance_left_pct)

    def _speed(self, reading) -> float:
        """Vitesse de la sortie : par défaut celle du vélo sur la route à cette puissance (pente du mode libre,
        plat en séance), calculée par l'application, ERG compris (avec un pignon unique, la vitesse du home
        trainer ne suit que la cadence). Au choix, celle du home trainer quand il l'envoie."""
        if self.route_ride:  # sur un parcours, la distance suit la vitesse simulée de la route
            return round(self.route.speed_kmh, 2)
        trainer = getattr(reading, "speed_kmh", None)
        if self.speed_source == SPEED_TRAINER and trainer is not None:
            return round(trainer * self._speed_factor(), 2)
        return round(self.road_kmh, 2)

    def set_speed_source(self, source: str) -> None:
        """Vitesse calculée par l'application (`SPEED_APP`) ou celle du home trainer (`SPEED_TRAINER`) ;
        gardé dans le profil."""
        self.speed_source = source if source in (SPEED_APP, SPEED_TRAINER) else SPEED_APP
        if self.profile is not None and self.profile.speed_source != self.speed_source:
            self.profile.speed_source = self.speed_source
            self.profiles.save()
        self._refresh()

    def _road_slope(self) -> Slope:
        """Route roulée par la vitesse calculée : pente du mode libre en pente, plat sinon."""
        grade = self.free.grade_pct if self.free_ride and self.free.mode is FreeMode.SLOPE else 0.0
        return Slope(grade, self.free.rider_kg, self.bike_kg)

    def _speed_factor(self) -> float:
        """Le volant d'un home trainer réel tourne au braquet du vélo : la vitesse virtuelle suit le
        braquet virtuel. (Le simulateur donne déjà la vitesse sur la route, d'après la puissance.)"""
        running = self.active.state is State.RUNNING
        return self.gears.factor if running and self.gears_apply and isinstance(self.source, Trainer) else 1.0

    def _push_target(self) -> None:
        # Hors séance (avant le départ, en pause), le home trainer reste en résistance libre.
        active = self.active
        running = active.state is State.RUNNING
        command = active.command if running else None
        if isinstance(command, Slope):  # hors ERG, le braquet virtuel fait partie de la résistance
            command = dataclasses.replace(command, gear=self.gears.factor)
        if self.power_meter is not None:
            command = self.power_match.command(command)  # ERG tenu selon le capteur de puissance
        self.source.set_target(command)

    def _refresh(self) -> None:
        self._refresh_source()
        self._refresh_power_chip()
        self._refresh_heart_chip()
        self._refresh_click_chip()
        page = "route" if self.route_ride else "free" if self.free_ride else "workout"
        if not self.tabs[page].isChecked():
            self.tabs[page].setChecked(True)
        view = self._ride_view()
        if self.route_ride:
            self.route_panel.refresh(view)
            return
        if self.free_ride:
            self.free_panel.refresh(view)
            return
        s = self.session
        self.workout_grid.refresh(view)
        target = s.target_w
        base = s.base_target_w
        bpm = s.target_bpm
        sub = "" if base is None or s.intensity_pct == 100 else f"séance : {base:.0f} W  ({s.intensity_pct} %)"
        color = None if target is None or s.state is State.FINISHED else zone_color(target, self.ftp)
        if s.state is State.FINISHED:  # ni « libre » ni anneau plein sur 0:00 : la séance est finie
            self.m_target.set("fin", "séance terminée · Espace : recommencer")
            self.m_target.title.setText("CIBLE")
            self.m_target.set_color(MUTED)
        elif target is None and bpm is not None:  # séance en FC roulée aux vitesses
            self.m_target.set(f"{bpm:.0f} bpm", "FC cible · résistance libre, aux vitesses")
            self.m_target.title.setText("CIBLE FC")
            self.m_target.set_color(HEART)
        else:
            if bpm is not None:
                sub = f"FC cible {bpm:.0f} bpm" + (f"  ·  {sub}" if sub else "")
            if not s.erg:
                sub = "ERG off : à suivre à la main" + (f"  ·  {sub}" if sub else "")
            self.m_target.set("libre" if target is None else f"{target:.0f} W", sub)
            self.m_target.title.setText("CIBLE" if s.erg else "CIBLE (ERG OFF)")
            # Récup (zone 1, grise) : chiffres en blanc, sinon ils auraient l'air éteints.
            self.m_target.set_color(TEXT if color is None or zone_index(target, self.ftp) == 0 else color)
        self.m_target.set_tint(color)
        if "power" in self.cards:  # la place a pu recevoir un autre indicateur
            self.cards["power"].set_tint(color)
        if color is None:
            self.zone_tag.hide()
        else:
            self.zone_tag.setText(f"{zone_label(target, self.ftp)}  ·  {target / self.ftp * 100:.0f} % FTP")
            set_style(self.zone_tag, pill(color))
            self.zone_tag.show()
        self.erg_button.setChecked(s.erg)
        self.erg_button.setText("ERG on" if s.erg else "ERG off")
        set_icon(self.erg_button, "check" if s.erg else None, "#6fd3a3")
        remaining = s.step_remaining_s
        seg = s.segment
        fraction = (remaining / seg.duration_s if remaining is not None and seg is not None and seg.duration_s
                    else None)
        brick = f"brique {min(s.index + 1, len(s.segments))} / {len(s.segments)}"
        if s.state is State.FINISHED:
            self.step_ring.set(0.0, "fin", f"{len(s.segments)} / {len(s.segments)}", MUTED)
        else:
            self.step_ring.set(fraction, "tour" if remaining is None else hms(remaining), brick, color or MUTED)
        self.intensity_label.setText(f"{s.intensity_pct} %")
        set_style(self.intensity_label, f"color: {TEXT if s.intensity_pct == 100 else ACCENT};")
        note = self._brick_note if self._brick_note and time.monotonic() < self._brick_note[1] else None
        countdown = self._countdown_s()
        if s.state is State.FINISHED:
            self.current_label.setText(note[0] if note else "Séance terminée")
            self.next_label.setText("")
        else:
            # Bilan de la brique qui vient de finir, quelques secondes, à la place de « Maintenant ».
            self.current_label.setText(note[0] if note else
                                       f"Maintenant : {describe_segment(s.segment, self.ftp, s.intensity_pct)}"
                                       f"   ·   {brick}")
            when = "Ensuite" if countdown is None else f"Dans {countdown} s"
            self.next_label.setText(f"{when} : {describe_segment(s.next_segment, self.ftp, s.intensity_pct)}"
                                    if s.next_segment else
                                    "Dernière brique" if countdown is None else f"Fin dans {countdown} s")
        # Tailles à l'échelle de la fenêtre (15 px et 14 px à l'échelle 1, voir la feuille de style).
        current_px = "" if self.scale == 1.0 else f"font-size: {round(15 * self.scale)}px;"
        next_px = "" if self.scale == 1.0 else f"font-size: {round(SUB_PX * self.scale)}px;"
        set_style(self.current_label, (f"color: {ACCENT};" if note else "") + current_px)
        set_style(self.next_label, (f"color: {ACCENT}; font-weight: 600;" if countdown is not None else "") + next_px)
        self.play_button.setText({State.RUNNING: "Pause", State.PAUSED: "Reprendre",
                                  State.FINISHED: "Recommencer"}.get(s.state, "Démarrer"))
        set_icon(self.play_button, "pause" if s.state is State.RUNNING else "play", "#18191c")
        self.chart.refresh()

    # --- vignette en arrière-plan ------------------------------------------

    def in_background(self) -> bool:
        """Fenêtre réduite, ou une autre fenêtre au premier plan que la fenêtre principale et ses dialogues
        (la vignette et son menu comptent pour l'arrière-plan). Sous Windows, demandé au système."""
        if self.isMinimized():
            return True
        front = foreground_window()
        if front is None:
            return QApplication.applicationState() != Qt.ApplicationActive
        hwnd, ours = front
        if not ours:
            return True
        mini_windows = [self.mini, QApplication.activePopupWidget()]
        return any(w is not None and w.windowHandle() is not None and int(w.windowHandle().winId()) == hwnd
                   for w in mini_windows)

    def _refresh_mini(self) -> None:
        """Vignette affichée pendant une sortie (en cours ou en pause) tant que le logiciel est en arrière-plan."""
        if self.mini.menu_open:  # menu du clic droit ouvert : la vignette reste telle quelle
            return
        riding = self.active.state in (State.RUNNING, State.PAUSED)
        if not (riding and self.isVisible() and self.in_background()):
            self.mini.hide()
            return
        self.mini.refresh(self._ride_view(), self.mini_status())
        self.mini.popup(self)

    def mini_status(self) -> str:
        """Ligne sous les valeurs de la vignette : pause ; en séance, brique et reste de la séance."""
        active = self.active
        status = "En pause" if active.state is State.PAUSED else ""
        if active is not self.session:
            return status
        s = self.session
        where = f"brique {min(s.index + 1, len(s.segments))} / {len(s.segments)}  ·  séance {hms(s.total_remaining_s)}"
        return "  ·  ".join(x for x in (status, where) if x)

    def bring_back(self) -> None:
        """Clic sur la vignette : la fenêtre principale revient au premier plan."""
        self.mini.hide()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    @staticmethod
    def _sensor_state(sensor) -> tuple[str, str]:
        """État court d'un capteur sans mesure, pour sa pastille (« recherche… », « signal perdu »), et le
        détail pour la bulle (« recherche… : aucun capteur à portée, pédalez pour le réveiller »)."""
        if sensor.state is SensorState.CONNECTED:
            return "signal perdu", ""
        state = sensor.state.value
        return state, "" if sensor.status == state else sensor.status

    @staticmethod
    def _set_chip(chip: QToolButton, text: str, tip: str, detail: str = "") -> None:
        """Texte d'une pastille du bandeau, coupé par « … » au-delà de CHIP_MAX_PX : sur un écran de 1 600 px,
        une pastille longue repoussait la FTP, le poids et le profil hors du bandeau. Le texte entier et le
        détail de l'état vont dans la bulle."""
        chip.ensurePolished()  # police de la feuille de style, pour mesurer le texte
        shown = chip.fontMetrics().elidedText(text, Qt.ElideRight, CHIP_MAX_PX)
        tip = "\n".join(line for line in (text if shown != text else "", detail, tip) if line)
        if chip.text() != shown:
            chip.setText(shown)
        if chip.toolTip() != tip:
            chip.setToolTip(tip)

    def _refresh_source(self) -> None:
        source = self.source
        self._remember("trainer", source)
        text = self._display_name("trainer", source)
        color, detail = GOOD, ""
        if isinstance(source, Trainer) and (source.state is not SensorState.CONNECTED or source.latest() is None):
            state, detail = self._sensor_state(source)
            text += f" : {state}"
            color = WAIT
        elif not isinstance(source, Trainer):
            color = OFF  # simulé
        self._set_chip(self.source_label, text, TRAINER_TIP, detail)
        if getattr(self, "_source_color", None) != color:
            self._source_color = color
            self.source_label.setIcon(dot(color))

    def _refresh_power_chip(self) -> None:
        sensor = self.power_meter
        tip, detail = None, ""
        self.power_chip_action.setVisible(sensor is not None)
        if sensor is None:
            text, color = "Puissance : aucun", OFF
        else:
            self._remember("power", sensor)
            if sensor.latest() is not None:
                name = self._display_name("power", sensor)
                text, color = name, GOOD  # le bandeau est plein : le nom seul, la bulle explique
                if self.power_match.ready and isinstance(self.source, Trainer):
                    offset = round(self.power_match.offset_w)
                    tip = (f"{name} : ses watts font foi. Le home trainer lit {abs(offset)} W de "
                           f"{'plus' if offset >= 0 else 'moins'} : la consigne ERG est corrigée de {offset:+d} W.")
            else:
                state, detail = self._sensor_state(sensor)
                text, color = f"Puissance : {state}", WAIT
        self._set_chip(self.power_chip, text, tip or POWER_TIP, detail)
        if getattr(self, "_power_color", None) != color:
            self._power_color = color
            self.power_chip.setIcon(dot(color))

    def _refresh_click_chip(self) -> None:
        sensor = self.click
        self.click_chip_action.setVisible(sensor is not None)
        if sensor is None:
            return
        self._remember("click", sensor)
        detail = ""
        if sensor.state is SensorState.CONNECTED:
            text, color = f"Braquet {self.gears.label}", GOOD
            status = sensor.latest()
            if status is not None and status.battery_pct is not None and status.battery_pct <= 20:
                text += f" · pile {status.battery_pct} %"
        else:
            state, detail = self._sensor_state(sensor)
            text, color = f"Click : {state}", WAIT
        self._set_chip(self.click_chip, text, CLICK_TIP, detail)
        if getattr(self, "_click_color", None) != color:
            self._click_color = color
            self.click_chip.setIcon(dot(color))

    def _refresh_heart_chip(self) -> None:
        sensor = self.heart_rate
        detail = ""
        if sensor is None:
            text, color = "Cardio : aucun", OFF
        elif sensor.latest() is not None:
            name = self._display_name("hr", sensor)
            text, color = (name if "cardio" in name.lower() else f"Cardio · {name}"), GOOD
        else:
            state, detail = self._sensor_state(sensor)
            text, color = f"Cardio : {state}", WAIT
        self._set_chip(self.heart_chip, text, HEART_TIP, detail)
        if getattr(self, "_heart_color", None) != color:
            self._heart_color = color
            self.heart_chip.setIcon(dot(color))

    def _shown_reading(self):
        """Dernière mesure, puissance moyennée sur le lissage choisi (affichage seulement)."""
        r = self._last_reading
        if r is not None and self.smoothing_s:
            average = self.power_average.average(self.smoothing_s)
            if average is not None:
                r = dataclasses.replace(r, power_w=average)
        return r

    def _ride_view(self) -> RideView:
        """Instantané de la sortie affichée, pour les cartes du catalogue d'indicateurs."""
        active = self.active
        r = self._shown_reading()
        if isinstance(active, RouteSession):
            speed = active.speed_kmh  # vitesse simulée sur la route
        elif r is None:
            speed = None
        else:
            speed = self._speed(r)  # la même que celle enregistrée
        ftp = self.ftp if isinstance(active, WorkoutSession) else active.ftp or DEFAULT_FTP
        heart, heart_off = self._heart_view()
        gear = self.gears.label if self.gears_apply else None
        return RideView(active, r, ftp, speed, gear, heart, heart_off, self.weight_box.value(),
                        smoothing_s=self.smoothing_s, hr_max=self.profile.hr_max if self.profile is not None else None,
                        cadence_low=self.cadence_low())

    def _heart_view(self) -> tuple[HeartRateReading | None, str]:
        """Dernière fréquence reçue, sinon pourquoi il n'y en a pas."""
        sensor = self.heart_rate
        if sensor is None:
            return None, "aucun capteur · pastille Cardio en haut"
        self._remember("hr", sensor)
        heart = sensor.latest()
        if heart is not None:
            return heart, ""
        state = sensor.status if sensor.state is not SensorState.CONNECTED else "signal perdu"
        return None, f"{self._display_name('hr', sensor)} : {state}"


CLICK_TIP = ("Zwift Click : ses boutons + / − changent le braquet virtuel hors ERG "
             "(parcours, mode libre en pente, séance ERG off)")
POWER_TIP = ("Capteur de puissance externe (pédales, manivelle) : ses watts font foi "
             "et l'ERG se règle dessus")
TRAINER_TIP = "Choisir ou calibrer le home trainer"
HEART_TIP = "Choisir la ceinture cardio"
CHIP_MAX_PX = 220  # largeur de texte d'une pastille du bandeau : tout le bandeau tient dans 1 600 px
def confirm_stop(parent, action: str, question: str) -> bool:
    """Confirmation avant d'arrêter la sortie : « Annuler » est le choix par défaut, pour qu'un
    Entrée ou un Échap en pleine séance ne coupe rien."""
    box = QMessageBox(QMessageBox.Question, action, question, parent=parent)
    yes = box.addButton(action, QMessageBox.AcceptRole)
    cancel = box.addButton("Annuler", QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is yes


FINISH_TIP = ("Terminer la sortie : choix du format (.fit par défaut), du nom et du dossier ; "
              "le .fit part vers Strava / Nolio (Ctrl+T)")


class _SyncSignals(QObject):
    done = Signal(list)  # comptes rendus d'envoi, émis depuis le fil d'envoi


class SensorDialog(QDialog):
    """Choix d'un appareil : un appareil mémorisé (renommable), simulé, Bluetooth (avec recherche)
    ou ANT+ (numéro, 0 = premier trouvé). Les appareils se mémorisent d'eux-mêmes à la connexion."""

    TITLE = ""
    ROLE = ""
    KINDS: list[tuple[str, str | None]] = []
    SIMULATED_TEXT = ""
    DEFAULT_KIND: str | None = "sim"  # proposé si rien n'a encore été choisi
    SCAN_TEXT = ""
    ANY_DEVICE = ""

    def __init__(self, book: DeviceBook, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.book = book
        self.setWindowTitle(self.TITLE)
        self.setMinimumWidth(460)
        form = QFormLayout(self)
        self.kind = QComboBox()
        self.pages = QStackedWidget()
        self._kind_pages: dict[str | None, QWidget] = {}
        self.pages.addWidget(self._saved_page())
        for device in book.devices(self.ROLE):
            self.kind.addItem(str(device), device)
        for label, kind in self.KINDS:
            self.kind.addItem(label, kind)
            page = self._kind_pages[kind] = self._page(kind)
            self.pages.addWidget(page)
        form.addRow("Appareil", self.kind)
        form.addRow("", self.pages)
        self.message = QLabel("")
        self.message.setObjectName("metricSub")
        self.message.setWordWrap(True)
        form.addRow("", self.message)
        self._extra_rows(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.kind.currentIndexChanged.connect(self._kind_changed)
        self.kind.setCurrentIndex(-1)
        self.kind.setCurrentIndex(self._initial_index())

        self._scan_result: list | Exception | None = None
        self._scan_timer = QTimer(self)
        self._scan_timer.timeout.connect(self._scan_done)

    def _extra_rows(self, form: QFormLayout) -> None:
        """Lignes propres à un type d'appareil, avant les boutons OK / Annuler."""

    def _initial_index(self) -> int:
        """Le dernier appareil choisi, sinon l'appareil par défaut (simulé, ou aucun cardio)."""
        last = self.book.last(self.ROLE)
        if last is not None:
            kind, ident = last
            saved = self.book.find(self.ROLE, kind, ident) if kind in ("ble", "ant") else None
            index = self.kind.findData(saved if saved is not None else kind)
            if index >= 0:
                if saved is None and kind == "ble" and ident:
                    self.ble_devices.addItem(ident, ident)
                    self.ble_devices.setCurrentIndex(self.ble_devices.count() - 1)
                elif saved is None and kind == "ant" and ident and ident.isdigit():
                    self.ant_number.setValue(int(ident))
                return index
        return self.kind.findData(self.DEFAULT_KIND)

    def _saved_page(self) -> QWidget:
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Nom de l'appareil")
        self.name_edit.setToolTip("Renommer cet appareil (Entrée pour valider)")
        self.name_edit.editingFinished.connect(self._rename)
        self.forget_button = QPushButton("Oublier")
        self.forget_button.setToolTip("Retirer cet appareil des appareils mémorisés")
        self.forget_button.clicked.connect(self._forget)
        row.addWidget(QLabel("Nom"))
        row.addWidget(self.name_edit, 1)
        row.addWidget(self.forget_button)
        return page

    def _page(self, kind: str | None) -> QWidget:
        if kind == "sim":
            return QLabel(self.SIMULATED_TEXT)
        if kind == "ble":
            page = QWidget()
            row = QHBoxLayout(page)
            row.setContentsMargins(0, 0, 0, 0)
            self.ble_devices = QComboBox()
            self.ble_devices.addItem(self.ANY_DEVICE, None)
            self.scan_button = QPushButton("Rechercher")
            self.scan_button.clicked.connect(self._scan)
            row.addWidget(self.ble_devices, 1)
            row.addWidget(self.scan_button)
            return page
        if kind == "ant":
            self.ant_number = QSpinBox()
            self.ant_number.setRange(0, 65535)
            self.ant_number.setSpecialValueText(self.ANY_DEVICE)
            return self.ant_number
        return QWidget()

    def saved_device(self) -> SavedDevice | None:
        data = self.kind.currentData()
        return data if isinstance(data, SavedDevice) else None

    def _kind_changed(self) -> None:
        saved = self.saved_device()
        if saved is not None:
            self.pages.setCurrentIndex(0)
            self.name_edit.setText(saved.name)
            what = "Adresse Bluetooth" if saved.kind == "ble" else "Numéro ANT+"
            self.message.setText(f"{what} : {saved.ident}")
        else:
            page = self._kind_pages.get(self.kind.currentData())
            if page is not None:
                self.pages.setCurrentWidget(page)
            self.message.setText("")

    def _rename(self) -> None:
        saved = self.saved_device()
        if saved is None or self.name_edit.text().strip() == saved.name:
            return
        self.book.rename(saved, self.name_edit.text())
        self.book.save()
        self.name_edit.setText(saved.name)
        self.kind.setItemText(self.kind.currentIndex(), str(saved))

    def _forget(self) -> None:
        saved = self.saved_device()
        if saved is None:
            return
        self.book.forget(saved)
        self.book.save()
        self.kind.removeItem(self.kind.currentIndex())
        self.kind.setCurrentIndex(self.kind.findData(saved.kind))
        if saved.kind == "ble":
            self.ble_devices.setCurrentIndex(0)
        self.message.setText(f"« {saved.name} » oublié.")

    def choice(self) -> tuple[str | None, str | None]:
        """Ce qui est choisi : (type, adresse ou numéro) ; type None = aucun appareil."""
        saved = self.saved_device()
        if saved is not None:
            return saved.kind, saved.ident
        kind = self.kind.currentData()
        if kind == "ble":
            return kind, self.ble_devices.currentData()
        if kind == "ant":
            return kind, ant_ident(self.ant_number.value())
        return kind, None

    def _connect_args(self) -> tuple[str | None, dict]:
        kind, ident = self.choice()
        if kind == "ant":
            return kind, {"address": None, "device_number": int(ident) if ident else 0}
        return kind, {"address": ident if kind == "ble" else None, "device_number": 0}

    def accept(self) -> None:
        self._rename()
        kind, ident = self.choice()
        self.book.set_last(self.ROLE, kind, ident)
        self.book.save()
        super().accept()

    def scan_devices(self) -> list:
        raise NotImplementedError

    def _scan(self) -> None:
        def work() -> None:
            try:
                self._scan_result = self.scan_devices()
            except Exception as e:  # noqa: BLE001 (affiché à l'utilisateur)
                self._scan_result = e

        self._scan_result = None
        self.scan_button.setEnabled(False)
        self.message.setText(self.SCAN_TEXT)
        threading.Thread(target=work, daemon=True).start()
        self._scan_timer.start(200)

    def _scan_done(self) -> None:
        result = self._scan_result
        if result is None:
            return
        self._scan_timer.stop()
        self.scan_button.setEnabled(True)
        if isinstance(result, Exception):
            self.message.setText(f"Recherche impossible : {result}")
            return
        while self.ble_devices.count() > 1:
            self.ble_devices.removeItem(1)
        for device in result:
            saved = self.book.display_name(self.ROLE, "ble", device.address)
            label = f"{saved}  ({device.address})" if saved else str(device)
            self.ble_devices.addItem(label, device.address)
        if result:
            self.ble_devices.setCurrentIndex(1)
        self.message.setText(f"{len(result)} appareil(s) trouvé(s)." if result else "Aucun appareil trouvé.")


class HeartRateDialog(SensorDialog):
    """Choix du capteur cardio : aucun, Bluetooth ou ANT+."""

    TITLE = "Capteur cardiaque"
    ROLE = "hr"
    KINDS = [("Aucun", None), ("Bluetooth", "ble"), ("ANT+ (clé USB)", "ant")]
    DEFAULT_KIND = None
    SCAN_TEXT = "Recherche des ceintures Bluetooth (5 s)… Mouillez la sangle pour la réveiller."
    ANY_DEVICE = "Première ceinture trouvée"

    def scan_devices(self) -> list:
        from ..sensors.ble import scan_heart_rate_monitors
        return scan_heart_rate_monitors(timeout=5)

    def sensor(self) -> BackgroundSensor[HeartRateReading] | None:
        kind, args = self._connect_args()
        if kind is None:
            return None
        return open_heart_rate_sensor(kind, **args)


class PowerMeterDialog(SensorDialog):
    """Choix du capteur de puissance externe : aucun (puissance du home trainer), Bluetooth ou ANT+."""

    TITLE = "Capteur de puissance"
    ROLE = "power"
    KINDS = [("Aucun : puissance du home trainer", None), ("Bluetooth", "ble"), ("ANT+ (clé USB)", "ant")]
    DEFAULT_KIND = None
    SCAN_TEXT = "Recherche des capteurs de puissance Bluetooth (5 s)… Pédalez pour les réveiller."
    ANY_DEVICE = "Premier capteur trouvé"

    def _extra_rows(self, form: QFormLayout) -> None:
        note = QLabel("Pédales, manivelle ou moyeu : ses watts remplacent ceux du home trainer à l'écran "
                      "et dans la sortie, et l'ERG se règle sur sa mesure.")
        note.setObjectName("metricSub")
        note.setWordWrap(True)
        form.addRow("", note)

    def scan_devices(self) -> list:
        from ..sensors.power_meter import scan_power_meters
        return scan_power_meters(timeout=5)

    def sensor(self) -> BackgroundSensor[PowerMeterReading] | None:
        kind, args = self._connect_args()
        if kind is None:
            return None
        return open_power_meter(kind, **args)


class ClickDialog(SensorDialog):
    """Choix de la commande de vitesses : aucune, ou un Zwift Click en Bluetooth."""

    TITLE = "Commande de vitesses"
    ROLE = "click"
    KINDS = [("Aucune : clavier (Maj+↑ / Maj+↓)", None), ("Zwift Click (Bluetooth)", "ble")]
    DEFAULT_KIND = None
    SCAN_TEXT = "Recherche des Zwift Click (5 s)… Appuyez sur un bouton du Click pour le réveiller."
    ANY_DEVICE = "Premier Click trouvé"

    def _extra_rows(self, form: QFormLayout) -> None:
        note = QLabel("Hors ERG (parcours, mode libre en pente, séance ERG off), les boutons + et − passent "
                      "24 braquets virtuels : le home trainer durcit ou adoucit la résistance comme si l'on "
                      "changeait de vitesse. Le braquet 12 est celui du vélo.\n"
                      "Click v2 : le connecter une fois à l'appli Zwift dans la journée, sinon il "
                      "se déconnecte au bout d'une minute.")
        note.setObjectName("metricSub")
        note.setWordWrap(True)
        form.addRow("", note)

    def scan_devices(self) -> list:
        from ..sensors.zwift_click import scan_zwift_clicks
        return scan_zwift_clicks(timeout=5)

    def sensor(self) -> BackgroundSensor | None:
        kind, args = self._connect_args()
        if kind is None:
            return None
        return open_zwift_click(address=args["address"])


class TrainerDialog(SensorDialog):
    """Choix du home trainer : simulé, en Bluetooth ou en ANT+ (toutes marques)."""

    TITLE = "Home trainer"
    ROLE = "trainer"
    KINDS = [("Simulé", "sim"), ("Bluetooth (FTMS)", "ble"), ("ANT+ FE-C (clé USB)", "ant")]
    SIMULATED_TEXT = "Puissance imitée : rejoint la consigne en quelques secondes."
    SCAN_TEXT = ("Recherche des home trainers Bluetooth (5 s)… Pédalez pour réveiller le home trainer, "
                 "et fermez les autres applis qui pourraient s'y connecter (Zwift, appli de la marque…).")
    ANY_DEVICE = "Premier home trainer trouvé"

    def __init__(self, book: DeviceBook, parent: QWidget | None = None, *, current: PowerSource | None = None,
                 current_name: str = "", before_calibration=None, choose_power_meter=None,
                 power_meter_name: str = "aucun", choose_click=None, click_name: str = "aucune") -> None:
        self.choose_power_meter = choose_power_meter
        self.power_meter_name = power_meter_name
        self.choose_click = choose_click
        self.click_name = click_name
        self.current = current
        self.current_name = current_name or getattr(current, "name", "")
        self.before_calibration = before_calibration
        super().__init__(book, parent)

    def _extra_rows(self, form: QFormLayout) -> None:
        self.calibrate_button = QPushButton("Calibrer…")
        self.calibrate_button.setToolTip("Calibration (spindown) du home trainer en service, pas à pas")
        self.calibrate_button.clicked.connect(self.calibrate)
        usable = self.current is not None and can_calibrate(self.current)
        self.calibrate_button.setEnabled(usable)
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.addWidget(self.calibrate_button)
        hint = QLabel(f"{self.current_name}" if usable else "")
        hint.setObjectName("metricSub")
        line.addWidget(hint, 1)
        form.addRow("Calibration", row)
        meter_row = QWidget()
        line = QHBoxLayout(meter_row)
        line.setContentsMargins(0, 0, 0, 0)
        self.power_meter_button = QPushButton("Choisir…")
        self.power_meter_button.setToolTip("Capteur de puissance externe (pédales, manivelle) : ses watts "
                                           "font foi et l'ERG du home trainer se règle dessus")
        self.power_meter_button.clicked.connect(self._choose_power_meter)
        self.power_meter_button.setEnabled(self.choose_power_meter is not None)
        line.addWidget(self.power_meter_button)
        self.power_meter_label = QLabel(self.power_meter_name)
        self.power_meter_label.setObjectName("metricSub")
        line.addWidget(self.power_meter_label, 1)
        form.addRow("Capteur de puissance", meter_row)
        click_row = QWidget()
        line = QHBoxLayout(click_row)
        line.setContentsMargins(0, 0, 0, 0)
        self.click_button = QPushButton("Choisir…")
        self.click_button.setToolTip(CLICK_TIP)
        self.click_button.clicked.connect(self._choose_click)
        self.click_button.setEnabled(self.choose_click is not None)
        line.addWidget(self.click_button)
        self.click_label = QLabel(self.click_name)
        self.click_label.setObjectName("metricSub")
        line.addWidget(self.click_label, 1)
        form.addRow("Commande de vitesses", click_row)

    def _choose_power_meter(self) -> None:
        if self.choose_power_meter is not None:
            self.power_meter_label.setText(self.choose_power_meter(self))

    def _choose_click(self) -> None:
        if self.choose_click is not None:
            self.click_label.setText(self.choose_click(self))

    def calibrate(self) -> None:
        if self.current is None:
            return
        if self.before_calibration is not None:
            self.before_calibration()
        CalibrationDialog(self.current, self.current_name, self).exec()

    def scan_devices(self) -> list:
        from ..sensors.trainer_ble import scan_trainers
        return scan_trainers(timeout=5)

    def sensor(self) -> PowerSource:
        kind, args = self._connect_args()
        return open_power_source(kind, **args)




def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="home-trainer-gui", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", nargs="?", help="séance .erg, .mrc, .zwo ou .fit, ou parcours .gpx")
    parser.add_argument("--profile", help="profil du cycliste (créé s'il n'existe pas) ; sinon choisi au lancement")
    parser.add_argument("--ftp", type=float, help="FTP en watts (remplace celle du profil)")
    parser.add_argument("--weight", type=float,
                        help="poids du cycliste en kg, pour la pente simulée (remplace celui du profil)")
    parser.add_argument("--bricks", help="séance en notation briques")
    parser.add_argument("--trainer", choices=["sim", "ble", "ant"],
                        help="home trainer : simulé, Bluetooth (FTMS) ou ANT+ (FE-C) "
                             "(défaut : le dernier utilisé, sinon simulé)")
    parser.add_argument("--trainer-address", help="adresse Bluetooth du home trainer (sinon le premier trouvé)")
    parser.add_argument("--trainer-ant-id", type=int, default=0,
                        help="numéro ANT+ du home trainer (sinon le premier trouvé)")
    parser.add_argument("--hr", choices=["ble", "ant", "aucun"],
                        help="capteur cardio : Bluetooth, ANT+ ou aucun "
                             "(défaut : le dernier utilisé, sinon aucun)")
    parser.add_argument("--hr-address", help="adresse Bluetooth de la ceinture (sinon la première trouvée)")
    parser.add_argument("--hr-ant-id", type=int, default=0,
                        help="numéro ANT+ de la ceinture (sinon la première trouvée)")
    parser.add_argument("--power", choices=["ble", "ant", "aucun"],
                        help="capteur de puissance externe (pédales, manivelle) : Bluetooth, ANT+ ou aucun "
                             "(défaut : le dernier utilisé, sinon aucun)")
    parser.add_argument("--power-address", help="adresse Bluetooth du capteur de puissance (sinon le premier trouvé)")
    parser.add_argument("--power-ant-id", type=int, default=0,
                        help="numéro ANT+ du capteur de puissance (sinon le premier trouvé)")
    args = parser.parse_args(argv)

    setup_logging()  # journaux/home-trainer.log : erreurs visibles même sans console
    _set_windows_app_id()
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Home trainer")
    install(app)  # polices embarquées et feuille de style
    if ICON.exists():
        app.setWindowIcon(QIcon(str(ICON)))
    # Sans option, on rebranche les appareils de la dernière fois (mémorisés dans le profil utilisateur).
    book = DeviceBook.load()
    documents = documents_folder()
    profiles = ProfileBook.load(rides_root=default_rides_root(documents))  # sorties dans Documents
    if profiles.problem:  # le fichier illisible sera gardé de côté (profils.illisible-…) à la première écriture
        QMessageBox.warning(None, "Profils", profiles.problem + "\nLe fichier illisible est gardé à côté de "
                            f"{profiles.path}.")
    profiles.migrate_legacy()  # comptes et sorties d'avant les profils → premier profil
    profiles.migrate_rides()  # sorties encore dans AppData → Documents
    if args.profile:
        profile = profiles.find(args.profile) or profiles.create(args.profile)
        profiles.last = profile.id
        profiles.save()
    else:
        profile = profiles.startup_profile() or choose_profile(profiles, startup=True)
    if profile is None:  # « Quitter » sur le choix du profil
        return 0
    if args.hr is None:
        hr_kind, hr_address, hr_number = book.startup_choice("hr", ("ble", "ant", None), default=None)
    else:
        hr_kind = None if args.hr == "aucun" else args.hr
        hr_address, hr_number = args.hr_address, args.hr_ant_id
    if args.power is None:
        power_kind, power_address, power_number = book.startup_choice("power", ("ble", "ant", None), default=None)
    else:
        power_kind = None if args.power == "aucun" else args.power
        power_address, power_number = args.power_address, args.power_ant_id
    click_kind, click_address, _ = book.startup_choice("click", ("ble", None), default=None)
    if args.trainer is None:
        trainer_kind, trainer_address, trainer_number = book.startup_choice("trainer", ("sim", "ble", "ant"))
    else:
        trainer_kind, trainer_address, trainer_number = args.trainer, args.trainer_address, args.trainer_ant_id
    heart_rate = (None if hr_kind is None
                  else open_heart_rate_sensor(hr_kind, address=hr_address, device_number=hr_number))
    power_meter = (None if power_kind is None
                   else open_power_meter(power_kind, address=power_address, device_number=power_number))
    source = open_power_source(trainer_kind, address=trainer_address, device_number=trainer_number)
    try:
        workout = parse_workout(args.bricks or DEFAULT_BRICKS,
                                name="Séance en briques" if args.bricks else "Sweet spot (démo)")
    except BrickSyntaxError as e:
        # Lancée depuis une icône, l'appli n'a pas de console : les erreurs s'affichent dans une fenêtre.
        QMessageBox.warning(None, "Briques invalides", str(e))
        workout = parse_workout(DEFAULT_BRICKS, name="Sweet spot (démo)")
    window = MainWindow(workout, profile.ftp, source=source, heart_rate=heart_rate, book=book,
                        profiles=profiles, profile=profile, power_meter=power_meter,
                        click=None if click_kind is None else open_zwift_click(address=click_address),
                        rescue_dir=rescue_dir())
    window.resize(1400, 780)
    window.set_session_ftp_weight(args.ftp, args.weight)
    window.set_library(Library.load(documents=documents))
    window.show()
    if args.file:  # fichier passé en argument, ou glissé sur l'icône
        window.open_path(args.file)
    return app.exec()


def _set_windows_app_id() -> None:
    """Sous Windows, montre l'icône de l'appli dans la barre des tâches (et non celle de Python)."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("HomeTrainer.App")
        except (AttributeError, OSError):
            pass


if __name__ == "__main__":
    sys.exit(main())
