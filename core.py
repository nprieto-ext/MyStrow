"""
Configuration globale et constantes pour MyStrow - Controleur Lumiere DMX
"""
import sys
import os
import json
import math
import random
import socket
import struct
import wave
import array
import re
import time
import unicodedata
from pathlib import Path

from i18n import tr

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QFrame, QPushButton, QToolButton,
    QFileDialog, QTableWidget, QTableWidgetItem, QAbstractItemView,
    QSplitter, QSlider, QScrollArea, QStyle, QMenu, QWidgetAction,
    QMessageBox, QHeaderView, QComboBox, QDialog, QTabWidget
)
from PySide6.QtCore import Qt, QTimer, QUrl, QSize, QPoint, QRect, QObject, Signal
from PySide6.QtGui import (
    QColor, QPainter, QBrush, QIcon, QPixmap, QCloseEvent, QFont,
    QPen, QPolygon, QCursor, QPalette, QLinearGradient
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
try:
    from PySide6.QtMultimediaWidgets import QVideoWidget
except ImportError:
    # Fallback si le backend multimedia n'est pas disponible (ex: Mac sans dylibs)
    QVideoWidget = None

# === EXTENSIONS MEDIA ===
# SOURCE UNIQUE. La liste était recopiée dans cinq filtres de fichiers qui ont
# divergé avec le temps : un ALAC (.m4a) ou un AIFF (.aif) n'apparaissait pas
# dans la moitié des dialogues, alors que le lecteur les décode très bien
# (backend Qt/FFmpeg embarqué). L'utilisateur en concluait « format non
# supporté » - il ne l'était que dans la boîte d'ouverture.
# Toutes ces extensions ont été vérifiées : QMediaPlayer les charge et rend
# leur durée correctement.
AUDIO_EXTENSIONS = (
    ".mp3", ".wav", ".flac", ".aac", ".m4a", ".m4b",
    ".aif", ".aiff", ".aifc", ".caf",          # AIFF / Apple (ALAC en .m4a et .caf)
    ".ogg", ".oga", ".opus", ".wma", ".wv",
)
VIDEO_EXTENSIONS = (
    ".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm",
    ".m4v", ".mpg", ".mpeg",
)
IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".webp", ".tiff",
)


def _ext_filter(label, *groups):
    """« Medias (*.mp3 *.wav …) » à partir des tuples d'extensions."""
    exts = " ".join(f"*{e}" for group in groups for e in group)
    return f"{label} ({exts})"


# === FILTRES FICHIERS ===
MEDIA_EXTENSIONS_FILTER = _ext_filter(
    tr("core3_001"), AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, IMAGE_EXTENSIONS)
# Cartouches et localisation de média : audio + vidéo, sans les images.
AV_EXTENSIONS_FILTER = _ext_filter(tr("core3_001"), AUDIO_EXTENSIONS, VIDEO_EXTENSIONS)

# === CONFIGURATION GLOBALE ===
APP_NAME = "MyStrow"
VERSION = "3.2.30"

# Période du timer d'envoi DMX, en millisecondes (25 ms = 40 fps).
# Constante partagée et non valeur recopiée : le timer était relancé à 40 ms
# après un passage dans le testeur DMX, et le parc restait à 25 fps pour tout
# le reste de la session - « le DMX rame, un redémarrage corrige ».
DMX_FRAME_MS = 25


# === RÉSOLUTION DE L'HORLOGE SYSTÈME (Windows) ===============================
# Mesuré le 08/09/2026 : sous Windows, la granularité par défaut du planificateur
# est de 15,625 ms, et Qt arrondit CHAQUE QTimer au multiple supérieur. Aucun
# timer de MyStrow ne tournait donc à la cadence demandée :
#     DMX          25 ms  ->  31,2 ms  (32 fps au lieu de 40)
#     effets       40 ms  ->  46,9 ms  (21 fps au lieu de 25)
#     restitution  50 ms  ->  62,5 ms  (16 fps au lieu de 20)
# `timeBeginPeriod(1)` ramène la granularité à 1 ms pour tout le processus.
# À ne PAS confondre avec une optimisation de charge : sans lui, demander 25 ms
# ne peut pas donner 25 ms, quelle que soit la puissance de la machine.
_TIMER_PERIOD_MS = 1
_timer_period_set = False


def enable_high_res_timers():
    """Passe la granularité des timers à 1 ms (Windows). No-op ailleurs.

    Rendu : True si la résolution a bien été relevée. Idempotent - chaque
    `timeBeginPeriod` réussi doit être équilibré par un `timeEndPeriod`, on ne
    l'appelle donc qu'une fois.
    """
    global _timer_period_set
    if _timer_period_set or sys.platform != "win32":
        return _timer_period_set
    try:
        import ctypes
        if ctypes.windll.winmm.timeBeginPeriod(_TIMER_PERIOD_MS) == 0:  # TIMERR_NOERROR
            _timer_period_set = True
    except Exception as e:
        print(f"[TIMER] resolution 1 ms indisponible : {e}")
    return _timer_period_set


# Période du timer de restitution de la timeline REC Lumière (aperçu ET show).
# Constante partagée : l'aperçu tournait à 40 ms et la restitution à 50, donc
# deux rendus différents du même montage.
TIMELINE_FRAME_MS = 40


class MediaClock:
    """Horloge lumière lissée, dérivée de la position d'un lecteur média.

    `QMediaPlayer.position()` n'avance pas régulièrement. Mesuré le 08/09/2026
    sur une vidéo 1080p/25 fps : le temps réel avançait d'un pas constant de
    46,9 ms pendant que `position()` faisait des bonds de 0 à 116 ms (en audio
    seul, par paquets de 26 ms). Tout ce qui se calcule DIRECTEMENT dessus -
    trajectoires pan/tilt, mouvements automatiques, fondus, fondus enchaînés -
    avance donc tantôt à 0x, tantôt à 2,5x la vitesse réelle. C'est exactement
    ça, une lyre qui saccade.

    Le remède est celui déjà retenu pour l'horloge de phase des effets : avancer
    au temps RÉEL, et ne se recaler sur le lecteur que quand l'écart cesse
    d'être de la gigue (seek, boucle, décrochage). Entre deux recalages, une
    correction proportionnelle douce absorbe la dérive sans à-coup, de sorte que
    l'horloge ne s'éloigne jamais du son.
    """

    RESYNC_MS  = 250.0   # au-delà, ce n'est plus de la gigue : on saute
    TRIM       = 0.05    # rattrapage doux : 5 % de l'écart par image
    MAX_STEP_S = 0.5     # image en retard (freeze UI, veille) : ne pas propulser

    def __init__(self):
        self.reset()

    def reset(self):
        """Oublie l'estimation - au démarrage d'un média, après une pause, un seek."""
        self._est  = None
        self._wall = None

    def update(self, raw_ms):
        """Rend la position lissée (ms) pour la position brute du lecteur."""
        now = time.monotonic()
        if self._est is None:
            self._est, self._wall = float(raw_ms), now
            return int(self._est)
        dt = min(self.MAX_STEP_S, max(0.0, now - self._wall))
        self._wall = now
        self._est += dt * 1000.0
        drift = float(raw_ms) - self._est
        if abs(drift) > self.RESYNC_MS:
            self._est = float(raw_ms)      # seek / boucle / décrochage : on suit
        else:
            self._est += drift * self.TRIM
        return int(self._est)


def make_precise_timer(parent=None):
    """QTimer en `Qt.PreciseTimer` - à utiliser pour toute cadence temps réel.

    Le type par défaut de QTimer est `Qt.CoarseTimer`, que Qt arrondit sur
    Windows au multiple supérieur de 15,625 ms : demander 25 ms donnait 31,2 ms
    (mesuré), soit 32 fps là où le code croyait en produire 40. C'est
    systématique, pas de la charge - la machine la plus rapide du monde n'y
    changerait rien. `PreciseTimer` ramène la moyenne sur la valeur demandée
    (25,0 / 40,0 / 50,0 ms mesurés).

    Réservé aux timers de cadence (DMX, effets, restitution, aperçu) : un timer
    précis coûte plus cher au système, inutile pour un rafraîchissement d'UI.
    """
    t = QTimer(parent) if parent is not None else QTimer()
    t.setTimerType(Qt.PreciseTimer)
    return t


def restore_timer_resolution():
    """Rend la résolution d'horloge au système, à la fermeture."""
    global _timer_period_set
    if not _timer_period_set:
        return
    try:
        import ctypes
        ctypes.windll.winmm.timeEndPeriod(_TIMER_PERIOD_MS)
    except Exception:
        pass
    _timer_period_set = False

# === FIREBASE (clé publique Web - identique à compte.html) ===
FIREBASE_API_KEY    = "AIzaSyAQjGJXGCSWzOE-wvKXh6sbZy6JDhL8tqA"
FIREBASE_PROJECT_ID = "mystrow-907be"

# === BREVO (email marketing + transactionnel) ===
# Récupérer la clé API dans Brevo > SMTP & API > API Keys
BREVO_API_KEY      = ""  # Clé stockée dans brevo_config.py (ignoré par git)
BREVO_SENDER_EMAIL = "hello@mystrow.io"  # Domaine à vérifier dans Brevo
BREVO_SENDER_NAME  = "MyStrow"
BREVO_LIST_ID      = 3                  # ID de la liste newsletter (entier, 0 = sans liste)
try:
    # Surcharge locale optionnelle (dev only) - ignorée si la clé est vide
    import firebase_config as _fc
    if getattr(_fc, "FIREBASE_API_KEY", ""):
        FIREBASE_API_KEY = _fc.FIREBASE_API_KEY
    if getattr(_fc, "FIREBASE_PROJECT_ID", ""):
        FIREBASE_PROJECT_ID = _fc.FIREBASE_PROJECT_ID
except ImportError:
    pass
try:
    import brevo_config as _bc
    if getattr(_bc, "BREVO_API_KEY", ""):
        BREVO_API_KEY = _bc.BREVO_API_KEY
except ImportError:
    pass

# === MIDI SUPPORT ===
# Détection via find_spec (sans importer le module - évite le scan MIDI au démarrage)
import importlib.util as _iutil
MIDI_AVAILABLE = False
midi_lib = None
if _iutil.find_spec("rtmidi") is not None:
    MIDI_AVAILABLE = True
    midi_lib = "rtmidi"
elif _iutil.find_spec("rtmidi2") is not None:
    MIDI_AVAILABLE = True
    midi_lib = "rtmidi2"

# === MAPPING COULEURS AKAI ===
AKAI_COLOR_MAP = {
    "white": 5,      # Jaune vif (le plus proche du blanc)
    "red": 3,        # Rouge vif
    "orange": 9,     # Orange vif
    "yellow": 13,    # Jaune-vert vif
    "green": 25,     # Vert lime vif
    "cyan": 37,      # Cyan
    "blue": 45,      # Bleu
    "violet": 53,    # Violet vif
    "magenta": 49,   # Rose/Magenta vif
}

# Mapping hex exact des couleurs du simulateur
HEX_COLOR_MAP = {
    "#ffffff": 3,   # Blanc -> Rouge vif (interverti avec ligne 2)
    "#ff0000": 5,   # Rouge -> Jaune (interverti avec ligne 1)
    "#ff8800": 9,   # Orange -> Orange vif (9)
    "#ffdd00": 13,  # Jaune -> Jaune vif (13)
    "#00ff00": 21,  # Vert -> Vert vif (21)
    "#00dddd": 37,  # Cyan -> Cyan (37)
    "#0000ff": 45,  # Bleu -> Bleu (45)
    "#ff00ff": 53,  # Magenta/Violet -> Violet (53)
}


def rgb_to_akai_velocity(qcolor):
    """Convertit une QColor RGB en velocite AKAI (approximation)"""
    r, g, b = qcolor.red(), qcolor.green(), qcolor.blue()

    # Detection par couleur HTML (plus precis)
    hex_color = qcolor.name().lower()

    # Chercher la couleur exacte
    if hex_color in HEX_COLOR_MAP:
        return HEX_COLOR_MAP[hex_color]

    # Sinon, approximation par dominante
    # Blanc (toutes composantes elevees)
    if r > 200 and g > 200 and b > 200:
        return 5  # Jaune vif (proche du blanc)

    # Rouge dominant
    if r > 150 and g < 150 and b < 150:
        return 3  # Rouge pur

    # Orange (rouge + vert moyen)
    if r > 200 and g > 100 and g < 200 and b < 100:
        return 9  # Orange

    # Jaune (rouge + vert)
    if r > 200 and g > 200 and b < 100:
        return 13  # Jaune

    # Vert dominant
    if g > 150 and r < 150 and b < 150:
        return 21  # Vert

    # Cyan (vert + bleu)
    if g > 150 and b > 150 and r < 100:
        return 37  # Cyan

    # Bleu dominant
    if b > 150 and r < 150 and g < 150:
        return 45  # Bleu

    # Magenta (rouge + bleu)
    if r > 150 and b > 150 and g < 100:
        return 53  # Violet/Magenta

    # Par defaut
    return 5


def resource_path(filename):
    """Retourne le chemin absolu d'une ressource embarquee.
    Compatible mode dev et PyInstaller --onefile (sys._MEIPASS)."""
    if getattr(sys, 'frozen', False):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, filename)


def ffmpeg_exe():
    """Chemin de l'exécutable ffmpeg.

    Priorité au binaire EMBARQUÉ (bundlé dans l'exe via PyInstaller → transparent
    pour l'utilisateur, aucune installation ni ffmpeg dans le PATH requis). Repli
    sur « ffmpeg » du PATH (utile en dev ou si un ffmpeg système est présent).

    Vit ici et non dans light_timeline : c'est le SEUL décodeur capable de lire
    l'ALAC, l'AIFF ou l'Opus (miniaudio s'arrête à wav/mp3/flac/ogg), donc la
    forme d'onde ET l'IA Lumière en dépendent toutes les deux.
    """
    name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    try:
        p = resource_path(name)
        if os.path.exists(p):
            return p
    except Exception:
        pass
    return "ffmpeg"


def fmt_time(ms):
    """Formate un temps en ms : MM:SS, ou H:MM:SS au-delà d'une heure."""
    if ms <= 0:
        return "00:00"
    s = ms // 1000
    h = s // 3600
    if h > 0:
        return f"{h}:{(s % 3600) // 60:02d}:{s % 60:02d}"
    return f"{s//60:02d}:{s%60:02d}"


# Ligne « site internet » de la playlist : le chemin est « WEB:<url> ».
WEB_PREFIX = "WEB:"


def is_web_entry(data) -> bool:
    return isinstance(data, str) and data.startswith(WEB_PREFIX)


def web_url(data) -> str:
    """URL d'une entrée « WEB:… » ; chaîne vide si ce n'en est pas une."""
    return data[len(WEB_PREFIX):] if is_web_entry(data) else ""


def media_icon(path):
    """Retourne un emoji selon le type de fichier media"""
    # Avant l'extension : une URL qui finit en .mp4 ou .png reste un site.
    if is_web_entry(path):
        return "web"
    ext = Path(path).suffix.lower()
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    return "file"


def create_icon(icon_type, color="#ffffff"):
    """Cree des icones elegantes type console pro"""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)

    if icon_type == "play":
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        points = [QPoint(18, 12), QPoint(18, 52), QPoint(52, 32)]
        painter.drawPolygon(QPolygon(points))
    elif icon_type == "pause":
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(18, 12, 10, 40, 2, 2)
        painter.drawRoundedRect(36, 12, 10, 40, 2, 2)
    elif icon_type == "prev":
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(16, 18, 4, 28, 2, 2)
        points = [QPoint(48, 18), QPoint(48, 46), QPoint(22, 32)]
        painter.drawPolygon(QPolygon(points))
    elif icon_type == "next":
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(44, 18, 4, 28, 2, 2)
        points = [QPoint(16, 18), QPoint(16, 46), QPoint(42, 32)]
        painter.drawPolygon(QPolygon(points))
    elif icon_type == "tap":
        # Cercle plein centré - représente un tap/impulsion
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawEllipse(16, 16, 32, 32)
    elif icon_type == "to_start":
        # |◀  aller au début
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(14, 16, 5, 32, 2, 2)
        points = [QPoint(48, 16), QPoint(48, 48), QPoint(21, 32)]
        painter.drawPolygon(QPolygon(points))
    elif icon_type == "to_end":
        # ▶|  aller à la fin
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        points = [QPoint(16, 16), QPoint(16, 48), QPoint(43, 32)]
        painter.drawPolygon(QPolygon(points))
        painter.drawRoundedRect(45, 16, 5, 32, 2, 2)
    elif icon_type == "loop":
        # 🔁 deux demi-boucles, une flèche à chaque bout (lecture en boucle)
        painter.setPen(QPen(QColor(color), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(20, 20, 42, 20)
        painter.drawArc(34, 20, 20, 24, 90 * 16, -180 * 16)
        painter.drawLine(44, 44, 22, 44)
        painter.drawArc(10, 20, 20, 24, 270 * 16, -180 * 16)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(color))
        painter.drawPolygon(QPolygon([QPoint(40, 11), QPoint(40, 29), QPoint(50, 20)]))
        painter.drawPolygon(QPolygon([QPoint(24, 35), QPoint(24, 53), QPoint(14, 44)]))

    painter.end()
    return QIcon(pixmap)


# ─── Débattement mécanique pan / tilt ─────────────────────────────────────────
# Combien de DEGRÉS une lyre balaie sur toute sa course DMX. Le chiffre varie
# d'un modèle à l'autre : 540°/270° est le plus répandu, mais on trouve du
# 630°, du 360° et des lyres à tilt 180°.
#
# ⚠️ Il était écrit EN DUR à trois endroits, et pas avec la même valeur :
#   - la 3D supposait 360° de pan  (`plan_3d_web.html`, deux sites)
#   - le moteur d'effets supposait 540°, via `PAN_ANGULAR_RATIO = 0.5`
# Sur une lyre 540° la 3D montrait donc une lyre qui ne tournait qu'à moitié -
# d'où « la 3D ne correspond pas à la réalité », sans que rien ne l'explique.
# Les défauts ci-dessous reprennent EXACTEMENT ce que le moteur d'effets
# supposait déjà : la sortie DMX ne bouge pas, c'est l'affichage qui vient
# s'aligner sur elle.

PAN_RANGE_DEFAULT  = 540.0
TILT_RANGE_DEFAULT = 270.0

# LASER : pas de lyre qui tourne, des miroirs qui balaient une fenetre etroite,
# et le MEME angle sur les deux axes. Garder 540/270 rendait
# `pan_angular_ratio` = 0,5 : un « cercle » sortait en ovale deux fois plus
# etroit, et la 3D faisait pivoter le boitier de 270° de chaque cote.
LASER_SCAN_DEFAULT = 60.0

# Bornes de saisie : 20° couvre l'angle de balayage d'un laser, au-delà de
# 720° aucun constructeur ne va.
PAN_TILT_RANGE_MIN = 20.0
PAN_TILT_RANGE_MAX = 720.0


def pan_tilt_ranges(proj):
    """(pan°, tilt°) balayés par la course DMX complète de cette lyre.

    Tolère l'attribut absent (patch antérieur), None et 0 : un débattement nul
    replierait tous les faisceaux sur la verticale.
    """
    def _lire(nom, defaut):
        try:
            v = float(getattr(proj, nom, None) or defaut)
        except (TypeError, ValueError):
            return defaut
        return v if PAN_TILT_RANGE_MIN <= v <= PAN_TILT_RANGE_MAX else defaut

    rng = (_lire('pan_range',  PAN_RANGE_DEFAULT),
           _lire('tilt_range', TILT_RANGE_DEFAULT))
    # Un laser resté sur le couple des LYRES n'a jamais été réglé (`Projector`
    # pose 540/270 à tout le monde) : il prend l'angle de balayage d'un laser.
    # Une valeur saisie à la main, elle, est respectée.
    if (getattr(proj, 'fixture_type', None) == "Laser"
            and rng == (PAN_RANGE_DEFAULT, TILT_RANGE_DEFAULT)):
        return (LASER_SCAN_DEFAULT, LASER_SCAN_DEFAULT)
    return rng


def mount_is_hung(proj):
    """Vrai si la lyre est accrochée tête en bas (RX du plan 3D proche de 0°).

    RX : 0 = accrochée, faisceau vers le bas · 90 = couchée · 180 = posée au
    sol, faisceau vers le haut. Attribut absent (patch ancien, plan 3D jamais
    ouvert) = accrochée, le modèle historique.
    """
    try:
        rx = float(getattr(proj, 'rot3d_x', 0.0) or 0.0)
    except (TypeError, ValueError):
        rx = 0.0
    rx = (rx + 180.0) % 360.0 - 180.0
    return abs(rx) <= 45.0


_REST_CACHE = {}


def rest_pantilt(proj):
    """Position de REPOS (pan, tilt) d'une lyre, déduite de son accroche 3D.

    Retour utilisateur 19/11/2026 : « le balancier [...] en regardant le
    plafond ». Le repos historique 32768/32768 vise dans l'axe du socle :
    le sol pour une lyre accrochée, le PLAFOND pour une lyre posée.
    - Accrochée (ou accroche inconnue) : (32768, 32768), au bit près.
    - Posée / couchée : visée au-dessus du public calculée par la même
      géométrie que le plan 3D (`light_actions.aim_values`, « rest_floor »),
      dans les limites de la lyre.
    Mis en cache : la recherche sur grille coûte quelques ms.
    """
    if mount_is_hung(proj):
        return (32768, 32768)
    def _f(nom, d=0.0):
        try:
            return float(getattr(proj, nom, d) or d)
        except (TypeError, ValueError):
            return d
    cle = (round(_f('rot3d_x'), 1), round(_f('body_rotation'), 1), round(_f('rot3d_z'), 1),
           pan_tilt_ranges(proj),
           int(_f('pan_min', 0)), int(_f('pan_max', 65535)),
           int(_f('tilt_min', 0)), int(_f('tilt_max', 65535)))
    r = _REST_CACHE.get(cle)
    if r is None:
        try:
            from light_actions import aim_values
            r = tuple(int(v) for v in aim_values(proj, "rest_floor"))
        except Exception:
            r = (32768, 32768)
        if len(_REST_CACHE) > 512:
            _REST_CACHE.clear()
        _REST_CACHE[cle] = r
    return r


# Valeur DMX du bouton « Prisme ON ». Beaucoup de spots chinois laissent le
# prisme sorti sur 0-99 (« 0-99 off, 100-127 on, 128-255 rotation ») : 64 tombait
# dans la zone OFF. 115 = prisme fixe sur ces spots, et prisme engagé sur les
# canaux classiques « 0-7 off, 8-127 on ».
PRISM_ON_DMX = 115


# ── Plage utile par canal (« brider » un canal) ──────────────────────────────
# Beaucoup d'appareils d'entree de gamme rangent un programme AUTOMATIQUE dans
# le haut de la course d'un canal : laser 10 canaux dont Pan/Tilt valent
# « position » sur 0-127 et « mouvement auto » au-dela, PAR « Dim 0-127,
# 128+ strobe »… `channel_ranges` ({type: [min, max]}, DMX brut 0-255) borne
# ce que le moteur envoie.
#
# Le moteur MET A L'ECHELLE (fader 0-100 % → min..max) plutot que de couper :
# couper laisserait la moitie de la course morte et la console aurait l'air
# bloquee. Les valeurs BRUTES (curseurs par numero, couche d'effet « Canal »,
# `channel_defaults`) sont seulement BORNEES : ce sont des valeurs DMX que
# l'utilisateur a choisies telles quelles, les etirer leur ferait mentir.
#
# Les canaux fins (PanFine/TiltFine) suivent la plage de leur canal principal :
# le couple 16 bits est mis a l'echelle d'un bloc, sinon la position saute.
#
# ⚠️ Seuls les canaux CONTINUS sont mis a l'echelle. Roue de couleurs, gobos,
# presets, strobe, shutter… sortent une valeur DMX EXACTE (un slot calibre, une
# bande) : l'etirer ferait tomber le slot « Rouge » sur le jaune. Ceux-la sont
# seulement bornes.
RANGE_SCALED_TYPES = frozenset({
    "Dim", "Dim2", "R", "G", "B", "W", "Ambre", "Orange", "UV", "Lime",
    "C", "M", "Y", "Zoom", "Focus", "Iris", "Speed",
    "Pan", "PanFine", "Tilt", "TiltFine",
})

def channel_range(ranges, ch_type):
    """(min, max) valide du canal `ch_type`, ou None si non bride.

    Tolere l'absence, les cles JSON, les bornes inversees ou hors 0-255. Une
    plage 0-255 (aucune bride) rend None pour ne rien couter au moteur.
    """
    if not ranges:
        return None
    r = ranges.get(ch_type)
    if not r or len(r) != 2:
        return None
    try:
        lo, hi = int(r[0]), int(r[1])
    except (TypeError, ValueError):
        return None
    lo, hi = max(0, min(255, lo)), max(0, min(255, hi))
    if hi < lo:
        lo, hi = hi, lo
    if lo == 0 and hi == 255:
        return None
    return lo, hi


def normalize_channel_ranges(ranges):
    """Copie propre de `channel_ranges` (listes [min, max], brides seulement)."""
    out = {}
    for k in (ranges or {}):
        r = channel_range(ranges, k)
        if r is not None:
            out[str(k)] = [r[0], r[1]]
    return out


def scale_to_range(val, rng):
    """Valeur 0-255 du moteur mise a l'echelle dans la plage `rng`."""
    if rng is None:
        return max(0, min(255, int(val)))
    lo, hi = rng
    return lo + int(round(max(0, min(255, int(val))) * (hi - lo) / 255.0))


def clamp_to_range(val, rng):
    """Valeur DMX brute bornee a la plage `rng` (sans mise a l'echelle)."""
    v = max(0, min(255, int(val)))
    if rng is None:
        return v
    return max(rng[0], min(rng[1], v))


def scale16_to_range(val16, rng):
    """Couple 16 bits (Pan/Tilt + fin) mis a l'echelle dans la plage du canal
    principal : min → min*256, max → max*256+255."""
    v = max(0, min(65535, int(val16)))
    if rng is None:
        return v
    lo16, hi16 = rng[0] << 8, (rng[1] << 8) | 0xFF
    return lo16 + int(round(v * (hi16 - lo16) / 65535.0))


# ── Panneau laser (menu du plan de feu) ──────────────────────────────────────
# Un laser n'a pas de roue de gobos : son canal `Gobo1` choisit un DESSIN parmi
# N, chacun occupant une bande egale de 0-255. Le menu le pilote donc en
# « Motif 12 / 51 » plutot qu'en curseur brut.

def laser_pattern_count(labels, profile):
    """Nombre de motifs du laser, lu dans le nom du canal `Gobo1`.

    Convention des fixtures integrees : « Choix du motif (51) ». Rend None si
    le nom ne le dit pas - le menu retombe alors sur des pas de DMX bruts.
    """
    import re
    if not labels or not profile or "Gobo1" not in profile:
        return None
    i = list(profile).index("Gobo1")
    if i >= len(labels) or not labels[i]:
        return None
    m = re.search(r"\((\d+)\)", str(labels[i]))
    n = int(m.group(1)) if m else 0
    return n if 2 <= n <= 256 else None


def laser_pattern_index(dmx, n):
    """Motif (0..n-1) atteint pour une valeur DMX : bandes egales de 0-255."""
    return min(n - 1, max(0, int(dmx)) * n // 256)


def laser_pattern_dmx(i, n):
    """Valeur DMX au MILIEU de la bande du motif i - loin des deux bords, la
    ou un arrondi constructeur ne fait pas tomber sur le voisin."""
    return min(255, int((int(i) % n + 0.5) * 256 / n))


def short_channel_label(label):
    """Nom de canal sans ses precisions entre parentheses, pour une etiquette
    de menu : « Position X (0-127 ; 128+ = auto) » → « Position X »."""
    import re
    return re.sub(r"\s*\([^)]*\)", "", str(label or "")).strip()


def pan_tilt_angles(proj, pan_dmx, tilt_dmx):
    """(pan, tilt) en RADIANS depuis le milieu de course, pour cette lyre.

    32768 = milieu de course = 0 rad. C'est le point neutre d'une lyre : 0 et
    65535 sont ses deux butées, pas un « éteint ».

    Source UNIQUE du passage DMX → angle. La 3D (corps ET faisceau) doit s'en
    servir : ce sont deux calculs séparés dans `plan_3d_web.html`, et les
    laisser diverger fait pointer le faisceau à côté de la lentille.
    """
    pan_deg, tilt_deg = pan_tilt_ranges(proj)
    return ((pan_dmx  - 32768) / 32768.0 * math.radians(pan_deg  / 2.0),
            (tilt_dmx - 32768) / 32768.0 * math.radians(tilt_deg / 2.0))


def pantilt_offset(proj, axe):
    """Décalage (DMX 16 bits, signé) du centre de la lyre sur l'axe 'pan' ou 'tilt'.

    « 🎯 Définir le centre » (Patch DMX, clic sur le canal Pan/Tilt). Tout
    MyStrow raisonne dans un repère où 32768 = la lyre au centre : face au
    public en Pan, dans l'axe du socle en Tilt. Une lyre tournée sur son
    accroche (BoomTone accrochées écrans vers le public : centre à 90° sur la
    droite, client Alan, 27/11/2026) a son vrai centre ailleurs. Le décalage
    est ajouté EN SORTIE (`artnet_dmx`), donc pointeur, presets, 3D, effets
    et LIVE suivent sans rien savoir de lui.

    Tolère l'attribut absent (patch antérieur), None et les valeurs hors bornes.
    """
    try:
        off = int(getattr(proj, f'{axe}_offset', 0) or 0)
    except (TypeError, ValueError):
        return 0
    return off if -65535 <= off <= 65535 else 0


def pantilt_out(proj, pan, tilt):
    """Repère de l'application → valeurs avant swap/inversion (décalage appliqué)."""
    return (max(0, min(65535, int(pan)  + pantilt_offset(proj, 'pan'))),
            max(0, min(65535, int(tilt) + pantilt_offset(proj, 'tilt'))))


def pan_angular_ratio(proj):
    """Facteur d'amplitude PAN d'un effet, pour que le cercle soit rond.

    À amplitude DMX égale, le pan couvre `pan_range / tilt_range` fois plus
    d'angle que le tilt : un « cercle » se projetterait en « 8 » aplati. On
    réduit donc l'amplitude pan d'autant.

    Vaut 0,5 sur une 540°/270° - exactement l'ancienne constante en dur
    `PAN_ANGULAR_RATIO`, d'où une sortie DMX inchangée pour les lyres qui
    gardent les valeurs par défaut.
    """
    pan_deg, tilt_deg = pan_tilt_ranges(proj)
    return tilt_deg / pan_deg if pan_deg else 0.5


def pt_shape_pan_ratio(proj, tilt_forme):
    """Facteur PAN d'une trajectoire de couche « Pan/Tilt ».

    `pan_angular_ratio` sert à garder un cercle rond. Une forme qui ne
    bouge QUE le pan (Balancier : tilt None/« Fixe ») n'a rien à arrondir :
    la réduire de moitié donnait un balayage minuscule (retour utilisateur
    19/11/2026, « le balancier ne fait que des minuscules mouvements »).
    Parité obligatoire : moteur, aperçu de l'éditeur, tablette (engine.js).
    """
    if not tilt_forme or tilt_forme == "Fixe":
        return 1.0
    return pan_angular_ratio(proj)


# ─── Répartition des effets entre fixtures ────────────────────────────────────
# Partagé par le moteur (main_window) et l'éditeur d'effets : une seule source
# de vérité, sinon les deux divergeraient et l'aperçu mentirait sur le rendu.

SPREAD_MODES = [
    ("lineaire",    "Linéaire",         "1, 2, 3, 4… - chenillard classique"),
    ("miroir",      "Miroir (centre)",  "Part du centre vers les extrémités"),
    ("miroir_in",   "Miroir (bords)",   "1&8, puis 2&7, puis 3&6 - paires symétriques"),
    ("pair_impair", "Pair / impair",    "Une fixture sur deux, en alternance"),
    ("aleatoire",   "Aléatoire",        "Ordre dispersé, mais reproductible"),
]


def spread_rank(i, n, mode="lineaire"):
    """
    Rang normalisé (0..1) d'une fixture pour la répartition d'un effet.

    C'est ce rang que le « Décalage » transforme en déphasage. En linéaire il
    suit l'ordre de patch (1, 2, 3…), d'où le chenillard classique. Les autres
    modes rendent le même rang à plusieurs fixtures, qui s'allument alors
    ensemble - « miroir (bords) » donne 1&8, puis 2&7, puis 3&6.

    Vaut pour des projecteurs classiques comme pour les pixels d'une barre :
    un pixel est une fixture parmi les autres.
    """
    n = max(1, int(n))
    if n == 1:
        return 0.0
    # Distance au centre, 0 au milieu → 1 aux extrémités.
    # Rang le plus BAS = fixture qui passe en premier.
    dist = abs(i - (n - 1) / 2.0) / ((n - 1) / 2.0)
    if mode == "miroir":
        return dist            # centre d'abord, puis vers les bords
    if mode == "miroir_in":
        return 1.0 - dist      # bords d'abord : 1&8, puis 2&7, puis 3&6
    if mode == "pair_impair":
        return 0.0 if i % 2 == 0 else 0.5
    if mode == "aleatoire":
        # Déterministe : un show rejoué doit donner exactement la même figure.
        # Mélange type Knuth : un simple i*K % M reste monotone sur de petits
        # index et ne disperserait rien du tout.
        h = (i + 1) * 2654435761 % 4294967296
        h ^= h >> 13
        h = (h * 1274126177) % 4294967296
        h ^= h >> 16
        return (h % 10000) / 10000.0
    return i / n


# ── Minutage d'un preset position (pad POS, clip Position de REC Lumière) ────
# Réglé au clic droit du pad POS, stocké DANS le preset :
#   "move"         durée du trajet de chaque lyre (s)
#   "spread"       décalage entre deux départs (s)
#   "spread_order" fwd | rev | out | in
# Sans "move", chaque usage garde sa durée historique (0,5 s au pad, 1,5 s en
# REC Lumière) : un show existant ne change pas tant qu'on ne règle rien.
POSITION_SPREAD_ORDERS = ("fwd", "rev", "out", "in")


def position_spread_ranks(n, order):
    """Rang de départ de chaque lyre (0 = part la première).

    fwd : ordre du patch · rev : inverse · out : du centre vers les côtés ·
    in : des côtés vers le centre (les lyres symétriques partent ensemble).
    """
    if n <= 0:
        return []
    if order == "rev":
        return [n - 1 - i for i in range(n)]
    if order in ("out", "in"):
        mid = (n - 1) / 2.0
        dist = [int(abs(i - mid)) for i in range(n)]
        if order == "in":
            top = max(dist)
            return [top - d for d in dist]
        return dist
    return list(range(n))


def position_preset_timing(preset, default_move):
    """(trajet s, décalage s, ordre) d'un preset, avec repli sur `default_move`."""
    p = preset or {}

    def _f(v, d):
        try:
            return d if v is None else max(0.0, float(v))
        except (TypeError, ValueError):
            return d
    order = p.get("spread_order", "fwd")
    if order not in POSITION_SPREAD_ORDERS:
        order = "fwd"
    return _f(p.get("move"), default_move), _f(p.get("spread"), 0.0), order


def position_wave_fraction(elapsed, rank, move, spread):
    """Avancement 0..1 (lissé) d'une lyre de rang `rank`, `elapsed` s après le départ."""
    t = elapsed - rank * spread
    if t <= 0:
        return 0.0
    if move <= 0:
        return 1.0
    a = min(1.0, t / move)
    return a * a * (3.0 - 2.0 * a)


def position_preset_values(preset, lyres):
    """{id(lyre): (pan, tilt)} d'un preset de position, apparié aux lyres présentes.

    Appariement en trois passes - adresse DMX (clé la plus sûre : unique par
    fixture et insensible aux renommages), puis nom, puis rang dans la liste.
    Trois passes et non un test à trois branches par lyre : sinon une lyre
    appariée par nom pouvait manger l'entrée qu'une lyre suivante réclamait par
    son adresse.

    Une entrée déjà attribuée est **consommée** : deux lyres ne peuvent pas
    hériter du même état. Sans ça, deux lyres homonymes dont la seconde a été
    repatchée recevaient toutes les deux la position de la première (elle
    n'avait pas consommé son entrée en s'appariant par adresse), et deux lyres
    à la même adresse tombaient toutes les deux sur la dernière entrée.

    Une lyre sans correspondance est absente du résultat : à l'appelant de lui
    laisser la position qu'elle a déjà - et de prévenir l'utilisateur, car un
    preset enregistré quand le rig comptait moins de lyres laisse sinon les
    nouvelles immobiles, sans le moindre message.

    Source unique pour le rappel manuel d'une position ET pour le centre d'un
    effet Pan/Tilt : un cercle doit tourner autour du point où le rappel aurait
    posé la lyre, pas ailleurs.
    """
    out = {}
    etats = (preset or {}).get("projectors", []) or []

    par_addr, par_nom = {}, {}
    for j, s in enumerate(etats):
        addr = str(s.get("start_address") or "")
        if addr:
            par_addr.setdefault(addr, []).append(j)
        nom = s.get("name")
        if nom:
            par_nom.setdefault(nom, []).append(j)

    pris = set()          # index des entrées déjà attribuées
    apparie = {}          # index de lyre -> index d'entrée

    def _libre(indices):
        for j in indices:
            if j not in pris:
                return j
        return None

    # Passe 1 : adresse DMX
    for i, p in enumerate(lyres):
        addr = str(getattr(p, 'start_address', '') or '')
        j = _libre(par_addr.get(addr, [])) if addr else None
        if j is not None:
            apparie[i] = j
            pris.add(j)

    # Passe 2 : nom
    for i, p in enumerate(lyres):
        if i in apparie:
            continue
        nom = getattr(p, 'name', '')
        j = _libre(par_nom.get(nom, [])) if nom else None
        if j is not None:
            apparie[i] = j
            pris.add(j)

    # Passe 3 : rang dans la liste
    for i, p in enumerate(lyres):
        if i in apparie or i >= len(etats) or i in pris:
            continue
        apparie[i] = i
        pris.add(i)

    for i, p in enumerate(lyres):
        j = apparie.get(i)
        if j is None:
            continue
        etat = etats[j]
        out[id(p)] = (int(etat.get("pan", 32768)),
                      int(etat.get("tilt", 32768)))
    return out


def find_position_preset(presets, idx, name=""):
    """Retrouve un preset de position par index, en se rattrapant sur le nom.

    Les couches d'effet stockent l'index (convention des clips de position),
    mais un preset renommé, inséré ou supprimé décalerait la liste : le nom
    sert alors de filet. Rend None si rien ne correspond.
    """
    presets = presets or []
    if idx is not None and 0 <= int(idx) < len(presets):
        trouve = presets[int(idx)]
        if not name or trouve.get("name") == name:
            return trouve
    if name:
        return next((p for p in presets if p.get("name") == name), None)
    return None


def chase_slot(pos_cycles, n, direction=1):
    """Rang allumé à un instant donné d'un chenillard exclusif (forme « Un par un »).

    `pos_cycles` = position exprimée en NOMBRE DE CYCLES (`freq*t` + départ) :
    un cycle entier fait défiler la cible une fois de bout en bout. La fonction
    ne rend qu'UN seul rang - c'est là toute l'exclusivité : les autres fixtures
    sont éteintes, sans dépendre du DÉCALAGE ni de la largeur d'une forme d'onde.

    Les formes classiques ne peuvent pas donner ça : « Flash » est allumé la
    moitié du cycle, donc la moitié du rig est toujours allumée, quel que soit
    le décalage.

    Sens : 1 = 1,2,3… · -1 = 1, puis n, n-1… · 0 = aller-retour sans redoubler
    les extrémités (1,2,3,4,5,4,3,2).
    """
    n = max(1, int(n))
    if n == 1:
        return 0
    # `// 1` plutôt qu'int() : il faut un plancher, y compris sur un départ
    # négatif - int() tronquerait vers zéro et ferait bégayer le rang 0.
    p = int((float(pos_cycles) * n) // 1)
    if direction == 0:
        m = 2 * n - 2
        q = p % m
        return q if q < n else m - q
    if direction == -1:
        return (-p) % n
    return p % n


def block_index(i, n, block):
    """Replie l'index d'une fixture sur des paquets de `block` fixtures.

    C'est la colonne GROUPER de l'éditeur d'effets : au lieu d'une phase par
    fixture, une phase par PAQUET. Avec 25 projecteurs et block=5, les 5
    premiers partagent l'index 0, les 5 suivants l'index 1… soit 5 phases -
    la rangée entière s'allume d'un coup et c'est la rangée qui défile.

    Retourne (index de paquet, nombre de paquets), à passer tels quels à
    `spread_rank`. block ≤ 1 rend l'index inchangé : les effets existants,
    enregistrés sans cette clé, gardent exactement leur figure.

    Le dernier paquet peut être incomplet (25 fixtures par 4 → 6 paquets dont
    un de 1) : c'est voulu, plutôt que de refuser les tailles non divisibles.
    """
    n = max(1, int(n))
    b = max(1, int(block or 1))
    if b <= 1:
        return int(i), n
    return int(i) // b, max(1, (n + b - 1) // b)


FX_FADER_KNEE = 80        # position du fader FX au-delà de laquelle on accélère
FX_FADER_MAX_MULT = 2.5   # multiplicateur au sommet du fader


def fx_fader_mult(value):
    """Multiplicateur de vitesse des effets à couches depuis le fader FX (0-100).

    Le fader ne faisait que RALENTIR : à fond il valait ×1, et un effet de la
    bibliothèque ne pouvait jamais aller plus vite que sa vitesse d'origine
    (« même à fond l'effet reste lent », FuraxX, 15/11/2026).

    Jusqu'au coude (80, la valeur par défaut) rien ne change : ×(valeur/100).
    Au-delà, la courbe monte linéairement de ×0,8 à ×2,5. Un show réglé sur la
    valeur par défaut garde exactement sa vitesse.

    ⚠️ Même courbe côté tablette : `fxFaderMult` dans mobile/src/engine.js.
    """
    v = max(0.0, min(100.0, float(value or 0.0)))
    if v <= FX_FADER_KNEE:
        return max(0.01, v / 100.0)
    lo = FX_FADER_KNEE / 100.0
    return lo + (v - FX_FADER_KNEE) / (100.0 - FX_FADER_KNEE) * (FX_FADER_MAX_MULT - lo)


def quick_fx_fader_mult(value):
    """Multiplicateur du fader FX (fader 9) pour les effets RAPIDES du plan de feu.

    Ils ignoraient le fader : un DJ qui lançait un cercle depuis le plan 2D et
    poussait le fader 9 pour suivre la musique ne voyait rien changer
    (FuraxX / Djch28, 21/11/2026). Même courbe que `fx_fader_mult`, ramenée à
    ×1 à la position par défaut (80) pour que rien ne change sans toucher au
    fader : ×3,1 au sommet, plus lent en dessous. Plancher ×0,1 (le minimum du
    curseur VITESSE du plan 2D) : un fader oublié en bas ne fige pas tout.

    ⚠️ `MainWindow._quick_move_layers` en dépend : un mouvement enregistré sur
    un pad doit tourner à la même vitesse que l'effet rapide.
    """
    return max(0.1, fx_fader_mult(value) / fx_fader_mult(FX_FADER_KNEE))


def layer_follows_master(layer):
    """La couche suit-elle la vitesse générale (fader FX, BPM, tap tempo) ?

    Case « GÉN » de l'éditeur d'effets, cochée par défaut : tous les effets
    enregistrés sans cette clé gardent exactement leur comportement.
    Décochée, la couche « vit sa vie » : elle tourne à sa seule VIT, quelle que
    soit la vitesse générale. Usage typique : accélérer un mouvement de lyres
    au fader FX sans toucher à la cadence du changement de gobo.
    """
    if isinstance(layer, dict):
        v = layer.get("follow_master", True)
    else:
        v = getattr(layer, "follow_master", True)
    return v is None or bool(v)


# Multiplicateur appliqué à l'horloge LIBRE (couches décochées) : celui du fader
# FX à sa position par défaut. Une couche décochée tourne donc exactement comme
# avant tant que personne ne touche au fader - décocher ne change rien à l'œil,
# c'est seulement bouger la vitesse générale qui ne l'atteint plus.
FREE_CLOCK_MULT = FX_FADER_KNEE / 100.0


def layer_time(layer, t, t_free=None):
    """Instant de PHASE à utiliser pour une couche.

    `t` = horloge déformée par la vitesse générale, `t_free` = horloge libre
    (temps réel × FREE_CLOCK_MULT). Sans `t_free` (appelant qui ne connaît pas
    encore l'horloge libre), on retombe sur `t`.
    """
    if t_free is None or layer_follows_master(layer):
        return t
    return t_free


def layer_frequency(speed, mult=1.0, fader_mult=1.0):
    """Cycles par seconde d'une couche d'effet, depuis sa VITESSE 0-100.

    La formule `0.05 + speed/100 * 7` portait un plancher de 0.05 Hz qui ne
    disparaissait JAMAIS : vitesse 0 laissait tourner l'effet à un cycle toutes
    les 20 secondes. Le curseur descend bien à 0 (cf. _NUM_FIELDS), et un
    utilisateur qui pose 0 attend un arrêt, pas un rampement invisible qu'on
    finit par prendre pour une dérive de l'application.

    Vitesse 0 rend donc 0.0 : la couche est FIGÉE. Elle n'est pas éteinte pour
    autant - la forme reste évaluée à sa position de départ, décalage et
    RÉPARTITION compris, ce qui donne une pose statique étalée sur les
    fixtures. C'est la seule lecture cohérente de « vitesse nulle ».

    `mult` est le multiplicateur de vitesse d'un axe (trajectoires Pan/Tilt),
    appliqué à la VITESSE, donc avant le plancher - comme dans le code d'origine.
    `fader_mult` est le fader FX général, appliqué à la fréquence finale : à 0
    il gelait déjà tout, ce comportement est conservé.

    ⚠️ Point UNIQUE : sept endroits recopiaient cette formule (l'aperçu de
    l'éditeur, sa vignette de courbe, les deux axes d'une trajectoire, et les
    trois équivalents du moteur de restitution). Toute divergence entre eux
    rejoue « l'aperçu ne ressemble pas au show ». Passer par ici.
    """
    s = max(0.0, float(speed or 0.0)) * float(mult if mult is not None else 1.0)
    if s <= 0.0:
        return 0.0
    return (0.05 + s / 100.0 * 7.0) * float(fader_mult if fader_mult is not None else 1.0)


def effect_cycle_seconds(layers, n_fixtures=1):
    """Durée d'UN passage complet d'un effet à couches, en temps de PHASE.

    Sert au mode « Une fois » : l'effet s'arrête quand sa couche la plus lente
    a fait un tour entier. Temps de phase (l'horloge déformée par le fader FX,
    cf. `MainWindow._effect_clock`) et non secondes réelles : à mi-vitesse
    l'effet dure deux fois plus longtemps mais fait bien un tour, pas un demi.

    Couches ignorées : Fixe/Off (rien ne bouge) et VITESSE 0 (figée, cf.
    `layer_frequency`). Une trajectoire Pan/Tilt tourne à la vitesse de sa
    couche ou plus vite (multiplicateurs >= 1 de PAN_TILT_SHAPES) : son tour
    complet est celui de la couche, quelle que soit sa forme. Un « Un par un »
    en aller-retour doit revenir à son départ : (2n-2)/n cycles, n = nombre de
    paquets (GROUPER).

    `layers` = dicts sérialisés (`EffectLayer.to_dict`). Rend 0.0 si rien
    n'est animé - l'appelant choisit alors son repli.
    """
    longest = 0.0
    n = max(1, int(n_fixtures or 1))
    for ld in layers or []:
        if not isinstance(ld, dict):
            continue
        forme = ld.get("forme")
        if forme in ("Fixe", "Off") and ld.get("attribute") != "Pan/Tilt":
            continue
        freq = layer_frequency(ld.get("speed", 50))
        if freq <= 0.0:
            continue
        cycles = 1.0
        if forme == "Un par un" and ld.get("direction", 1) == 0:
            paquets = -(-n // max(1, int(ld.get("block", 1) or 1)))
            if paquets > 1:
                cycles = (2 * paquets - 2) / paquets
        longest = max(longest, cycles / freq)
    return longest


# ─── Couche « Canal » : n'importe quel canal du patch ─────────────────────────
# Les couches historiques (Dimmer, R/V/B, Pan/Tilt…) pilotent des NOTIONS que le
# moteur traduit ensuite en canaux. Une couche « Canal » vise directement un
# canal du profil : le prisme d'une lyre, la rotation Z d'un laser, le débit
# d'une machine à étincelles. Sa valeur 0-255 part dans `proj.effect_channels`
# ({n° de canal, 1 = premier : valeur}), que la sortie DMX lit AVANT tout le
# reste le temps de l'effet - le mute excepté.
#
# Deux façons de désigner le canal :
#  · par TYPE (`channel_type`) : tous les appareils qui ont ce type, sur tous
#    les canaux de ce type (ils sont gangés partout ailleurs, pareil ici) ;
#  · par NUMÉRO (`channel_num` + `channel_sig`) : un canal précis d'UN modèle,
#    reconnu à la signature de son profil. Seule façon d'atteindre les canaux
#    « Unused » d'un laser, ou le 3e de quatre canaux « Prism ».

def profile_signature(profile):
    """Empreinte courte et stable d'un profil DMX (liste de types de canaux)."""
    import zlib
    txt = "|".join(str(c) for c in (profile or []))
    return f"{zlib.crc32(txt.encode('utf-8')) & 0xFFFFFFFF:08x}"


def _layer_get(layer, key, default=None):
    """Lecture d'un réglage de couche, qu'elle soit un dict (moteur) ou un
    objet EffectLayer (éditeur)."""
    if isinstance(layer, dict):
        return layer.get(key, default)
    return getattr(layer, key, default)


def channel_layer_key(layer):
    """Identité du canal visé par une couche : "T:<type>", "N:<sig>:<n°>" ou ""."""
    num = _layer_get(layer, 'channel_num')
    if num:
        try:
            return f"N:{_layer_get(layer, 'channel_sig', '') or ''}:{int(num)}"
        except (TypeError, ValueError):
            return ""
    ch_type = _layer_get(layer, 'channel_type', '') or ''
    return f"T:{ch_type}" if ch_type else ""


def channel_layer_indices(layer, proj):
    """Index (0 = premier canal) visés par une couche « Canal » sur un appareil.

    Vide si l'appareil n'a pas ce canal. ⚠️ Les machines à effet ne sont
    atteintes que par leur canal de SORTIE (Spark, Flame, Smoke) ou par un
    canal désigné par numéro sur leur propre modèle : une couche « Speed »
    réglée pour des lyres ne doit pas toucher la durée d'une machine à
    étincelles, et une couche « Dim » ne doit jamais rien déclencher.
    """
    profile = getattr(proj, 'dmx_profile', None) or []
    if not profile:
        return []
    num = _layer_get(layer, 'channel_num')
    if num:
        try:
            num = int(num)
        except (TypeError, ValueError):
            return []
        sig = _layer_get(layer, 'channel_sig', '') or ''
        if 1 <= num <= len(profile) and sig == profile_signature(profile):
            return [num - 1]
        return []
    ch_type = _layer_get(layer, 'channel_type', '') or ''
    if not ch_type or ch_type == "Unused":
        return []
    if fixture_is_fx_machine(proj) and ch_type not in FX_MACHINE_OUTPUT_CHANNELS:
        return []
    return [i for i, c in enumerate(profile) if c == ch_type]


def _channel_wave(forme, x):
    """Formes d'onde des couches - mêmes courbes que le moteur du show."""
    import math as _math
    if forme == "Sinus":
        return (_math.sin(2 * _math.pi * x) + 1) / 2
    if forme == "Flash":
        return 1.0 if x < 0.5 else 0.0
    if forme == "Triangle":
        return 1.0 - abs(2 * x - 1)
    if forme == "Montée":
        return x
    if forme == "Descente":
        return 1.0 - x
    if forme == "Fixe":
        return 1.0
    return 0.0


_CHANNEL_TARGET_GROUPS = {"A": "face", "B": "lat", "C": "contre",
                          "D": "douche1", "E": "douche2", "F": "douche3",
                          "G": "groupe_g", "H": "groupe_h"}


def channel_layer_outputs(layers, projectors, t, allowed_groups=None, t_free=None):
    """Valeurs des couches « Canal » à l'instant de phase `t`.

    Retourne {id(proj): {n° de canal (1 = premier): 0-255}}.

    ⚠️ Point UNIQUE : le moteur du show (`MainWindow._update_effect_from_layers`)
    et l'aperçu de l'éditeur appellent tous deux cette fonction - l'aperçu ne
    peut donc pas diverger du show sur ces couches.

    Mêmes réglages que les autres couches : cible (Tous, Pair/Impair, groupe,
    Sélection), VITESSE, DÉCALAGE et RÉPARTITION, GROUPER, FONDU, MIN/MAX/AMP.
    Une différence voulue : le rang d'étalement se compte parmi les appareils
    qui ONT le canal. Un chenillard de prisme court de lyre en lyre, sans temps
    mort sur les PAR du même groupe.
    Plusieurs couches sur un même canal : la plus haute l'emporte (HTP).
    `allowed_groups` = groupes du clip en restitution ; une couche « Sélection »
    les ignore, comme dans le moteur.
    """
    out = {}
    t_glob = t
    layers = [l for l in (layers or []) if _layer_get(l, 'attribute') == "Canal"]
    if not layers or not projectors:
        return out
    key_by_id = {id(p): k for p, k in zip(projectors, projector_selection_keys(projectors))}
    allowed = set(allowed_groups or ())

    for layer in layers:
        preset = _layer_get(layer, 'target_preset', 'Tous') or 'Tous'
        groups = [_CHANNEL_TARGET_GROUPS.get(g, g)
                  for g in (_layer_get(layer, 'target_groups', []) or [])]
        ranks = layer_selection_ranks(layer) if preset == "Selection" else None

        cibles = []
        for p in projectors:
            idx = channel_layer_indices(layer, p)
            if not idx:
                continue
            grp = getattr(p, 'group', '')
            if ranks is not None:
                if key_by_id.get(id(p)) not in ranks:
                    continue
            else:
                if allowed and grp not in allowed:
                    continue
                if preset in _CHANNEL_TARGET_GROUPS and grp != _CHANNEL_TARGET_GROUPS[preset]:
                    continue
            if groups and grp not in groups:
                continue
            cibles.append((p, idx))
        if preset in ("Pair", "Impair"):
            garde = 0 if preset == "Pair" else 1
            cibles = [c for j, c in enumerate(cibles) if j % 2 == garde]
        if ranks is not None:
            cibles.sort(key=lambda c: ranks[key_by_id[id(c[0])]])
        n = len(cibles)
        if n == 0:
            continue

        t         = layer_time(layer, t_glob, t_free)   # case GÉN
        freq      = layer_frequency(_layer_get(layer, 'speed', 50))
        size      = float(_layer_get(layer, 'size', 100) or 0)
        spread    = float(_layer_get(layer, 'spread', 0) or 0)
        phase     = float(_layer_get(layer, 'phase', 0) or 0) / 100.0
        fade      = float(_layer_get(layer, 'fade', 0) or 0) / 100.0
        direction = _layer_get(layer, 'direction', 1)
        forme     = _layer_get(layer, 'forme', 'Sinus') or 'Sinus'
        block     = _layer_get(layer, 'block', 1)
        mode      = _layer_get(layer, 'spread_mode', 'lineaire') or 'lineaire'
        group_amp = _layer_get(layer, 'group_amp', None) or {}
        sp        = spread / 180.0   # même échelle que le moteur

        for j, (p, idx) in enumerate(cibles):
            i_rk, n_rk = block_index(j, n, block)
            rk = spread_rank(i_rk, n_rk, mode)
            if direction == 0:
                x = (abs(2 * ((freq * t) % 1.0) - 1) + rk * sp + phase) % 1.0
            elif direction == -1:
                x = (freq * t - rk * sp + phase) % 1.0
            else:
                x = (freq * t + rk * sp + phase) % 1.0
            if forme == "Un par un":
                raw = 1.0 if chase_slot(freq * t + phase, n_rk, direction) == i_rk else 0.0
            elif forme in ("Audio", "Aléatoire"):
                raw = random_wave(freq, t, i_rk)
            else:
                raw = _channel_wave(forme, x)
            if fade > 0 and forme != "Un par un":
                raw = raw * (1 - fade) + _channel_wave("Sinus", x) * fade
            grp = getattr(p, 'group', '')
            if grp in group_amp:
                min_v, max_v = group_amp[grp][0] / 100.0, group_amp[grp][1] / 100.0
            else:
                min_v = float(_layer_get(layer, 'min_val', 0) or 0) / 100.0
                max_v = float(_layer_get(layer, 'max_val', 100) or 0) / 100.0
            scaled = (min_v + raw * (max_v - min_v)) * size / 100.0
            val = int(round(max(0.0, min(1.0, scaled)) * 255))
            d = out.setdefault(id(p), {})
            for k in idx:
                if val > d.get(k + 1, -1):
                    d[k + 1] = val
    return out


GRADIENT_ATTR = "Dégradé"


def gradient_layer_spec(layer):
    """Réglages du dégradé d'une couche « Dégradé ».

    Une couche créée par le panneau Pixel map du plan 2D porte un dict `grad`
    complet (plusieurs couleurs, forme, angle, vitesse en tours/s). Une couche
    ajoutée à la main dans l'éditeur d'effets n'a que ses colonnes : on prend
    alors COULEUR 1 → COULEUR 2, de gauche à droite, à la VITESSE de la couche.
    """
    from pixel_map import GradientSpec
    g = _layer_get(layer, 'grad', None)
    if isinstance(g, dict) and g:
        spec = GradientSpec.from_dict(g)
        # La colonne VITESSE de la couche était IGNORÉE dès qu'un `grad`
        # existait : la pousser à fond dans l'éditeur ne changeait rien, et
        # l'effet plafonnait à grad.speed × 2,5 (fader FX) - 0,4 → 1 tour/s,
        # dix fois moins qu'un effet classique (« Enrouge&noir », 18/11/26).
        # Elle sert désormais de MULTIPLICATEUR : 50 (défaut, tous les effets
        # déjà enregistrés) = ×1, 100 = ×4, 0 = figé.
        try:
            v = max(0.0, min(100.0, float(_layer_get(layer, 'speed', 50))))
        except (TypeError, ValueError):
            v = 50.0
        spec.speed = float(spec.speed or 0.0) * (v / 50.0) ** 2
        return spec
    return GradientSpec(
        stops=[_layer_get(layer, 'color1', '#ff0000') or '#ff0000',
               _layer_get(layer, 'color2', '#0000ff') or '#0000ff'],
        shape="linear", angle=0.0,
        speed=layer_frequency(_layer_get(layer, 'speed', 50)))


def gradient_layer_outputs(layers, projectors, all_projectors, t, t_free=None):
    """Couleurs des couches « Dégradé » (pixel map) à l'instant de phase `t`.

    Retourne {id(couche): {id(proj): (r, g, b) en 0-1}}.

    Chaque fixture prend la couleur du dégradé à SA POSITION sur le plan 2D
    (`canvas_x`/`canvas_y`), ramenée à l'étendue des fixtures visées par la
    couche - pas à son rang dans le patch. C'est ce qui en fait un « LED
    mapper » et pas un chenillard.

    ⚠️ Point UNIQUE : le moteur du show (`MainWindow._update_effect_from_layers`)
    et l'aperçu de l'éditeur appellent tous deux cette fonction - parité
    aperçu/show garantie, comme `channel_layer_outputs`.

    `projectors`     = fixtures candidates (déjà filtrées par le moteur : sans
                       machines, groupes du clip) - leur ORDRE sert à Pair/Impair.
    `all_projectors` = le patch complet, pour les clés de la cible « Sélection ».
    """
    from pixel_map import spec_positions, output_for, is_wheel_fixture
    out = {}
    layers = [l for l in (layers or []) if _layer_get(l, 'attribute') == GRADIENT_ATTR]
    if not layers or not projectors:
        return out
    key_by_id = {id(p): k for p, k in
                 zip(all_projectors, projector_selection_keys(all_projectors))}
    for layer in layers:
        preset = _layer_get(layer, 'target_preset', 'Tous') or 'Tous'
        groups = [_CHANNEL_TARGET_GROUPS.get(g, g)
                  for g in (_layer_get(layer, 'target_groups', []) or [])]
        ranks = layer_selection_ranks(layer) if preset == "Selection" else None
        cibles = []
        for i, p in enumerate(projectors):
            if getattr(p, 'matrix_role', None) == 'master':
                continue
            grp = getattr(p, 'group', '')
            if ranks is not None:
                if key_by_id.get(id(p)) not in ranks:
                    continue
            elif preset == "Pair" and i % 2 != 0:
                continue
            elif preset == "Impair" and i % 2 != 1:
                continue
            elif preset in _CHANNEL_TARGET_GROUPS and grp != _CHANNEL_TARGET_GROUPS[preset]:
                continue
            if groups and grp not in groups:
                continue
            cibles.append(p)
        if not cibles:
            continue
        spec = gradient_layer_spec(layer)
        pos = spec_positions(
            [(getattr(p, 'canvas_x', None), getattr(p, 'canvas_y', None)) for p in cibles],
            spec)
        amp = max(0.0, float(_layer_get(layer, 'size', 100) or 0)) / 100.0
        turns = float(spec.speed or 0.0) * float(layer_time(layer, t, t_free))  # case GÉN
        d = out.setdefault(id(layer), {})
        for p, s in zip(cibles, pos):
            val = output_for(spec, s, turns, is_wheel_fixture(p))
            d[id(p)] = (val[0] / 255.0 * amp, val[1] / 255.0 * amp,
                        val[2] / 255.0 * amp)
    return out


def effect_channel_value(proj, ch_type, default=0):
    """Valeur posée par une couche « Canal » sur le premier canal `ch_type`,
    sinon `default`. Sert aux affichages (3D) qui lisent l'état par type."""
    fx = getattr(proj, 'effect_channels', None)
    if fx:
        for i, c in enumerate(getattr(proj, 'dmx_profile', None) or []):
            if c == ch_type and (i + 1) in fx:
                return fx[i + 1]
    return default


def strobe_speed_from_dmx(v):
    """Valeur DMX d'un canal Strobe -> vitesse 0-100 (inverse d'artnet_dmx,
    qui étale 0-100 % sur 16-250 ; en dessous de 16, strobe éteint)."""
    if v < 16:
        return 0
    return min(100, round((v - 16) / (250 - 16) * 100))


def displayed_strobe_speed(proj):
    """Vitesse de strobe à AFFICHER (plans 2D et 3D).

    Une couche « Canal » visant le type Strobe écrit la valeur brute dans
    `effect_channels`, sans toucher `strobe_speed` : le rig strobait, les
    plans restaient fixes. Cette valeur passe devant `strobe_speed` sur le
    fil - même ordre ici."""
    v = effect_channel_value(proj, "Strobe", None)
    if v is not None:
        return strobe_speed_from_dmx(v)
    return getattr(proj, 'strobe_speed', 0) or 0


def clear_effect_channels(projectors):
    """Vide la sortie des couches « Canal » sur tous les appareils.

    Fonction et non méthode : les moteurs l'appellent depuis des méthodes
    empruntées par des fenêtres factices (tests), qui n'ont que `projectors`.
    """
    for p in projectors or []:
        if getattr(p, 'effect_channels', None):
            p.effect_channels = {}


# Canaux dont une valeur déclenche une ACTION de l'appareil - reset, extinction
# de lampe, programme interne, blackout d'un laser dont le canal de mode sort de
# sa plage « DMX » - plutôt qu'un réglage visible. Proposés quand même à la
# couche « Canal » (c'est parfois le seul moyen d'animer un laser), mais signalés.
SENSITIVE_CHANNEL_TYPES = frozenset({
    "Mode", "Reset", "Preset1", "Preset2", "Preset3", "Preset4",
})


def patch_channel_choices(projectors):
    """Canaux proposés à une couche « Canal », construits depuis le patch.

    Liste de dicts {key, channel_type, channel_num, channel_sig, label, count,
    pyro} :
      · un choix par TYPE présent dans le patch (hors Unused), qui vise tous les
        appareils ayant ce type - sur une machine, seul son canal de sortie ;
      · un choix par NUMÉRO pour ce qu'un type ne suffit pas à désigner :
        « Unused » (un laser en aligne 18), type répété dans un même profil
        (quatre « Prism »), et les réglages d'une machine (durée, mode).
        Libellé = modèle · n° · nom constructeur.
    Types d'abord, puis canaux par modèle dans l'ordre du profil.
    """
    import re as _re
    par_type, par_num = {}, {}
    for p in projectors or []:
        prof = list(getattr(p, 'dmx_profile', None) or [])
        if not prof:
            continue
        labels = list(getattr(p, 'channel_labels', None) or [])
        if len(labels) != len(prof):
            labels = []
        sig = profile_signature(prof)
        machine = fixture_is_fx_machine(p)
        modele = (_re.sub(r"\s*\d+$", "", getattr(p, 'name', '') or '')
                  or getattr(p, 'fixture_type', '') or "?")
        for i, c in enumerate(prof):
            sortie = c in FX_MACHINE_OUTPUT_CHANNELS
            if c != "Unused" and (not machine or sortie):
                e = par_type.setdefault(c, {
                    "key": f"T:{c}", "channel_type": c, "channel_num": None,
                    "channel_sig": "", "label": channel_label(c),
                    "pyro": c in ("Spark", "Flame"),
                    "sensible": c in SENSITIVE_CHANNEL_TYPES, "_ids": set(),
                    "_tri": (0, channel_label(c).lower(), 0)})
                e["_ids"].add(id(p))
            if c == "Unused" or prof.count(c) > 1 or (machine and not sortie):
                nom = labels[i] if labels and labels[i] else channel_label(c)
                key = f"N:{sig}:{i + 1}"
                e = par_num.setdefault(key, {
                    "key": key, "channel_type": c, "channel_num": i + 1,
                    "channel_sig": sig, "label": f"{modele} · {i + 1} {nom}",
                    "pyro": False, "sensible": c in SENSITIVE_CHANNEL_TYPES, "_ids": set(),
                    "_tri": (1, modele.lower(), i + 1)})
                e["_ids"].add(id(p))
    choix = sorted(list(par_type.values()) + list(par_num.values()),
                   key=lambda e: e["_tri"])
    for e in choix:
        e["count"] = len(e.pop("_ids"))
        e.pop("_tri")
    return choix


def random_wave(freq, t, index):
    """Valeur 0-1 de la forme « Aléatoire », renouvelée une fois par cycle.

    « Aléatoire » était la seule forme dont la VITESSE ne servait à rien : les
    trois moteurs tiraient un nombre au hasard à une cadence codée en dur -
    à chaque frame DMX en live (25 Hz), 15 Hz dans l'aperçu, 12 Hz dans la
    vignette de courbe. VIT restait réglable dans le tableau mais n'agissait
    sur rien, VIT 0 ne figeait pas, et le show scintillait plus vite et plus
    dur que son propre aperçu.

    La graine est ici le NUMÉRO DE CYCLE (`int(freq*t)`) : la couche tire une
    nouvelle valeur une fois par cycle, exactement comme les autres formes
    parcourent leur courbe une fois par cycle. VIT reprend donc son sens
    habituel, et freq=0 (VIT 0, ou fader FX à 0) fige le motif au lieu de le
    laisser grésiller.

    `index` est le rang de la fixture (ou le pixel, dans la vignette) : les
    fixtures changent ensemble mais chacune vers sa propre valeur - c'est ce
    qui fait le scintillement plutôt qu'un flash commun.

    ⚠️ Point UNIQUE, au même titre que `layer_frequency` : le live, l'aperçu de
    l'éditeur et la vignette doivent tirer le MÊME nombre, sinon on rejoue
    « l'aperçu ne ressemble pas au show ».
    """
    return random.Random(int(float(freq) * float(t)) * 1000 + int(index)).random()


def effect_dim_base_color(proj, current):
    """Couleur que module un effet DIMMER SEUL sur cette fixture.

    Une couche Dimmer sans couche couleur ne fait qu'atténuer la couleur déjà
    posée sur le projecteur. Sur un spot dont la couleur vient de sa ROUE - un
    profil sans canal R/G/B - cette couleur RGB est une fiction : le faisceau
    sort blanc dès que le Dim s'ouvre, quelle que soit la valeur RGB gardée
    côté application.

    Or `base_color` est remis à NOIR par tous les chemins d'extinction
    (blackout, rappel de mémoire sans projecteur actif, reset de cue). Noir ×
    dimmer restait noir : la lyre s'affichait éteinte dans le plan de feu, la
    3D et l'aperçu de l'éditeur - alors que le canal Dim sortait bien et que le
    vrai projecteur pulsait. D'où le réflexe d'ajouter une couche RGB blanche
    qui ne servait qu'à réparer l'image.

    Rend donc la couleur de la ROUE quand la fixture en a une - jamais noire,
    une roue étant toujours posée sur un slot (position 0 = « Open », blanc) :
    le problème d'origine reste réglé, et la lyre garde à l'écran la couleur
    qu'elle sort VRAIMENT. Rendre du blanc en dur affichait une lyre blanche
    alors qu'elle était sur le rouge, en 3D comme dans l'aperçu de l'éditeur.

    Rend du BLANC pour les autres profils sans R/G/B (barre UV, gradateur…),
    et `current` inchangé partout ailleurs : un profil vide (fixture non
    patchée) compte comme « ailleurs », faute de quoi on repeindrait en blanc
    des projecteurs dont on ne sait rien.

    ⚠️ Point UNIQUE : le moteur de restitution et l'aperçu de l'éditeur ont
    chacun leur branche « Dimmer seul ». Les faire diverger ici, c'est rejouer
    « l'aperçu ne ressemble pas au show ». Passer par ici.
    """
    profile = getattr(proj, 'dmx_profile', None) or []
    if not profile or 'R' in profile or 'G' in profile or 'B' in profile:
        return current
    roue = color_wheel_display_color(proj)
    if roue is not None:
        return roue
    return QColor(255, 255, 255)


def cw_full_value(r, g, b):
    """Ramene une couleur a pleine valeur (composante max = 255).

    Une roue de couleurs ne porte qu'une TEINTE : l'intensite est portee par le
    dimmer/shutter, jamais par la position de la roue. Toute comparaison de
    couleur destinee a choisir un slot doit donc se faire a pleine valeur des
    deux cotes, sinon la distance RVB est dominee par la luminosite et le choix
    part sur le slot le plus SOMBRE des que la couleur baisse.
    """
    m = max(r, g, b)
    if m == 0:
        return (r, g, b)
    return (r * 255 // m, g * 255 // m, b * 255 // m)


def cw_slot_for_color(slots, color):
    """Slot de roue dont la TEINTE est la plus proche de `color`.

    Renvoie None si la couleur est noire : le noir n'a pas de teinte, il n'y a
    donc rien a choisir et la roue doit rester ou elle est. C'est ce cas qui
    faisait osciller une lyre a roue entre vert et blanc : les moteurs d'effets
    rappellent le mapping a chaque frame avec `proj.color`, noir une frame sur
    deux en Strobe/Flash, et le noir « ressemblait » au slot vert de la table
    generique (distance a #00cc44 plus courte qu'a #ffffff).

    Metrique unique de l'app : `MainWindow._update_color_wheel` (pads, memoires,
    timeline, tablette) et le selecteur de couleur du plan 2D passent tous ici.
    """
    if not slots:
        return None
    cr, cg, cb = color.red(), color.green(), color.blue()
    if max(cr, cg, cb) == 0:
        return None
    cr, cg, cb = cw_full_value(cr, cg, cb)

    def _dist(s):
        sc = QColor(s.get('color', '#ffffff'))
        sr, sg, sb = cw_full_value(sc.red(), sc.green(), sc.blue())
        return (sr - cr) ** 2 + (sg - cg) ** 2 + (sb - cb) ** 2

    return min(slots, key=_dist)


# Roue de couleurs generique, utilisee quand la fixture ne declare pas ses slots
# (c'est le cas de toutes les fixtures de builtin_fixtures.py : elles ont le
# canal ColorWheel dans leur profil, mais pas de table de slots - celle-ci ne
# vient que d'un import OFL/QLC+ ou de l'assistant de calibration).
# Position 0 = « Open » : une roue est toujours sur un slot, elle ne peut pas
# etre noire.
CW_DEFAULT_SLOTS = [
    {"dmx": 0,   "color": "#ffffff", "name": "Open"},
    {"dmx": 20,  "color": "#ff3300", "name": "Rouge"},
    {"dmx": 42,  "color": "#ff8800", "name": "Orange"},
    {"dmx": 64,  "color": "#ffff00", "name": "Jaune"},
    {"dmx": 85,  "color": "#00cc44", "name": "Vert"},
    {"dmx": 106, "color": "#00ccff", "name": "Cyan"},
    {"dmx": 128, "color": "#0044ff", "name": "Bleu"},
    {"dmx": 149, "color": "#cc00ff", "name": "Magenta"},
    {"dmx": 170, "color": "#ff99cc", "name": "Rose"},
    {"dmx": 192, "color": "#ffee88", "name": "CTO"},
]


def cw_slot_at(slots, dmx):
    """Slot de roue actif pour une valeur DMX.

    On prend le DERNIER slot franchi (`dmx <= v`), pas le plus proche : sur une
    roue reelle les positions occupent des plages contigues, et la couleur ne
    change qu'une fois la position atteinte. Le « plus proche » faisait basculer
    l'affichage sur la couleur suivante a mi-chemin, avant que la roue ait
    tourne.
    """
    slots = slots or CW_DEFAULT_SLOTS
    passed = [s for s in slots if int(s.get("dmx", 0)) <= dmx]
    return (max(passed, key=lambda s: int(s.get("dmx", 0))) if passed
            else min(slots, key=lambda s: int(s.get("dmx", 0))))


def color_wheel_display_color(proj, brightness=None):
    """Couleur a AFFICHER d'une fixture dont la teinte vient de sa ROUE.

    Sur un profil sans R/G/B, `proj.color` est une FICTION : le faisceau sort de
    la couleur ou est posee la roue (`proj.color_wheel`), quoi que vaille le RVB
    garde cote application. Et ce RVB part reellement au blanc des qu'un effet
    Dimmer seul module la fixture (cf. `effect_dim_base_color`) : s'y fier
    affichait une lyre BLANCHE alors qu'elle sort du rouge.

    Renvoie None si la fixture n'est pas concernee - l'affichage suit alors le
    modele `color`/`level`, comme avant.

    ⚠️ Point UNIQUE : le plan de feu 2D (`PlanDeFeuCanvas._get_fill_color`) et la
    3D (`Plan3DWebWindow._to_data`) passent tous les deux ici. Les faire diverger,
    c'est rejouer « la 3D n'a pas la meme couleur que la 2D ».
    """
    prof = getattr(proj, 'dmx_profile', None) or []
    if 'ColorWheel' not in prof:
        return None
    if 'R' in prof and 'G' in prof and 'B' in prof:
        return None
    slot = cw_slot_at(getattr(proj, 'color_wheel_slots', None),
                      int(getattr(proj, 'color_wheel', 0) or 0))
    c = QColor(slot.get('color', '#ffffff'))
    if brightness is None:
        return c
    br = max(0.0, min(1.0, brightness))
    return QColor(int(c.red() * br), int(c.green() * br), int(c.blue() * br))


# Teintes d'AFFICHAGE d'un projecteur blanc (`Projector.white_tint`).
WHITE_TINTS = {
    "":     (255, 255, 255),   # neutre, par defaut
    "warm": (255, 190, 110),
    "cold": (205, 226, 255),
}


def is_colorless(proj) -> bool:
    """True si la fixture a un W ou un Dim mais aucun moyen de faire une couleur."""
    prof = set(getattr(proj, 'dmx_profile', None) or [])
    if prof & {"R", "G", "B", "C", "M", "Y", "Lime", "ColorWheel"}:
        return False
    return bool(prof & {"W", "Dim", "Dim2"})


def white_tinted(proj, value) -> QColor:
    """Blanc de la fixture (neutre, chaud ou froid) a l'intensite `value` (0..1)."""
    v = max(0.0, min(1.0, value))
    t = WHITE_TINTS.get(getattr(proj, 'white_tint', '') or '', WHITE_TINTS[""])
    return QColor(*(int(round(c * v)) for c in t))


def white_display_color(proj, color=None):
    """Couleur a AFFICHER d'un projecteur qui ne sait faire que du blanc.

    Un blinder pose sur « bleu » s'affichait bleu alors qu'il sort du blanc
    (client Maxime, 28/12/2026). L'intensite est celle que le moteur DMX envoie
    VRAIMENT sur le canal W d'un profil sans RVB : la luminance de la couleur,
    plus le boost blanc (cf. `ArtNetDMX`, branche "W").

    `color` : couleur emise, niveau compris (defaut `proj.color`).
    Renvoie None si la fixture n'est pas concernee, ou si elle ne sort pas de
    blanc (noir, UV ou ambre seuls) : l'affichage suit alors son cours normal.

    Un gradateur (Dim sans W) n'est concerne que si une teinte a ete choisie :
    sa lampe peut porter une gelatine, on ne decrete pas qu'il est blanc.

    ⚠️ Point UNIQUE : plan 2D, 3D et tablette passent tous ici.
    """
    if not is_colorless(proj):
        return None
    if 'W' in proj.dmx_profile:
        c = color if color is not None else getattr(proj, 'color', None)
        if c is None:
            return None
        v = (c.red() * 0.30 + c.green() * 0.59 + c.blue() * 0.11
             + int(getattr(proj, 'white_boost', 0) or 0)) / 255.0
    elif getattr(proj, 'white_tint', ''):
        v = (emitted_brightness(proj) if color is None
             else max(color.red(), color.green(), color.blue()) / 255.0)
    else:
        return None
    return white_tinted(proj, v) if v > 0 else None


def emitted_brightness(proj) -> float:
    """Luminosite REELLEMENT emise par la fixture, 0..1.

    `Projector.level` ne suffit pas : les moteurs d'effets encodent toute la
    brillance dans `proj.color` et forcent `level = 100` pour ouvrir le dimmer
    (cf. `MainWindow._update_effect_from_layers`). Sur une fixture RVB ca se
    voit quand meme, l'affichage lisant `proj.color`. Sur une fixture a ROUE de
    couleurs, non : sa teinte vient de `color_wheel`, et la brillance cachee
    dans `proj.color` etait purement et simplement jetee - une couche RVB (ou
    Permut) faisait sauter la roue de slot en slot a intensite CONSTANTE, alors
    que le vrai projecteur, lui, pulsait.

    Meme regle que le moteur DMX (`ArtNetDMX.update_from_projectors`, branche
    `effect_active`) : si `color` s'ecarte de `base_color x level`, c'est un
    effet qui pilote, et l'intensite est la composante max de `color`.

    ⚠️ Point UNIQUE : le plan 2D et la 3D passent tous les deux ici pour les
    fixtures a roue. Les faire diverger, c'est rejouer « la 3D n'a pas la meme
    couleur que la 2D ».
    """
    level = float(getattr(proj, 'level', 0) or 0)
    col   = getattr(proj, 'color', None)
    if col is None:
        return max(0.0, min(1.0, level / 100.0))
    max_c = max(col.red(), col.green(), col.blue())
    base  = getattr(proj, 'base_color', None) or col
    if level > 0:
        effect_active = (abs(col.red()   - int(base.red()   * level / 100)) > 4 or
                         abs(col.green() - int(base.green() * level / 100)) > 4 or
                         abs(col.blue()  - int(base.blue()  * level / 100)) > 4)
    else:
        # level=0 mais couleur non noire → un effet tient la fixture allumee
        # (frame ON d'un strobe, par exemple).
        effect_active = bool(max_c)
    # Couleur NOIRE = faisceau fermé (fixture à roue : la roue ne fait pas le
    # noir, c'est le Dim). Sans ça base_color noire × couleur noire passait
    # pour « pas d'effet » → intensité = level (100 %) : un dégradé Rouge/Noir
    # lancé depuis le noir montrait du rouge plein (ou le blanc de la roue sur
    # Open) à la place du noir. Même règle que `ArtNetDMX`.
    if level > 0 and max_c == 0:
        return 0.0
    if effect_active:
        return max_c / 255.0
    return max(0.0, min(1.0, level / 100.0))


# ─────────────────────────────────────────────────────────────────────────────
# Roue de gobos symbolique - 16 slots
# ─────────────────────────────────────────────────────────────────────────────
# Faute de connaître les motifs réels de chaque appareil, les deux plans
# représentent le canal Gobo par des motifs conventionnels : le slot vaut
# `gobo // GOBO_SLOT_STEP`, même découpage des deux côtés.
#
# ⚠️ CET ORDRE FAIT FOI. Il est dessiné DEUX fois, avec des moyens différents -
# `plan_de_feu._draw_gobo_pattern` au QPainter dans la tache au sol, et
# `_createGoboTexture` au canvas dans `plan_3d_web.html`. Les deux listes
# étaient DIVERGENTES (le slot 3 montrait une croix × en 2D et trois cercles en
# 3D) : le même show ne se lisait pas pareil selon le plan ouvert. Toute
# modification ici doit être reportée dans les deux dessins.
#
# ⚠️ POURQUOI LES NOUVEAUX MOTIFS SONT EN POSITIONS IMPAIRES. La roue est passée
# de 8 à 16 slots. Les 8 motifs d'origine occupaient les valeurs DMX 0, 32, 64…
# 224 ; en les reposant simplement dans l'ordre, un show existant qui envoie 64
# serait passé de « Étoile 4 branches » à « Trois palmes » - le même fichier ne
# se serait plus affiché pareil. Les huit anciens gardent donc leur valeur DMX
# (index pair = ancien index × 2) et les huit nouveaux se glissent entre eux.
# L'ordre paraît décousu ; il est le prix de la compatibilité, et une vraie roue
# d'appareil n'est de toute façon pas ordonnée logiquement.
#
# La couche « Gobo » de l'éditeur d'effets produit
# `int(niveau * (GOBO_SLOT_COUNT - 1)) * GOBO_SLOT_STEP`, donc elle balaie
# exactement ces seize slots.
GOBO_SLOT_NAMES = (
    "Ouvert",              #  0 - pas de motif        (DMX   0)
    "Barre",               #  1 - nouveau             (DMX  16)
    "Anneau",              #  2 - ex-slot 1           (DMX  32)
    "Logo MyStrow",        #  3 - nouveau             (DMX  48)
    "Étoile 4 branches",   #  4 - ex-slot 2           (DMX  64)
    "Nuée de points",      #  5 - ex-« Gouttes »      (DMX  80)
    "Trois cercles",       #  6 - ex-slot 3           (DMX  96)
    "Feuillage",           #  7 - nouveau             (DMX 112)
    "Trois palmes",        #  8 - ex-slot 4           (DMX 128)
    "Vitrail",             #  9 - nouveau             (DMX 144)
    "Breakup",             # 10 - ex-slot 5           (DMX 160)
    "Spirale",             # 11 - nouveau             (DMX 176)
    "Six rayons",          # 12 - ex-slot 6           (DMX 192)
    "Triangles",           # 13 - nouveau             (DMX 208)
    "Bull's-eye",          # 14 - ex-slot 7           (DMX 224)
    "Nuages",              # 15 - nouveau             (DMX 240)
)

GOBO_SLOT_COUNT = len(GOBO_SLOT_NAMES)          # 16
GOBO_SLOT_STEP  = 256 // GOBO_SLOT_COUNT        # 16 valeurs DMX par slot

# Pictogrammes du sélecteur de gobo (menu contextuel du plan 2D). Un par slot,
# dans le même ordre : le bouton doit évoquer ce que le plan va dessiner.
GOBO_SLOT_ICONS = (
    "○", "▬", "◎", "◑", "✦", "⁘", "⊙", "❦",
    "❋", "◈", "⊛", "◠", "✳", "▲", "◉", "☁",
)


def gobo_slot_index(dmx) -> int:
    """Slot de roue atteint par une valeur DMX (0 → `GOBO_SLOT_COUNT - 1`).

    Point de passage unique : le plan 2D, le plan 3D et le sélecteur doivent
    découper le canal EXACTEMENT pareil, sinon le même show ne se lit pas de la
    même façon selon la fenêtre ouverte - c'est très précisément le bug qui
    avait fait diverger les deux listes de motifs.
    """
    try:
        v = int(dmx)
    except (TypeError, ValueError):
        return 0
    return max(0, min(GOBO_SLOT_COUNT - 1, v // GOBO_SLOT_STEP))


def gobo_slot_dmx(idx) -> int:
    """Valeur DMX à envoyer pour poser le slot `idx` (bas de la plage).

    Utilisée partout où le logiciel CHOISIT un gobo sans connaître la vraie roue
    de l'appareil (LIVE, IA, éditeur d'effets, roue générique) : le bas de plage
    est la seule valeur dont on soit sûr qu'elle tombe dans le bon cran.
    """
    try:
        i = int(idx)
    except (TypeError, ValueError):
        return 0
    return max(0, min(GOBO_SLOT_COUNT - 1, i)) * GOBO_SLOT_STEP


def gobo_display_slot(proj, dmx) -> int:
    """Motif à DESSINER (0 → `GOBO_SLOT_COUNT - 1`) pour la valeur Gobo `dmx`.

    Sans calibration, c'est le découpage symbolique `gobo_slot_index`. Mais la
    vraie roue d'une lyre n'a aucune raison de suivre cet ordre : son étoile
    peut être à DMX 40, là où le plan dessinait « Anneau ». L'éditeur de roue
    de gobos laisse donc choisir une forme par slot (`"shape"` dans
    `gobo_wheel_slots`), et c'est elle qui l'emporte : on prend le slot calibré
    le plus PROCHE de la valeur - les slots importés (OFL, QLC+) notent le
    milieu de leur plage, ceux du logiciel le bas, le plus proche couvre les
    deux conventions.

    Un slot sans `"shape"` (import, ancien patch) retombe sur le découpage
    symbolique : un show existant s'affiche exactement comme avant tant que
    l'utilisateur n'a rien choisi.

    ⚠️ Point UNIQUE pour le plan 2D (`PlanDeFeuCanvas`) et la 3D
    (`Plan3DWebWindow._to_data`, champ `gobo_slot`).
    """
    try:
        v = int(dmx)
    except (TypeError, ValueError):
        v = 0
    slots = getattr(proj, 'gobo_wheel_slots', None) or []
    best = None
    for s in slots:
        if not isinstance(s, dict) or 'dmx' not in s:
            continue
        try:
            d = abs(int(s['dmx']) - v)
        except (TypeError, ValueError):
            continue
        if best is None or d < best[0]:
            best = (d, s)
    if best is not None and best[1].get('shape') is not None:
        try:
            return max(0, min(GOBO_SLOT_COUNT - 1, int(best[1]['shape'])))
        except (TypeError, ValueError):
            pass
    return gobo_slot_index(v)


# ── Gobos du LIVE : une tuile = un gobo de la VRAIE roue ─────────────────────
#
# Avant (07/12/2026), la grille LIVE montrait les seize motifs symboliques
# (« Étoile », « Anneau »…) mais envoyait le X-ième gobo de la vraie roue, ou
# X × 16 quand la roue était plus courte - valeur qui peut tomber dans une
# plage de rotation / shake. Le nom de la tuile, la vraie lyre et le plan
# racontaient trois choses différentes.
#
# Règle : la grille suit la roue du modèle de lyre le plus présent (la
# « référence »). Chaque autre lyre cherche sur SA roue le même gobo :
# même forme (choisie dans l'éditeur de roue), sinon même nom, sinon même
# position, sinon son dernier gobo. Jamais de valeur hors de sa roue.

_GOBO_LIVE_TYPES = ("Moving Head", "Laser")
GOBO_ICON_UNKNOWN = "◌"     # gobo réel dont la forme n'a pas été renseignée


def _gobo_wheel(proj) -> list:
    """Slots valides (dict avec `dmx`) de la roue de gobos de `proj`."""
    out = []
    for s in (getattr(proj, 'gobo_wheel_slots', None) or []):
        if not isinstance(s, dict):
            continue
        try:
            int(s.get('dmx'))
        except (TypeError, ValueError):
            continue
        out.append(s)
    return out[:GOBO_SLOT_COUNT]


def _gobo_wheel_key(slots) -> tuple:
    return tuple((int(s['dmx']), str(s.get('name', '')), s.get('shape')) for s in slots)


def live_gobo_reference(projectors):
    """Roue du modèle de lyre le plus présent, ou None (aucune roue connue).

    Deux lyres du même modèle ont la même roue : on compte donc les roues, pas
    les noms de modèle. À égalité, la première rencontrée dans le patch gagne.
    """
    counts, first = {}, {}
    for p in projectors or []:
        if getattr(p, 'fixture_type', '') not in _GOBO_LIVE_TYPES:
            continue
        slots = _gobo_wheel(p)
        if not slots:
            continue
        k = _gobo_wheel_key(slots)
        counts[k] = counts.get(k, 0) + 1
        first.setdefault(k, slots)
    if not counts:
        return None
    best = max(counts, key=lambda k: counts[k])   # max garde le 1er à égalité
    return first[best]


def live_gobo_tiles(reference) -> list:
    """[(pictogramme, nom)] des tuiles LIVE pour cette référence."""
    if not reference:
        return [(GOBO_SLOT_ICONS[i], GOBO_SLOT_NAMES[i]) for i in range(GOBO_SLOT_COUNT)]
    tiles = []
    for i, s in enumerate(reference):
        shape = s.get('shape')
        try:
            icon = GOBO_SLOT_ICONS[int(shape)]
        except (TypeError, ValueError, IndexError):
            icon = GOBO_SLOT_ICONS[0] if i == 0 else GOBO_ICON_UNKNOWN
        name = str(s.get('name') or '').strip() or f"Gobo {i}"
        tiles.append((icon, name))
    return tiles


def live_gobo_dmx(proj, idx, reference) -> int:
    """Valeur Gobo à envoyer à `proj` pour la tuile LIVE `idx`."""
    try:
        idx = max(0, int(idx))
    except (TypeError, ValueError):
        idx = 0
    if reference:
        idx = min(idx, len(reference) - 1)
        ref = reference[idx]
        shape, name = ref.get('shape'), str(ref.get('name') or '').strip().lower()
    else:
        idx = min(idx, GOBO_SLOT_COUNT - 1)
        shape, name = idx, ''
    slots = _gobo_wheel(proj)
    if not slots:
        # Pas de roue connue : DMX symbolique de la forme, que les plans 2D/3D
        # dessinent tels quels.
        try:
            return gobo_slot_dmx(int(shape))
        except (TypeError, ValueError):
            return gobo_slot_dmx(idx)
    if reference and _gobo_wheel_key(slots) == _gobo_wheel_key(reference):
        return int(slots[idx]['dmx'])
    if shape is not None:
        for s in slots:
            if s.get('shape') is not None and str(s.get('shape')) == str(shape):
                return int(s['dmx'])
    if name:
        for s in slots:
            if str(s.get('name') or '').strip().lower() == name:
                return int(s['dmx'])
    return int(slots[min(idx, len(slots) - 1)]['dmx'])


def fixture_projects_gobo(proj) -> bool:
    """Cette fixture peut-elle projeter un GOBO a l'ecran (plan 2D et 3D) ?

    Le rendu se decidait sur la seule valeur du canal (`proj.gobo > 0`), donc en
    fait sur le TYPE `Gobo1` pose dans le profil. Or ce type est le seul, avec
    `ColorWheel`, a ouvrir un editeur de presets nommes : qui veut des presets
    sur un canal de MODE / PROGRAMME declare son canal en `Gobo1` puis le
    renomme. Resultat : un PAR LED se couvrait de motifs de gobo des le premier
    preset clique, et le renommage n'y changeait rien - l'affichage lit le type,
    jamais le nom.

    Un PAR LED, une barre, un strobe n'ont pas d'optique de projection : ils ne
    PEUVENT pas faire de gobo, quelle que soit la valeur du canal. Le motif est
    donc rendu aux seules fixtures qui en portent une :

    - `Moving Head` - le type de toutes les lyres spot / beam ;
    - `Laser` - il dessine son motif par `Gobo1` ;
    - toute fixture dont le profil contient `Gobo1Rot` ou `Gobo2`. Ces canaux
      n'existent QUE sur un appareil a vraie roue de gobos, et ils rattrapent le
      projecteur de gobos FIXE (sans Pan/Tilt), que `_detect_fixture_type`
      classe en « PAR LED » faute de type dedie.

    ⚠️ `gobo_wheel_slots` ne peut PAS servir de preuve : l'editeur de roue les
    ecrit, et c'est precisement ce que remplit l'utilisateur detourne.

    ⚠️ Point UNIQUE : le plan de feu 2D (`PlanDeFeuCanvas.paintEvent`) et la 3D
    (`Plan3DWebWindow._to_data`, drapeau `has_gobo`) passent tous les deux ici.
    Les faire diverger, c'est rejouer « la 3D ne montre pas la meme chose que la
    2D ».
    """
    if getattr(proj, 'fixture_type', '') in ("Moving Head", "Laser"):
        return True
    prof = getattr(proj, 'dmx_profile', None) or []
    return 'Gobo1Rot' in prof or 'Gobo2' in prof


# ── Machines à effet (fumée, brouillard, étincelles, flamme) ────────────────
#
# Ces appareils ne font pas de LUMIÈRE. Leur « niveau » ne commande pas un
# dimmer mais un DÉBIT (fumée, brume) ou un DÉCLENCHEMENT (étincelles, flamme) :
# les envoyer dans un chenillard ou dans l'IA reviendrait à faire cracher une
# machine au rythme de la musique - spectaculaire sur une machine à fumée,
# inacceptable sur un lance-flamme.
#
# La fumée s'était déjà gagné cette exclusion, mais écrite SEIZE fois en dur
# sous la forme `p.group != "fumee"`. Le groupe n'est pas une preuve : rien
# n'empêche de ranger un lance-flamme dans le groupe « face », et une flamme
# partie sur un effet de couleur ne se rattrape pas. On tranche donc sur le
# TYPE, en gardant le groupe comme second filet pour les plans existants.
FX_MACHINE_TYPES = frozenset({
    "Machine a fumee",
    "Machine a brouillard",
    "Machine a etincelles",
    "Lance-flamme",
})

# Canal de SORTIE de chaque machine : celui que pilote `proj.level`. Ils sont
# mutuellement exclusifs - une machine a un débit, pas trois.
FX_MACHINE_OUTPUT_CHANNELS = ("Smoke", "Spark", "Flame")


def fixture_motor_only(proj) -> bool:
    """Appareil À MOTEUR qui n'est pas une lyre : barre LED à Tilt motorisé…

    Le LIVE ne faisait bouger que les types « Moving Head »/« Laser ». Une barre
    patchée en « Barre LED » (Tilt + Speed puis cellules RGBW, retour client
    18/11/2026) restait donc immobile alors que son canal Tilt existe. Sur une
    barre à pixels, c'est le MASTER (canaux globaux) qui porte le Tilt.
    Ces appareils reçoivent le MOUVEMENT seulement : leur couleur reste celle
    du wash (pas la couleur/le gobo des lyres).
    """
    if getattr(proj, 'fixture_type', '') in ("Moving Head", "Laser"):
        return False
    if fixture_is_fx_machine(proj):
        return False
    prof = getattr(proj, 'dmx_profile', None) or []
    return "Pan" in prof or "Tilt" in prof


def fixture_is_fx_machine(proj) -> bool:
    """Cette fixture est-elle une machine à effet plutôt qu'une lumière ?

    ⚠️ Point UNIQUE : effets, IA, aperçus et sélections passent tous par ici.
    Ajouter un type de machine sans l'inscrire dans `FX_MACHINE_TYPES`, c'est
    le laisser entrer dans le premier chenillard venu.
    """
    if getattr(proj, 'fixture_type', '') in FX_MACHINE_TYPES:
        return True
    # Second filet : un plan d'avant ces types range ses machines dans « fumee ».
    return getattr(proj, 'group', '') == "fumee"


# Machines PYROTECHNIQUES : celles dont la sortie est un DÉCLENCHEMENT bref et
# visible, pas une atmosphère qui s'installe. La distinction sert au noir
# général : couper la brume à chaque blackout viderait la salle de son
# atmosphère (c'est pour ça que la fumée en était exemptée), mais laisser une
# gerbe d'étincelles ou une flamme tourner pendant un noir n'a aucun sens.
FX_MACHINE_PYRO_TYPES = frozenset({
    "Machine a etincelles",
    "Lance-flamme",
})


# Genre de machine, pour le rendu 3D. Les noms de type restent du côté Python :
# la scène Three.js reçoit un mot-clé stable ('fog', 'haze', 'spark', 'flame')
# et n'a jamais à connaître le vocabulaire français des types de fixtures.
FX_MACHINE_KIND = {
    "Machine a fumee":      "fog",
    "Machine a brouillard": "haze",
    "Machine a etincelles": "spark",
    "Lance-flamme":         "flame",
}


def fixture_machine_kind(proj):
    """'fog' | 'haze' | 'spark' | 'flame' pour une machine, sinon None."""
    return FX_MACHINE_KIND.get(getattr(proj, 'fixture_type', ''))


def fixture_is_pyro(proj) -> bool:
    """Machine à déclenchement (étincelles, flamme) plutôt qu'à atmosphère ?"""
    return getattr(proj, 'fixture_type', '') in FX_MACHINE_PYRO_TYPES


def fixture_output_channel(proj):
    """Canal de débit/déclenchement d'une machine à effet, ou None.

    Lu depuis le PROFIL et non depuis le type : c'est le profil qui décide de
    ce qui part sur le fil, et un appareil importé (GDTF, QLC+) peut porter un
    canal `Spark` sans avoir été classé comme machine à étincelles.
    """
    prof = getattr(proj, 'dmx_profile', None) or []
    for ch in FX_MACHINE_OUTPUT_CHANNELS:
        if ch in prof:
            return ch
    return None


# Canal de sortie attendu pour chaque type de machine.
FX_MACHINE_OUTPUT_FOR_TYPE = {
    "Machine a fumee":      "Smoke",
    "Machine a brouillard": "Smoke",
    "Machine a etincelles": "Spark",
    "Lance-flamme":         "Flame",
}

# Lecture du NOM de canal d'une machine (bibliothèques QLC+, GDTF…). QLC+ n'a
# pas de groupe « fumée » : le débit arrive en « Effect », « Intensity » ou
# « Maintenance » selon l'auteur du profil. Sans cette lecture, les 57 machines
# QLC+ arrivaient SANS canal Smoke - débit mort, curseur compris (Stairville
# AFH-600, Discord 16/10/2026).
_MACHINE_FAN_WORDS = ("fan", "blower", "ventil")
_MACHINE_TIMING_WORDS = ("duration", "interval", "time", "delay", "sleep",
                         "speed", "durée", "duree", "intervalle")
_MACHINE_STRONG_WORDS = ("fog", "smoke", "haze", "faze", "pump", "fumee",
                         "fumée", "brouillard", "spark", "flame", "fire")
_MACHINE_OTHER_WORDS = ("red", "green", "blue", "amber", "white", "uv",
                        "colour", "color", "chase", "program", "macro", "mode",
                        "strobe", "shutter", "dimmer", "brightness", "led",
                        "enable", "on-off")
_MACHINE_WEAK_WORDS = ("volume", "output", "amount", "density", "intensity",
                       "level", "débit", "debit")


def _machine_label_role(label):
    """'fan' | 'out' | None d'après le nom d'un canal de machine."""
    n = (label or "").strip().lower()
    if not n:
        return None
    if any(w in n for w in _MACHINE_FAN_WORDS):
        return "fan"
    if any(w in n for w in _MACHINE_TIMING_WORDS):
        return None
    if any(w in n for w in _MACHINE_STRONG_WORDS):
        return "out"
    if any(w in n for w in _MACHINE_OTHER_WORDS):
        return None
    if n == "effect" or any(w in n for w in _MACHINE_WEAK_WORDS):
        return "out"
    return None


def fix_machine_profile(fixture_type, profile, labels=None):
    """Profil d'une machine à effet, avec son canal de sortie retrouvé.

    Une machine sans `Smoke`/`Spark`/`Flame` a un débit MORT : la sortie DMX
    (`artnet_dmx`) ne pilote que ces canaux-là. On désigne donc le canal de
    sortie - et le ventilateur s'il est nommé :
      * avec les noms de canaux : le premier qui parle de fumée/débit ;
      * sans noms : seulement si la machine n'a qu'UN canal, qui est alors
        forcément le débit. Sur plusieurs canaux sans nom, on ne devine pas.
    Tout autre profil revient inchangé (copie).
    """
    prof = list(profile or [])
    out_ch = FX_MACHINE_OUTPUT_FOR_TYPE.get(fixture_type)
    if not out_ch or not prof or any(c in prof for c in FX_MACHINE_OUTPUT_CHANNELS):
        return prof
    labels = list(labels or [])
    if len(labels) == len(prof):
        roles = [_machine_label_role(l) for l in labels]
        if "out" in roles:
            prof[roles.index("out")] = out_ch
            if "fan" in roles and "Fan" not in prof:
                prof[roles.index("fan")] = "Fan"
            return prof
    if len(prof) == 1:
        prof[0] = out_ch
    return prof


def projector_selection_keys(projectors):
    """Clé (groupe, index_local) de chaque projecteur, dans l'ordre de la liste.

    Même convention que le plan de feu (PlanDeFeu._local_idx_for) : un compteur
    par groupe. C'est l'identité utilisée par la cible « Sélection » d'un effet
    pour viser des projecteurs PRÉCIS, indépendamment de leur groupe. Doit rester
    identique entre l'aperçu de l'éditeur (_compute_preview) et le moteur de
    restitution (_update_effect_from_layers) - sinon l'aperçu diverge du show.
    """
    keys = []
    counters = {}
    for p in projectors:
        g = getattr(p, 'group', '')
        li = counters.get(g, 0)
        counters[g] = li + 1
        keys.append((g, li))
    return keys


def layer_rec_centers(layer, projectors):
    """{id(lyre): (pan, tilt)} : centre ENREGISTRÉ avec une couche Pan/Tilt.

    Un mouvement enregistré sur un pad (REC → pad FX, effet rapide du plan 2D)
    garde le point autour duquel chaque lyre tournait (`centers`, clé
    « groupe|index » de `projector_selection_keys`). Sans lui, en séquence
    (REC Lumière, éditeur, show), le mouvement tournait autour de la position
    du moment - souvent le repos - et « ne balayait pas comme prévu »
    (artifice81, 20/11/2026). `layer` : dict ou objet couche. {} si absent.
    """
    centres = (layer.get("centers") if isinstance(layer, dict)
               else getattr(layer, "centers", None)) or {}
    if not centres:
        return {}
    out = {}
    for p, (g, i) in zip(projectors, projector_selection_keys(projectors)):
        c = centres.get(f"{g}|{i}")
        if c and len(c) >= 2:
            try:
                out[id(p)] = (int(c[0]), int(c[1]))
            except (TypeError, ValueError):
                continue
    return out


def projector_track_key(group_display, local_index):
    """Cle stable de la piste dediee a UN projecteur dans le REC Lumiere.

    Volontairement construite sur (groupe, index LOCAL au groupe) - la meme
    convention que le plan de feu et que la cible « Selection » d'un effet
    (`projector_selection_keys`) - et NON sur l'index global du patch : ajouter
    une fixture a un autre groupe ne doit pas deplacer les blocs deja poses.

    Le prefixe « @ » garantit qu'aucune cle ne peut entrer en collision avec un
    nom de piste de groupe (« A », « Lyres », « Public »…) ni avec les pistes
    speciales (« Effet », « Sequence », « Position », « Gobo », « Audio »).

    Cette cle est le `name` de la piste, donc ce qui part dans le .tui - elle ne
    doit jamais dependre du NOM de la fixture, qui se renomme librement dans le
    patch. Le libelle affiche, lui, suit le nom (cf. `_projector_track_entries`).
    """
    return f"@{group_display}{local_index + 1}"


def is_projector_track(name) -> bool:
    """True si `name` est la cle d'une piste projecteur (cf. projector_track_key)."""
    return isinstance(name, str) and name.startswith("@")


def layer_selection_ranks(layer):
    """Rang de chaque projecteur d'une couche « Sélection », dans l'ordre choisi.

    Retourne {(groupe, index_local): rang}, rang partant de 0. L'ORDRE de la
    liste `target_selection` est celui des clics sur le plan de feu : c'est lui
    que les moteurs donnent à `spread_rank`, pour qu'un chenillard parte dans le
    sens voulu (1, 2, 3…) au lieu de l'ordre du patch. Un doublon garde son
    premier rang.

    Accepte un dict (moteur) ou un objet EffectLayer (éditeur) ; vide si la
    couche ne cible pas une sélection.
    """
    if isinstance(layer, dict):
        sel = layer.get('target_selection') or []
    else:
        sel = getattr(layer, 'target_selection', None) or []
    out = {}
    for pair in sel:
        try:
            g, li = pair
            key = (g, int(li))
        except Exception:
            continue
        if key not in out:
            out[key] = len(out)
    return out


def layer_selection_set(layer):
    """Ensemble {(groupe, index_local)} ciblé par une couche « Sélection ».

    Conservé pour un simple test d'appartenance : les moteurs, eux, utilisent
    `layer_selection_ranks` car ils ont aussi besoin de l'ordre.
    """
    return set(layer_selection_ranks(layer))


# ─── Libellés courts de canaux ────────────────────────────────────────────────
# Le TYPE stocké reste inchangé (« Ambre ») : seul l'affichage est raccourci,
# pour tenir dans les pastilles et les blocs de profil.
CH_SHORT = {
    "Ambre": "A",
}


def channel_label(ch):
    """Libellé d'affichage d'un type de canal."""
    return CH_SHORT.get(ch, ch)


# ─── Noms de canaux : un seul vocabulaire ─────────────────────────────────────
# Deux bibliothèques alimentent les profils, et elles ne nommaient pas les mêmes
# canaux pareil. Les 194 fixtures natives emploient le vocabulaire du moteur
# (« Ambre ») ; les 1710 fixtures QLC+ étaient recopiées telles quelles avec le
# leur (« A »). Résultat : le moteur cherchait « Ambre » dans un profil qui
# disait « A », et la branche correspondante ne s'exécutait JAMAIS.
#
# `Effects` et `Gobo1Rot` étaient les plus touchés : aucune des deux
# bibliothèques ne les écrivait sous ce nom, donc ces deux branches de
# `artnet_dmx` étaient du code mort - 3654 canaux « Effect » et 56 « GoboRot »
# dans la base, tous muets.
CHANNEL_ALIASES = {
    "A":        "Ambre",     # QLC+ : LED ambre
    "Amber":    "Ambre",
    "Effect":   "Effects",   # QLC+ : canal macro/effet interne
    "GoboRot":  "Gobo1Rot",  # QLC+ : rotation/indexation du gobo
    "Gobo1Rotation": "Gobo1Rot",
    "PrismRotation": "PrismRot",
}


def canonical_channel(ch):
    """Nom de canal ramené au vocabulaire du moteur DMX."""
    return CHANNEL_ALIASES.get(ch, ch) if isinstance(ch, str) else ch


def canonical_profile(profile):
    """Profil complet canonicalisé. Tolère None et les valeurs non-texte."""
    if not profile:
        return []
    return [canonical_channel(c) for c in profile]


# ─── Noms de fabricants : un seul vocabulaire ─────────────────────────────────
# Même histoire que les canaux, un cran plus haut. Quatre bibliothèques
# alimentent la liste - 196 fixtures natives, la collection locale de
# l'utilisateur (perso + Firestore), 627 fixtures OFL, 1710 fixtures QLC+ - et
# aucune ne s'accorde sur l'orthographe du fabricant. `FIXTURE_LIBRARY` groupe
# sur la chaîne BRUTE : « cameo » (88 fixtures) et « Cameo » (87) formaient donc
# deux rubriques distinctes, et le tri étant sensible à la casse, elles se
# retrouvaient aux deux BOUTS de la liste - « cameo » et « beamZ » après
# « lightmaXX », loin de leurs jumelles. 23 fabricants étaient ainsi éclatés en
# 2 à 4 rubriques, dont American DJ (274 fixtures) et Eurolite (223).
#
# ⚠️ La normalisation est faite à L'AFFICHAGE, jamais dans les données. Réécrire
# le champ `manufacturer` de ~/.mystrow_fixtures.json serait pire que le mal :
# le bouton Actualiser déduplique sur la clé `(nom, fabricant)` et remplace en
# bloc ce qui vient de la bibliothèque - un renommage local serait écrasé pour
# les fixtures Firestore, et ferait REVENIR la copie distante en double pour les
# fixtures perso (cf. `fixture_packs.vient_de_la_bibliotheque`).

# Orthographe retenue pour l'affichage. La clé de rapprochement ignore casse,
# accents, espaces et ponctuation : « MacMah », « Mac Mah », « MEGA-Lite » ou
# « U`King » tombent d'eux-mêmes sur la bonne entrée, sans alias à écrire.
_MFR_CANONIQUES = (
    "AFX Light", "American DJ", "BeamZ", "Betopper", "Blizzard", "BoomTone DJ",
    "Cameo", "Chauvet", "Eurolite", "Fun Generation", "Générique", "GLX",
    "Ibiza Light", "IMG Stage Line", "Kam", "LEDJ", "Mac Mah", "Martin",
    "Mega Lite", "Philips", "PR Lighting", "Prolights", "UKing",
)

# Variantes que la seule normalisation ne rattrape pas : abréviation, faute de
# frappe, ou nom de gamme accolé à la marque.
_MFR_ALIAS = {
    "ADJ":                  "American DJ",
    "AFX":                  "AFX Light",
    "BETOPER":              "Betopper",          # faute de frappe, 3 fixtures
    "Blizzard Lighting":    "Blizzard",
    "BoomTone":             "BoomTone DJ",
    # Chauvet DJ et Chauvet Professional sont deux gammes RÉELLES du même
    # fabricant. Les garder séparées, c'était surtout garder une troisième
    # rubrique « Chauvet » (219 fixtures QLC+) qui, elle, ne veut rien dire.
    "Chauvet DJ":           "Chauvet",
    "Chauvet Professional": "Chauvet",
    "Generic":              "Générique",
    "GLX Lighting":         "GLX",
    "Ibiza":                "Ibiza Light",
    "Martin Professional":  "Martin",
    "Philips Selecon":      "Philips",
}


def _mfr_key(nom):
    """Clé de rapprochement d'un nom de fabricant : casse, accents et
    ponctuation retirés. « Mac Mah », « MacMah » et « MAC-MAH » ont la même."""
    s = unicodedata.normalize("NFKD", str(nom or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", s.lower())


_MFR_MAP = {_mfr_key(n): n for n in _MFR_CANONIQUES}
_MFR_MAP.update({_mfr_key(k): v for k, v in _MFR_ALIAS.items()})


def canonical_manufacturer(nom):
    """Fabricant ramené à une orthographe unique, pour l'AFFICHAGE.

    Un fabricant absent de la table garde son orthographe exacte : on ne
    fusionne que ce qui a été vérifié à la main. Ajouter une marque, c'est
    ajouter une ligne à `_MFR_CANONIQUES` - ou à `_MFR_ALIAS` si la variante
    n'est pas une simple question de casse.
    """
    nom = (nom or "").strip()
    return _MFR_MAP.get(_mfr_key(nom), nom) if nom else "Générique"


def build_fixture_library(all_fixtures):
    """{fabricant: [fixtures]} - « Générique » en tête, puis l'ordre alphabétique.

    Ce bloc était recopié à L'IDENTIQUE en trois endroits de `main_window`
    (construction initiale, retour d'import, retour d'Actualiser). C'est
    exactement par là que les rubriques divergeaient.

    ⚠️ Le tri est insensible à la casse : `sorted()` brut range toutes les
    majuscules avant toutes les minuscules, ce qui expédiait « beamZ » et
    « cameo » à la fin de la liste, après « lightmaXX ».
    """
    lib = {}
    for fx in all_fixtures:
        lib.setdefault(canonical_manufacturer(fx.get("manufacturer")), []).append(fx)
    ordre = {}
    if "Générique" in lib:
        ordre["Générique"] = lib.pop("Générique")
    for cle in sorted(lib, key=lambda s: (s.lower(), s)):
        ordre[cle] = lib[cle]
    return ordre


# ─── TLS : un seul contexte pour tout le réseau sortant ───────────────────────

_SSL_CTX_CACHE = None


def make_ssl_context():
    """Contexte SSL compatible Mac / Windows / PyInstaller.

    On fait confiance à l'UNION des racines :
      1. magasin système - sur Windows il inclut les racines injectées par les
         antivirus à scan HTTPS (Avast, Kaspersky, ESET…) et les proxys
         d'entreprise. Sans elles, leur MITM TLS casse la vérification (alors
         que le navigateur, lui, passe par le magasin système) ;
      2. bundle certifi - indispensable sur macOS où Python n'embarque pas de
         racines système, et complément utile sur Windows.
    La vérification reste ACTIVE : aucun downgrade de sécurité.

    ⚠️ Ne JAMAIS écrire `ssl.create_default_context(cafile=certifi.where())` :
    passer un `cafile` empêche CPython de charger les racines système
    (`create_default_context` ne fait `load_default_certs()` que si aucun
    cafile/capath/cadata n'est fourni). On obtient alors certifi SEUL, ce qui
    a laissé les écrans de licence en erreur SSL derrière un antivirus bien
    après que la mise à jour, elle, ait été réparée (remontée du 12/08/2026).
    """
    global _SSL_CTX_CACHE
    if _SSL_CTX_CACHE is not None:
        return _SSL_CTX_CACHE
    import ssl
    ctx = None
    # Windows : on fait vérifier la chaîne par Windows LUI-MÊME (CryptoAPI,
    # comme Chrome/Edge) via `truststore`. Lire le magasin système depuis
    # Python ne suffit pas toujours : Windows télécharge certaines racines à la
    # demande, et un antivirus/réseau filtrant peut présenter une chaîne que
    # seul CryptoAPI sait valider. Symptôme : « CERTIFICATE_VERIFY_FAILED -
    # unable to get local issuer certificate » à la mise à jour ET au
    # téléchargement du modèle de l'assistant, alors que le navigateur passe
    # (client FuraxX, 3.2.16, 13/11/2026). En cas d'absence ou d'échec, on
    # retombe sur l'union magasin système + certifi ci-dessous.
    import sys as _sys
    if _sys.platform == "win32":
        try:
            import truststore
            ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            _SSL_CTX_CACHE = ctx
            return ctx
        except Exception as e:
            print(f"[SSL] truststore indisponible ({e}) : magasin système + certifi")
            ctx = None
    try:
        ctx = ssl.create_default_context()        # racines système
    except Exception:
        ctx = None
    try:
        import certifi
        if ctx is not None:
            ctx.load_verify_locations(cafile=certifi.where())   # + certifi
        else:
            ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    if ctx is None:
        ctx = ssl.create_default_context()
    _SSL_CTX_CACHE = ctx
    return ctx


# ─── Téléchargement officiel ──────────────────────────────────────────────────

SITE_URL = "https://mystrow.fr/"
# Journal des mises a jour (pages du site, editees a la main), par langue.
CHANGELOG_URLS = {
    "fr": "https://mystrow.fr/nouveautes",
    "en": "https://mystrow.fr/en/whats-new",
    "es": "https://mystrow.fr/es/whats-new",
    "de": "https://mystrow.fr/de/whats-new",
    "pt": "https://mystrow.fr/pt/whats-new",
}

# Page Shop du site (Pack MyStrow + matériel compatible). Remplace la fenêtre
# « Matériel recommandé » depuis le 20/10/2026 : une seule vitrine à tenir à jour.
SHOP_URLS = {
    "fr": "https://mystrow.fr/shop",
    "en": "https://mystrow.fr/en/shop",
    "es": "https://mystrow.fr/es/shop",
    "de": "https://mystrow.fr/de/shop",
    "pt": "https://mystrow.fr/pt/shop",
}

# Point d'entrée officiel du téléchargement : la Cloud Function du site, qui
# redirige vers l'asset GitHub de la dernière version ET enregistre la
# statistique de téléchargement. On ne code donc PAS l'URL GitHub en dur - le
# dialogue d'erreur d'intégrité pointait ainsi sur « MyStrow_Installer.dmg »,
# un nom d'asset qui n'existe plus : bouton en 404 pour tous les utilisateurs
# Mac, précisément au moment où l'application refuse de démarrer.
_DOWNLOAD_REDIRECT = ("https://us-central1-mystrow-907be.cloudfunctions.net"
                      "/download_redirect?p=")


def message_erreur_reseau(exc) -> str:
    """Traduit une exception réseau en phrase que l'utilisateur peut agir.

    Ce qu'on remplace : `<urlopen error [Errno 11001] getaddrinfo failed>`,
    affiché tel quel à un utilisateur en plein show. C'est de l'anglais, c'est
    un numéro, et surtout ça ne dit pas quoi faire - alors que ce cas précis a
    une cause très concrète et très fréquente en salle : **le nom de domaine ne
    se résout pas**, typiquement un portail Wi-Fi qu'il faut encore valider.

    Les cas sont reconnus sur le TEXTE de l'exception, pas seulement sur son
    type : selon la couche qui échoue, la même panne DNS arrive tantôt en
    `socket.gaierror`, tantôt emballée dans une `URLError` dont le `reason`
    porte le message. Ne tester que le type laisserait passer la moitié des cas.
    """
    import socket as _socket

    # `URLError` range la vraie cause dans `.reason` ; c'est elle qui porte le
    # type utile, l'enveloppe ne dit rien.
    cause = getattr(exc, "reason", None) or exc
    texte = f"{exc} {cause}".lower()

    dns = (isinstance(cause, _socket.gaierror)
           or "getaddrinfo" in texte
           or "11001" in texte              # WSAHOST_NOT_FOUND (Windows)
           or "name or service not known" in texte
           or "nodename nor servname" in texte)   # macOS
    if dns:
        return tr("net_err_dns")
    if "ssl" in texte or "certificat" in texte or "handshake" in texte:
        # La cause technique suit la phrase : « SSL refusé » recouvre des pannes
        # sans rapport (racine inconnue d'un antivirus, proxy qui parle HTTP,
        # connexion coupée en plein handshake…) et, sans elle, la photo d'écran
        # d'un client ne permet pas de trancher (Lindthout, 03/10/2026).
        detail = str(getattr(cause, "reason", None) or cause).strip()
        if len(detail) > 140:
            detail = detail[:140] + "…"
        return f"{tr('net_err_ssl')}\n({detail})" if detail else tr("net_err_ssl")
    if "timed out" in texte or "timeout" in texte:
        return tr("net_err_timeout")
    if "refused" in texte or "unreachable" in texte or "10061" in texte:
        return tr("net_err_unreachable")
    return tr("net_err_generic")


def download_url() -> str:
    """URL de téléchargement de l'installeur pour la plateforme courante."""
    if sys.platform == "darwin":
        import platform as _pf
        return _DOWNLOAD_REDIRECT + ("mac" if _pf.machine() == "arm64" else "mac_intel")
    return _DOWNLOAD_REDIRECT + "win"


def fit_button(btn, marge: int = 30):
    """Donne à un bouton une largeur minimale suffisante pour SON texte.

    Les libellés sont traduits (fr/en/es) et souvent préfixés d'un emoji : une
    largeur figée finit toujours par tronquer dans une langue ou une autre, ou
    dès qu'on ajoute un bouton dans la rangée. Mesuré : « 📁 Joindre les logs »
    réclame 242 px et n'en recevait que 120 dans la fenêtre « Soumettre une
    idée » (3 boutons dans 420 px fixes).

    `marge` couvre le rembourrage de la feuille de style et la bordure.
    """
    texte = btn.text()
    if texte:
        btn.setMinimumWidth(btn.fontMetrics().horizontalAdvance(texte) + marge)
    return btn


# ─── Listes déroulantes insensibles à la molette ──────────────────────────────

class ComboSansMolette(QComboBox):
    """QComboBox qui IGNORE la molette.

    Presque toutes nos listes vivent dans une fenêtre défilante. Avec un
    QComboBox standard, faire défiler la page en passant au-dessus d'une liste
    en change la valeur au lieu de scroller - et la liste avale en plus le
    défilement, donc la page ne bouge pas : l'utilisateur insiste, et modifie un
    réglage à chaque cran, sans le moindre retour visuel. Sur l'aiguillage des
    sorties DMX ça réaffecte un univers, sur le patch ça change le profil d'une
    fixture, en pleine prestation.

    `ignore()` laisse l'événement remonter à la zone défilante : la page scrolle
    normalement. La valeur reste réglable au clic et au clavier.

    À utiliser pour TOUTE nouvelle liste déroulante - le seul cas où un
    QComboBox nu se justifie est une liste hors de toute zone défilante, et ça
    ne coûte rien de prendre celle-ci quand même.

    `fleche=True` dessine un chevron à droite : nos feuilles de style
    (`::drop-down { border: none }`) masquent la flèche native, et sans elle
    rien ne dit que la liste se déroule. Réserver ~24 px à droite dans la QSS.
    """

    def __init__(self, *args, fleche=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._fleche = fleche

    def wheelEvent(self, event):
        event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._fleche:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        couleur = "#00d4ff" if (self.underMouse() or self.view().isVisible()) else "#bbbbbb"
        p.setPen(QPen(QColor(couleur), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        cx, cy = self.width() - 14, self.height() / 2
        p.drawPolyline([QPoint(int(cx - 4), int(cy - 2)), QPoint(int(cx), int(cy + 2)),
                        QPoint(int(cx + 4), int(cy - 2))])
        p.end()


# ─── Blocs « canal dédié » (UV / Ambre) ───────────────────────────────────────
# Deux couleurs de la palette REC Lumière ne désignent pas une teinte à
# reconstituer en RVB mais une LED DÉDIÉE de la fixture : « Black Light » = la
# LED UV, « Ambre » = la LED ambre. Poser ces blocs doit piloter CE canal seul,
# à 100 %, et laisser le RVB à zéro - un violet RVB n'excite aucun pigment
# fluorescent, et l'ambre reconstitué en RVB donne un jaune sale à côté de la
# vraie LED. Même logique que les curseurs du plan de feu : ces canaux ne sont
# jamais dérivés du RVB (cf. artnet_dmx, Ambre/Orange pilotés au boost seul).
#
# Chaque bloc liste PLUSIEURS canaux candidats, par ordre de préférence : une
# même LED physique n'a pas le même nom d'un patch à l'autre. La LED ambre d'un
# par 6-en-1 (RVB + Blanc + Ambre + UV) s'appelle « Ambre » dans un profil
# custom, mais « Orange » dans le profil intégré RGBWOUV - et l'import de
# bibliothèque range aussi les emitters ambrés sous « Orange » quand leur teinte
# déclarée penche vers #ff8800. Ne chercher que « Ambre » faisait échouer le
# bloc sur ces fixtures : il retombait sur l'approximation RVB, et le moteur DMX
# extrait alors min(R,V,B) vers le canal W - la LED ambre restait éteinte et
# c'est la BLANCHE qui s'allumait (« l'ambre sort du blanc », remonté en 3.1.79,
# la version qui a introduit ces blocs).
SPECIAL_BLOCK_COLORS = {
    (100,   0, 255): (("UV",    "uv"),),                                # « Black Light »
    (255, 180,  30): (("Ambre", "amber_boost"), ("Orange", "orange_boost")),  # « Ambre »
}

# Teinte d'AFFICHAGE des canaux dédiés (plan de feu). Uniquement du rendu :
# proj.color doit rester la vraie valeur RVB envoyée en DMX, sinon la LED
# rouge/bleue s'allumerait en même temps que la LED dédiée.
SPECIAL_TINTS = {
    "uv":           (136,  68, 255),
    "amber_boost":  (255, 153,   0),
    "orange_boost": (255, 136,   0),
}


def special_block_channel(color, profile=None):
    """(canal_du_profil, attribut_projecteur) si `color` est un bloc dédié.

    Reconnaissance par valeur RVB EXACTE. C'est ce qui fait marcher les shows
    déjà enregistrés : un bloc couleur n'est sérialisé que par sa couleur, il
    n'y a donc aucun drapeau à migrer dans les .tui/.lrec existants. Une teinte
    voisine choisie à la main (violet, orange…) reste du RVB normal.

    `profile` : liste des canaux de la fixture. Le premier candidat qu'elle
    possède gagne. Sans profil, on renvoie le candidat préféré (usage hors
    fixture, comme l'extinction de tous les canaux dédiés).
    """
    if color is None:
        return None
    try:
        key = (color.red(), color.green(), color.blue())
    except AttributeError:
        return None
    candidats = SPECIAL_BLOCK_COLORS.get(key)
    if not candidats:
        return None
    if profile is None:
        return candidats[0]
    for ch_name, attr in candidats:
        if ch_name in profile:
            return (ch_name, attr)
    return None


def apply_special_block(proj, color, intensity):
    """Applique un bloc « canal dédié » (UV / Ambre) sur `proj`.

    Retourne True si le bloc a été traité comme canal dédié - l'appelant ne doit
    alors PAS poser la couleur RVB. Retourne False si la fixture n'a pas ce
    canal : on retombe sur le rendu RVB d'origine (approximation), sinon poser
    un bloc UV sur un PAR RVB l'éteindrait purement et simplement.

    Le niveau du bloc est conservé : sur une fixture à canal Dim, la LED dédiée
    passe DERRIÈRE le master (Dim = proj.level dans le moteur DMX) - la mettre à
    255 avec un dimmer fermé ne donnerait rien.
    """
    spec = special_block_channel(color, getattr(proj, 'dmx_profile', None) or [])
    if not spec:
        return False
    _ch_name, attr = spec
    lvl = max(0, min(100, int(intensity)))
    setattr(proj, attr, int(255 * lvl / 100.0))
    proj.level      = lvl
    proj.base_color = QColor(0, 0, 0)
    proj.color      = QColor(0, 0, 0)
    return True


def clear_special_blocks(proj):
    """Éteint les canaux dédiés qu'un bloc peut allumer (UV, Ambre).

    À appeler quand on pose une couleur NORMALE par un chemin exclusif (boutons
    couleur de la fenêtre EXT, raccourcis clavier) : ces boutons se remplacent
    l'un l'autre, et sans ça « BLACK LIGHT puis ROUGE » sortait rouge **avec**
    l'UV encore allumé. Couvre TOUS les canaux qu'un bloc peut viser, y compris
    `orange_boost` - sur les profils où la LED ambre s'appelle « Orange », c'est
    lui que le bloc Ambre a allumé. Le boost Blanc n'est jamais touché : aucun
    bloc ne le pilote, il reste purement additif.
    """
    for candidats in SPECIAL_BLOCK_COLORS.values():
        for _ch, attr in candidats:
            setattr(proj, attr, 0)


def special_tint_color(proj):
    """Couleur d'affichage d'une fixture allumée uniquement sur un canal dédié.

    Sans ça, un bloc UV affiche la fixture ÉTEINTE dans le plan de feu (son RVB
    est à zéro) alors qu'elle éclaire pour de vrai.
    """
    r = g = b = 0.0
    for attr, (tr, tg, tb) in SPECIAL_TINTS.items():
        f = max(0, min(255, int(getattr(proj, attr, 0) or 0))) / 255.0
        if f <= 0:
            continue
        r += tr * f
        g += tg * f
        b += tb * f
    return QColor(min(255, int(r)), min(255, int(g)), min(255, int(b)))


# === BANDEAU « CONSULTER LE GUIDE » ===

# Bandeau discret en pied de fenêtre renvoyant vers un guide du site.
# Centralisé ici pour que toutes les fenêtres gardent EXACTEMENT la même
# présentation : le style était recopié à la main d'une fenêtre à l'autre, et
# rien n'empêchait une couleur ou une taille de dériver au fil des ajouts.
GUIDE_BANNER_HEIGHT = 20
GUIDE_BANNER_BG     = "#060606"
GUIDE_BANNER_BORDER = "#101010"
GUIDE_BANNER_FG     = "#333"
GUIDE_BANNER_SIZE   = "10px"


def guide_banner(texte: str, url: str) -> QLabel:
    """Bandeau « <texte> → Consulter le guide » cliquable, en pied de fenêtre.

    `texte` est l'accroche, sans la flèche ni la mention du guide : elles sont
    ajoutées ici pour que la formulation reste homogène partout.
    """
    lbl = QLabel(
        tr("core3_003", url=url, GUIDE_BANNER_FG=GUIDE_BANNER_FG, GUIDE_BANNER_SIZE=GUIDE_BANNER_SIZE, texte=texte)
    )
    lbl.setStyleSheet(
        f"background:{GUIDE_BANNER_BG}; padding:0 14px; "
        f"border-top:1px solid {GUIDE_BANNER_BORDER};"
    )
    lbl.setOpenExternalLinks(True)
    lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    lbl.setFixedHeight(GUIDE_BANNER_HEIGHT)
    return lbl


# Variante encadrée verte, à poser EN HAUT de la fenêtre. Le bandeau discret
# ci-dessus se fait oublier - précisément ce qu'on ne veut pas quand le réglage
# se joue pour moitié dans un AUTRE logiciel (le node DMX, OBS, vMix) et que
# rien dans la fenêtre ne peut le montrer. En pied de fenêtre il passait en
# prime sous la barre des tâches sur certaines configurations.
GUIDE_ENCART_BG     = "#161f16"
GUIDE_ENCART_BORDER = "#2a3a2a"
GUIDE_ENCART_FG     = "#888"
GUIDE_ENCART_LINK   = "#44cc88"


def guide_banner_encart(texte: str, url: str, lien: str = tr("core3_004")) -> QLabel:
    """Encart vert « 💡 <texte>  <lien> », centré, à placer en tête de fenêtre.

    `texte` est l'accroche seule ; l'ampoule et le libellé du lien sont ajoutés
    ici pour que les fenêtres qui renvoient vers le site restent identiques.
    """
    lbl = QLabel(
        f'💡  {texte}  '
        f'<a href="{url}" style="color:{GUIDE_ENCART_LINK};'
        f'text-decoration:underline;">{lien}</a>'
    )
    lbl.setAlignment(Qt.AlignCenter)
    lbl.setWordWrap(True)
    lbl.setOpenExternalLinks(True)
    lbl.setStyleSheet(
        f"color:{GUIDE_ENCART_FG}; font-size:11px; background:{GUIDE_ENCART_BG};"
        f" border:1px solid {GUIDE_ENCART_BORDER}; border-radius:5px;"
        f" padding:5px 10px;"
    )
    return lbl


# === RAPPORTS DE DIAGNOSTIC ===

SUPPORT_EMAIL = "nicolas@mystrow.fr"

# Les clients mail tronquent les URL mailto trop longues (et Outlook refuse
# carrément au-delà de ~2000 caractères). On coupe le rapport et on invite à
# coller la version complète, déjà placée dans le presse-papiers.
_MAILTO_BODY_MAX = 1500


def copy_report(text):
    """Place un rapport dans le presse-papiers. Retourne True si non vide."""
    if not text or not text.strip():
        return False
    QApplication.clipboard().setText(text)
    return True


def send_report_email(parent, subject, report, intro=""):
    """Ouvre le client mail de l'utilisateur avec le rapport pré-rempli.

    Le rapport est TOUJOURS copié dans le presse-papiers d'abord : si le client
    mail tronque le corps du message (ou ne s'ouvre pas du tout), l'utilisateur
    a de quoi coller le rapport complet à la main.
    """
    import urllib.parse
    from PySide6.QtGui import QDesktopServices

    report = (report or "").strip()
    copy_report(report)

    body = report
    truncated = len(body) > _MAILTO_BODY_MAX
    if truncated:
        body = body[:_MAILTO_BODY_MAX] + "\n\n[…rapport tronqué - le rapport complet est dans votre presse-papiers, faites Coller ici…]"

    head = intro or "Bonjour,\n\nVoici le rapport de diagnostic généré par MyStrow."
    full = f"{head}\n\nMyStrow {VERSION} - {sys.platform}\n\n--- RAPPORT ---\n{body}\n"

    url = QUrl("mailto:{}?subject={}&body={}".format(
        SUPPORT_EMAIL,
        urllib.parse.quote(f"[MyStrow {VERSION}] {subject}"),
        urllib.parse.quote(full),
    ))
    ok = QDesktopServices.openUrl(url)
    if not ok:
        QMessageBox.information(
            parent, tr("core_send_report"),
            tr("core_mail_failed", mail=SUPPORT_EMAIL))
    elif truncated:
        QMessageBox.information(
            parent, tr("core_send_report"),
            tr("core_report_shortened"))
    return ok
