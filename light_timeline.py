"""
Composants de timeline lumiere : LightClip, ColorPalette, LightTrack
Version complete avec toutes les fonctionnalites:
- Bicolores draggables
- Anti-collision (pas de chevauchement)
- Fades etirables
- Forme d'onde audio style Virtual DJ PRO
- Curseur rouge sur toutes les pistes
- Mode cut (coupe ou on clique)
- Selection multiple multi-pistes avec drag groupe
"""

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QMenu, QComboBox, QDialog, QMessageBox, QInputDialog, QSlider, QApplication,
    QGridLayout, QCheckBox, QTabWidget, QSpinBox, QFrame, QSizePolicy, QToolTip,
    QLineEdit, QWidgetAction, QScrollArea
)
from PySide6.QtCore import Qt, QPoint, QSize, QRect, QMimeData, QTimer

from PySide6.QtGui import (
    QColor, QPainter, QPen, QBrush, QPolygon, QCursor,
    QPixmap, QIcon, QLinearGradient, QDrag, QPainterPath, QFont, QFontMetrics
)

import sys
import copy
import wave
import array
import random
import math
import struct
import time
import re
from pathlib import Path

from i18n import tr, tr_name


def _ffmpeg_exe():
    """Chemin de l'exécutable ffmpeg - voir core.ffmpeg_exe().

    Conservé comme alias : l'IA Lumière en a besoin aussi, la logique a donc
    déménagé dans core plutôt que d'être recopiée.
    """
    from core import ffmpeg_exe
    return ffmpeg_exe()

# Map FR colour name → i18n key (used for both ColorPalette and PalettePanel)
_COLOR_KEYS = {
    "Rouge":          "color_rouge",
    "Rouge vif":      "color_rouge_vif",
    "Orange":         "color_orange",
    "Jaune":          "color_jaune",
    "Lime":           "color_lime",
    "Vert":           "color_vert",
    "Turquoise":      "color_turquoise",
    "Cyan":           "color_cyan",
    "Bleu ciel":      "color_bleu_ciel",
    "Bleu":           "color_bleu",
    "Bleu marine":    "color_bleu_marine",
    "Violet":         "color_violet",
    "Indigo":         "color_indigo",
    "Magenta":        "color_magenta",
    "Rose":           "color_rose",
    "Blanc":          "color_blanc",
    "Blanc chaud":    "color_blanc_chaud",
    "Ambre":          "color_ambre",
    "Black Light":    "color_black_light",
    "Noir":           "color_noir",
}

def _cn(name_fr: str) -> str:
    """Return *name_fr* translated to the current language."""
    key = _COLOR_KEYS.get(name_fr)
    if key is None and "/" in name_fr:   # bicolore « Rouge/Bleu »
        return "/".join(_cn(p) for p in name_fr.split("/"))
    return tr(key) if key else name_fr

def _bicolor_name(a: str, b: str) -> str:
    return f"{_cn(a)} + {_cn(b)}"

try:
    import miniaudio
    HAS_MINIAUDIO = True
except ImportError:
    HAS_MINIAUDIO = False

try:
    from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat
    from PySide6.QtCore import QUrl, QCoreApplication, QEventLoop
    HAS_QAUDIO_DECODER = True
except ImportError:
    HAS_QAUDIO_DECODER = False


# Cache pour BUILTIN_EFFECTS - évite l'import répété dans le paintEvent
_builtin_effects_cache = None

def _get_builtin_effects():
    global _builtin_effects_cache
    if _builtin_effects_cache is None:
        try:
            from effect_editor import BUILTIN_EFFECTS
            _builtin_effects_cache = BUILTIN_EFFECTS
        except Exception:
            _builtin_effects_cache = []
    return _builtin_effects_cache


# ── Colonnes de mémoire réservées aux captures « REC séquence » ────────────────
# Plage haute de colonnes où sont allouées les mémoires REC. L'allocation SAUTE
# toute colonne mappée à un fader AKAI (cf. _alloc_rec_memory_slot) : les mémoires
# REC restent donc invisibles sur le contrôleur, tout en réutilisant l'infra
# mémoire (snapshot, résolution memory_ref, persistance, parité aperçu/show).
# La classification biblio (section « REC ») repose sur le tag mem["_rec"], pas
# sur la colonne - robuste même si l'utilisateur a des mémoires dans cette plage.
REC_MEM_COL_START = 50
REC_MEM_COL_END   = 98   # inclus → 49 colonnes × 8 = 392 slots


_REC_NAME_RE = re.compile(r'^REC \d')


def _is_rec_memory(mem) -> bool:
    """Vrai si la mémoire est une capture REC. Reconnue par le tag `_rec` (posé à
    l'enregistrement) OU, en repli auto-réparant, par un nom « REC n » - ainsi les
    anciennes captures (créées avant le tag) restent classées dans la section REC."""
    if not isinstance(mem, dict):
        return False
    if mem.get("_rec"):
        return True
    return bool(_REC_NAME_RE.match(mem.get("name") or ""))


class LightClip:
    """Un clip de lumiere sur la timeline avec effets et bicolore"""

    def __init__(self, start_time, duration, color, intensity, parent_track):
        self.start_time = start_time  # ms
        self.duration = duration  # ms
        self.color = color  # QColor
        self.color2 = None  # QColor pour bicolore
        self.intensity = intensity  # 0-100
        self.parent_track = parent_track

        # Effets (ancien système)
        self.effect = None
        self.effect_speed = 50
        # Nouveau système : couches d'effets structurées (list[dict])
        self.effect_layers    = []
        self.effect_play_mode = "loop"   # "loop" | "once"
        self.effect_duration  = 0        # secondes (0 = pas de minuteur)
        self.effect_name        = ""       # nom du preset sélectionné dans l'éditeur
        self.effect_target_groups = []  # [] = Tous, sinon liste de lettres ex: ["A","C","F"]

        # Fades
        self.fade_in_duration = 0
        self.fade_out_duration = 0
        # Fondu enchaîné couleur (crossfade) avec le bloc PRÉCÉDENT adjacent de
        # la même piste : sur les `xfade` premières ms du bloc, la couleur morphe
        # de la couleur du bloc précédent vers la sienne (sans passer par le
        # noir), l'intensité étant interpolée aussi. 0 = désactivé.
        self.xfade = 0

        # Mouvement Pan/Tilt (Moving Head uniquement)
        self.pan_start    = 128   # 0-255
        self.tilt_start   = 128
        self.pan_end      = 128
        self.tilt_end     = 128
        self.move_effect  = None  # None | "cercle" | "figure8" | "balayage_h" | "balayage_v" | "aleatoire"
        self.move_speed   = 0.5   # Hz
        self.move_amplitude = 60

        # Stroboscope (0 = désactivé, 1-100 = vitesse)
        self.strobe_speed = 0

        # Position stockee pour interactions souris
        self.x_pos = 0
        self.width_val = 0

        # Clip de séquence (mémoire AKAI)
        self.memory_ref = None    # (mem_col, row) ou None
        self.memory_label = ""    # ex: "A1", "B3"
        self.cue_index = None     # None = cue courant, int = cue fixé (expansion multi-cue)

        # Clip de position lyre
        self.position_preset_idx  = None  # index dans main_window.position_presets
        self.position_preset_name = ""    # nom pour affichage

        # Clip de gobo
        self.gobo_dmx      = None   # valeur DMX du slot de roue (0-255)
        self.gobo_name     = ""     # nom du gobo, pour l'affichage
        self.gobo_rotation = 0      # canal Gobo1Rot (0-255), brut : les plages
                                    # de rotation varient d'une lyre à l'autre,
                                    # on n'invente pas de correspondance nommée


def lerp_qcolor(c1, c2, t):
    """Interpolation linéaire entre deux QColor (t=0 → c1, t=1 → c2)."""
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return QColor(
        int(c1.red()   + (c2.red()   - c1.red())   * t),
        int(c1.green() + (c2.green() - c1.green()) * t),
        int(c1.blue()  + (c2.blue()  - c1.blue())  * t),
    )


def resolve_memory_projectors(mem_ref, cue_index, memories):
    """État projecteurs d'une mémoire (cue courant ou fixé), ou None."""
    if not mem_ref or not memories:
        return None
    col, row = mem_ref[0], mem_ref[1]
    if col >= len(memories) or row >= len(memories[col]):
        return None
    mem = memories[col][row]
    if not mem:
        return None
    cues = mem.get("cues", [])
    if cues:
        ci = cue_index or 0
        return cues[min(ci, len(cues) - 1)].get("projectors", [])
    return mem.get("projectors", [])


# Canaux de faisceau restitués par une mémoire en piste Séquence, avec leur
# valeur de REPOS. Le repos sert de test « la mémoire a-t-elle vraiment réglé ce
# canal ? » - voir le raisonnement dans `apply_seq_memories_htp`.
# ⚠️ Le shutter est ouvert à 255 : son repos n'est pas 0.
# ⚠️ Défini AVANT `SequenceInfoDialog` : le tableau « Contenu séquence » s'en
# sert pour décider si une mémoire règle vraiment un canal. Deux listes de repos
# finiraient par diverger - la fenêtre mentirait sur ce que la restitution fait.
_REPOS_FAISCEAU = {
    "gobo": 0, "gobo_rotation": 0, "gobo2": 0,
    "zoom": 0, "focus": 0, "iris": 0,
    "prism": 0, "prism_rotation": 0,
    "color_wheel": 0, "effects": 0, "speed": 0, "mode_value": 0,
    # Programmes internes : repos = 0, comme `mode_value`. Un canal de macro
    # laissé collé en fin de bloc continuerait à faire tourner un automatisme de
    # l'appareil par-dessus la suite du show.
    "preset1": 0, "preset2": 0, "preset3": 0, "preset4": 0,
    "shutter": 255,
}

# Canaux de faisceau d'une mémoire, dans l'ordre d'affichage du tableau
# « Contenu séquence ». Le libellé est volontairement court : c'est une colonne,
# pas une fiche technique.
_MEM_BEAM_CH = (
    ("gobo",           "Gobo"),
    ("gobo_rotation",  tr("lt3_004")),
    ("gobo2",          "Gobo 2"),
    ("color_wheel",    tr("lt3_008")),
    ("prism",          tr("lt3_010")),
    ("prism_rotation", tr("lt3_012")),
    ("zoom",           "Zoom"),
    ("focus",          "Focus"),
    ("iris",           "Iris"),
    ("shutter",        "Shutter"),
    ("strobe_speed",   "Strobe"),
    ("effects",        tr("lt3_024")),
    ("speed",          tr("lt3_026")),
    ("mode_value",     "Mode"),
    ("preset1",        "Preset 1"),
    ("preset2",        "Preset 2"),
    ("preset3",        "Preset 3"),
    ("preset4",        "Preset 4"),
    ("fan_speed",      tr("lt3_038")),
)

# Canaux de couleur dédiés. À part des précédents parce qu'ils ne partent QUE si
# la mémoire allume le projecteur (cf. `apply_seq_memories_htp`) : les mélanger
# au faisceau laisserait croire qu'un ambre à niveau 0 fait quelque chose.
_MEM_MISC_CH = (
    ("uv",           "UV"),
    ("white_boost",  tr("lt3_040")),
    ("amber_boost",  tr("lt3_042")),
    ("orange_boost", tr("lt3_044")),
)


_MEM_MISC_KEYS = frozenset(k for k, _l in _MEM_MISC_CH)


def mem_ch_repos(key):
    """Valeur de repos d'un canal de mémoire (0 sauf le shutter, ouvert à 255)."""
    return _REPOS_FAISCEAU.get(key, 0)


def memory_state_is_set(ps):
    """La mémoire impose-t-elle quelque chose à CE projecteur ?

    Une mémoire capture l'état de TOUT le rig, y compris les projecteurs qu'elle
    ne vise pas (niveau 0, pan/tilt au centre, canaux au repos) : les lister tous
    noierait l'information. Le test suit exactement ce que la restitution
    applique - niveau, pan/tilt hors centre, canaux bruts, et tout canal de
    faisceau hors repos.

    ⚠️ Les canaux de faisceau font partie du test. Sans eux, une mémoire « juste
    un gobo » (rig éteint, `level` 0 partout) était déclarée vide et la fenêtre
    affichait « n'allume ni ne bouge aucun projecteur » - on en concluait que le
    REC n'avait rien enregistré, alors que le gobo était bien là et bien rejoué
    par un clip Séquence.
    """
    if int(ps.get("level", 0) or 0) > 0:
        return True
    if int(ps.get("pan", 32768) or 32768) != 32768:
        return True
    if int(ps.get("tilt", 32768) or 32768) != 32768:
        return True
    if ps.get("channel_extras"):
        return True
    # Canaux dédiés (UV, Blanc, Ambre, Orange) aussi : une mémoire « juste de
    # l'UV » est une surcouche comme une autre (cf. `compose_memory_params`).
    for _k, _lbl in _MEM_BEAM_CH + _MEM_MISC_CH:
        if _k in ps and int(ps.get(_k) or 0) != mem_ch_repos(_k):
            return True
    return False


def mem_param_repos(key):
    """Repos d'un paramètre de mémoire : centre pour pan/tilt, sinon le canal."""
    if key in ("pan", "tilt"):
        return 32768
    return mem_ch_repos(key)


# Paramètres qu'une mémoire peut porter seule, un par un.
MEM_PARAMS = (("pan", "tilt")
              + tuple(k for k, _l in _MEM_BEAM_CH)
              + tuple(k for k, _l in _MEM_MISC_CH))


# Canaux bruts qui sont de la LUMIÈRE : forcés au curseur dans une mémoire, ils
# suivent le fader de cette mémoire comme le niveau. Les autres canaux bruts
# (Mode, gobo, CTO…) restent des réglages, posés tels quels.
_EXTRAS_LUMIERE = frozenset(("Dim", "Dim2", "W", "UV", "Ambre", "Orange", "Lime"))


def _extra_est_lumiere(ch, profile):
    """Clé de `channel_extras` (type, ou numéro de canal éventuellement en
    chaîne après un aller-retour JSON) désignant un canal de lumière ?"""
    if isinstance(ch, int) or (isinstance(ch, str) and ch.isdigit()):
        n = int(ch)
        return bool(profile) and 1 <= n <= len(profile) and profile[n - 1] in _EXTRAS_LUMIERE
    return ch in _EXTRAS_LUMIERE


def compose_memory_params(states, brights=None, profile=None):
    """Ce que plusieurs mémoires levées imposent ensemble à UN projecteur.

    Une mémoire n'impose que ce qu'elle a enregistré HORS REPOS : juste un
    strobe, juste un gobo, juste une position… Les paramètres restés au repos
    ne sont pas « enregistrés » : ils laissent la main aux autres mémoires.
    C'est ce qui permet de lever une mémoire « strobe » par-dessus un look sans
    recentrer ses lyres, refermer son gobo ou couper son UV.

    `states` : états du projecteur, du plus prioritaire au moins prioritaire.
    Retourne `(params, extras)` :
      - params : {clé: (valeur, rang de la mémoire qui l'impose)} ;
      - extras : canaux bruts fusionnés, canal par canal, même priorité.
    Un paramètre absent de `params` n'est imposé par personne : repos.
    Contrepartie assumée : une mémoire ne peut pas imposer une valeur de
    REPOS par-dessus une autre (lyre pile au centre, gobo ouvert).

    `brights` (fader 0-1 de chaque état, même ordre) + `profile` : les canaux
    bruts de LUMIÈRE (`_EXTRAS_LUMIERE`) sont scalés par le fader de la mémoire
    qui les pose, et une mémoire au fader à 0 ne les pose pas du tout. Sans ça,
    un PC blanc chaud/froid réglé aux curseurs (deux canaux Dim, remonté
    client le 16/10/2026) restait allumé fader baissé, jusqu'au CLEAR.
    """
    params, extras = {}, {}
    for rang, ps in enumerate(states):
        if not isinstance(ps, dict):
            continue
        for k in MEM_PARAMS:
            if k in params or ps.get(k) is None:
                continue
            v = int(ps[k])
            if v != mem_param_repos(k):
                params[k] = (v, rang)
        b = brights[rang] if brights is not None else None
        for ch, v in (ps.get("channel_extras") or {}).items():
            if ch in extras:
                continue
            if b is not None and _extra_est_lumiere(ch, profile):
                if b <= 0:
                    continue
                v = int(int(v) * min(1.0, b))
            extras[ch] = v
    return params, extras


# Familles de paramètres qu'on retire d'un bloc dans « Contenu séquence » :
# « light » = niveau + couleur, « position » = pan ET tilt, « raw » = canaux
# bruts, sinon la clé du canal elle-même (strobe_speed, gobo, uv…).
def memory_param_families(ps):
    """Ce qu'un état de mémoire impose VRAIMENT, famille par famille, dans
    l'ordre d'affichage. Même critère « hors repos » que `memory_state_is_set`."""
    out = []
    if int(ps.get("level", 0) or 0) > 0:
        out.append("light")
    if any(ps.get(k) is not None and int(ps[k]) != 32768 for k in ("pan", "tilt")):
        out.append("position")
    for k, _l in _MEM_BEAM_CH + _MEM_MISC_CH:
        if k in ps and int(ps.get(k) or 0) != mem_ch_repos(k):
            out.append(k)
    if ps.get("channel_extras"):
        out.append("raw")
    return out


def strip_memory_param(ps, fam):
    """Retire une famille de paramètres d'un état de mémoire (cf. ci-dessus)."""
    if fam == "light":
        ps["level"] = 0
        ps["base_color"] = "#000000"
    elif fam == "position":
        # ⚠️ Clés SUPPRIMÉES, pas remises à 32768 : le rappel par pad AKAI
        # (`_apply_memory_to_projectors`) recentrerait la lyre dès que la clé
        # existe. Absente, aucun moteur n'y touche.
        ps.pop("pan", None)
        ps.pop("tilt", None)
    elif fam == "raw":
        ps["channel_extras"] = {}
    elif fam in ps:
        ps[fam] = mem_ch_repos(fam)


# Canal du profil DMX → paramètre de mémoire qui l'alimente. Sert au tableau
# « Contenu séquence » : une colonne par canal que la lyre possède VRAIMENT.
# ⚠️ Un profil sans « Strobe » mais avec « Shutter » strobe quand même : le
# moteur DMX pousse `strobe_speed` dans la bande strobe du shutter.
_PROFILE_TO_MEM = {
    "Strobe": ("strobe_speed",), "Shutter": ("shutter", "strobe_speed"),
    "DimStrobe": ("strobe_speed",),
    "Gobo1": ("gobo",), "Gobo1Rot": ("gobo_rotation",), "Gobo2": ("gobo2",),
    "ColorWheel": ("color_wheel",), "Prism": ("prism",),
    "PrismRot": ("prism_rotation",), "Zoom": ("zoom",), "Focus": ("focus",),
    "Iris": ("iris",), "Effects": ("effects",), "Speed": ("speed",),
    "Mode": ("mode_value",), "Fan": ("fan_speed",),
    "Preset1": ("preset1",), "Preset2": ("preset2",),
    "Preset3": ("preset3",), "Preset4": ("preset4",),
    "UV": ("uv",), "W": ("white_boost",), "Ambre": ("amber_boost",),
    "Orange": ("orange_boost",),
}


def memory_supported_keys(proj):
    """Paramètres de mémoire que ce projecteur sait sortir, d'après son profil."""
    out = set()
    for ch in (getattr(proj, "dmx_profile", None) or []):
        out.update(_PROFILE_TO_MEM.get(ch, ()))
    return out

class MemoryChannelsDialog(QDialog):
    """Édition canal par canal de ce qu'une mémoire impose à UN projecteur.

    Deuxième étage du tableau « Contenu séquence » : ses colonnes Faisceau et
    Divers résument des dizaines de canaux, impossible de les éditer en ligne.
    Ici chaque canal a son curseur, y compris ceux que la mémoire laisse au
    repos - c'est aussi comme ça qu'on AJOUTE un gobo à un projecteur que la
    mémoire ne réglait pas.

    Les canaux bruts (`channel_extras`) sont éditables et supprimables : ils
    priment sur tout le reste au moment de la trame DMX, et un canal brut oublié
    dans une mémoire est exactement ce qui fait tourner l'automatisme d'une
    machine pendant tout le show.
    """

    def __init__(self, parent, ps, proj_name):
        super().__init__(parent)
        from PySide6.QtWidgets import QDialogButtonBox, QFormLayout, QGroupBox

        self._spins      = {}     # clé canal -> QSpinBox
        self._extra_rows = []     # [clé, QSpinBox|None, QWidget]  (None = retiré)

        self.setWindowTitle(tr("lt_seq_info_ch_title", proj=proj_name))
        self.setMinimumSize(420, 560)
        self.setStyleSheet(
            "QDialog { background:#141414; } QLabel { color:#ddd; }"
            "QGroupBox { color:#00d4ff; border:1px solid #2a2a2a; border-radius:4px;"
            "            margin-top:8px; padding-top:8px; }"
            "QGroupBox::title { subcontrol-origin: margin; left:8px; }"
            "QSpinBox, QLineEdit { background:#1e1e1e; color:#e0e0e0;"
            "            border:1px solid #333; padding:2px 4px; }"
        )
        lay = QVBoxLayout(self)

        hint = QLabel(tr("lt_seq_info_ch_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#777; font-size:10px;")
        lay.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border:none; background:transparent; }")
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 6, 0)

        for titre, table in ((tr("lt_seq_info_col_beam"), _MEM_BEAM_CH),
                             (tr("lt_seq_info_col_misc"), _MEM_MISC_CH)):
            box = QGroupBox(titre)
            form = QFormLayout(box)
            form.setContentsMargins(8, 6, 8, 6)
            form.setSpacing(4)
            for key, label in table:
                spin = QSpinBox()
                spin.setRange(0, 255)
                spin.setValue(int(ps.get(key, mem_ch_repos(key)) or 0))
                spin.setToolTip(tr("lt_seq_info_ch_repos", v=mem_ch_repos(key)))
                self._spins[key] = spin
                form.addRow(QLabel(label), spin)
            body_lay.addWidget(box)

        # ── Canaux bruts ──────────────────────────────────────────────────
        self._extras_box = QGroupBox(tr("lt_seq_info_ch_raw"))
        self._extras_lay = QVBoxLayout(self._extras_box)
        self._extras_lay.setContentsMargins(8, 6, 8, 6)
        self._extras_lay.setSpacing(4)
        for key in sorted((ps.get("channel_extras") or {}).keys(), key=str):
            self._add_extra_row(key, ps["channel_extras"][key])
        add_row = QHBoxLayout()
        self._new_key = QLineEdit()
        self._new_key.setPlaceholderText(tr("lt_seq_info_ch_raw_key"))
        self._new_val = QSpinBox()
        self._new_val.setRange(0, 255)
        btn_add = QPushButton("+")
        btn_add.setFixedWidth(28)
        btn_add.clicked.connect(self._add_new_extra)
        add_row.addWidget(self._new_key, 1)
        add_row.addWidget(self._new_val)
        add_row.addWidget(btn_add)
        self._extras_lay.addLayout(add_row)
        body_lay.addWidget(self._extras_box)

        body_lay.addStretch()
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _add_extra_row(self, key, value):
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        spin = QSpinBox()
        spin.setRange(0, 255)
        try:
            spin.setValue(int(value))
        except (TypeError, ValueError):
            spin.setValue(0)
        btn = QPushButton("✖")
        btn.setFixedWidth(26)
        btn.setStyleSheet("QPushButton { background:transparent; color:#f44336; border:0; }")
        btn.setToolTip(tr("lt_seq_info_ch_raw_del"))
        h.addWidget(QLabel(tr("lt_seq_info_ch_raw_lbl", k=key)), 1)
        h.addWidget(spin)
        h.addWidget(btn)

        entry = [key, spin, row]
        self._extra_rows.append(entry)

        def _drop():
            entry[1] = None          # marqué retiré, purgé à la validation
            row.setParent(None)
        btn.clicked.connect(_drop)

        self._extras_lay.insertWidget(len(self._extra_rows) - 1, row)

    def _add_new_extra(self):
        # Un numéro de canal reste écrit en décimal : c'est la forme que prend
        # une clé entière après un aller-retour JSON, et celle que
        # `ArtNetDMX.update_from_projectors` sait relire.
        key = self._new_key.text().strip()
        if not key or any(k == key for k, s, _w in self._extra_rows if s is not None):
            return
        self._add_extra_row(key, self._new_val.value())
        self._new_key.clear()
        self._new_val.setValue(0)

    def apply_to(self, ps):
        """Écrit l'édition dans l'état de mémoire. Retourne True si ça a bougé."""
        change = False
        for key, spin in self._spins.items():
            v = int(spin.value())
            if int(ps.get(key, mem_ch_repos(key)) or 0) != v:
                change = True
            ps[key] = v
        extras = {k: int(s.value()) for k, s, _w in self._extra_rows if s is not None}
        if dict(ps.get("channel_extras") or {}) != extras:
            change = True
        ps["channel_extras"] = extras
        return change


class SequenceInfoDialog(QDialog):
    """Fenêtre « Contenu séquence » d'une mémoire : ce qu'elle impose,
    projecteur par projecteur - et son ÉDITION.

    UNE seule implémentation pour les deux portes d'entrée - le clic droit sur
    un clip Séquence de REC Lumière, et le clic droit sur un pad mémoire de
    l'AKAI. C'est la même mémoire qu'on regarde : deux tableaux séparés
    finiraient par diverger sur les critères de filtrage ou sur ce que
    « supprimer un projecteur » veut dire.

    Volontairement limitée à CE QUE LA MÉMOIRE IMPOSE - pas au résultat final
    sur le câble, qui dépend de ce qui est posé en même temps ailleurs (fusion
    HTP).

    **Toute édition porte sur la mémoire elle-même**, donc sur TOUS les clips
    qui la rappellent ET sur le pad AKAI, et elle part sur disque immédiatement :
    les mémoires ne vivent que dans `~/.maestro_akai_config.json` et le Ctrl+Z de
    REC Lumière ne les couvre pas. D'où la confirmation sur la suppression, seule
    opération qu'on ne rattrape pas à l'œil.

    `intensity` module les niveaux affichés (colonne « Effectif ») : c'est
    l'intensité du clip côté REC Lumière, le fader de la colonne côté pad AKAI.
    `intensity_key` nomme correctement cette modulation dans l'en-tête. Elle ne
    s'édite pas ici - elle n'appartient pas à la mémoire.
    """

    # Colonnes fixes ; viennent ensuite une colonne PAR CANAL (celles que les
    # lyres affichées possèdent, plus celles que la mémoire règle), puis les
    # canaux bruts et le ✖. Tout ce qui suit C_TILT se lit dans `self._cols`.
    C_PROJ, C_GROUP, C_ADDR, C_LEVEL, C_EFF, C_COLOR, C_PAN, C_TILT = range(8)
    _FIXED_COLS = ("proj", "group", "addr", "level", "eff", "color", "pan", "tilt")

    def __init__(self, parent, main_window, memory_ref, cue_index=0, label="",
                 intensity=100, fades=(0, 0),
                 intensity_key="lt_seq_info_intensity", on_change=None):
        super().__init__(parent)
        from PySide6.QtWidgets import (QDialogButtonBox, QTableWidget,
                                       QAbstractItemView)

        self._mw    = main_window
        self._ref   = memory_ref
        self._cue   = cue_index or 0
        self._label = label or (f"MEM {memory_ref[0] + 1}.{memory_ref[1] + 1}"
                                if memory_ref else tr("lt_seq_info_no_mem"))
        self._inten = intensity
        self._fades = fades
        self._inten_key = intensity_key
        self._on_change = on_change     # rafraîchir l'appelant après édition
        self._loading   = False         # garde-fou anti-réentrance sur itemChanged
        self._idxs      = []            # n° de projecteur affiché, par ligne
        self._cols      = list(self._FIXED_COLS)   # clé de chaque colonne
        self._undo      = []            # instantanés des états avant chaque retrait

        self.setWindowTitle(tr("lt_seq_info_title", mem=self._label))
        self.setMinimumSize(1100, 480)
        self.setStyleSheet(
            "QDialog { background:#141414; }"
            "QLabel { color:#e0e0e0; }"
            "QCheckBox { color:#bbb; }"
            "QTableWidget { background:#141414; alternate-background-color:#181818;"
            "               color:#e0e0e0; gridline-color:#242424;"
            "               selection-background-color:#1a3a4a; border:1px solid #333; }"
            "QHeaderView::section { background:#1a1a1a; color:#00d4ff; border:0;"
            "               border-bottom:1px solid #333; padding:4px 6px;"
            "               font-size:11px; }"
        )
        lay = QVBoxLayout(self)

        self._head = QLabel()
        self._head.setTextFormat(Qt.RichText)
        lay.addWidget(self._head)

        # « Cette mémoire envoie : » - une pastille par paramètre réellement
        # imposé, ✖ pour le retirer de TOUS les projecteurs d'un coup (mémoire
        # « que du strobe » : retirer Position et Niveau + couleur).
        self._chips_scroll = QScrollArea()
        self._chips_scroll.setWidgetResizable(True)
        self._chips_scroll.setFixedHeight(40)
        self._chips_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._chips_scroll.setStyleSheet(
            "QScrollArea { border:none; background:transparent; }")
        self._chips_host = QWidget()
        self._chips_host.setObjectName("seq_chips")
        self._chips_host.setStyleSheet("#seq_chips { background:#141414; }")
        self._chips_lay = QHBoxLayout(self._chips_host)
        self._chips_lay.setContentsMargins(0, 2, 0, 2)
        self._chips_lay.setSpacing(6)
        self._chips_scroll.setWidget(self._chips_host)
        lay.addWidget(self._chips_scroll)

        bar = QHBoxLayout()
        self._chk_all = QCheckBox(tr("lt_seq_info_all_rig"))
        self._chk_all.setToolTip(tr("lt_seq_info_all_rig_tip"))
        self._chk_all.toggled.connect(lambda _: self._rebuild())
        bar.addWidget(self._chk_all)
        bar.addSpacing(16)
        # Navigation entre cues d'une mémoire multi-cue : regarder le cue
        # voisin sans fermer/rouvrir la fenêtre. Masquée s'il n'y a qu'un cue.
        nav_css = ("QPushButton { background:#1e1e1e; color:#00d4ff; border:1px solid #333;"
                   "              border-radius:3px; padding:3px 8px; }"
                   "QPushButton:disabled { color:#444; border-color:#282828; }")
        self._btn_cue_prev = QPushButton("◀")
        self._btn_cue_prev.setStyleSheet(nav_css)
        self._btn_cue_prev.setToolTip("Alt+←")
        self._btn_cue_prev.clicked.connect(lambda: self._step_cue(-1))
        self._cmb_cue = QComboBox()
        self._cmb_cue.setMinimumWidth(160)
        self._cmb_cue.setStyleSheet(
            "QComboBox { background:#1e1e1e; color:#e0e0e0; border:1px solid #333;"
            "            border-radius:3px; padding:2px 8px; }"
            "QComboBox QAbstractItemView { background:#1e1e1e; color:#e0e0e0;"
            "            selection-background-color:#1a3a4a; }")
        self._cmb_cue.currentIndexChanged.connect(self._on_cue_combo)
        self._btn_cue_next = QPushButton("▶")
        self._btn_cue_next.setStyleSheet(nav_css)
        self._btn_cue_next.setToolTip("Alt+→")
        self._btn_cue_next.clicked.connect(lambda: self._step_cue(1))
        for w in (self._btn_cue_prev, self._cmb_cue, self._btn_cue_next):
            bar.addWidget(w)
        bar.addStretch()
        self._btn_undo = QPushButton(tr("lt_seq_info_undo"))
        self._btn_undo.setStyleSheet(
            "QPushButton { background:#1e1e1e; color:#ddd; border:1px solid #333;"
            "              border-radius:3px; padding:3px 10px; }"
            "QPushButton:disabled { color:#555; border-color:#282828; }")
        self._btn_undo.setEnabled(False)
        self._btn_undo.clicked.connect(self._undo_last)
        self._btn_undo.setToolTip("Ctrl+Z")
        bar.addWidget(self._btn_undo)
        # Ctrl+Z = « Annuler » de la fenêtre. Elle est modale : le Ctrl+Z de
        # REC Lumière ne l'atteint pas. Pendant la saisie dans une case, c'est
        # l'éditeur de texte qui garde son propre Ctrl+Z (ShortcutOverride).
        from PySide6.QtGui import QShortcut, QKeySequence
        QShortcut(QKeySequence.Undo, self, activated=self._undo_last)
        QShortcut(QKeySequence("Alt+Left"), self, activated=lambda: self._step_cue(-1))
        QShortcut(QKeySequence("Alt+Right"), self, activated=lambda: self._step_cue(1))
        self._btn_del = QPushButton(tr("lt_seq_info_clear_sel"))
        self._btn_del.setToolTip(tr("lt_seq_info_sheet_hint"))
        self._btn_del.setStyleSheet(
            "QPushButton { background:#2a1a1a; color:#f44336; border:1px solid #4a2a2a;"
            "              border-radius:3px; padding:3px 10px; }"
            "QPushButton:disabled { color:#555; border-color:#282828; }")
        self._btn_del.clicked.connect(self._clear_selected_cells)
        bar.addWidget(self._btn_del)
        lay.addLayout(bar)

        self._table = QTableWidget(0, 0)
        self._table.verticalHeader().setVisible(False)
        self._table.setAlternatingRowColors(True)
        # Sélection par CELLULE : un clic sur un titre de colonne prend toute
        # la colonne (« tout le Pan »), Suppr la vide.
        self._table.setSelectionBehavior(QAbstractItemView.SelectItems)
        self._table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.DoubleClicked |
                                    QAbstractItemView.EditKeyPressed |
                                    QAbstractItemView.AnyKeyPressed)
        self._table.setWordWrap(False)
        self._table.itemChanged.connect(self._on_item_changed)
        self._table.cellDoubleClicked.connect(self._on_double_click)
        self._table.itemSelectionChanged.connect(self._sync_del_button)
        self._table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._on_context_menu)
        # Suppr / Retour arrière interceptés AVANT la vue : avec AnyKeyPressed,
        # la touche ouvrirait sinon l'éditeur de la cellule.
        self._table.installEventFilter(self)
        lay.addWidget(self._table, 1)

        self._foot = QLabel()
        self._foot.setWordWrap(True)
        self._foot.setStyleSheet("color:#888; font-size:10px;")
        lay.addWidget(self._foot)

        btns = QDialogButtonBox(QDialogButtonBox.Close)
        btns.rejected.connect(self.reject)
        btns.accepted.connect(self.accept)
        lay.addWidget(btns)

        self._fill_cue_combo()
        self._rebuild()

    # ── Navigation entre cues ─────────────────────────────────────────────

    def _cue_labels(self):
        mems = self._memories()
        if not self._ref or not mems:
            return []
        col, row = self._ref[0], self._ref[1]
        if col >= len(mems) or row >= len(mems[col]) or not mems[col][row]:
            return []
        return [c.get("label") or f"Cue {i + 1}"
                for i, c in enumerate(mems[col][row].get("cues", []))]

    def _fill_cue_combo(self):
        labels = self._cue_labels()
        if labels:
            self._cue = max(0, min(self._cue, len(labels) - 1))
        self._cmb_cue.blockSignals(True)
        self._cmb_cue.clear()
        for i, lbl in enumerate(labels):
            txt = f"{i + 1} / {len(labels)}"
            if lbl != f"Cue {i + 1}":
                txt += f"  ·  {lbl}"
            self._cmb_cue.addItem(f"Cue {txt}")
        if labels:
            self._cmb_cue.setCurrentIndex(self._cue)
        self._cmb_cue.blockSignals(False)
        multi = len(labels) > 1
        for w in (self._btn_cue_prev, self._cmb_cue, self._btn_cue_next):
            w.setVisible(multi)
        self._sync_cue_nav()

    def _sync_cue_nav(self):
        n = self._cmb_cue.count()
        self._btn_cue_prev.setEnabled(self._cue > 0)
        self._btn_cue_next.setEnabled(self._cue < n - 1)

    def _set_cue(self, i):
        n = self._cmb_cue.count()
        if n <= 1 or not (0 <= i < n) or i == self._cue:
            return
        # Une saisie en cours s'applique au cue qu'on quitte, pas au suivant.
        if self._table.state() == self._table.State.EditingState:
            self._table.setFocus()
        self._cue = i
        self._cmb_cue.blockSignals(True)
        self._cmb_cue.setCurrentIndex(i)
        self._cmb_cue.blockSignals(False)
        self._sync_cue_nav()
        self._rebuild()

    def _step_cue(self, delta):
        self._set_cue(self._cue + delta)

    def _on_cue_combo(self, i):
        self._set_cue(i)

    def eventFilter(self, obj, ev):
        from PySide6.QtCore import QEvent
        if (obj is self._table and ev.type() == QEvent.KeyPress
                and ev.key() in (Qt.Key_Delete, Qt.Key_Backspace)
                and self._table.state() != self._table.State.EditingState):
            self._clear_selected_cells()
            return True
        return super().eventFilter(obj, ev)

    # ── Données ───────────────────────────────────────────────────────────

    def _memories(self):
        return getattr(self._mw, 'memories', None)

    def _states(self):
        """États projecteurs du cue regardé - référence VIVE sur la mémoire."""
        return resolve_memory_projectors(self._ref, self._cue, self._memories()) or []

    def _cue_count(self) -> int:
        mems = self._memories()
        if not self._ref or not mems:
            return 0
        col, row = self._ref[0], self._ref[1]
        if col >= len(mems) or row >= len(mems[col]):
            return 0
        mem = mems[col][row]
        return len(mem.get("cues", [])) if mem else 0

    def _set_idxs(self):
        """N° des projecteurs que la mémoire règle réellement."""
        states = self._states()
        projectors = getattr(self._mw, 'projectors', None) or []
        n = min(len(states), len(projectors))
        return [i for i in range(n) if memory_state_is_set(states[i])]

    def _visible_idxs(self):
        """N° des projecteurs affichés - ceux que la mémoire règle, ou tous."""
        if not self._chk_all.isChecked():
            return self._set_idxs()
        # ⚠️ TOUT le patch, pas `min(len(states), …)` : une mémoire enregistrée
        # avant l'ajout d'un projecteur a une liste plus courte que le rig, et
        # la 2e barre LED patchée après le REC n'apparaissait jamais - même
        # « tout le patch » coché. L'entrée manquante est créée à la 1re édition
        # (`_ensure_state`), pas ici : simplement regarder ne modifie rien.
        projectors = getattr(self._mw, 'projectors', None) or []
        return list(range(len(projectors)))

    def _ensure_state(self, idx):
        """Allonge la liste de la mémoire jusqu'au projecteur `idx` (édition
        d'une ligne patchée après le REC). Entrées neutres : niveau 0, pas de
        pan/tilt. Rien à faire si l'entrée existe déjà."""
        states = resolve_memory_projectors(self._ref, self._cue, self._memories())
        if states is None:
            return
        n_proj = len(getattr(self._mw, 'projectors', None) or [])
        while len(states) <= idx < n_proj:
            states.append({"level": 0, "base_color": "#000000"})

    def _proj(self, idx):
        projs = getattr(self._mw, 'projectors', None) or []
        return projs[idx] if idx < len(projs) else None

    def _proj_name(self, idx):
        p = self._proj(idx)
        return (getattr(p, 'name', '') if p is not None else '') or f"#{idx + 1}"

    def _gobo_names(self):
        """{valeur DMX: nom} des gobos du patch - pour lire « 64 Étoile »."""
        if not hasattr(self, '_gobo_cache'):
            try:
                self._gobo_cache = {d: n for d, n, _c
                                    in LibraryPanel._available_gobos(self._mw)}
            except Exception:
                self._gobo_cache = {}
        return self._gobo_cache

    def _channel_cols(self):
        """Canaux à afficher en colonnes : ceux des lyres listées + ceux que la
        mémoire règle (même sur un projecteur sans le canal : la valeur est là,
        il faut pouvoir la voir et la retirer)."""
        states = self._states()
        wanted = set()
        for i in self._idxs:
            wanted |= memory_supported_keys(self._proj(i))
            if i < len(states):
                wanted |= set(memory_param_families(states[i]))
        return [k for k, _l in _MEM_BEAM_CH + _MEM_MISC_CH if k in wanted]

    # ── Construction du tableau ───────────────────────────────────────────

    def _col(self, key):
        return self._cols.index(key) if key in self._cols else -1

    def _set_cell(self, r, c, text, editable=False, dim=False, bg=None, tip=""):
        from PySide6.QtWidgets import QTableWidgetItem
        it = self._table.item(r, c)
        if it is None:
            it = QTableWidgetItem()
            self._table.setItem(r, c, it)
        it.setText(text)
        flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled
        if editable:
            flags |= Qt.ItemIsEditable
        it.setFlags(flags)
        it.setForeground(QColor("#666") if dim else QColor("#e0e0e0"))
        it.setBackground(QBrush(QColor(bg)) if bg else QBrush())
        if c >= len(self._FIXED_COLS) or c in (self.C_LEVEL, self.C_PAN, self.C_TILT):
            it.setTextAlignment(Qt.AlignCenter)
        if tip:
            it.setToolTip(tip)
        return it

    def _rebuild(self):
        """Rejoue le filtre, reconstruit colonnes, lignes puis contenu."""
        from PySide6.QtWidgets import QHeaderView
        self._idxs = self._visible_idxs()
        self._cols = list(self._FIXED_COLS) + self._channel_cols() + ["raw", "del"]
        labels = [tr("lt_seq_info_col_proj"), tr("lt_seq_info_col_group"),
                  tr("lt_seq_info_col_addr"), tr("lt_seq_info_col_level") + " %",
                  tr("lt_seq_info_col_eff"), tr("lt_seq_info_col_color"),
                  "Pan %", "Tilt %"]
        names = dict(_MEM_BEAM_CH + _MEM_MISC_CH)
        labels += [names[k] for k in self._cols[len(self._FIXED_COLS):-2]]
        labels += [tr("lt_seq_info_ch_raw"), ""]
        self._loading = True
        try:
            self._table.clear()
            self._table.setColumnCount(len(self._cols))
            self._table.setHorizontalHeaderLabels(labels)
            self._table.setRowCount(len(self._idxs))
            for r, idx in enumerate(self._idxs):
                self._fill_row(r, idx, create=True)
        finally:
            self._loading = False
        hh = self._table.horizontalHeader()
        for c in range(len(self._cols)):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(self._col("raw"), QHeaderView.Stretch)
        self._table.setColumnHidden(self.C_EFF, (self._inten or 0) == 100)
        self._refresh_header()
        self._sync_del_button()

    def _refresh(self):
        """Réécrit les cellules SANS toucher au jeu de lignes ni de colonnes.

        Une édition qui vide une ligne (niveau à 0, gobo remis au repos) ne doit
        pas la faire disparaître sous le curseur au milieu d'une saisie : le
        filtre n'est rejoué qu'au prochain `_rebuild` - case « tout le patch »,
        pastille, suppression, annulation, réouverture de la fenêtre.
        """
        self._loading = True
        try:
            for r, idx in enumerate(self._idxs):
                self._fill_row(r, idx, create=False)
        finally:
            self._loading = False
        self._refresh_header()

    def _fill_row(self, r, idx, create=False):
        states = self._states()
        # Projecteur patché après le REC : pas encore d'entrée → ligne vide.
        ps = states[idx] if idx < len(states) else {}
        p = self._proj(idx)
        group_display = getattr(self._mw, 'GROUP_DISPLAY', {}) or {}
        supported = memory_supported_keys(p)
        # Pas de profil connu (projecteur sans patch détaillé) : on ne grise
        # rien, faute de savoir.
        unknown_profile = not getattr(p, 'dmx_profile', None)

        lvl   = int(ps.get("level", 0) or 0)
        inten = self._inten or 0
        pan   = ps.get("pan")
        tilt  = ps.get("tilt")

        if p is None:
            addr = "-"
        elif getattr(p, 'universe', 0):
            addr = f"U{getattr(p, 'universe', 0) + 1}·{getattr(p, 'start_address', 1)}"
        else:
            addr = str(getattr(p, 'start_address', 1))
        grp = getattr(p, 'group', '') if p is not None else ''

        it = self._set_cell(r, self.C_PROJ, self._proj_name(idx))
        it.setData(Qt.UserRole, idx)
        self._set_cell(r, self.C_GROUP, group_display.get(grp, grp))
        self._set_cell(r, self.C_ADDR, addr, dim=True)
        self._set_cell(r, self.C_LEVEL, str(lvl), editable=True, dim=lvl <= 0,
                       bg="#1a2a33" if lvl > 0 else None,
                       tip=tr("lt_seq_info_tip_level"))
        self._set_cell(r, self.C_EFF, f"{int(lvl * inten / 100)} %", dim=True)

        col_it = self._set_cell(r, self.C_COLOR, "-", dim=True,
                                tip=tr("lt_seq_info_tip_color"))
        if lvl > 0:
            qc = QColor(ps.get("base_color", "#ffffff"))
            col_it.setText(qc.name())
            col_it.setBackground(qc)
            col_it.setForeground(QColor("#000") if qc.lightness() > 128 else QColor("#fff"))

        for c, v in ((self.C_PAN, pan), (self.C_TILT, tilt)):
            on = v is not None and int(v) != 32768
            self._set_cell(r, c, "" if v is None else str(round(int(v) * 100 / 65535)),
                           editable=True, dim=not on, bg="#1a2a33" if on else None,
                           tip=tr("lt_seq_info_tip_pos"))

        for c in range(len(self._FIXED_COLS), len(self._cols) - 2):
            key = self._cols[c]
            v = int(ps.get(key, mem_ch_repos(key)) or 0)
            repos = mem_ch_repos(key)
            a_le_canal = unknown_profile or key in supported
            if v != repos:
                txt = str(v)
                if key == "gobo" and self._gobo_names().get(v):
                    txt = f"{v} {self._gobo_names()[v]}"
                # Valeur posée sur un projecteur qui n'a pas ce canal : rouge
                # sombre, elle ne sort nulle part - autant la voir et la retirer.
                self._set_cell(r, c, txt, editable=True,
                               bg="#1a2a33" if a_le_canal else "#3a1c1c",
                               tip=tr("lt_seq_info_tip_cell", v=repos))
            elif a_le_canal:
                self._set_cell(r, c, "·", editable=True, dim=True,
                               tip=tr("lt_seq_info_tip_cell", v=repos))
            else:
                self._set_cell(r, c, "", bg="#101010")

        extras = ps.get("channel_extras") or {}
        self._set_cell(r, self._col("raw"),
                       " · ".join(f"{k}={v}" for k, v in extras.items()),
                       bg="#1a2a33" if extras else None,
                       tip=tr("lt_seq_info_tip_beam"))

        if create:
            btn = QPushButton("✖")
            btn.setFixedWidth(28)
            btn.setToolTip(tr("lt_seq_info_del_tip"))
            btn.setStyleSheet(
                "QPushButton { background:transparent; color:#f44336; border:0; }"
                "QPushButton:hover { color:#ff7b72; }")
            btn.clicked.connect(lambda _=False, i=idx: self._delete_projectors([i]))
            self._table.setCellWidget(r, self._col("del"), btn)

    def _refresh_header(self):
        head = [f"<b style='font-size:15px'>{self._label}</b>"]
        cues = self._cue_count()
        if cues > 1:
            head.append(tr("lt_seq_info_cue", n=self._cue + 1, total=cues))
        head.append(tr(self._inten_key, v=self._inten))
        fi, fo = int(self._fades[0] or 0), int(self._fades[1] or 0)
        if fi or fo:
            head.append(tr("lt_seq_info_fades", fi=fi, fo=fo))
        self._head.setText("&nbsp;&nbsp;·&nbsp;&nbsp;".join(head))

        self._rebuild_chips()
        n_set = len(self._set_idxs())
        if n_set:
            self._foot.setText(f"{tr('lt_seq_info_count', n=n_set)} · "
                               f"{tr('lt_seq_info_sheet_hint')}")
        else:
            self._foot.setText(f"{tr('lt_seq_info_empty')} · "
                               f"{tr('lt_seq_info_all_rig_tip')}")

    # ── Paramètres imposés : pastilles, retrait, annulation ──────────────

    def _fam_label(self, fam):
        if fam == "light":
            return tr("lt_seq_info_fam_light")
        if fam == "position":
            return tr("lt_seq_info_col_pos")
        if fam == "raw":
            return tr("lt_seq_info_ch_raw")
        return dict(_MEM_BEAM_CH + _MEM_MISC_CH).get(fam, fam)

    def _families_count(self, idxs=None):
        """{famille: nb de projecteurs qui l'imposent}, dans l'ordre d'affichage."""
        states = self._states()
        idxs = self._set_idxs() if idxs is None else idxs
        count = {}
        for i in idxs:
            if i < len(states):
                for fam in memory_param_families(states[i]):
                    count[fam] = count.get(fam, 0) + 1
        return count

    def _rebuild_chips(self):
        while self._chips_lay.count():
            it = self._chips_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        count = self._families_count()
        lbl = QLabel(tr("lt_seq_info_sends") if count else tr("lt_seq_info_sends_none"))
        lbl.setStyleSheet("color:#888; font-size:11px;")
        self._chips_lay.addWidget(lbl)
        for fam, n in count.items():
            btn = QPushButton(f"{self._fam_label(fam)} · {n}   ✖")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(tr("lt_seq_info_fam_del_tip", p=self._fam_label(fam)))
            btn.setStyleSheet(
                "QPushButton { background:#1a2a33; color:#cfeefa; border:1px solid #2c4a58;"
                "              border-radius:11px; padding:3px 10px; font-size:11px; }"
                "QPushButton:hover { background:#3a1c1c; color:#ff8a80;"
                "                    border-color:#6a2c2c; }")
            btn.clicked.connect(lambda _=False, f=fam: self._strip(f))
            self._chips_lay.addWidget(btn)
        self._chips_lay.addStretch()

    def _push_undo(self):
        # Chaque instantané retient SON cue : annuler après avoir changé de cue
        # doit restaurer le cue modifié (et y revenir), pas écraser celui affiché.
        self._undo.append((self._cue, [copy.deepcopy(ps) for ps in self._states()]))
        self._btn_undo.setEnabled(True)

    def _undo_last(self):
        if not self._undo:
            return
        cue, snap = self._undo.pop()
        if cue != self._cue:
            self._cue = cue
            self._fill_cue_combo()
        # Restauration EN PLACE : les dicts sont des références vives sur la
        # mémoire (clips, pad AKAI) - les remplacer couperait le lien.
        for ps, old in zip(self._states(), snap):
            ps.clear()
            ps.update(old)
        self._btn_undo.setEnabled(bool(self._undo))
        self._save()
        self._rebuild()

    def _strip(self, fam, idxs=None):
        """Retire une famille de paramètres - de TOUT le rig de la mémoire
        par défaut (y compris les projecteurs masqués), sinon de `idxs`."""
        states = self._states()
        idxs = range(len(states)) if idxs is None else idxs
        cibles = [states[i] for i in idxs
                  if i < len(states) and fam in memory_param_families(states[i])]
        if not cibles:
            return
        self._push_undo()
        for ps in cibles:
            strip_memory_param(ps, fam)
        self._save()
        self._rebuild()

    def _cell_family(self, col):
        """Ce que vider une cellule de cette colonne retire (None = rien)."""
        key = self._cols[col] if 0 <= col < len(self._cols) else None
        if key in ("level", "eff", "color"):
            return "light"
        if key in ("pan", "tilt", "raw"):
            return key
        if key in dict(_MEM_BEAM_CH + _MEM_MISC_CH):
            return key
        return None

    def _clear_selected_cells(self):
        """Suppr : remet au repos chaque valeur sélectionnée. La ligne et la
        colonne restent en place (pas de saut sous la souris)."""
        states = self._states()
        todo = []
        for mi in self._table.selectedIndexes():
            r, fam = mi.row(), self._cell_family(mi.column())
            if fam is None or r >= len(self._idxs) or self._idxs[r] >= len(states):
                continue
            ps = states[self._idxs[r]]
            if fam in ("pan", "tilt"):
                if fam in ps:
                    todo.append((ps, fam))
            elif fam in memory_param_families(ps):
                todo.append((ps, fam))
        if not todo:
            return
        self._push_undo()
        for ps, fam in todo:
            if fam in ("pan", "tilt"):
                ps.pop(fam, None)   # cf. `strip_memory_param` : jamais 32768
            else:
                strip_memory_param(ps, fam)
        self._save()
        self._refresh()

    def _on_context_menu(self, pos):
        r = self._table.rowAt(pos.y())
        if r < 0 or r >= len(self._idxs):
            return
        idxs = self._selected_idxs()
        if self._idxs[r] not in idxs:
            idxs = [self._idxs[r]]
        menu = QMenu(self)
        if any(self._cell_family(mi.column()) for mi in self._table.selectedIndexes()):
            menu.addAction(tr("lt_seq_info_clear_sel") + "   (Suppr)",
                           self._clear_selected_cells)
            menu.addSeparator()
        for fam, n in self._families_count(idxs).items():
            txt = tr("lt_seq_info_fam_del", p=self._fam_label(fam))
            if len(idxs) > 1:
                txt += f"  ({n}/{len(idxs)})"
            menu.addAction(txt, lambda f=fam: self._strip(f, idxs))
        if not menu.isEmpty():
            menu.addSeparator()
        menu.addAction(tr("lt_seq_info_del_tip"),
                       lambda: self._delete_projectors(idxs))
        menu.exec(self._table.viewport().mapToGlobal(pos))

    def _sync_del_button(self):
        self._btn_del.setEnabled(any(self._cell_family(mi.column())
                                     for mi in self._table.selectedIndexes()))

    def _selected_idxs(self):
        out = []
        for r in sorted({i.row() for i in self._table.selectedIndexes()}):
            if r < len(self._idxs):
                out.append(self._idxs[r])
        return out

    # ── Édition ───────────────────────────────────────────────────────────

    def _on_item_changed(self, item):
        if self._loading:
            return
        r, col = item.row(), item.column()
        if r >= len(self._idxs) or col >= len(self._cols):
            return
        idx    = self._idxs[r]
        self._ensure_state(idx)
        states = self._states()
        if idx >= len(states):
            return
        ps  = states[idx]
        key = self._cols[col]
        txt = item.text().strip().replace("%", "").replace(",", ".").strip()
        if key == "gobo":
            txt = txt.split(" ")[0]         # « 64 Étoile » → 64

        if key == "level":
            try:
                v = max(0, min(100, int(round(float(txt or 0)))))
            except ValueError:
                self._refresh()
                return
            self._push_undo()
            ps["level"] = v
            # Rallumer un projecteur laissé à 0 le rendrait noir : la capture
            # écrit `base_color` = #000000 dès que le niveau est à 0
            # (cf. `_build_snapshot`). On repart du blanc - la pastille est juste
            # à côté pour choisir mieux.
            if v > 0 and QColor(ps.get("base_color", "#000000")) == QColor("#000000"):
                ps["base_color"] = "#ffffff"
        elif key in ("pan", "tilt"):
            if txt == "":
                # ⚠️ La clé est SUPPRIMÉE, pas remise à 32768 : le rappel par pad
                # AKAI (`_apply_memory_to_projectors`) applique le pan/tilt dès
                # que la clé existe, même au centre - il recentrerait la lyre au
                # lieu de la laisser tranquille. Absente, les deux moteurs
                # l'ignorent.
                self._push_undo()
                ps.pop(key, None)
            else:
                try:
                    pct = max(0.0, min(100.0, float(txt)))
                except ValueError:
                    self._refresh()
                    return
                self._push_undo()
                ps[key] = int(round(pct * 65535 / 100))
        elif key in dict(_MEM_BEAM_CH + _MEM_MISC_CH):
            if txt in ("", "·"):
                v = mem_ch_repos(key)
            else:
                try:
                    v = max(0, min(255, int(round(float(txt)))))
                except ValueError:
                    self._refresh()
                    return
            self._push_undo()
            ps[key] = v
        else:
            return
        self._save()
        self._refresh()

    def _on_double_click(self, r, col):
        if r >= len(self._idxs) or col >= len(self._cols):
            return
        idx    = self._idxs[r]
        key = self._cols[col]
        if key in ("color", "raw"):
            self._ensure_state(idx)
        states = self._states()
        if idx >= len(states):
            return
        ps  = states[idx]

        if key == "color":
            from PySide6.QtWidgets import QColorDialog
            depart = QColor(ps.get("base_color", "#ffffff"))
            if not depart.isValid() or depart == QColor("#000000"):
                depart = QColor("#ffffff")
            c = QColorDialog.getColor(depart, self, tr("lt_seq_info_col_color"))
            if not c.isValid():
                return
            self._push_undo()
            ps["base_color"] = c.name()
            # Une couleur sur un projecteur éteint ne sort pas : la mémoire ne
            # pose couleur et canaux dédiés que si elle l'allume.
            if int(ps.get("level", 0) or 0) <= 0:
                ps["level"] = 100
            self._save()
            self._refresh()
        elif key == "raw":
            snap = [copy.deepcopy(s) for s in states]
            dlg = MemoryChannelsDialog(self, ps, self._proj_name(idx))
            if dlg.exec() == QDialog.Accepted and dlg.apply_to(ps):
                self._undo.append((self._cue, snap))
                self._btn_undo.setEnabled(True)
                self._save()
                self._rebuild()

    def _save(self):
        """Écrit la mémoire sur disque et prévient l'appelant.

        Immédiat : les mémoires ne vivent QUE dans `~/.maestro_akai_config.json`
        et le Ctrl+Z de REC Lumière ne les couvre pas - le filet, c'est le
        bouton « Annuler » de la fenêtre, tant qu'elle est ouverte.
        """
        if self._mw is not None and self._ref:
            if hasattr(self._mw, '_save_akai_config_auto'):
                self._mw._save_akai_config_auto()
            if hasattr(self._mw, '_refresh_memory_pad'):
                self._mw._refresh_memory_pad(self._ref[0], self._ref[1])
        if callable(self._on_change):
            self._on_change()

    # ── Suppression d'un ou plusieurs projecteurs ─────────────────────────

    def _delete_projectors(self, idxs):
        """Retire des projecteurs de la mémoire. True si c'est fait.

        « Retirer » = NEUTRALISER l'entrée, jamais la sortir de la liste :
        celle-ci est indexée par NUMÉRO DE PROJECTEUR (`enumerate` →
        `projectors[i]`), un `pop()` décalerait tout le rig d'un cran.

        L'édition porte sur la mémoire elle-même : elle vaut pour TOUS les clips
        qui la rappellent ET pour le pad AKAI, d'où la confirmation.
        """
        states = self._states()
        idxs = [i for i in idxs if 0 <= i < len(states)]
        if not idxs:
            return False

        quoi = (self._proj_name(idxs[0]) if len(idxs) == 1
                else tr("lt_seq_info_del_n", n=len(idxs)))
        if QMessageBox.question(
                self, tr("lt_seq_info_del_title"),
                tr("lt_seq_info_del_confirm", proj=quoi, mem=self._label),
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel) != QMessageBox.Yes:
            return False

        self._push_undo()
        for i in idxs:
            ps = states[i]
            ps["level"]          = 0
            ps["base_color"]     = "#000000"
            ps["strobe_speed"]   = 0
            ps["channel_extras"] = {}
            for key, _lbl in _MEM_BEAM_CH:
                if key in ps:
                    ps[key] = mem_ch_repos(key)
            for key, _lbl in _MEM_MISC_CH:
                if key in ps:
                    ps[key] = 0
            # ⚠️ Les clés `pan`/`tilt` sont SUPPRIMÉES et non remises à 32768 :
            # le rappel par pad AKAI applique le pan/tilt dès que la clé existe,
            # même au centre - il recentrerait la lyre au lieu de la laisser
            # tranquille. Absente, les deux moteurs l'ignorent.
            ps.pop("pan", None)
            ps.pop("tilt", None)

        self._save()
        self._rebuild()
        return True

def movement_pan_tilt(get, elapsed_s, progress):
    """Pan/tilt 16 bits d'un clip de mouvement - DÉFINITION UNIQUE.

    `get(cle, defaut)` lit le clip, qu'il soit un dict (restitution) ou un objet
    Clip (aperçu de l'éditeur) : les deux moteurs appellent donc exactement le
    même calcul. Ils avaient chacun le leur, et l'aperçu ne connaissait tout
    simplement pas `move_effect` - cercle, figure8, balayage et aléatoire ne
    bougeaient pas du tout en montage et bougeaient en show.

    `elapsed_s` = secondes écoulées depuis le début du clip (mouvements auto),
    `progress`  = 0..1 dans le clip (trajectoire linéaire).
    """
    move_effect = get('move_effect', None)
    move_speed  = get('move_speed', 0.5)
    move_amp    = get('move_amplitude', 60)
    pan_start   = get('pan_start', 128)
    tilt_start  = get('tilt_start', 128)
    pan_end     = get('pan_end', 128)
    tilt_end    = get('tilt_end', 128)

    if move_effect:
        # Effets auto - centre 0-255 (spinbox du dialogue), amplitude 5-120,
        # convertis en 16 bits.
        t        = elapsed_s * move_speed * 2 * math.pi
        ctr_pan  = pan_start  * 257   # 0-255 → 0-65535
        ctr_tilt = tilt_start * 257
        amp_16   = move_amp   * 256   # 5-120 → 1280-30720
        if move_effect == 'cercle':
            pan_val  = ctr_pan  + int(amp_16 * math.cos(t))
            tilt_val = ctr_tilt + int(amp_16 * math.sin(t))
        elif move_effect == 'figure8':
            pan_val  = ctr_pan  + int(amp_16 * math.sin(t))
            tilt_val = ctr_tilt + int(amp_16 * math.sin(2 * t) / 2)
        elif move_effect == 'balayage_h':
            pan_val  = ctr_pan  + int(amp_16 * math.sin(t))
            tilt_val = ctr_tilt
        elif move_effect == 'balayage_v':
            pan_val  = ctr_pan
            tilt_val = ctr_tilt + int(amp_16 * math.sin(t))
        elif move_effect == 'aleatoire':
            pan_val  = ctr_pan  + int(amp_16 * 0.6 * math.sin(t * 1.0) +
                                      amp_16 * 0.4 * math.sin(t * 1.7 + 1.3))
            tilt_val = ctr_tilt + int(amp_16 * 0.6 * math.cos(t * 0.8 + 0.7) +
                                      amp_16 * 0.4 * math.cos(t * 2.1 + 2.5))
        else:
            pan_val, tilt_val = ctr_pan, ctr_tilt
    else:
        # Trajectoire linéaire - valeurs 16 bits (PanTiltPad, 0-65535)
        p = max(0.0, min(1.0, progress))
        pan_val  = int(pan_start  + (pan_end  - pan_start)  * p)
        tilt_val = int(tilt_start + (tilt_end - tilt_start) * p)

    return (max(0, min(65535, int(pan_val))),
            max(0, min(65535, int(tilt_val))))


def clip_has_movement(get):
    """Vrai si le clip porte un mouvement pan/tilt (auto ou trajectoire)."""
    return bool(get('move_effect', None)) or any(
        get(k, 128) != 128 for k in ('pan_start', 'pan_end', 'tilt_start', 'tilt_end'))


def reset_beam_channels(projectors, blackout=False):
    """Ramène au repos TOUT ce qu'une restitution a pu poser sur le faisceau.

    À l'arrêt d'une timeline (fin du dernier clip, fin du média, pause,
    changement de ligne, sortie du mode « Play Lumiere », STOP), le moteur DMX
    continue d'émettre l'état des `Projector` 25 fois par seconde. Or les seuls
    arrêts qui nettoyaient quoi que ce soit remettaient `level`/`color` à zéro -
    et rien d'autre. Tous les canaux de faisceau posés par le dernier clip
    restaient donc collés jusqu'au prochain CLEAR :

    - `channel_extras` (canaux bruts) : c'est LE symptôme client. Un « jeu de
      lumière » dont le mode auto/son est un canal brut posé par une mémoire de
      la piste Séquence continuait de tourner indéfiniment après la fin du
      morceau - le niveau à 0 n'y change rien, ces machines ignorent le dimmer
      dans leurs modes internes. « Faut faire clear partout pour stopper. »
    - `strobe_speed`, `gobo`, `prism`, `color_wheel`, `shutter`, `uv`/blanc/
      ambre/orange : même mécanique, symptômes plus discrets (gobo qui reste,
      strobe qui déborde sur le média suivant).

    Le pan/tilt est volontairement EXCLU : recentrer les lyres à chaque arrêt de
    séquence les ferait sauter au milieu de la course entre deux morceaux
    (cf. la plainte « la lyre part au centre en fin d'effet »).

    `blackout=True` éteint en plus le projecteur - réservé aux arrêts qui
    noircissaient déjà (fin de timeline, pause).
    """
    for p in projectors:
        for _attr, _repos in _REPOS_FAISCEAU.items():
            setattr(p, _attr, _repos)
        p.strobe_speed = 0
        p.uv = p.white_boost = p.amber_boost = p.orange_boost = 0
        p.channel_extras = {}
        if blackout:
            p.level      = 0
            p.base_color = QColor("black")
            p.color      = QColor("black")


# ── Mode hybride : la restitution ne prend QUE ce que ses blocs pilotent ─────
# `apply_timeline_to_dmx` repart d'un rig noir à chaque image : c'est ce qui
# fait qu'un bloc s'éteint tout seul à sa fin. Appliqué à TOUT le parc, ça
# effaçait aussi l'éclairage tenu à la main, même entre deux blocs : « je monte
# au fader, ça s'allume une demi-seconde puis ça se coupe, la REC prend le
# lead ». Sur le fil DMX, la couche pads + faders survivait (reposée avant
# chaque envoi), mais le plan 2D, la 3D et la tablette tombaient au noir, et
# tout réglage hors pads (clic sur le plan 2D, tablette, curseurs) disparaissait
# pour de bon.
#
# On compare donc, attribut par attribut, le rig avant et après l'image : ce que
# la timeline a réellement posé lui appartient, le reste est rendu tel quel. Ce
# qu'elle prend est mémorisé (valeur manuelle d'avant) et rendu quand elle le
# lâche - fin du bloc, pause, arrêt.
_HYB_LUMIERE = ("level", "color", "base_color", "color_wheel",
                "uv", "white_boost", "amber_boost", "orange_boost")
_HYB_POSITION = ("pan", "tilt")
_HYB_ATTRS = (_HYB_LUMIERE + _HYB_POSITION
              + ("strobe_speed", "channel_extras")
              + tuple(a for a in _REPOS_FAISCEAU if a != "color_wheel"))


def _hyb_copie(v):
    if isinstance(v, QColor):
        return QColor(v)
    if isinstance(v, dict):
        return dict(v)
    return v


def hyb_snapshot(p):
    """État de show d'un projecteur : les attributs que la restitution écrit."""
    return {a: _hyb_copie(getattr(p, a)) for a in _HYB_ATTRS if hasattr(p, a)}


def _hyb_au_repos(a, v):
    if a in ("color", "base_color"):
        return v is None or (v.red() == 0 and v.green() == 0 and v.blue() == 0)
    if a == "channel_extras":
        return not v
    if a in _REPOS_FAISCEAU:
        return v == _REPOS_FAISCEAU[a]
    return not v   # level, strobe, UV, blanc, ambre, orange : repos = 0


def hyb_merge(projectors, avant, tenus, forces=None, collants=False,
              garder_position=False):
    """Fusionne la sortie de la timeline avec l'état manuel d'avant l'image.

    `avant`  : `hyb_snapshot` de chaque projecteur, pris AVANT la remise au noir.
    `tenus`  : {idx: {attr: valeur manuelle}} - ce que la timeline tient.
               Modifié en place, il persiste d'une image à l'autre.
    `forces` : {idx: attrs} pris d'office même au repos (bloc couleur noir ou
               en fondu, verrous Position / Gobo, projecteurs d'une mémoire).
    `collants` : un effet tourne. Un chenillard passe par le noir : ce qu'il
               tient, il le garde jusqu'à son arrêt, sinon le look manuel
               réapparaîtrait une image sur deux.
    `garder_position` : un bloc est actif. Le pan/tilt n'a pas de repos, on
               le détecte au mouvement - une lyre arrivée sur sa position ne
               bouge plus, elle ne doit pas pour autant repartir sur la
               position manuelle tant que le bloc dure.
    """
    forces = forces or {}
    for i, p in enumerate(projectors):
        if i >= len(avant):
            break
        av = avant[i]
        held = tenus.get(i, {})
        pris = set(forces.get(i, ()))
        for a in av:
            v = getattr(p, a)
            if a in _HYB_POSITION:
                if v != av[a] or (garder_position and a in held):
                    pris.add(a)
            elif not _hyb_au_repos(a, v):
                pris.add(a)
            if collants and a in held:
                pris.add(a)
        # La lumière va d'un bloc : la couleur de la timeline sur le niveau
        # manuel donnerait un mélange que personne n'a programmé.
        if pris & set(_HYB_LUMIERE):
            pris |= {a for a in _HYB_LUMIERE if a in av}
        for a in av:
            if a in pris:
                if a not in held:
                    held[a] = av[a]
            else:
                setattr(p, a, _hyb_copie(held.pop(a) if a in held else av[a]))
        if held:
            tenus[i] = held
        else:
            tenus.pop(i, None)


def hyb_rendre(projectors, tenus):
    """La timeline s'arrête : rendre à la main tout ce qu'elle tenait."""
    for i, held in list(tenus.items()):
        if i < len(projectors):
            for a, val in held.items():
                setattr(projectors[i], a, _hyb_copie(val))
    tenus.clear()


def apply_seq_memories_htp(entries, memories, projectors, main_win,
                           lock_pantilt_idxs=None, lock_gobo_idxs=None):
    """
    Applique une ou plusieurs mémoires de séquence en HTP sur les projecteurs.

    HTP = « highest takes precedence » : pour chaque projecteur, la mémoire qui
    l'allume le plus fort gagne (couleur, niveau, pan/tilt, strobe, canaux
    bruts). Les mémoires qui touchent des projecteurs disjoints s'empilent donc
    naturellement ; sur un projecteur partagé, la plus lumineuse l'emporte -
    aucun mélange additif (deux couches ne virent pas au blanc).

    UNE seule fonction pour l'aperçu (timeline_editor) ET la restitution
    (sequencer) : c'est ce qui garantit qu'un show rejoué est identique à ce
    qu'on a réglé dans l'éditeur.

    `entries` : liste de dicts {memory_ref, cue_index, brightness(0..1)}.
    """
    # 1) Résoudre chaque mémoire en (état projecteurs, luminosité)
    resolved = []
    for e in entries:
        ps_list = resolve_memory_projectors(
            e.get("memory_ref"), e.get("cue_index"), memories)
        if ps_list:
            resolved.append((ps_list, e.get("brightness", 1.0)))
    if not resolved:
        return

    # 2) Fusion HTP : par projecteur, garder la contribution la plus lumineuse
    merged = {}   # idx -> (niveau_effectif, ps, brightness)
    couches = {}  # idx -> [(niveau_effectif, brightness, ps)] toutes mémoires
    for ps_list, brightness in resolved:
        for i, ps in enumerate(ps_list):
            if i >= len(projectors):
                continue
            eff = ps.get("level", 0) * brightness
            couches.setdefault(i, []).append((eff, brightness, ps))
            cur = merged.get(i)
            if cur is None or eff > cur[0]:
                merged[i] = (eff, ps, brightness)

    # 3) Application
    fx_ids = getattr(main_win, '_fx_clip_ids', None)
    for i, (_eff, ps, brightness) in merged.items():
        proj = projectors[i]
        # Pan/tilt, strobe, faisceau, canaux bruts : paramètre par paramètre,
        # chaque mémoire ne pose que ce qu'elle a enregistré HORS REPOS (cf.
        # `compose_memory_params`, même règle que les pads en live). Priorité à
        # la plus lumineuse, puis au fader le plus haut. Une mémoire « juste un
        # strobe » posée sur un look le fait donc stroboscoper ; avant, la
        # mémoire qui allumait le plus fort imposait SON strobe (0) et ses
        # canaux bruts à tout le monde.
        #
        # Une mémoire POSE, elle n'EFFACE pas ce qu'une autre piste a posé :
        # un clip Séquence n'est qu'une piste parmi d'autres, empilée sur les
        # pistes Couleur, Gobo et Position qui tournent juste avant nous. Une
        # mémoire capture TOUT le rig, canaux au repos compris : appliquée
        # telle quelle, elle remettrait le gobo de la piste Gobo à zéro
        # (régression 3.1.79 sur l'UV et l'ambre). Contrepartie assumée : en
        # piste Séquence, une mémoire ne peut pas RETIRER un gobo ni recentrer
        # une lyre, seulement en poser. Pour effacer, la piste dédiée.
        #
        # Deux verrous explicites priment : un clip de la piste Position actif
        # (pan/tilt), un clip de la piste Gobo actif (gobo + rotation).
        ordre = sorted(couches.get(i, []), key=lambda t: (t[0], t[1]), reverse=True)
        params, extras = compose_memory_params(
            [c[2] for c in ordre], brights=[c[1] for c in ordre],
            profile=getattr(proj, 'dmx_profile', None))
        _pt_verrou = bool(lock_pantilt_idxs and i in lock_pantilt_idxs)
        _gobo_verrou = bool(lock_gobo_idxs and i in lock_gobo_idxs)
        for _attr, (_v, _rang) in params.items():
            if _attr in _MEM_MISC_KEYS:
                _v = int(_v * ordre[_rang][1])   # scalés par la luminosité du clip
            if _pt_verrou and _attr in ("pan", "tilt"):
                continue
            if _gobo_verrou and _attr in ("gobo", "gobo_rotation"):
                continue
            setattr(proj, _attr, _v)
        # Le strobe, lui, s'éteint quand plus personne ne le pose : c'est de la
        # lumière, pas un réglage de faisceau qu'une autre piste aurait posé.
        if "strobe_speed" not in params:
            proj.strobe_speed = 0
        proj.channel_extras = extras
        if ps.get("level", 0) > 0:
            lvl = int(ps["level"] * brightness)
            base = QColor(ps["base_color"])
            # Canaux dédiés (UV, Blanc, Ambre, Orange) : leur REMISE À ZÉRO se
            # fait DANS ce bloc, jamais au-dessus (au-dessus, on ne pose que
            # des valeurs hors repos).
            #
            # Une mémoire capture l'état de TOUS les projecteurs, y compris ceux
            # qu'elle ne vise pas - ils y figurent avec level 0 et sans clé
            # `uv`. Appliqués inconditionnellement (régression 3.1.79), ces
            # `setattr(proj, attr, 0)` s'exécutaient donc sur tout le rig dès
            # qu'une piste Séquence était active, et remettaient à zéro l'UV ou
            # l'Ambre posés juste avant par un bloc de la piste couleur - lequel
            # met le RVB à zéro par conception (cf. core.apply_special_block).
            # Résultat : bloc « Black Light » ou « Ambre » totalement muet,
            # projecteur éteint. Ici, une mémoire ne peut effacer ces canaux que
            # lorsqu'elle allume réellement le projecteur, donc qu'elle en
            # définit l'état complet - ce que fait déjà la couleur RVB.
            # Sauf si une mémoire levée avec elle les pose (posés plus haut).
            for _attr in ("uv", "white_boost", "amber_boost", "orange_boost"):
                if _attr in params:
                    continue
                setattr(proj, _attr, int(ps.get(_attr, 0) * brightness))
            proj.level = lvl
            proj.base_color = base
            proj.color = QColor(
                int(base.red()   * lvl / 100.0),
                int(base.green() * lvl / 100.0),
                int(base.blue()  * lvl / 100.0),
            )
            if hasattr(main_win, '_update_color_wheel'):
                main_win._update_color_wheel(proj, base)
            if fx_ids is not None and hasattr(fx_ids, 'add'):
                fx_ids.add(id(proj))


def scope_layers_to_groups(layers, groups):
    """Restreint chaque couche d'effet aux `groups` (lettres) du clip.

    Sert à cloisonner les pistes Effet lors de leur FUSION (superposition) : sans
    ça, une couche « Tous » d'un effet (ex. couleur sur A,B) déborde sur les
    groupes d'un autre effet fusionné (ex. lyre sur D) → la lyre se fait flasher.

    L'assignation de groupe du clip est AUTORITAIRE : une couche qui porte déjà
    son propre `target_groups` (ex. les 8 groupes hérités de la définition de
    l'effet) est INTERSECTÉE avec les groupes du clip. Sinon, en multi-piste
    (où le filtre projecteur `cfg.target_groups` devient l'union et ne cloisonne
    plus), un effet assigné à un seul groupe débordait sur tous les projos ciblés.
    En mono-piste ce garde-fou était masqué par le filtre projecteur, d'où un bug
    visible « uniquement avec plusieurs pistes effet, uniquement dans le show ».
    L'intersection ne doit jamais retomber sur une liste vide (= « Tous » dans le
    moteur) : dans ce cas on force les groupes du clip. Parité aperçu/show.
    """
    if not groups:
        return list(layers)
    gset = set(groups)
    out = []
    for l in layers:
        l = dict(l)
        preset = l.get('target_preset', 'Tous')
        # Cible « Sélection » : elle vise des projecteurs PRÉCIS et prime sur le
        # groupe du clip → on ne la cloisonne surtout pas (sinon la sélection
        # serait vidée si elle sort du périmètre du clip).
        if preset == 'Selection':
            out.append(l)
            continue
        existing = l.get('target_groups')
        if existing:
            # Couche déjà restreinte → intersecter avec les groupes du clip.
            inter = [g for g in existing if g in gset]
            l['target_groups'] = inter if inter else list(groups)
        elif preset in ('Tous', 'Pair', 'Impair', '', None):
            # Couche générique → la cloisonner aux groupes du clip.
            l['target_groups'] = list(groups)
        elif preset not in gset:
            # Preset = un groupe précis hors périmètre du clip → forcer le clip.
            l['target_groups'] = list(groups)
        out.append(l)
    return out


def xfade_obj_get(clip, key, default=None):
    """Accesseur `xfade_resolve` pour un LightClip (objet). Mappe start→start_time."""
    if key == 'start':
        return getattr(clip, 'start_time', default)
    return getattr(clip, key, default)


def xfade_dict_get(clip, key, default=None):
    """Accesseur `xfade_resolve` pour un clip sérialisé (dict)."""
    return clip.get(key, default)


def _xfade_morph(left, right, p, get):
    """Interpole (couleur, couleur2, intensité) du bloc `left` vers `right` à p∈[0,1].

    `color2` n'est renvoyé que si au moins un des deux blocs est bicolore (on
    conserve alors la structure bicolore pendant le morph)."""
    def _col(clip, key):
        v = get(clip, key, None)
        if v is None:
            return None
        return v if isinstance(v, QColor) else QColor(v)

    lc1 = _col(left,  'color') or QColor("black")
    rc1 = _col(right, 'color') or QColor("black")
    li  = get(left,  'intensity', 100)
    ri  = get(right, 'intensity', 100)

    color     = lerp_qcolor(lc1, rc1, p)
    intensity = int(li + (ri - li) * p)

    lc2 = _col(left,  'color2')
    rc2 = _col(right, 'color2')
    color2 = None
    if lc2 is not None or rc2 is not None:
        color2 = lerp_qcolor(lc2 or lc1, rc2 or rc1, p)
    return color, color2, intensity


def xfade_resolve(active_clip, prev_clip, next_clip, current_time, get):
    """Résout un fondu enchaîné couleur CENTRÉ sur la jointure entre 2 blocs.

    Le champ `xfade` (ms) est porté par le bloc de DROITE d'une jointure. Le
    fondu est centré sur la coupe : il s'étale de `jointure - xfade/2` à
    `jointure + xfade/2` (moitié sur chaque bloc), la couleur ET l'intensité
    morphant du bloc gauche vers le bloc droit sans passer par le noir.

    `active_clip` = le bloc actif ce frame (celui que le moteur a sélectionné).
    On teste sa TÊTE (jointure avec `prev_clip`, si active porte un xfade) et sa
    QUEUE (jointure avec `next_clip`, si next porte un xfade). Renvoie
    (color, color2, intensity) ou None hors zone de fondu. Sert les DEUX moteurs
    (aperçu éditeur + show) - parité obligatoire.
    """
    start = get(active_clip, 'start', 0)
    dur   = get(active_clip, 'duration', 0)
    end   = start + dur

    # ── TÊTE : la jointure gauche (active_clip morphe DEPUIS prev_clip) ──
    x_head = (get(active_clip, 'xfade', 0) or 0)
    if x_head > 0 and prev_clip is not None:
        p_end = get(prev_clip, 'start', 0) + get(prev_clip, 'duration', 0)
        if abs(p_end - start) <= 5:  # adjacent
            half = x_head / 2.0
            if current_time <= start + half:  # moitié droite du fondu, sur active
                p = (current_time - (start - half)) / x_head   # 0.5 → 1.0
                return _xfade_morph(prev_clip, active_clip, p, get)

    # ── QUEUE : la jointure droite (active_clip morphe VERS next_clip) ──
    if next_clip is not None:
        x_tail = (get(next_clip, 'xfade', 0) or 0)
        if x_tail > 0:
            n_start = get(next_clip, 'start', 0)
            if abs(end - n_start) <= 5:  # adjacent
                half = x_tail / 2.0
                if current_time >= n_start - half:  # moitié gauche du fondu, sur active
                    p = (current_time - (n_start - half)) / x_tail   # 0.0 → 0.5
                    return _xfade_morph(active_clip, next_clip, p, get)

    return None


class _ColorSwatch(QPushButton):
    """Bouton couleur avec rendu premium - gradient + shine."""

    S = 46   # taille en px

    def __init__(self, color1, color2=None, label="", parent=None):
        super().__init__(parent)
        self.c1 = color1
        self.c2 = color2   # None = couleur simple, sinon bicolore
        self.setFixedSize(self.S, self.S)
        self.setToolTip(label)
        self.setCursor(QCursor(Qt.OpenHandCursor))
        self._hovered = False
        self.setStyleSheet("QPushButton { border: none; background: transparent; padding: 0px; }")

    def enterEvent(self, e):
        self._hovered = True;  self.update()

    def leaveEvent(self, e):
        self._hovered = False; self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        S = self.S
        r = 9    # rayon coins

        path = QPainterPath()
        path.addRoundedRect(0, 0, S, S, r, r)
        p.setClipPath(path)

        # Fond (couleur ou bicolore)
        if self.c2:
            p.fillRect(0, 0, S // 2, S, self.c1)
            p.fillRect(S // 2, 0, S - S // 2, S, self.c2)
            # Ligne séparatrice subtile
            p.setPen(QPen(QColor(0, 0, 0, 80), 1))
            p.drawLine(S // 2, 0, S // 2, S)
        else:
            p.fillRect(0, 0, S, S, self.c1)

        # Dégradé brillance (haut → bas)
        grad = QLinearGradient(0.0, 0.0, 0.0, float(S))
        grad.setColorAt(0.0,  QColor(255, 255, 255, 70))
        grad.setColorAt(0.45, QColor(255, 255, 255, 0))
        grad.setColorAt(1.0,  QColor(0,   0,   0,  55))
        p.fillRect(0, 0, S, S, QBrush(grad))

        # Shine coin haut-gauche
        shine = QLinearGradient(0.0, 0.0, float(S) * 0.65, float(S) * 0.45)
        shine.setColorAt(0.0, QColor(255, 255, 255, 80))
        shine.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(0, 0, int(S * 0.7), int(S * 0.5), QBrush(shine))

        # Bord intérieur
        p.setClipRect(self.rect())
        _noir = self.c2 is None and self.c1 == QColor(0, 0, 0)
        if self._hovered:
            p.setPen(QPen(QColor(255, 255, 255, 220), 2))
        elif _noir:
            # Noir sur le fond #111 de la palette : sans contour, la pastille
            # est invisible.
            p.setPen(QPen(QColor(110, 110, 110), 1))
        else:
            p.setPen(QPen(QColor(0, 0, 0, 90), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(1, 1, S - 2, S - 2, r - 1, r - 1)

        # Glow hover (halo extérieur)
        if self._hovered and not _noir:
            glow_c = QColor(self.c1)
            glow_c.setAlpha(120)
            p.setPen(QPen(glow_c, 3))
            p.drawRoundedRect(0, 0, S, S, r, r)

        p.end()


class ColorPalette(QWidget):
    """Palette de couleurs draggable - flow layout auto-wrap selon la largeur fenetre."""

    _SPACING = 5
    _MARGIN  = 6

    def __init__(self, parent_editor):
        super().__init__()
        self.parent_editor = parent_editor
        self.setStyleSheet("background: #111111; border-top: 1px solid #252525;")

        # ── Couleurs simples ─────────────────────────────────────────
        self.colors = [
            (_cn("Rouge"),         QColor(255,   0,   0)),
            (_cn("Rouge vif"),     QColor(255,   0,   0)),
            (_cn("Orange"),        QColor(255, 140,  20)),
            (_cn("Jaune"),         QColor(255, 230,   0)),
            (_cn("Lime"),          QColor(140, 255,   0)),
            (_cn("Vert"),          QColor( 30, 210,  60)),
            (_cn("Turquoise"),     QColor(  0, 200, 140)),
            (_cn("Cyan"),          QColor(  0, 220, 255)),
            (_cn("Bleu ciel"),     QColor( 80, 170, 255)),
            (_cn("Bleu"),          QColor( 50, 110, 255)),
            (_cn("Bleu marine"),   QColor( 20,  50, 200)),
            (_cn("Violet"),        QColor(160,  30, 255)),
            (_cn("Indigo"),        QColor( 90,   0, 200)),
            (_cn("Magenta"),       QColor(255,  20, 210)),
            (_cn("Rose"),          QColor(255,  80, 160)),
            (_cn("Blanc"),         QColor(255, 255, 255)),
            (_cn("Blanc chaud"),   QColor(255, 220, 160)),
            (_cn("Ambre"),         QColor(255, 180,  30)),
            (_cn("Black Light"),   QColor(100,   0, 255)),
            # Noir : en mode hybride, la REC ne touche pas à ce qu'aucun bloc
            # ne pilote. Le noir n'est donc plus « le fond » d'une piste : il
            # faut un bloc pour l'imposer (cf. light_timeline.hyb_merge).
            (_cn("Noir"),          QColor(  0,   0,   0)),
        ]

        # ── Bicolores ────────────────────────────────────────────────
        self.bicolors = [
            (_bicolor_name("Rouge","Bleu"),         QColor(255,  45,  45), QColor( 50, 110, 255)),
            (_bicolor_name("Rouge","Cyan"),         QColor(255,  45,  45), QColor(  0, 220, 255)),
            (_bicolor_name("Rouge","Violet"),       QColor(255,  45,  45), QColor(160,  30, 255)),
            (_bicolor_name("Rouge","Orange"),       QColor(255,  45,  45), QColor(255, 140,  20)),
            (_bicolor_name("Rouge","Rose"),         QColor(255,  45,  45), QColor(255,  80, 160)),
            (_bicolor_name("Rouge","Blanc"),        QColor(255,  45,  45), QColor(255, 255, 255)),
            (_bicolor_name("Orange","Bleu"),        QColor(255, 140,  20), QColor( 50, 110, 255)),
            (_bicolor_name("Orange","Violet"),      QColor(255, 140,  20), QColor(160,  30, 255)),
            (_bicolor_name("Jaune","Violet"),       QColor(255, 230,   0), QColor(160,  30, 255)),
            (_bicolor_name("Jaune","Bleu"),         QColor(255, 230,   0), QColor( 50, 110, 255)),
            (_bicolor_name("Vert","Rouge"),         QColor( 30, 210,  60), QColor(255,  45,  45)),
            (_bicolor_name("Vert","Jaune"),         QColor( 30, 210,  60), QColor(255, 230,   0)),
            (_bicolor_name("Vert","Violet"),        QColor( 30, 210,  60), QColor(160,  30, 255)),
            (_bicolor_name("Vert","Orange"),        QColor( 30, 210,  60), QColor(255, 140,  20)),
            (_bicolor_name("Cyan","Magenta"),       QColor(  0, 220, 255), QColor(255,  20, 210)),
            (_bicolor_name("Cyan","Rouge"),         QColor(  0, 220, 255), QColor(255,  45,  45)),
            (_bicolor_name("Cyan","Violet"),        QColor(  0, 220, 255), QColor(160,  30, 255)),
            (_bicolor_name("Bleu","Violet"),        QColor( 50, 110, 255), QColor(160,  30, 255)),
            (_bicolor_name("Bleu","Cyan"),          QColor( 50, 110, 255), QColor(  0, 220, 255)),
            (_bicolor_name("Bleu","Rose"),          QColor( 50, 110, 255), QColor(255,  80, 160)),
            (_bicolor_name("Violet","Rose"),        QColor(160,  30, 255), QColor(255,  80, 160)),
            (_bicolor_name("Magenta","Jaune"),      QColor(255,  20, 210), QColor(255, 230,   0)),
            (_bicolor_name("Magenta","Cyan"),       QColor(255,  20, 210), QColor(  0, 220, 255)),
            (_bicolor_name("Rose","Blanc"),         QColor(255,  80, 160), QColor(255, 255, 255)),
            (_bicolor_name("Blanc","Bleu"),         QColor(255, 255, 255), QColor( 50, 110, 255)),
            (_bicolor_name("Blanc chaud","Bleu"),   QColor(255, 220, 160), QColor( 50, 110, 255)),
        ]

        # ── Creer toutes les swatches comme enfants directs ──────────
        self._swatches = []      # swatches simples
        self._bi_swatches = []   # swatches bicolores
        # index de la 1ere swatch bicolore dans la liste complete
        self._bicolor_start = len(self.colors)

        for name, color in self.colors:
            btn = _ColorSwatch(color, label=name)
            if color == QColor(0, 0, 0):
                btn.setToolTip(tr("lt_noir_tip"))
            btn.setParent(self)
            btn.mousePressEvent = lambda e, c=color: self.start_drag(e, c)
            self._swatches.append(btn)

        for name, col1, col2 in self.bicolors:
            btn = _ColorSwatch(col1, col2, label=name)
            btn.setParent(self)
            btn.mousePressEvent = lambda e, c1=col1, c2=col2: self.start_bicolor_drag(e, c1, c2)
            self._bi_swatches.append(btn)

        self._all_swatches = self._swatches + self._bi_swatches
        self._update_height(1)  # hauteur initiale = 1 ligne

    # ── Layout flow ──────────────────────────────────────────────────

    def _update_height(self, n_rows):
        S    = _ColorSwatch.S
        step = S + self._SPACING
        h    = self._MARGIN * 2 + n_rows * step - self._SPACING
        self.setMinimumHeight(h)
        self.setMaximumHeight(h)
        self.updateGeometry()  # notifie le parent layout du changement de taille

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout()

    def showEvent(self, event):
        super().showEvent(event)
        self._relayout()

    def _relayout(self):
        S      = _ColorSwatch.S
        step   = S + self._SPACING
        m      = self._MARGIN
        avail  = max(step, self.width() - 2 * m)
        cols   = max(1, avail // step)

        col = row = 0
        for i, btn in enumerate(self._all_swatches):
            # Petit gap visuel entre simples et bicolores quand ils sont sur la meme ligne
            if i == self._bicolor_start and col > 0:
                col += 1  # un espace vide de separation
                if col >= cols:
                    col = 0; row += 1

            x = m + col * step
            y = m + row * step
            btn.move(x, y)
            btn.show()
            col += 1
            if col >= cols:
                col = 0; row += 1

        n_rows = row + (1 if col > 0 else 0)
        self._update_height(max(1, n_rows))

    def start_drag(self, event, color):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(color.name())
        drag.setMimeData(mime)
        pix = QPixmap(46, 46)
        pix.fill(color)
        drag.setPixmap(pix)
        drag.exec(Qt.CopyAction)

    def start_bicolor_drag(self, event, color1, color2):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(f"{color1.name()}#{color2.name()}")
        drag.setMimeData(mime)
        pix = QPixmap(46, 46)
        p = QPainter(pix)
        p.fillRect(0, 0, 23, 46, color1)
        p.fillRect(23, 0, 23, 46, color2)
        p.end()
        drag.setPixmap(pix)
        drag.exec(Qt.CopyAction)


class MemoryDragButton(QPushButton):
    """Bouton draggable représentant une mémoire AKAI enregistrée."""

    def __init__(self, label, color, mem_col, row, parent=None):
        super().__init__(label, parent)
        self.mem_col = mem_col
        self.mem_row = row
        self.mem_color = color
        self.setFixedSize(50, 46)
        lum = color.red() * 0.299 + color.green() * 0.587 + color.blue() * 0.114
        txt = "#000" if lum > 140 else "#fff"
        bg = color.name()
        self.setStyleSheet(f"""
            QPushButton {{
                background: {bg};
                color: {txt};
                border: 2px solid #333;
                border-radius: 5px;
                font-size: 9px;
                font-weight: bold;
            }}
            QPushButton:hover {{ border-color: #00d4ff; border-width: 2px; }}
        """)
        self.setToolTip(tr("lt_sequence_tooltip", label=label))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            drag = QDrag(self)
            mime = QMimeData()
            data = f"{self.mem_col},{self.mem_row},{self.text()},{self.mem_color.name()}"
            mime.setData('application/x-sequence', data.encode())
            drag.setMimeData(mime)
            pix = QPixmap(50, 46)
            pix.fill(self.mem_color)
            p = QPainter(pix)
            lum = self.mem_color.red() * 0.299 + self.mem_color.green() * 0.587 + self.mem_color.blue() * 0.114
            p.setPen(QColor("#000" if lum > 140 else "#fff"))
            p.drawText(pix.rect(), Qt.AlignCenter, self.text())
            p.end()
            drag.setPixmap(pix)
            drag.setHotSpot(QPoint(25, 23))
            drag.exec(Qt.CopyAction)


class _EffectChip(QWidget):
    """Chip draggable représentant un effet - pour la ligne Effets de la palette."""

    H = 46

    def __init__(self, eff_dict, parent=None):
        super().__init__(parent)
        self._eff = eff_dict
        name  = tr_name(eff_dict.get("name", ""))
        emoji = eff_dict.get("emoji", "✨")
        self._label = f"{emoji}  {name}"
        self.setFixedHeight(self.H)
        fm = QFontMetrics(QFont())
        w  = max(80, fm.horizontalAdvance(self._label) + 28)
        self.setFixedWidth(w)
        self.setToolTip(name)
        self.setCursor(QCursor(Qt.OpenHandCursor))
        self._hovered = False

    def enterEvent(self, e):  self._hovered = True;  self.update()
    def leaveEvent(self, e):  self._hovered = False; self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.H
        r = 7
        path = QPainterPath()
        path.addRoundedRect(0, 0, W, H, r, r)
        bg = QColor("#3a1060") if self._hovered else QColor("#22083a")
        p.fillPath(path, QBrush(bg))
        # Accent line top
        p.setPen(QPen(QColor("#cc44ff"), 2))
        p.drawLine(r, 1, W - r, 1)
        # Text
        p.setPen(QColor("#d09aff"))
        f = p.font(); f.setPixelSize(11); f.setBold(True); p.setFont(f)
        p.drawText(QRect(0, 0, W, H), Qt.AlignCenter, self._label)
        # Border
        border = QColor("#aa33ee") if self._hovered else QColor("#3d1266")
        p.setPen(QPen(border, 1)); p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.end()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            import json as _json
            drag = QDrag(self)
            mime = QMimeData()
            data = {
                "name":   self._eff.get("name", ""),
                "type":   self._eff.get("type", ""),
                "layers": self._eff.get("layers", []),
            }
            mime.setData('application/x-effect', _json.dumps(data).encode())
            drag.setMimeData(mime)
            pix = QPixmap(self.width(), self.H)
            pix.fill(QColor("#22083a"))
            drag.setPixmap(pix)
            drag.setHotSpot(QPoint(self.width() // 2, self.H // 2))
            drag.exec(Qt.CopyAction)


# ══════════════════════════════════════════════════════════════════════════════
#  LIBRARY PANEL  -  panneau bibliothèque latéral (nouveau layout éditeur)
# ══════════════════════════════════════════════════════════════════════════════

class _LibraryItem(QWidget):
    """Ligne draggable de base dans la bibliothèque. Supporte la sélection multiple."""
    H  = 28
    SW = 14   # taille swatch

    def __init__(self, name, panel=None, parent=None):
        super().__init__(parent)
        self._name     = name
        self._panel    = panel
        self._selected = False
        self._hovered  = False
        self._is_paint_active = False
        self.setFixedHeight(self.H)
        self.setCursor(QCursor(Qt.OpenHandCursor))

        if panel:
            panel._register(self)

        h = QHBoxLayout(self)
        h.setContentsMargins(22, 0, 10, 0)
        h.setSpacing(8)

        self._sw = QWidget()
        self._sw.setFixedSize(self.SW, self.SW)
        self._sw.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._sw.paintEvent = self._swatch_paint
        h.addWidget(self._sw)

        lbl = QLabel(name)
        lbl.setStyleSheet(
            "color: #999; font-size: 11px; background: transparent; border: none;"
        )
        lbl.setAttribute(Qt.WA_TransparentForMouseEvents)
        h.addWidget(lbl, 1)
        self._lbl = lbl   # exposé pour recoloration du libellé (ex. REC)

    def _set_label_color(self, color):
        """Recolore le texte du libellé (identification visuelle)."""
        if getattr(self, '_lbl', None) is not None:
            self._lbl.setStyleSheet(
                f"color: {QColor(color).name()}; font-size: 11px; "
                "font-weight: 600; background: transparent; border: none;"
            )

    # ── Swatch (override) ────────────────────────────────────────────────────

    def _swatch_paint(self, event):
        pass

    def _get_paint_brush(self):
        return None  # override in subclasses

    def _lock_labels(self):
        """(texte « Bloquer », texte « Débloquer ») du menu contextuel.
        Surchargé par type d'item (couleur / séquence / REC / effet)."""
        return (tr("lt3_045"), tr("lt3_046"))

    # ── Visuel ───────────────────────────────────────────────────────────────

    def enterEvent(self, e):
        self._hovered = True;  self.update()

    def leaveEvent(self, e):
        self._hovered = False; self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if self._is_paint_active:
            p.fillRect(self.rect(), QColor(255, 149, 0, 50))
            p.setPen(QPen(QColor(255, 149, 0, 220), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(1, 1, self.width() - 2, self.height() - 2)
        elif self._selected:
            p.fillRect(self.rect(), QColor(0, 212, 255, 40))
            p.setPen(QPen(QColor(0, 212, 255, 160), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRect(0, 0, self.width() - 1, self.height() - 1)
        elif self._hovered:
            p.fillRect(self.rect(), QColor(255, 255, 255, 12))
        p.end()

    # ── Sélection + Drag ─────────────────────────────────────────────────────

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            ed = self._panel.parent_editor if self._panel else None
            if ed and getattr(ed, 'paint_mode', False):
                brush = self._get_paint_brush()
                if brush:
                    ed.paint_brush = brush
                    for it in self._panel._safe_items():
                        it._is_paint_active = (it is self)
                        try: it.update()
                        except RuntimeError: pass
                event.accept()
                return
            self._drag_start = event.position().toPoint()
            if self._panel:
                ctrl = bool(event.modifiers() & Qt.ControlModifier)
                # Si l'item est déjà sélectionné et qu'on va dragger → ne pas effacer la sélection
                if not ctrl and self in self._panel._selection:
                    pass   # garder la sélection existante pour le drag multi
                else:
                    self._panel._toggle_selection(self, ctrl)
        super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        ed = self._panel.parent_editor if self._panel else None
        if ed is None:
            return

        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background: #1a1a1a; color: #ddd; border: 1px solid #333; border-radius: 6px; }"
            "QMenu::item { padding: 7px 20px; font-size: 12px; }"
            "QMenu::item:selected { background: #2a2a2a; color: white; }"
        )
        handlers = {}
        if self._get_paint_brush() is not None:
            _lock, _unlock = self._lock_labels()
            lock_act = menu.addAction(_unlock if self._is_paint_active else _lock)
            handlers[lock_act] = self._toggle_paint_lock
        handlers.update(self._context_extra_actions(menu, ed))

        if menu.isEmpty():
            return
        chosen = menu.exec(event.globalPos())
        cb = handlers.get(chosen)
        if cb:
            cb()

    def _context_extra_actions(self, menu, ed):
        """Actions contextuelles en plus du « Bloquer » - retourne {QAction: callable}.
        Surchargé par sous-classe (ex. Renommer / Supprimer un REC)."""
        return {}

    def _toggle_paint_lock(self):
        """Active / désactive le mode peinture avec cet item comme pinceau."""
        brush = self._get_paint_brush()
        ed = self._panel.parent_editor if self._panel else None
        if brush is None or ed is None:
            return
        if self._is_paint_active:
            # Désactiver
            ed.paint_mode = False
            ed.paint_brush = None
            if hasattr(ed, 'paint_btn'):
                ed.paint_btn.setChecked(False)
            ed.setCursor(Qt.ArrowCursor)
            for track in ed.tracks:
                track.setCursor(Qt.ArrowCursor)
            if hasattr(ed, 'track_waveform'):
                ed.track_waveform.setCursor(Qt.ArrowCursor)
            for it in self._panel._safe_items():
                it._is_paint_active = False
                try: it.update()
                except RuntimeError: pass
        else:
            # Activer
            ed.paint_brush = brush
            ed.paint_mode = True
            if hasattr(ed, 'paint_btn'):
                ed.paint_btn.setChecked(True)
            # Couper le mode cut si actif
            if getattr(ed, 'cut_mode', False):
                ed.cut_mode = False
                if hasattr(ed, 'cut_btn'):
                    ed.cut_btn.setChecked(False)
            ed.setCursor(Qt.CrossCursor)
            for track in ed.tracks:
                track.setCursor(Qt.CrossCursor)
            if hasattr(ed, 'track_waveform'):
                ed.track_waveform.setCursor(Qt.CrossCursor)
            for it in self._panel._safe_items():
                it._is_paint_active = (it is self)
                try: it.update()
                except RuntimeError: pass
        # Rafraîchir l'info-bulle « <nom> bloqué » de l'éditeur.
        if hasattr(ed, '_update_paint_hint'):
            ed._update_paint_hint()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            # Multi-drag si plusieurs items sélectionnés et cet item en fait partie
            if (self._panel
                    and len(self._panel._selection) > 1
                    and self in self._panel._selection):
                self._panel._do_multi_drag(self)
            else:
                self._do_single_drag()
        super().mouseMoveEvent(event)

    def _do_single_drag(self):
        pass  # override dans sous-classes


class _LibraryColorItem(_LibraryItem):
    def __init__(self, name, color, panel=None, parent=None):
        self._color = color
        super().__init__(name, panel, parent)

    def _get_paint_brush(self):
        return {"type": "color", "color": self._color}

    def _swatch_paint(self, event):
        p = QPainter(self._sw)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.SW, self.SW, 3, 3)
        p.fillPath(path, QBrush(self._color))
        p.end()

    def _do_single_drag(self):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(self._color.name())
        drag.setMimeData(mime)
        pix = QPixmap(46, 46); pix.fill(self._color)
        drag.setPixmap(pix); drag.setHotSpot(QPoint(23, 23))
        drag.exec(Qt.CopyAction)


class _LibraryBicolorItem(_LibraryItem):
    def __init__(self, name, c1, c2, panel=None, parent=None):
        self._c1 = c1
        self._c2 = c2
        super().__init__(name, panel, parent)

    def _get_paint_brush(self):
        return {"type": "bicolor", "c1": self._c1, "c2": self._c2}

    def _swatch_paint(self, event):
        p = QPainter(self._sw)
        S = self.SW
        path = QPainterPath()
        path.addRoundedRect(0, 0, S, S, 3, 3)
        p.setClipPath(path)
        p.fillRect(0, 0, S // 2, S, self._c1)
        p.fillRect(S // 2, 0, S - S // 2, S, self._c2)
        p.end()

    def _do_single_drag(self):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(f"{self._c1.name()}#{self._c2.name()}")
        drag.setMimeData(mime)
        pix = QPixmap(46, 46)
        p = QPainter(pix)
        p.fillRect(0, 0, 23, 46, self._c1)
        p.fillRect(23, 0, 23, 46, self._c2)
        p.end()
        drag.setPixmap(pix); drag.setHotSpot(QPoint(23, 23))
        drag.exec(Qt.CopyAction)


class _LibraryMemItem(_LibraryItem):
    def __init__(self, label, color, mem_col, row, panel=None, parent=None, is_rec=False):
        self._mem_color = color
        self._mem_col   = mem_col
        self._mem_row   = row
        self._is_rec    = is_rec
        super().__init__(label, panel, parent)
        # REC avec une couleur perso choisie → colorer aussi le libellé.
        if is_rec:
            _ed, _mw = self._mw()
            try:
                _custom = _mw.memory_custom_colors[mem_col][row] if _mw else None
            except Exception:
                _custom = None
            if _custom:
                self._set_label_color(_custom)

    def _get_paint_brush(self):
        return {"type": "mem", "color": self._mem_color, "col": self._mem_col, "row": self._mem_row, "label": self._name}

    def _lock_labels(self):
        if self._is_rec:
            return (tr("lt3_047"), tr("lt3_048"))
        return (tr("lt3_049"), tr("lt3_050"))

    def _context_extra_actions(self, menu, ed):
        # Renommer / Supprimer réservés aux captures REC (pas aux mémoires AKAI,
        # qui se gèrent depuis la fenêtre principale).
        if not self._is_rec:
            return {}
        menu.addSeparator()
        handlers = {}
        rename_act = menu.addAction(tr("lt_rename_rec"))
        handlers[rename_act] = self._rename_rec
        # Sous-menu palette : choisir la couleur du REC parmi plusieurs pastilles.
        color_menu = menu.addMenu(tr("lt_color"))
        for hexc in self._REC_PALETTE:
            act = color_menu.addAction(self._color_icon(hexc), hexc)
            handlers[act] = (lambda h=hexc: self._recolor_rec(h))
        delete_act = menu.addAction(tr("lt_delete_rec"))
        handlers[delete_act] = self._delete_rec
        return handlers

    _REC_PALETTE = ["#ffffff", "#ff0000", "#ff8800", "#ffdd00",
                    "#00ff00", "#00dddd", "#2266ff", "#ff00ff",
                    "#ff66aa", "#8844ff", "#888888"]

    @staticmethod
    def _color_icon(hexc):
        from PySide6.QtGui import QIcon
        pix = QPixmap(16, 16)
        pix.fill(QColor(hexc))
        return QIcon(pix)

    def _recolor_rec(self, hexc):
        ed, mw = self._mw()
        if not mw:
            return
        qc = QColor(hexc)
        try:
            mw.memory_custom_colors[self._mem_col][self._mem_row] = qc
        except Exception:
            pass
        if hasattr(mw, '_save_akai_config_auto'):
            mw._save_akai_config_auto()
        # Répercuter la couleur d'affichage sur les blocs de séquence liés
        # (purement visuel - la lumière vient de la mémoire, pas de clip.color).
        ref = (self._mem_col, self._mem_row)
        if ed:
            for t in getattr(ed, 'tracks', []):
                for c in getattr(t, 'clips', []):
                    if getattr(c, 'memory_ref', None) == ref:
                        c.color = QColor(qc)
                t.update()
        if self._panel:
            self._panel.refresh()

    def _mw(self):
        ed = self._panel.parent_editor if self._panel else None
        return ed, (getattr(ed, 'main_window', None) if ed else None)

    def _rename_rec(self):
        from PySide6.QtWidgets import QInputDialog, QLineEdit
        ed, mw = self._mw()
        if not mw:
            return
        name, ok = QInputDialog.getText(self, tr("lt_rename_rec_title"),
                                        tr("lt_new_name"), QLineEdit.Normal, self._name)
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        try:
            mem = mw.memories[self._mem_col][self._mem_row]
        except Exception:
            mem = None
        if isinstance(mem, dict):
            mem["name"] = name
            if hasattr(mw, '_save_akai_config_auto'):
                mw._save_akai_config_auto()
        # Mettre à jour le libellé des blocs de séquence qui pointent dessus.
        ref = (self._mem_col, self._mem_row)
        if ed:
            for t in getattr(ed, 'tracks', []):
                for c in getattr(t, 'clips', []):
                    if getattr(c, 'memory_ref', None) == ref:
                        c.memory_label = name
                t.update()
        if self._panel:
            self._panel.refresh()

    def _delete_rec(self):
        from PySide6.QtWidgets import QMessageBox
        ed, mw = self._mw()
        if not mw:
            return
        ref = (self._mem_col, self._mem_row)
        n_refs = 0
        if ed:
            for t in getattr(ed, 'tracks', []):
                for c in getattr(t, 'clips', []):
                    if getattr(c, 'memory_ref', None) == ref:
                        n_refs += 1
        msg = tr("lt3_051", name=self._name)
        if n_refs:
            msg += (tr("lt3_052", n_refs=n_refs))
        box = QMessageBox(self)
        box.setWindowTitle(tr("lt2_delete_rec"))
        box.setIcon(QMessageBox.Warning)
        box.setText(msg)
        box.setStyleSheet(
            "QMessageBox { background:#1e1e1e; }"
            "QLabel { color:#eee; font-size:12px; }"
            "QPushButton { background:#2a2a2a; color:#fff; border:1px solid #444;"
            " border-radius:5px; padding:6px 18px; min-width:90px; font-size:12px; }"
            "QPushButton:hover { border-color:#00d4ff; background:#333; }"
        )
        del_btn = box.addButton(tr("lt_delete"), QMessageBox.AcceptRole)
        box.addButton(tr("lt_cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(box.buttons()[-1])   # défaut = Annuler (sécurité)
        box.exec()
        if box.clickedButton() is not del_btn:
            return
        # Retirer les blocs qui référencent cette mémoire.
        if ed:
            for t in getattr(ed, 'tracks', []):
                t.clips = [c for c in t.clips if getattr(c, 'memory_ref', None) != ref]
                if hasattr(t, 'selected_clips'):
                    t.selected_clips = [c for c in t.selected_clips
                                        if getattr(c, 'memory_ref', None) != ref]
                t.update()
        # Supprimer la mémoire REC.
        try:
            mw.memories[self._mem_col][self._mem_row] = None
        except Exception:
            pass
        if hasattr(mw, '_save_akai_config_auto'):
            mw._save_akai_config_auto()
        if ed and hasattr(ed, 'save_state'):
            ed.save_state()
        if self._panel:
            self._panel.refresh()

    def _swatch_paint(self, event):
        p = QPainter(self._sw)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.SW, self.SW, 3, 3)
        p.fillPath(path, QBrush(self._mem_color))
        p.end()

    def _do_single_drag(self):
        drag = QDrag(self)
        mime = QMimeData()
        data = f"{self._mem_col},{self._mem_row},{self._name},{self._mem_color.name()}"
        mime.setData('application/x-sequence', data.encode())
        drag.setMimeData(mime)
        pix = QPixmap(50, 46); pix.fill(self._mem_color)
        p = QPainter(pix)
        lum = (self._mem_color.red()   * 0.299
             + self._mem_color.green() * 0.587
             + self._mem_color.blue()  * 0.114)
        p.setPen(QColor("#000" if lum > 140 else "#fff"))
        p.drawText(pix.rect(), Qt.AlignCenter, self._name)
        p.end()
        drag.setPixmap(pix); drag.setHotSpot(QPoint(25, 23))
        drag.exec(Qt.CopyAction)


class _LibraryEffectItem(_LibraryItem):
    def __init__(self, eff_dict, panel=None, parent=None):
        self._eff = eff_dict
        emoji = eff_dict.get("emoji", "✨")
        name  = tr_name(eff_dict.get("name", ""))
        super().__init__(f"{emoji}  {name}", panel, parent)

        # L'emoji de l'effet fait déjà office de pastille : le swatch violet
        # vide était un doublon. On le masque - le layout l'ignore et l'emoji
        # vient donc se placer pile dans la colonne des swatches des autres
        # sections, l'alignement de la bibliothèque est conservé.
        self._sw.hide()

    def _get_paint_brush(self):
        return {"type": "effect", "eff": self._eff}

    def _lock_labels(self):
        return (tr("lt3_053"), tr("lt3_054"))

    def _do_single_drag(self):
        import json as _json
        drag = QDrag(self)
        mime = QMimeData()
        data = {
            "name":   self._eff.get("name",   ""),
            "type":   self._eff.get("type",   ""),
            "layers": self._eff.get("layers", []),
        }
        mime.setData('application/x-effect', _json.dumps(data).encode())
        drag.setMimeData(mime)
        pix = QPixmap(80, 46); pix.fill(QColor("#22083a"))
        drag.setPixmap(pix); drag.setHotSpot(QPoint(40, 23))
        drag.exec(Qt.CopyAction)


class _LibrarySection(QWidget):
    """Section repliable dans la bibliothèque (▼/▶ + liste d'items)."""

    _HDR_SS = (
        "QPushButton { background: #141414; color: #555; font-size: 8px; font-weight: bold; "
        "letter-spacing: 1px; text-align: left; border: none; "
        "border-bottom: 1px solid #1c1c1c; padding: 6px 10px; } "
        "QPushButton:hover { color: #bbb; background: #1a1a1a; }"
    )

    def __init__(self, title, parent_layout):
        super().__init__()
        self.setStyleSheet("background: #0f0f0f;")
        self._title_text = title
        self._expanded   = True

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        self._hdr = QPushButton(f"▼  {title}")
        self._hdr.setStyleSheet(self._HDR_SS)
        self._hdr.clicked.connect(self._toggle)
        v.addWidget(self._hdr)

        self._body = QWidget()
        self._body.setStyleSheet("background: transparent;")
        self._bv = QVBoxLayout(self._body)
        self._bv.setContentsMargins(0, 0, 0, 0)
        self._bv.setSpacing(0)
        v.addWidget(self._body)

        parent_layout.addWidget(self)

    def add_item(self, widget):
        self._bv.addWidget(widget)

    def clear_items(self):
        """Vide la section et retourne les widgets retirés."""
        removed = []
        while self._bv.count():
            item = self._bv.takeAt(0)
            w = item.widget()
            if w:
                removed.append(w)
                w.deleteLater()
        return removed

    def _toggle(self):
        self._expanded = not self._expanded
        self._body.setVisible(self._expanded)
        arrow = "▼" if self._expanded else "▶"
        self._hdr.setText(f"{arrow}  {self._title_text}")


class _LibraryPositionItem(_LibraryItem):
    """Item draggable représentant un preset de position lyre."""

    def __init__(self, preset_idx, name, panel=None, parent=None, pdf=None):
        """`pdf` : preset Plan de Feu pas encore converti en position AKAI.

        Ces presets vivent dans un AUTRE fichier (~/.mystrow_moving_presets.json)
        que les positions AKAI (~/.maestro_akai_config.json). On les affiche donc
        ici, mais la conversion n'a lieu qu'au moment où l'on s'en sert : ouvrir
        REC Lumière ne doit pas recopier 30 presets dans la config au passage.
        """
        self._preset_idx = preset_idx
        self._pdf        = pdf
        # Pas de « ↕ » devant le nom : le swatch en dessine déjà un (doublon).
        super().__init__(name, panel, parent)

    def _get_paint_brush(self):
        return None  # pas de peinture couleur

    def _swatch_paint(self, event):
        p = QPainter(self._sw)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.SW, self.SW, 3, 3)
        p.fillPath(path, QBrush(QColor("#0d2a5c")))
        p.setPen(QColor("#5588ff"))
        p.setFont(p.font())
        p.drawText(QRect(0, 0, self.SW, self.SW), Qt.AlignCenter, "↕")
        p.end()

    def _resolve_idx(self):
        """Index dans position_presets, en convertissant le preset Plan de Feu au besoin.

        La conversion elle-même vit dans `MainWindow.pdf_position_to_akai_index`
        - point unique partagé avec le menu POSITION de l'éditeur d'effets. Elle
        RAFRAÎCHIT une copie de même nom au lieu de simplement la retrouver :
        celle-ci date du premier glisser-déposer, et une lyre ajoutée au rig
        depuis puis fusionnée dans la position côté plan de feu n'y figurait
        pas - « le merge ne s'applique pas dans REC Lumière ».
        """
        if self._preset_idx is not None or not self._pdf:
            return self._preset_idx
        panel = getattr(self, '_panel', None)
        mw = getattr(getattr(panel, 'parent_editor', None), 'main_window', None)
        if mw is None or not hasattr(mw, 'pdf_position_to_akai_index'):
            return None
        self._preset_idx = mw.pdf_position_to_akai_index(self._pdf)
        return self._preset_idx

    def _do_single_drag(self):
        import json as _json
        idx = self._resolve_idx()
        if idx is None:
            return
        drag = QDrag(self)
        mime = QMimeData()
        data = {"idx": idx, "name": self._name}
        mime.setData('application/x-position', _json.dumps(data).encode())
        drag.setMimeData(mime)
        pix = QPixmap(80, 46)
        pix.fill(QColor("#0d2a5c"))
        p = QPainter(pix)
        p.setPen(QColor("#88aaff"))
        f = p.font(); f.setBold(True); f.setPixelSize(11); p.setFont(f)
        p.drawText(pix.rect(), Qt.AlignCenter, data["name"])
        p.end()
        drag.setPixmap(pix); drag.setHotSpot(QPoint(40, 23))
        drag.exec(Qt.CopyAction)


class _LibraryGoboItem(_LibraryItem):
    """Item draggable représentant un gobo de la roue."""

    def __init__(self, dmx, name, color="#aaaaaa", panel=None, parent=None):
        self._gobo_dmx   = int(dmx)
        self._gobo_color = color or "#aaaaaa"
        # Pas de « ◍ » devant le nom : le swatch dessine déjà le cercle (doublon).
        super().__init__(name, panel, parent)

    def _get_paint_brush(self):
        return None  # pas de peinture couleur

    def _swatch_paint(self, event):
        p = QPainter(self._sw)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.SW, self.SW, 3, 3)
        p.fillPath(path, QBrush(QColor("#2a2410")))
        p.setPen(QColor(self._gobo_color))
        p.drawEllipse(QRect(2, 2, self.SW - 4, self.SW - 4))
        p.end()

    def _do_single_drag(self):
        import json as _json
        drag = QDrag(self)
        mime = QMimeData()
        data = {"dmx": self._gobo_dmx, "name": self._name}
        mime.setData('application/x-gobo', _json.dumps(data).encode())
        drag.setMimeData(mime)
        pix = QPixmap(80, 46)
        pix.fill(QColor("#2a2410"))
        p = QPainter(pix)
        p.setPen(QColor("#e6c060"))
        f = p.font(); f.setBold(True); f.setPixelSize(11); p.setFont(f)
        p.drawText(pix.rect(), Qt.AlignCenter, data["name"])
        p.end()
        drag.setPixmap(pix); drag.setHotSpot(QPoint(40, 23))
        drag.exec(Qt.CopyAction)


class LibraryPanel(QWidget):
    """Panneau bibliothèque à droite : COULEUR / BICOULEUR / MÉMOIRE / EFFETS.
    Supporte la sélection multiple (Ctrl+clic) et le drag multi-items.

    Le titre et la barre de recherche sont épinglés en haut : seules les
    sections défilent, pour garder le champ de recherche accessible même en
    bas de la liste (elle fait plusieurs milliers de pixels avec les effets).
    """

    def __init__(self, parent_editor):
        super().__init__()
        self.parent_editor = parent_editor
        self._selection: list = []       # items sélectionnés dans l'ordre de sélection
        self._all_items: list = []      # tous les _LibraryItem enregistrés

        self.setObjectName("libPanel")
        self.setMinimumWidth(190)
        self.setMaximumWidth(280)
        self.setStyleSheet(
            "#libPanel { background: #0f0f0f; border: none;"
            " border-right: 1px solid #1c1c1c; }"
            "QScrollArea { background: #0f0f0f; border: none; }"
            "QScrollBar:vertical { background: #0a0a0a; width: 6px; margin: 0; }"
            "QScrollBar::handle:vertical { background: #252525; border-radius: 3px; min-height: 20px; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }"
        )

        # Colonne fixe : [en-tête épinglé] [recherche épinglée] [zone scrollable]
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QVBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(0)
        root.addLayout(header)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        root.addWidget(self._scroll, 1)

        content = QWidget()
        content.setStyleSheet("background: #0f0f0f;")
        v = QVBoxLayout(content)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # Titre + compteur sélection
        hdr_row = QWidget(); hdr_row.setStyleSheet("background: #0a0a0a;")
        hdr_h = QHBoxLayout(hdr_row); hdr_h.setContentsMargins(0, 0, 0, 0)
        title = QLabel(tr("lt2_library"))
        title.setFixedHeight(24)
        title.setStyleSheet(
            "color: #383838; font-size: 8px; font-weight: bold; letter-spacing: 2px; "
            "background: transparent; border-bottom: 1px solid #161616;"
        )
        hdr_h.addWidget(title, 1)
        self._sel_lbl = QLabel("")
        self._sel_lbl.setFixedHeight(24)
        self._sel_lbl.setStyleSheet(
            "color: #00d4ff; font-size: 9px; font-weight: bold; "
            "background: transparent; border-bottom: 1px solid #161616; padding-right: 8px;"
        )
        self._sel_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        hdr_h.addWidget(self._sel_lbl)
        header.addWidget(hdr_row)

        # ── Barre de recherche ────────────────────────────────────────────
        search_row = QWidget()
        search_row.setStyleSheet("background: #0a0a0a; border-bottom: 1px solid #161616;")
        sr_h = QHBoxLayout(search_row)
        sr_h.setContentsMargins(8, 4, 8, 4)
        sr_h.setSpacing(4)
        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText(tr("lt_search"))
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setFixedHeight(24)
        self._search_input.setStyleSheet(
            "QLineEdit { background: #161616; color: #ccc; border: 1px solid #2a2a2a; "
            "border-radius: 4px; padding: 0 8px; font-size: 11px; } "
            "QLineEdit:focus { border-color: #00d4ff44; }"
        )
        self._search_input.textChanged.connect(self._filter)
        sr_h.addWidget(self._search_input)
        header.addWidget(search_row)

        self._sec_color      = _LibrarySection(tr("lt3_055"), v)
        self._sec_bi         = _LibrarySection(tr("lt3_056"), v)
        self._sec_mem        = _LibrarySection(tr("lt3_057"), v)
        self._sec_rec        = _LibrarySection("REC", v)
        self._sec_pos        = _LibrarySection(tr("lt_sec_positions"), v)
        self._sec_gobo       = _LibrarySection("GOBOS", v)
        self._sec_eff        = _LibrarySection(tr("lt3_060"), v)
        self._sec_custom_eff = _LibrarySection(tr("lt3_061"), v)

        v.addStretch()
        self._scroll.setWidget(content)

        self._populate_static()
        self.refresh()

    def _filter(self, text: str):
        """Filtre les items de la bibliothèque selon le texte de recherche."""
        query = text.strip().lower()
        for item in self._safe_items():
            visible = not query or query in item._name.lower()
            item.setVisible(visible)
        # Masquer les sections entièrement vides
        for sec in (self._sec_color, self._sec_bi, self._sec_mem, self._sec_rec,
                    self._sec_pos, self._sec_gobo, self._sec_eff,
                    self._sec_custom_eff):
            body = sec._body
            any_visible = any(
                body.layout().itemAt(i).widget().isVisible()
                for i in range(body.layout().count())
                if body.layout().itemAt(i).widget()
            )
            sec.setVisible(any_visible or not query)

    def wheelEvent(self, event):
        """Scroll vertical de la bibliothèque - ne remonte jamais à la timeline."""
        sb = self._scroll.verticalScrollBar()
        sb.setValue(sb.value() - event.angleDelta().y() // 2)
        event.accept()

    # ── Gestion du registre d'items ───────────────────────────────────────────

    def _register(self, item):
        self._all_items.append(item)

    def _deregister_list(self, items):
        for w in items:
            if w in self._all_items:
                self._all_items.remove(w)
            if w in self._selection:
                self._selection.remove(w)

    # ── Sélection ─────────────────────────────────────────────────────────────

    def _safe_items(self):
        """Retourne _all_items en filtrant les objets C++ déjà supprimés."""
        live = []
        for it in self._all_items:
            try:
                it.isVisible()
                live.append(it)
            except RuntimeError:
                pass
        self._all_items = live
        return live

    def _toggle_selection(self, item, ctrl: bool):
        if ctrl:
            if item in self._selection:
                self._selection.remove(item)
                item._selected = False
                try: item.update()
                except RuntimeError: pass
            else:
                self._selection.append(item)
                item._selected = True
                try: item.update()
                except RuntimeError: pass
        else:
            for other in list(self._selection):
                other._selected = False
                try: other.update()
                except RuntimeError: pass
            self._selection = [item]
            item._selected = True
            try: item.update()
            except RuntimeError: pass

        n = len(self._selection)
        self._sel_lbl.setText(tr("lt3_062", n=n) if n > 1 else "")

    def _clear_selection(self):
        for item in list(self._selection):
            item._selected = False
            item.update()
        self._selection = []
        self._sel_lbl.setText("")

    # ── Drag multi-items ──────────────────────────────────────────────────────

    def _do_multi_drag(self, source):
        import json as _json

        items_data = []
        types_set  = set()

        # Ordre de sélection (ordre des clics)
        for item in self._selection:
            if isinstance(item, _LibraryColorItem):
                items_data.append({"type": "color",   "value": item._color.name()})
                types_set.add("color")
            elif isinstance(item, _LibraryBicolorItem):
                items_data.append({"type": "bicolor",
                                   "value": f"{item._c1.name()}#{item._c2.name()}"})
                types_set.add("bicolor")
            elif isinstance(item, _LibraryMemItem):
                items_data.append({"type": "memory",
                                   "value": f"{item._mem_col},{item._mem_row},"
                                            f"{item._name},{item._mem_color.name()}"})
                types_set.add("memory")
            elif isinstance(item, _LibraryEffectItem):
                items_data.append({"type": "effect",
                                   "value": _json.dumps({
                                       "name":   item._eff.get("name",   ""),
                                       "type":   item._eff.get("type",   ""),
                                       "layers": item._eff.get("layers", []),
                                   })})
                types_set.add("effect")
            elif isinstance(item, _LibraryPositionItem):
                items_data.append({"type": "position",
                                   "value": _json.dumps({
                                       "idx":  item._preset_idx,
                                       "name": item._name,
                                   })})
                types_set.add("position")

        if not items_data:
            return

        drag = QDrag(source)
        mime = QMimeData()
        mime.setData('application/x-multi-library',       _json.dumps(items_data).encode())
        mime.setData('application/x-multi-library-types', ",".join(types_set).encode())
        drag.setMimeData(mime)

        # Pixmap : badge avec nombre d'items
        n   = len(items_data)
        pix = QPixmap(64, 28)
        pix.fill(QColor("#0d0d0d"))
        p = QPainter(pix)
        p.setPen(QPen(QColor("#00d4ff"), 1))
        p.drawRect(0, 0, 63, 27)
        p.setPen(QColor("#00d4ff"))
        f = p.font(); f.setBold(True); f.setPixelSize(11); p.setFont(f)
        p.drawText(pix.rect(), Qt.AlignCenter, f"× {n}")
        p.end()
        drag.setPixmap(pix)
        drag.setHotSpot(QPoint(32, 14))
        drag.exec(Qt.CopyAction)

    # ── Remplissage ───────────────────────────────────────────────────────────

    def _populate_static(self):
        for name, c in PalettePanel.COLORS:
            self._sec_color.add_item(_LibraryColorItem(name, c, panel=self))
        for name, c1, c2 in PalettePanel.BICOLORS:
            self._sec_bi.add_item(_LibraryBicolorItem(name, c1, c2, panel=self))
        try:
            from effect_editor import BUILTIN_EFFECTS
            for eff in BUILTIN_EFFECTS:
                self._sec_eff.add_item(_LibraryEffectItem(eff, panel=self))
        except Exception:
            pass
        self._refresh_custom_effects()

    def _refresh_custom_effects(self):
        """Recharge les effets personnalisés dans la section MES EFFETS."""
        import json as _json
        removed = self._sec_custom_eff.clear_items()
        self._deregister_list(removed)

        custom_path = Path.home() / ".mystrow_custom_effects.json"
        custom_effects = []
        if custom_path.exists():
            try:
                with open(custom_path, "r", encoding="utf-8") as f:
                    custom_effects = _json.load(f)
            except Exception:
                custom_effects = []

        if custom_effects:
            for eff in custom_effects:
                item = _LibraryEffectItem(eff, panel=self)
                self._sec_custom_eff.add_item(item)
        else:
            empty = QLabel(tr("lt2_no_custom_fx"))
            empty.setStyleSheet(
                "color: #2a2a2a; font-size: 10px; font-style: italic; "
                "background: transparent; padding: 5px 10px;"
            )
            self._sec_custom_eff.add_item(empty)

    def refresh(self):
        """Rafraîchit la section Mémoires et les effets personnalisés."""
        removed = self._sec_mem.clear_items()
        self._deregister_list(removed)

        mw       = getattr(self.parent_editor, 'main_window', None)
        memories = getattr(mw, 'memories', None) if mw else None
        count    = 0

        if memories:
            for mem_col, col_mems in enumerate(memories):
                for row_idx, mem in enumerate(col_mems):
                    if mem is None or _is_rec_memory(mem):
                        continue   # captures REC → section « REC » dédiée
                    color = PalettePanel._dominant_color(mem, mw, mem_col, row_idx)
                    label = f"MEM {mem_col + 1}.{row_idx + 1}"
                    self._sec_mem.add_item(
                        _LibraryMemItem(label, color, mem_col, row_idx, panel=self)
                    )
                    count += 1

        if count == 0:
            empty = QLabel(tr("lt2_no_memory"))
            empty.setStyleSheet(
                "color: #2a2a2a; font-size: 10px; font-style: italic; "
                "background: transparent; padding: 5px 10px;"
            )
            self._sec_mem.add_item(empty)

        # ── Section REC (captures « REC séquence », colonnes réservées) ─────────
        removed_rec = self._sec_rec.clear_items()
        self._deregister_list(removed_rec)
        rec_count = 0
        if memories:
            for mem_col, col_mems in enumerate(memories):
                for row_idx, mem in enumerate(col_mems):
                    if not _is_rec_memory(mem):
                        continue
                    # Les projecteurs sont dans cues[0] → couleur dominante réelle.
                    cues = mem.get("cues") if isinstance(mem, dict) else None
                    cue0 = cues[0] if cues else mem
                    color = PalettePanel._dominant_color(cue0, mw, mem_col, row_idx)
                    label = (mem.get("name") if isinstance(mem, dict) else None) \
                        or f"REC {mem_col}.{row_idx}"
                    self._sec_rec.add_item(
                        _LibraryMemItem(label, color, mem_col, row_idx, panel=self, is_rec=True)
                    )
                    rec_count += 1
        if rec_count == 0:
            empty_rec = QLabel(tr("lt_no_rec"))
            empty_rec.setStyleSheet(
                "color: #2a2a2a; font-size: 10px; font-style: italic; "
                "background: transparent; padding: 5px 10px;"
            )
            self._sec_rec.add_item(empty_rec)

        # ── Section Positions lyre ─────────────────────────────────────────────
        removed_pos = self._sec_pos.clear_items()
        self._deregister_list(removed_pos)

        pos_presets = getattr(mw, 'position_presets', []) if mw else []
        # Les positions viennent de DEUX fichiers distincts : les positions AKAI
        # (position_presets, ~/.maestro_akai_config.json) et les presets du plan
        # de feu (~/.mystrow_moving_presets.json). Seules les premières étaient
        # listées ici - d'où l'impression d'avoir perdu des positions alors
        # qu'elles n'étaient simplement pas affichées. On montre les deux, en
        # écartant par NOM les presets déjà repris côté AKAI pour ne pas doubler.
        pdf_presets = []
        try:
            if mw and hasattr(mw, '_load_pdf_presets'):
                # Resynchroniser les copies AKAI déjà existantes sur leur preset
                # plan de feu : sans ça, les clips Position posés sur la timeline
                # pointent sur une copie figée au premier usage, et fusionner une
                # nouvelle lyre dans la position ne change rien à la restitution.
                if hasattr(mw, 'sync_pdf_positions_into_akai'):
                    mw.sync_pdf_positions_into_akai()
                _all_pdf = mw._load_pdf_presets() or []
                deja = {p.get("name") for p in pos_presets}
                pdf_presets = [p for p in _all_pdf if p.get("name") not in deja]
        except Exception as e:
            print(f"[REC] presets plan de feu illisibles: {e}")

        if pos_presets or pdf_presets:
            for pi, preset in enumerate(pos_presets):
                # _LibraryItem s'enregistre déjà auprès du panneau : un
                # _register() supplémentaire inscrivait chaque position DEUX fois
                # dans _all_items, que _deregister_list ne retirait qu'une fois -
                # la liste grossissait de 9 entrées à chaque rafraîchissement.
                self._sec_pos.add_item(
                    _LibraryPositionItem(pi, preset.get("name", f"POS {pi+1}"), panel=self))
            for preset in pdf_presets:
                self._sec_pos.add_item(
                    _LibraryPositionItem(None, preset.get("name", "POS"),
                                         panel=self, pdf=preset))
        else:
            empty_pos = QLabel(tr("lt_pos_empty"))
            empty_pos.setStyleSheet(
                "color: #2a2a2a; font-size: 10px; font-style: italic; "
                "background: transparent; padding: 5px 10px;"
            )
            self._sec_pos.add_item(empty_pos)

        # ── Section Gobos ──────────────────────────────────────────────────────
        removed_gobo = self._sec_gobo.clear_items()
        self._deregister_list(removed_gobo)

        for dmx, nom, coul in self._available_gobos(mw):
            self._sec_gobo.add_item(_LibraryGoboItem(dmx, nom, coul, panel=self))
        if not self._sec_gobo._bv.count():
            empty_gobo = QLabel(tr("lt2_no_gobo_wheel"))
            empty_gobo.setStyleSheet(
                "color: #2a2a2a; font-size: 10px; font-style: italic; "
                "background: transparent; padding: 5px 10px;"
            )
            self._sec_gobo.add_item(empty_gobo)

        self._refresh_custom_effects()

    @staticmethod
    def _available_gobos(mw):
        """[(dmx, nom, couleur)] des gobos du patch, dédoublonnés par valeur DMX.

        On agrège les roues de TOUTES les fixtures équipées : deux lyres de
        modèles différents n'ont pas les mêmes slots, et n'afficher que ceux de
        la première priverait l'utilisateur des gobos des autres. Le
        dédoublonnage se fait sur la valeur DMX, seule donnée qui parte
        réellement sur le câble.
        """
        vus, out = set(), []
        for proj in getattr(mw, 'projectors', []) or []:
            prof = getattr(proj, 'dmx_profile', None) or []
            if 'Gobo1' not in prof:
                continue
            slots = getattr(proj, 'gobo_wheel_slots', None) or []
            if not slots:
                # Roue non décrite (fixture patchée avant l'extraction des roues,
                # ou profil sans détail) : on propose la table générique plutôt
                # qu'une section vide. Sans ça, une lyre équipée d'un canal Gobo1
                # n'offrait AUCUN bloc à glisser - la piste était inutilisable.
                # Mêmes valeurs que l'éditeur de roue de gobos.
                try:
                    from color_wheel_editor import _GENERIC_GOBO_SLOTS
                    slots = _GENERIC_GOBO_SLOTS
                except Exception:
                    slots = []
            for slot in slots:
                try:
                    dmx = int(slot.get("dmx"))
                except (TypeError, ValueError):
                    continue
                if dmx in vus:
                    continue
                vus.add(dmx)
                out.append((dmx, slot.get("name") or f"Gobo {dmx}",
                            slot.get("color") or "#aaaaaa"))
        out.sort(key=lambda t: t[0])
        return out


# ══════════════════════════════════════════════════════════════════════════════
#  PALETTE PANEL  (conservé pour compatibilité - non affiché dans le nouveau layout)
# ══════════════════════════════════════════════════════════════════════════════

class PalettePanel(QWidget):
    """Palette 4 lignes : Couleurs / Bicoleurs / Mémoires / Effets - scrollables horizontalement."""

    _ROW_H   = 56
    _SCROLL_SS = """
        QScrollArea { background: transparent; border: none; }
        QScrollBar:horizontal {
            height: 4px; background: #181818; margin: 0;
        }
        QScrollBar::handle:horizontal {
            background: #444; border-radius: 2px; min-width: 20px;
        }
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
    """
    _LABEL_SS  = (
        "color: #606060; font-size: 7px; font-weight: bold; "
        "letter-spacing: 1px; background: transparent;"
    )

    COLORS = [
        (_cn("Rouge"),          QColor(255,   0,   0)),
        (_cn("Rouge vif"),      QColor(255,   0,   0)),
        (_cn("Orange"),         QColor(255, 140,  20)),
        (_cn("Jaune"),          QColor(255, 230,   0)),
        (_cn("Lime"),           QColor(140, 255,   0)),
        (_cn("Vert"),           QColor( 30, 210,  60)),
        (_cn("Turquoise"),      QColor(  0, 200, 140)),
        (_cn("Cyan"),           QColor(  0, 220, 255)),
        (_cn("Bleu ciel"),      QColor( 80, 170, 255)),
        (_cn("Bleu"),           QColor( 50, 110, 255)),
        (_cn("Bleu marine"),    QColor( 20,  50, 200)),
        (_cn("Violet"),         QColor(160,  30, 255)),
        (_cn("Indigo"),         QColor( 90,   0, 200)),
        (_cn("Magenta"),        QColor(255,  20, 210)),
        (_cn("Rose"),           QColor(255,  80, 160)),
        (_cn("Blanc"),          QColor(255, 255, 255)),
        (_cn("Blanc chaud"),    QColor(255, 220, 160)),
        (_cn("Ambre"),          QColor(255, 180,  30)),
        (_cn("Black Light"),    QColor(100,   0, 255)),
    ]

    BICOLORS = [
        (_bicolor_name("Rouge", "Bleu"),        QColor(255,  45,  45), QColor( 50, 110, 255)),
        (_bicolor_name("Rouge", "Cyan"),        QColor(255,  45,  45), QColor(  0, 220, 255)),
        (_bicolor_name("Rouge", "Violet"),      QColor(255,  45,  45), QColor(160,  30, 255)),
        (_bicolor_name("Rouge", "Orange"),      QColor(255,  45,  45), QColor(255, 140,  20)),
        (_bicolor_name("Rouge", "Rose"),        QColor(255,  45,  45), QColor(255,  80, 160)),
        (_bicolor_name("Rouge", "Blanc"),       QColor(255,  45,  45), QColor(255, 255, 255)),
        (_bicolor_name("Orange", "Bleu"),       QColor(255, 140,  20), QColor( 50, 110, 255)),
        (_bicolor_name("Orange", "Violet"),     QColor(255, 140,  20), QColor(160,  30, 255)),
        (_bicolor_name("Jaune", "Violet"),      QColor(255, 230,   0), QColor(160,  30, 255)),
        (_bicolor_name("Jaune", "Bleu"),        QColor(255, 230,   0), QColor( 50, 110, 255)),
        (_bicolor_name("Vert", "Rouge"),        QColor( 30, 210,  60), QColor(255,  45,  45)),
        (_bicolor_name("Vert", "Jaune"),        QColor( 30, 210,  60), QColor(255, 230,   0)),
        (_bicolor_name("Vert", "Violet"),       QColor( 30, 210,  60), QColor(160,  30, 255)),
        (_bicolor_name("Vert", "Orange"),       QColor( 30, 210,  60), QColor(255, 140,  20)),
        (_bicolor_name("Cyan", "Magenta"),      QColor(  0, 220, 255), QColor(255,  20, 210)),
        (_bicolor_name("Cyan", "Rouge"),        QColor(  0, 220, 255), QColor(255,  45,  45)),
        (_bicolor_name("Cyan", "Violet"),       QColor(  0, 220, 255), QColor(160,  30, 255)),
        (_bicolor_name("Bleu", "Violet"),       QColor( 50, 110, 255), QColor(160,  30, 255)),
        (_bicolor_name("Bleu", "Cyan"),         QColor( 50, 110, 255), QColor(  0, 220, 255)),
        (_bicolor_name("Bleu", "Rose"),         QColor( 50, 110, 255), QColor(255,  80, 160)),
        (_bicolor_name("Violet", "Rose"),       QColor(160,  30, 255), QColor(255,  80, 160)),
        (_bicolor_name("Magenta", "Jaune"),     QColor(255,  20, 210), QColor(255, 230,   0)),
        (_bicolor_name("Magenta", "Cyan"),      QColor(255,  20, 210), QColor(  0, 220, 255)),
        (_bicolor_name("Rose", "Blanc"),        QColor(255,  80, 160), QColor(255, 255, 255)),
        (_bicolor_name("Blanc", "Bleu"),        QColor(255, 255, 255), QColor( 50, 110, 255)),
        (_bicolor_name("Blanc chaud", "Bleu"),  QColor(255, 220, 160), QColor( 50, 110, 255)),
    ]

    def __init__(self, parent_editor):
        super().__init__()
        self.parent_editor = parent_editor
        self.setStyleSheet("background: #111111; border-top: 1px solid #252525;")

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # ── Couleurs ──────────────────────────────────────────────────────
        color_items = []
        for name, c in self.COLORS:
            sw = _ColorSwatch(c, label=name)
            sw.mousePressEvent = lambda e, col=c: self._drag_color(e, col)
            color_items.append(sw)
        v.addWidget(self._make_row(tr("lt_palette_colors"), color_items))
        v.addWidget(self._sep())

        # ── Bicoleurs ─────────────────────────────────────────────────────
        bi_items = []
        for name, c1, c2 in self.BICOLORS:
            sw = _ColorSwatch(c1, c2, label=name)
            sw.mousePressEvent = lambda e, a=c1, b=c2: self._drag_bicolor(e, a, b)
            bi_items.append(sw)
        v.addWidget(self._make_row(tr("lt_palette_bicolors"), bi_items))
        v.addWidget(self._sep())

        # ── Mémoires ─────────────────────────────────────────────────────
        mem_row_widget, self._mem_inner = self._make_row_dynamic(tr("lt_palette_memories"))
        v.addWidget(mem_row_widget)
        v.addWidget(self._sep())

        # ── Effets ───────────────────────────────────────────────────────
        eff_items = self._build_effect_chips()
        v.addWidget(self._make_row(tr("lt_palette_effects"), eff_items))

        self.refresh()

    # ── Helpers layout ────────────────────────────────────────────────────

    def _sep(self):
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setFixedHeight(1)
        sep.setStyleSheet("background: #1e1e1e; border: none;")
        return sep

    def _make_scroll(self):
        sc = QScrollArea()
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sc.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidgetResizable(True)
        sc.setStyleSheet(self._SCROLL_SS)
        return sc

    def _make_row(self, label_text, widgets):
        row = QWidget()
        row.setFixedHeight(self._ROW_H)
        row.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(row)
        hl.setContentsMargins(8, 5, 6, 5)
        hl.setSpacing(6)

        lbl = QLabel(label_text)
        lbl.setFixedWidth(62)
        lbl.setStyleSheet(self._LABEL_SS)
        lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        hl.addWidget(lbl)

        sc = self._make_scroll()
        cnt = QWidget(); cnt.setStyleSheet("background: transparent;")
        inner = QHBoxLayout(cnt)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(4)
        for w in widgets:
            inner.addWidget(w)
        inner.addStretch()
        sc.setWidget(cnt)
        hl.addWidget(sc, 1)
        return row

    def _make_row_dynamic(self, label_text):
        """Retourne (row_widget, inner_layout) pour remplissage dynamique."""
        row = QWidget()
        row.setFixedHeight(self._ROW_H)
        row.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(row)
        hl.setContentsMargins(8, 5, 6, 5)
        hl.setSpacing(6)

        lbl = QLabel(label_text)
        lbl.setFixedWidth(62)
        lbl.setStyleSheet(self._LABEL_SS)
        lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        hl.addWidget(lbl)

        sc = self._make_scroll()
        cnt = QWidget(); cnt.setStyleSheet("background: transparent;")
        inner = QHBoxLayout(cnt)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(4)
        inner.addStretch()
        sc.setWidget(cnt)
        hl.addWidget(sc, 1)
        return row, inner

    # ── Drag couleurs ──────────────────────────────────────────────────────

    def _drag_color(self, event, color):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(color.name())
        drag.setMimeData(mime)
        pix = QPixmap(46, 46); pix.fill(color)
        drag.setPixmap(pix)
        drag.exec(Qt.CopyAction)

    def _drag_bicolor(self, event, c1, c2):
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(f"{c1.name()}#{c2.name()}")
        drag.setMimeData(mime)
        pix = QPixmap(46, 46)
        p = QPainter(pix)
        p.fillRect(0, 0, 23, 46, c1)
        p.fillRect(23, 0, 23, 46, c2)
        p.end()
        drag.setPixmap(pix)
        drag.exec(Qt.CopyAction)

    # ── Effets ─────────────────────────────────────────────────────────────

    def _build_effect_chips(self):
        chips = []
        try:
            from effect_editor import BUILTIN_EFFECTS
            for eff in BUILTIN_EFFECTS:
                chips.append(_EffectChip(eff))
        except Exception:
            pass
        return chips

    # ── Mémoires ───────────────────────────────────────────────────────────

    def refresh(self):
        """Rafraîchit la ligne Mémoires."""
        inner = self._mem_inner
        while inner.count():
            item = inner.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        mw = getattr(self.parent_editor, 'main_window', None)
        memories = getattr(mw, 'memories', None) if mw else None
        count = 0

        if memories:
            for mem_col, col_mems in enumerate(memories):
                for row_idx, mem in enumerate(col_mems):
                    if mem is None:
                        continue
                    color = self._dominant_color(mem, mw, mem_col, row_idx)
                    label = f"MEM {mem_col + 1}.{row_idx + 1}"
                    btn = MemoryDragButton(label, color, mem_col, row_idx)
                    inner.addWidget(btn)
                    count += 1

        if count == 0:
            empty = QLabel(tr("lt_no_memory"))
            empty.setStyleSheet("color: #444; font-size: 10px; font-style: italic; background: transparent;")
            inner.addWidget(empty)

        inner.addStretch()

    @staticmethod
    def _dominant_color(mem, mw, mem_col, row):
        custom = getattr(mw, 'memory_custom_colors', None)
        if custom and custom[mem_col][row]:
            return QColor(custom[mem_col][row])
        counts = {}
        for ps in mem.get("projectors", []):
            if ps.get("level", 0) > 0:
                c = ps.get("base_color", "#000")
                counts[c] = counts.get(c, 0) + 1
        if counts:
            return QColor(max(counts, key=counts.get))
        return QColor("#444444")


class LightTrack(QWidget):
    """Une piste de lumiere (une ligne dans la timeline)"""

    # ── Géométrie verticale d'un bloc - SOURCE UNIQUE ────────────────────────
    # Ces trois valeurs étaient recopiées en dur dans le rendu (y=10, h=40), le
    # test de survol (10 < y < 50), les marqueurs de fondu enchaîné (30 → 50) et
    # les fantômes de copie. Toute densité de lignes autre que 100 % les faisait
    # diverger : le bloc dessiné n'était plus celui qu'on pouvait attraper.
    # Elles passent maintenant par clip_top() / clip_h() / clip_bottom(), qui
    # appliquent l'échelle choisie dans le menu Affichage.
    _CLIP_TOP_BASE = 10    # marge au-dessus du bloc, à l'échelle 1
    _CLIP_H_BASE   = 40    # hauteur du bloc, à l'échelle 1
    _CLIP_H_MIN    = 8     # en dessous, un bloc n'est plus attrapable

    def __init__(self, name, total_duration, parent_editor, color="#4488ff"):
        super().__init__()
        self.name = name
        self.total_duration = total_duration
        self.parent_editor = parent_editor
        self.track_color = QColor(color)
        self.clips = []
        self.pixels_per_ms = 0.05
        self.is_sequence_track  = False   # piste dédiée aux clips de séquence AKAI
        self.is_effect_track    = False   # piste dédiée aux effets lumière
        self.is_position_track  = False   # piste dédiée aux positions lyre
        self.is_gobo_track      = False   # piste dédiée aux gobos
        # Piste dédiée à UN projecteur : `name` est alors une clé « @A2 »
        # (core.projector_track_key) et non un nom de groupe, et le libellé
        # affiché est réécrit après coup avec le nom de la fixture.
        self.is_projector_track = False
        # ── En-tête de piste (colonne gelée de 145 px) ───────────────────
        # Dessinée dans paintEvent, et non plus par des widgets enfants : un
        # QLabel encadré plus deux QPushButton par piste, c'était ~180 widgets à
        # replacer à la main à chaque défilement sur un rig de 50 fixtures, et un
        # pavé gris qui écrasait la timeline. Ici : cadenas, nom, oeil, à plat.
        self.display_label = name    # texte affiché (≠ `name` pour un projecteur)
        self.label_indent  = 0       # retrait : rattache un projo à son groupe
        self.locked        = False   # cadenas : la piste refuse toute édition
        self.lockable      = True    # faux pour l'Audio (rien à protéger)
        self._hdr_hover    = None    # 'lock' quand la souris est dessus
        self.row_hidden    = False   # oeil : masquée de la timeline (vue seule)
        # Flèche de repli : posée par l'éditeur sur une piste de GROUPE qui a des
        # pistes « un projecteur seul » sous elle. Un clic replie le paquet.
        self.foldable      = False
        self.folded        = False

        self._normal_min_height = 100 if name == "Audio" else 60
        # Densité de la timeline (menu Affichage → Hauteur des lignes) : 1.0 =
        # taille d'origine, 0.5 = moitié, 0.25 = quart. Multiplie à la fois la
        # hauteur de la ligne, celle du bloc et la taille des textes.
        self._h_scale = 1.0
        self.setMinimumHeight(self._normal_min_height)
        # Fixer la largeur minimale dès l'init pour que le scrollbar horizontal apparaisse
        self.setMinimumWidth(145 + int(self.total_duration * self.pixels_per_ms) + 50)
        self.setAcceptDrops(True)
        self.setStyleSheet("""
            QWidget {
                background: #0a0a0a;
                border-bottom: 1px solid #2a2a2a;
            }
        """)

        # Variables pour interaction souris
        self.dragging_clip = None
        self.drag_offset = 0
        self.drag_start_positions = {}  # Pour drag multi-clips
        self.resizing_clip = None
        self.resize_edge = None
        self.resizing_xfade = None      # bloc dont on redimensionne le fondu enchaîné
        self._xfade_junction_x = 0
        self.selected_clips = []
        self.saved_positions = {}

        # Magnétisme
        self._snap_active = False
        self._snap_x = 0  # position pixel de la ligne de snap

        # Surlignage drop zone (drag depuis bibliothèque)
        self._drag_active = False

        # Cross-track drag
        self._cross_target_active = False
        self._cross_track_target = None

        # Fantômes d'Alt+glisser (copie) : [(start_ms, duree_ms, QColor)].
        # Pendant une copie, les blocs d'origine restent en place et c'est ce
        # fantôme qui suit le curseur - comme sur un pupitre lumière.
        self._drag_ghosts = []
        # Décalage courant du glisser. En copie les blocs ne bougeant plus,
        # c'est la SEULE trace de la distance parcourue au relâché.
        self._drag_delta = 0.0

        # Position du clic droit pour "Couper ici"
        self.last_context_click_x = 0

        # Forme d'onde audio
        self.waveform_data = None
        # Cache pixmap de la waveform (couche statique coûteuse)
        self._wave_cache = None
        self._wave_cache_key = None

        self.setMouseTracking(True)

    # ── Géométrie verticale à l'échelle courante ─────────────────────────────

    def clip_top(self):
        """Ordonnée du haut d'un bloc dans la piste."""
        return max(1, int(round(self._CLIP_TOP_BASE * self._h_scale)))

    def clip_h(self):
        """Hauteur d'un bloc."""
        return max(self._CLIP_H_MIN, int(round(self._CLIP_H_BASE * self._h_scale)))

    def clip_bottom(self):
        return self.clip_top() + self.clip_h()

    def font_px(self, base):
        """Taille de police mise à l'échelle, ou 0 si le texte ne rentre plus.

        Rendre 0 est un signal : à densité forte, les libellés à l'intérieur des
        blocs sont illisibles et brouillent la couleur - mieux vaut ne rien
        écrire que d'empiler des pixels. Les appelants testent `if px:`.
        """
        h = self.clip_h()
        if h < 16:
            return 0
        return max(8, min(int(base), h - 6))

    # ── En-tête de piste : géométrie et rendu ────────────────────────────────
    #
    # Trois zones dans la colonne gelée de 145 px, calquées sur un en-tête de
    # piste de montage : cadenas, nom, oeil. Tout est peint - le clic tape dans
    # les MÊMES rectangles que le rendu (`_header_rects`), donc aucune dérive
    # possible entre ce qu'on voit et ce qu'on touche, à n'importe quelle densité.
    HEADER_W = 145

    def _multi_family(self):
        """('effect'|'sequence', pistes de la famille) si cette piste appartient
        à une famille multi-lignes, sinon (None, []).

        Seules les pistes Effet et Séquence s'empilent : ce sont les deux qui
        fusionnent (superposition d'effets, HTP de mémoires). Les autres -
        Position, Gobo, groupes, projecteurs - sont uniques par conception, une
        deuxième ligne n'y voudrait rien dire.
        """
        ed = self.parent_editor
        if getattr(self, 'is_effect_track', False):
            return 'effect', list(getattr(ed, '_effect_tracks', None) or [])
        if getattr(self, 'is_sequence_track', False):
            return 'sequence', list(getattr(ed, '_sequence_tracks', None) or [])
        return None, []

    def _header_actions(self):
        """Icônes d'action de l'en-tête, de droite à gauche.

        Le « ＋ » ne s'affiche que sur la DERNIÈRE piste de la famille - une
        ligne par piste meublerait la colonne pour rien - et le « × » que sur
        les pistes ajoutées, jamais sur la première : c'est elle que chargent
        les montages existants et que vise le code par son nom.
        """
        pre = ['fold'] if getattr(self, 'foldable', False) else []
        fam, pistes = self._multi_family()
        if not fam or self not in pistes:
            return pre
        maxi = getattr(self.parent_editor,
                       '_MAX_EFFECT_TRACKS' if fam == 'effect'
                       else '_MAX_SEQUENCE_TRACKS', 8)
        actions = []
        if pistes[-1] is self and len(pistes) < maxi:
            actions.append('add')
        if pistes.index(self) > 0:
            actions.append('del')
        return pre + actions

    def _header_rects(self, offset):
        """{'lock': QRect, 'add'/'del': QRect} en coordonnées widget.

        `offset` = défilement horizontal : la colonne est gelée au bord gauche
        du viewport, elle suit donc la barre de défilement. La case du cadenas
        est réservée même quand la piste n'en porte pas (l'Audio), pour que TOUS
        les noms s'alignent sur la même verticale.

        Les actions se rangent à DROITE, en partant du bord : le nom leur cède
        la place (cf. `_paint_header`), il n'est jamais recouvert.
        """
        h = self.height()
        side = 15 if h >= 26 else max(9, h - 6)
        cy = max(0, (h - side) // 2)
        rects = {'lock': QRect(offset + 11 + self.label_indent, cy, side, side)}
        if h >= 18:
            x = offset + self.HEADER_W - 8 - side
            for key in self._header_actions():
                rects[key] = QRect(x, cy, side, side)
                x -= side + 4
        return rects

    def _paint_header(self, painter, offset):
        """Peint la colonne gelée : fond, accent de groupe, cadenas, nom."""
        h = self.height()
        painter.fillRect(offset, 0, self.HEADER_W, h, self.HEADER_BG)
        bar = QColor(self.track_color)
        bar.setAlpha(220)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(bar))
        painter.drawRect(offset, 0, 5, h)
        painter.setPen(QPen(QColor("#242428"), 1))
        painter.drawLine(offset + self.HEADER_W, 0, offset + self.HEADER_W, h)

        rects = self._header_rects(offset)
        r = rects['lock']
        # Sous ~18 px de ligne, un pictogramme devient une tache : on ne garde
        # que le nom. Le clic droit reste la porte d'entrée des réglages.
        icone = h >= 18 and self.lockable
        if icone:
            self._paint_lock(painter, r)
        gauche_actions = offset + self.HEADER_W - 10
        for key in ('fold', 'add', 'del'):
            if key in rects:
                self._paint_header_action(painter, rects[key], key)
                gauche_actions = min(gauche_actions, rects[key].left())

        px = self.header_font_px()
        if not px:
            return
        # Même typo que la bibliothèque de gauche : Segoe UI 11 px, sans gras.
        # Un en-tête de piste est un repère, pas un titre - le gras et les 12 px
        # d'avant alourdissaient une colonne qu'on lit soixante fois par écran.
        f = painter.font()
        f.setFamilies(self.NAME_FAMILIES)
        f.setBold(False)
        f.setPixelSize(px)
        painter.setFont(f)
        painter.setPen(self.NAME_LOCKED if self.locked else self.NAME_COLOR)
        x0 = r.right() + 9
        larg = gauche_actions - 6 - x0
        if larg > 12:
            fm = painter.fontMetrics()
            painter.drawText(QRect(x0, 0, larg, h), Qt.AlignVCenter | Qt.AlignLeft,
                             fm.elidedText(self.display_name(), Qt.ElideRight, larg))

    # Palette et typo de l'en-tête, alignées sur la bibliothèque de gauche
    # (`_LibraryItem` : Segoe UI, 11 px, #999, sans gras). L'en-tête est PEINT,
    # il ne récupère donc pas la feuille de style de la fenêtre comme le ferait
    # un QLabel : la famille est posée explicitement, sans quoi il retomberait
    # sur la police par défaut de Qt et jurerait avec le reste de l'éditeur.
    NAME_FAMILIES = ["Segoe UI", "Arial", "Helvetica", "sans-serif"]
    HEADER_BG   = QColor("#0d0d0d")
    NAME_COLOR  = QColor("#999999")
    NAME_LOCKED = QColor("#6d6d73")
    LOCK_IDLE   = QColor("#78787f")
    LOCK_HOVER  = QColor("#c9c9d0")
    LOCK_ON     = QColor("#e0c060")

    def header_font_px(self):
        """Taille du nom dans l'en-tête, ou 0 si la ligne est trop basse."""
        h = self.height()
        if h < 11:
            return 0
        return max(8, min(11, h - 6))

    def _paint_lock(self, painter, r):
        """Cadenas plein, anse en crochet - le dessin d'un pupitre de montage.

        Corps plein avec sa serrure ajourée, anse tracée par-dessus : fermée et
        centrée quand la piste est verrouillée, ouverte en crochet vers la
        gauche sinon. Tout est proportionnel au côté `w`, donc l'icône reste
        juste de 9 px (densité 25 %) à 15 px (densité 100 %).
        """
        from PySide6.QtCore import QRectF
        w = r.width()
        col = (self.LOCK_ON if self.locked else
               self.LOCK_HOVER if self._hdr_hover == 'lock' else self.LOCK_IDLE)

        # ── Corps ────────────────────────────────────────────────────────
        bx0 = r.left() + 0.14 * w
        bx1 = r.left() + 0.90 * w
        by0 = r.top() + 0.44 * w
        by1 = r.top() + 0.95 * w
        bcx = (bx0 + bx1) / 2.0
        corps = QRectF(bx0, by0, bx1 - bx0, by1 - by0)

        # ── Anse ─────────────────────────────────────────────────────────
        # Tracée AVANT le corps : le corps la recouvre proprement là où elle
        # s'y enfonce, sans avoir à calculer la jonction.
        ep = max(1.4, 0.17 * w)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(col, ep, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        anse = QPainterPath()
        if self.locked:
            R = 0.24 * w
            cy = by0 - 0.10 * w
            anse.moveTo(bcx + R, by0)
            anse.lineTo(bcx + R, cy)
            anse.arcTo(QRectF(bcx - R, cy - R, 2 * R, 2 * R), 0, 180)
            anse.lineTo(bcx - R, by0)
        else:
            # Crochet : la branche droite plonge dans le corps, la gauche reste
            # libre EN L'AIR - c'est ce déséquilibre qui se lit « ouvert » d'un
            # coup d'oeil. Le bout libre doit s'arrêter franchement au-dessus du
            # corps : posé dessus, il repassait sous le remplissage du corps et
            # les deux états devenaient impossibles à distinguer.
            R = 0.22 * w
            ax = bcx + 0.06 * w
            cy = by0 - 0.24 * w
            anse.moveTo(ax, by0)
            anse.lineTo(ax, cy)
            anse.arcTo(QRectF(ax - 2 * R, cy - R, 2 * R, 2 * R), 0, 180)
            anse.lineTo(ax - 2 * R, by0 - 0.13 * w)
        painter.drawPath(anse)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(col))
        painter.drawRoundedRect(corps, 0.08 * w, 0.08 * w)

        # ── Serrure ajourée ──────────────────────────────────────────────
        # Sous 13 px, le trou de serrure n'est plus qu'un pixel sale : on laisse
        # le corps plein, la silhouette suffit à reconnaître un cadenas.
        if w >= 13:
            painter.setBrush(QBrush(self.HEADER_BG))
            tr = 0.11 * w
            tcy = by0 + 0.34 * (by1 - by0)
            painter.drawEllipse(QRectF(bcx - tr, tcy - tr, 2 * tr, 2 * tr))
            fente = QPainterPath()
            fente.moveTo(bcx - tr * 0.62, tcy)
            fente.lineTo(bcx + tr * 0.62, tcy)
            fente.lineTo(bcx + tr * 0.34, by1 - 0.17 * (by1 - by0))
            fente.lineTo(bcx - tr * 0.34, by1 - 0.17 * (by1 - by0))
            fente.closeSubpath()
            painter.drawPath(fente)

    ADD_IDLE  = QColor("#5e6a5e")
    ADD_HOVER = QColor("#8bd88b")
    DEL_IDLE  = QColor("#6a5252")
    DEL_HOVER = QColor("#e07070")

    def _paint_header_action(self, painter, r, key):
        """« ＋ » (ajouter une piste de la famille) ou « × » (retirer celle-ci).

        Peints au trait comme le cadenas, et dans les MÊMES rectangles que le
        test de clic : à aucune densité de ligne l'icône ne peut se décaler de
        sa cible.
        """
        survol = (self._hdr_hover == key)
        if key == 'fold':
            # Chevron : ▾ paquet déplié, ▸ paquet replié.
            col = self.LOCK_HOVER if survol else self.LOCK_IDLE
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(col, max(1.4, r.width() * 0.12), Qt.SolidLine,
                                Qt.RoundCap, Qt.RoundJoin))
            cx, cy = r.center().x(), r.center().y()
            m = max(3, int(r.width() * 0.26))
            if self.folded:
                painter.drawPolyline([QPoint(cx - m // 2, cy - m), QPoint(cx + m // 2, cy),
                                      QPoint(cx - m // 2, cy + m)])
            else:
                painter.drawPolyline([QPoint(cx - m, cy - m // 2), QPoint(cx, cy + m // 2),
                                      QPoint(cx + m, cy - m // 2)])
            return
        col = ((self.ADD_HOVER if survol else self.ADD_IDLE) if key == 'add'
               else (self.DEL_HOVER if survol else self.DEL_IDLE))
        if survol:
            painter.setPen(Qt.NoPen)
            fond = QColor(col)
            fond.setAlpha(38)
            painter.setBrush(QBrush(fond))
            painter.drawRoundedRect(r.adjusted(-1, -1, 1, 1), 3, 3)
        m = max(3, int(r.width() * 0.28))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(col, max(1.4, r.width() * 0.11),
                            Qt.SolidLine, Qt.RoundCap))
        cx, cy = r.center().x(), r.center().y()
        if key == 'add':
            painter.drawLine(cx - m, cy, cx + m, cy)
            painter.drawLine(cx, cy - m, cx, cy + m)
        else:
            painter.drawLine(cx - m, cy - m, cx + m, cy + m)
            painter.drawLine(cx + m, cy - m, cx - m, cy + m)

    def header_hit(self, x, y):
        """'lock', 'fold', 'add', 'del' si le point touche l'icône, sinon None."""
        offset = self._scroll_offset()
        if not (offset <= x < offset + self.HEADER_W) or self.height() < 18:
            return None
        rects = self._header_rects(offset)
        for key in ('fold', 'add', 'del'):
            if key in rects and rects[key].adjusted(-3, -3, 3, 3).contains(int(x), int(y)):
                return key
        if not self.lockable:
            return None
        # Cible élargie : à 9 px de côté, viser au pixel près est intenable.
        r = rects['lock']
        return 'lock' if r.adjusted(-5, -4, 5, 4).contains(int(x), int(y)) else None

    def run_header_action(self, key):
        """Exécute « ＋ » / « × ». Retourne True si la piste vient d'être retirée.

        ⚠️ Le « × » supprime une piste ET ses blocs, et REC Lumière n'a pas de
        Ctrl+Z sur la structure des pistes : on demande confirmation dès qu'il y
        a quelque chose dessus.
        """
        fam, _pistes = self._multi_family()
        ed = self.parent_editor
        if fam == 'effect':
            ajouter, retirer = ed._add_effect_track, ed._remove_effect_track
        elif fam == 'sequence':
            ajouter, retirer = ed._add_sequence_track, ed._remove_sequence_track
        else:
            return False

        if key == 'add':
            ajouter()
        elif key == 'del':
            if self.clips and QMessageBox.question(
                    self, tr("lt_hdr_del_track_title"),
                    tr("lt_hdr_del_track_confirm",
                       track=self.display_name(), n=len(self.clips)),
                    QMessageBox.Yes | QMessageBox.Cancel,
                    QMessageBox.Cancel) != QMessageBox.Yes:
                return False
            retirer(self)
        else:
            return False

        # Le « ＋ » change de ligne (nouvelle dernière piste) : toutes les
        # en-têtes de la famille doivent être repeintes, pas seulement celle-ci
        # - qui, sur un « × », n'existe déjà plus.
        for t in list(getattr(ed, 'tracks', None) or []):
            if t is not self:
                t.update()
        if key == 'del':
            return True
        self.update()
        return False

    def update_header_hover(self, x, y):
        """Survol du cadenas : ne repeint que la colonne, et que si ça change."""
        zone = self.header_hit(x, y)
        if zone == self._hdr_hover:
            return
        self._hdr_hover = zone
        # L'en-tête est PEINT : sans widget dessous, il n'y a pas de tooltip
        # automatique - c'est le survol qui la pose.
        if zone in ('add', 'del'):
            fam, _ = self._multi_family()
            cle = ('lt_hdr_add_effect' if fam == 'effect' else 'lt_hdr_add_sequence') \
                if zone == 'add' else 'lt_hdr_del_track'
            QToolTip.showText(QCursor.pos(), tr(cle), self)
        elif zone == 'fold':
            QToolTip.showText(QCursor.pos(), tr('lt_hdr_fold'), self)
        off = self._scroll_offset()
        self.update(QRect(off, 0, self.HEADER_W, self.height()))

    def _scroll_offset(self):
        """Décalage horizontal courant du viewport (0 si l'éditeur n'en a pas)."""
        sc = getattr(self.parent_editor, 'tracks_scroll', None)
        return sc.horizontalScrollBar().value() if sc is not None else 0

    def leaveEvent(self, event):
        """Sortie de la piste : le cadenas ne doit pas rester allumé."""
        if self._hdr_hover is not None:
            self._hdr_hover = None
            self.update()
        super().leaveEvent(event)

    def set_locked(self, locked):
        """Cadenas.

        Une piste verrouillée refuse tout ce qui modifie ses blocs - glisser,
        redimensionner, déposer, peindre, couper, supprimer - mais continue de
        s'afficher ET de jouer normalement. C'est une protection d'édition, pas
        un mute : le show sort exactement pareil.
        """
        self.locked = bool(locked)
        if self.locked:
            self.selected_clips.clear()
        self.update()

    def set_base_height(self, px):
        """Hauteur de référence de la ligne à l'échelle 1 (50 px pour les pistes
        spécialisées, 60 pour un groupe, 100 pour l'Audio)."""
        self._normal_min_height = px
        self.apply_height_scale(self._h_scale)

    def apply_height_scale(self, scale):
        """Applique une densité (1.0 / 0.75 / 0.5 / 0.25) à toute la ligne."""
        self._h_scale = max(0.2, min(1.0, float(scale)))
        row = max(1, int(round(self._normal_min_height * self._h_scale)))
        self.setMinimumHeight(row)
        self.setMaximumHeight(row)
        self.update_clips()
        self.updateGeometry()
        self.update()

    def display_name(self):
        """Libellé lisible de la piste.

        Pour une piste projecteur, `name` est une clé interne (« @A2 », cf.
        `core.projector_track_key`) qu'on ne montre JAMAIS : le libellé porte le
        nom de la fixture.

        Les pistes fixes « Effet », « Séquence », « Position » (et « Effet 2 »,
        « Séquence 3 »…) gardent leur nom FRANÇAIS comme clé : le code et les
        montages enregistrés les retrouvent par ce nom (`track_map`, préfixes
        `Effet` / `Séquence` au chargement, restitution). On ne traduit donc que
        le libellé affiché - avant, ces en-têtes restaient en français dans
        toutes les langues.
        """
        # `display_label` vaut `name` par défaut (__init__) : seul un libellé
        # réellement différent (piste projecteur) court-circuite la traduction.
        if self.display_label and self.display_label != self.name:
            return self.display_label
        for base, key in (("Effet", "lt_track_effect"), ("Séquence", "lt_track_sequence"),
                          ("Position", "lt_track_position")):
            if self.name == base:
                return tr(key)
            if self.name.startswith(base + " ") and self.name[len(base) + 1:].isdigit():
                return f"{tr(key)} {self.name[len(base) + 1:]}"
        return self.name

    def targets_moving_head(self):
        """True si la piste pilote au moins une lyre.

        C'est ce qui ouvre le menu « Mouvement » d'un bloc. Le test portait
        auparavant sur le seul nom « Lyres » : une piste dédiée à UNE lyre
        (clé « @Lyres2 ») n'y avait donc pas droit, alors que le moteur d'aperçu
        comme la restitution appliquent déjà le pan/tilt d'un bloc quelle que
        soit sa piste.
        """
        try:
            mw = self.parent_editor.main_window
            idxs = mw.get_track_to_indices().get(self.name, [])
            return any(getattr(mw.projectors[i], 'fixture_type', '') in ('Moving Head', 'Laser')
                       for i in idxs if i < len(mw.projectors))
        except Exception:
            return self.name == "Lyres"

    def generate_waveform(self, audio_path, max_samples=5000, progress_callback=None, cancel_check=None):
        """Genere des donnees de forme d'onde a partir d'un fichier audio ou video"""
        print(f"🎵 Generation forme d'onde: {audio_path}")

        # Detecter les fichiers video -> extraction audio via ffmpeg
        ext = ''
        if '.' in audio_path:
            ext = audio_path.rsplit('.', 1)[-1].lower()
        video_extensions = ['mp4', 'mov', 'avi', 'mkv', 'wmv', 'flv', 'webm', 'm4v', 'mpg', 'mpeg']

        if ext in video_extensions:
            print(f"   Fichier video detecte (.{ext}), tentative extraction audio...")
            # Essai 1: ffmpeg
            result = self._extract_waveform_ffmpeg(audio_path, max_samples, cancel_check=cancel_check)
            if result:
                return result
            if cancel_check and cancel_check():
                return None
            # Essai 2: QAudioDecoder (natif Qt, pas de dependance externe)
            result = self._extract_waveform_qt(audio_path, max_samples, progress_callback=progress_callback, cancel_check=cancel_check)
            if result:
                return result
            print("   Aucune methode disponible pour extraire l'audio de la video")
            return None

        # Essayer WAV natif d'abord (rapide)
        try:
            with wave.open(audio_path, 'rb') as wav_file:
                n_channels = wav_file.getnchannels()
                sampwidth = wav_file.getsampwidth()
                framerate = wav_file.getframerate()
                n_frames = wav_file.getnframes()

                print(f"   WAV detecte: {n_channels}ch, {sampwidth*8}bit, {framerate}Hz")

                frames = wav_file.readframes(n_frames)

                if sampwidth == 1:
                    dtype = 'B'
                    audio_data = array.array(dtype, frames)
                    audio_data = [x - 128 for x in audio_data]
                elif sampwidth == 2:
                    dtype = 'h'
                    audio_data = array.array(dtype, frames)
                else:
                    return None

                if n_channels == 2:
                    audio_data = [abs(audio_data[i] + audio_data[i+1]) // 2 for i in range(0, len(audio_data), 2)]
                else:
                    audio_data = [abs(x) for x in audio_data]

                return self._downsample_waveform(audio_data, max_samples)

        except wave.Error:
            print(f"   Pas un fichier WAV, tentative decodage...")
            # Essai 1: ffmpeg - le plus robuste, gere tous les MP3 (VBR, ID3 corrompus, encodages non-standard)
            result = self._extract_waveform_ffmpeg(audio_path, max_samples, cancel_check=cancel_check)
            if result:
                return result
            if cancel_check and cancel_check():
                return None
            # Essai 2: miniaudio
            result = self._decode_with_miniaudio(audio_path, max_samples, cancel_check=cancel_check)
            if result:
                return result
            if cancel_check and cancel_check():
                return None
            # Essai 3: QAudioDecoder (fallback natif Qt)
            return self._extract_waveform_qt(audio_path, max_samples, progress_callback=progress_callback, cancel_check=cancel_check)

        except Exception as e:
            print(f"❌ Erreur generation forme d'onde: {e}")
            return None

    def _decode_with_miniaudio(self, audio_path, max_samples, cancel_check=None):
        """Decode un fichier audio (MP3/FLAC/OGG/AAC...) via miniaudio ou subprocess"""
        # Essai 1 : miniaudio en direct dans un thread pour ne pas bloquer l'UI
        if HAS_MINIAUDIO:
            import threading
            result_holder = [None]
            error_holder = [None]

            def _run():
                try:
                    decoded = miniaudio.decode_file(
                        audio_path,
                        output_format=miniaudio.SampleFormat.SIGNED16,
                        nchannels=1,
                        sample_rate=22050
                    )
                    samples = array.array('h', decoded.samples)
                    audio_data = [abs(s) for s in samples]
                    result_holder[0] = self._downsample_waveform(audio_data, max_samples)
                except Exception as e:
                    error_holder[0] = e

            thread = threading.Thread(target=_run, daemon=True)
            thread.start()
            _ma_start = time.time()
            _ma_timed_out = False
            while thread.is_alive():
                if cancel_check and cancel_check():
                    return None
                # Garde-fou : miniaudio (décodeur C) peut se figer INDÉFINIMENT sur
                # certains MP3 (VBR / ID3 non standard). Sans cette borne, la boucle
                # tournait à l'infini → « analyse bloquée » sur les machines SANS
                # ffmpeg (le seul chemin qui atteint miniaudio ici - avec ffmpeg
                # dans le PATH, l'étape précédente court-circuite). On abandonne
                # après 30 s et on laisse le décodeur Qt natif prendre le relais.
                if time.time() - _ma_start > 30:
                    _ma_timed_out = True
                    print("   ⚠️ miniaudio direct s'est figé (>30s) - abandon, bascule décodeur Qt")
                    break
                QApplication.processEvents()
                time.sleep(0.05)

            if result_holder[0] is not None:
                print(f"   miniaudio direct: {len(result_holder[0])} points")
                return result_holder[0]
            if error_holder[0]:
                print(f"   ⚠️ miniaudio direct echoue: {error_holder[0]}")
            if _ma_timed_out:
                # Le même décodeur relancé en subprocess se figerait pareil : on
                # saute directement au décodeur Qt (géré par l'appelant).
                return None

        # Essai 2 : subprocess vers Python 3.12 qui a miniaudio
        return self._decode_via_subprocess(audio_path, max_samples, cancel_check=cancel_check)

    def _decode_via_subprocess(self, audio_path, max_samples, cancel_check=None):
        """Decode via subprocess Python 3.12 (qui a miniaudio installe)"""
        import subprocess
        import json
        import os
        import threading

        # Chercher Python 3.12
        py312 = r"C:\Users\nikop\AppData\Local\Programs\Python\Python312\python.exe"
        if not os.path.exists(py312):
            for p in [r"C:\Python312\python.exe", r"C:\Python\python.exe"]:
                if os.path.exists(p):
                    py312 = p
                    break
            else:
                print(f"   ⚠️ Python 3.12 introuvable pour miniaudio")
                return None

        # Script inline qui decode et renvoie les amplitudes en JSON
        script = f'''
import miniaudio, array, json, sys
decoded = miniaudio.decode_file(
    r"{audio_path}",
    output_format=miniaudio.SampleFormat.SIGNED16,
    nchannels=1,
    sample_rate=22050
)
samples = array.array("h", decoded.samples)
step = max(1, len(samples) // {max_samples})
waveform = []
for i in range(0, len(samples), step):
    chunk = [abs(samples[j]) for j in range(i, min(i+step, len(samples)))]
    waveform.append(max(chunk))
max_val = max(waveform) if waveform else 1
waveform = [x / max_val for x in waveform] if max_val > 0 else waveform
print(json.dumps(waveform))
'''
        # Utiliser un thread pour eviter le deadlock de pipe (stdout peut depasser le buffer)
        proc_ref = [None]
        result_holder = [None]
        error_holder = [None]

        def run_proc():
            try:
                _kwargs = {}
                if sys.platform == "win32":
                    _kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                proc = subprocess.Popen(
                    [py312, "-c", script],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    **_kwargs
                )
                proc_ref[0] = proc
                # communicate() gere correctement le buffering
                stdout, stderr = proc.communicate(timeout=30)
                result_holder[0] = (proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if proc_ref[0]:
                    proc_ref[0].kill()
                    proc_ref[0].communicate()
                print("   ⚠️ Subprocess timeout (30s)")
            except Exception as e:
                error_holder[0] = e

        thread = threading.Thread(target=run_proc, daemon=True)
        thread.start()

        start_t = time.time()
        while thread.is_alive():
            if cancel_check and cancel_check():
                if proc_ref[0]:
                    proc_ref[0].kill()
                return None
            QApplication.processEvents()
            time.sleep(0.05)
            if time.time() - start_t > 35:
                if proc_ref[0]:
                    proc_ref[0].kill()
                return None

        if error_holder[0] or result_holder[0] is None:
            if error_holder[0]:
                print(f"   ❌ Erreur subprocess: {error_holder[0]}")
            return None

        returncode, stdout, stderr = result_holder[0]
        if returncode != 0:
            print(f"   ⚠️ Subprocess erreur: {stderr[:200]}")
            return None

        try:
            waveform = json.loads(stdout.strip())
            print(f"   ✅ subprocess Python3.12 miniaudio: {len(waveform)} points")
            self.waveform_data = waveform
            return waveform
        except Exception as e:
            print(f"   ❌ Erreur parsing JSON: {e}")
            return None

    def _extract_waveform_ffmpeg(self, media_path, max_samples, cancel_check=None):
        """Extrait la forme d'onde d'un fichier video via ffmpeg"""
        import subprocess
        import tempfile
        import os

        temp_wav = None
        stderr_log = None
        try:
            temp_wav = tempfile.mktemp(suffix='.wav')
            stderr_log = tempfile.mktemp(suffix='.log')

            # ffmpeg: extraire l'audio en WAV mono 22050Hz 16-bit.
            #  -nostdin : ne jamais attendre une entrée clavier (sinon hang).
            #  -loglevel error -nostats : sortie stderr minimale.
            # ⚠ stderr est redirigé vers un FICHIER (jamais bloquant), pas un PIPE :
            #   un PIPE non drainé pendant la boucle d'attente se remplit (~64 Ko) et
            #   bloque ffmpeg en écriture → analyse figée à 0% jusqu'au timeout. C'est
            #   la cause du « bloqué à 0% » sur certains MP3 (plus longs / plus verbeux).
            cmd = [
                _ffmpeg_exe(), '-nostdin', '-loglevel', 'error', '-nostats',
                '-i', media_path, '-vn', '-ac', '1', '-ar', '22050',
                '-acodec', 'pcm_s16le', '-y', temp_wav
            ]

            _ff_kwargs = {}
            if sys.platform == "win32":
                _ff_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            with open(stderr_log, 'wb') as _errf:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=_errf, **_ff_kwargs)
                start_t = time.time()
                while proc.poll() is None:
                    if cancel_check and cancel_check():
                        proc.kill()
                        proc.wait()
                        return None
                    QApplication.processEvents()
                    time.sleep(0.1)
                    if time.time() - start_t > 120:
                        proc.kill()
                        proc.wait()
                        print("   ⚠️ ffmpeg timeout (120s)")
                        return None
                proc.wait()

            if proc.returncode != 0:
                try:
                    stderr_short = open(stderr_log, 'rb').read().decode(errors='replace')[:200]
                except Exception:
                    stderr_short = ''
                print(f"   ⚠️ ffmpeg extraction echouee: {stderr_short}")
                return None

            if not os.path.exists(temp_wav) or os.path.getsize(temp_wav) < 100:
                print("   ⚠️ Fichier WAV extrait vide ou inexistant")
                return None

            # Lire le WAV extrait
            with wave.open(temp_wav, 'rb') as wav_file:
                n_frames = wav_file.getnframes()
                sampwidth = wav_file.getsampwidth()

                if sampwidth != 2 or n_frames == 0:
                    print(f"   ⚠️ Format WAV inattendu: {sampwidth}bytes, {n_frames} frames")
                    return None

                frames = wav_file.readframes(n_frames)
                audio_data = array.array('h', frames)
                audio_data = [abs(x) for x in audio_data]
                print(f"   ✅ ffmpeg extraction: {len(audio_data)} samples")
                return self._downsample_waveform(audio_data, max_samples)

        except FileNotFoundError:
            print("   ⚠️ ffmpeg non trouve dans le PATH")
            return None
        except Exception as e:
            print(f"   ❌ Erreur ffmpeg: {e}")
            return None
        finally:
            for _f in (temp_wav, stderr_log):
                if _f:
                    try:
                        os.unlink(_f)
                    except OSError:
                        pass

    def _extract_waveform_qt(self, media_path, max_samples, progress_callback=None, cancel_check=None):
        """Extrait la forme d'onde via QAudioDecoder (natif Qt, fonctionne pour audio ET video)"""
        if not HAS_QAUDIO_DECODER:
            print("   QAudioDecoder non disponible")
            return None

        import time

        print(f"   Tentative QAudioDecoder pour: {media_path}")

        try:
            decoder = QAudioDecoder()

            # Format basse resolution pour vitesse : mono, 16-bit, 8000Hz
            fmt = QAudioFormat()
            fmt.setSampleRate(8000)
            fmt.setChannelCount(1)
            fmt.setSampleFormat(QAudioFormat.Int16)
            decoder.setAudioFormat(fmt)

            decoder.setSource(QUrl.fromLocalFile(media_path))

            # Accumuler directement les pics par blocs (pas tous les samples)
            chunk_peaks = []
            samples_per_chunk = max(1, (8000 * 120) // max_samples)  # ~120s couvert
            current_chunk = []
            finished = [False]
            error_msg = [None]
            total_duration_ms = [0]

            def on_buffer_ready():
                nonlocal current_chunk
                buf = decoder.read()
                if buf.isValid():
                    raw = bytes(buf.data())
                    n = len(raw) // 2
                    if n == 0:
                        return
                    samples = array.array('h', raw)
                    for v in samples:
                        current_chunk.append(abs(v))
                        if len(current_chunk) >= samples_per_chunk:
                            chunk_peaks.append(max(current_chunk))
                            current_chunk = []

            def on_finished():
                finished[0] = True

            def on_error(error):
                error_msg[0] = str(decoder.errorString())
                finished[0] = True

            def on_duration_changed(dur):
                if dur > 0:
                    total_duration_ms[0] = dur

            decoder.bufferReady.connect(on_buffer_ready)
            decoder.finished.connect(on_finished)
            decoder.error.connect(on_error)
            decoder.durationChanged.connect(on_duration_changed)

            decoder.start()

            # Attendre la fin du decodage (max 120s)
            start_time = time.time()
            last_progress_pct = [0]
            while not finished[0] and (time.time() - start_time) < 120:
                QCoreApplication.processEvents()
                time.sleep(0.005)

                if cancel_check and cancel_check():
                    decoder.stop()
                    return None

                # Rapporter la progression
                if progress_callback and total_duration_ms[0] > 0:
                    pos = decoder.position()
                    if pos > 0:
                        pct = min(99, int(pos * 100 / total_duration_ms[0]))
                        if pct > last_progress_pct[0]:
                            last_progress_pct[0] = pct
                            progress_callback(pct)

            decoder.stop()

            # Ajouter le dernier chunk partiel
            if current_chunk:
                chunk_peaks.append(max(current_chunk))

            if error_msg[0]:
                print(f"   QAudioDecoder erreur: {error_msg[0]}")
                # Meme en cas d'erreur, on peut avoir des donnees partielles
                if not chunk_peaks:
                    return None

            if not chunk_peaks:
                print("   QAudioDecoder: aucun sample decode")
                return None

            # Normaliser 0.0-1.0
            max_val = max(chunk_peaks) if chunk_peaks else 1
            if max_val > 0:
                waveform = [p / max_val for p in chunk_peaks]
            else:
                waveform = chunk_peaks

            if progress_callback:
                progress_callback(100)

            elapsed = time.time() - start_time
            print(f"   QAudioDecoder: {len(waveform)} points en {elapsed:.1f}s")
            return waveform

        except Exception as e:
            print(f"   QAudioDecoder exception: {e}")
            return None

    def _downsample_waveform(self, audio_data, max_samples):
        """Reduit les donnees audio en max_samples points normalises 0.0-1.0"""
        step = max(1, len(audio_data) // max_samples)
        waveform = []
        for i in range(0, len(audio_data), step):
            chunk = audio_data[i:i+step]
            if chunk:
                waveform.append(max(chunk))

        if waveform:
            max_val = max(waveform)
            if max_val > 0:
                waveform = [x / max_val for x in waveform]

        print(f"✅ Forme d'onde generee: {len(waveform)} points")
        self.waveform_data = waveform
        return waveform

    def get_clip_at_pos(self, x, y):
        """Trouve le clip sous la position de la souris"""
        if y < self.clip_top() or y > self.clip_bottom():
            return None

        for clip in self.clips:
            clip_x = 145 + int(clip.start_time * self.pixels_per_ms)
            clip_width = int(clip.duration * self.pixels_per_ms)
            if clip_x <= x <= clip_x + clip_width:
                return clip, clip_x, clip_width
        return None

    def find_free_position(self, start_time, duration):
        """Trouve une position libre sur la timeline (pas de collision)"""
        sorted_clips = sorted(self.clips, key=lambda c: c.start_time)

        for clip in sorted_clips:
            clip_end = clip.start_time + clip.duration
            new_end = start_time + duration

            if start_time < clip_end and new_end > clip.start_time:
                start_time = clip_end

        return start_time

    # En dessous de ce seuil un bloc posé est inexploitable : invisible à la
    # lecture, impossible à rattraper à la souris. On préfère le repousser.
    MIN_DROP_MS = 1000

    def place_dropped_block(self, click_time, wanted_dur, min_dur=None):
        """(début, durée) d'un bloc lâché à `click_time`.

        Règle unique à toutes les familles - couleur, bicolore, mémoire AKAI,
        position, effet. Le bloc démarre LÀ OÙ on lâche : c'est ça, le geste.
        La durée n'est qu'un défaut, c'est donc elle qui cède quand la place
        manque. Sauf si le trou est si petit que le bloc n'aurait plus aucun
        sens (< min_dur) : on le repousse alors après le clip suivant.

        Avant, chaque branche de dropEvent() avait sa propre règle - les effets
        se recalaient au début du trou courant, les autres non - d'où un drop
        au comportement différent selon ce qu'on glissait.
        """
        if min_dur is None:
            min_dur = self.MIN_DROP_MS
        start = max(0, click_time)

        def _room(t):
            later = [c.start_time for c in self.clips if c.start_time >= t]
            return (min(later) if later else self.total_duration) - t

        # Lâché à l'intérieur d'un clip existant : impossible de démarrer là.
        for c in self.clips:
            if c.start_time <= start < c.start_time + c.duration:
                start = c.start_time + c.duration
                break

        room = _room(start)
        if room < min_dur:
            start = self.find_free_position(start, max(wanted_dur, min_dur))
            room = _room(start)
        return start, max(0, min(wanted_dur, room))

    def _cross_compatible(self, other):
        """True si un clip peut être glissé de self vers `other` (drag vertical).

        On ne mélange jamais les familles : couleur↔couleur, effet↔effet et
        séquence↔séquence. Position et Gobo n'ont qu'une piste chacune, donc
        pas de cross-track possible."""
        if other is self:
            return False
        if self.is_position_track or self.is_gobo_track:
            return False
        if self.is_sequence_track:
            return getattr(other, 'is_sequence_track', False)
        if self.is_effect_track:
            return getattr(other, 'is_effect_track', False)
        # self = piste couleur → cible = autre piste couleur
        return not (other.is_sequence_track or other.is_effect_track
                    or other.is_position_track or other.is_gobo_track)

    def _cross_drag_enabled(self):
        """La piste autorise-t-elle le glisser cross-track ? (couleur, effet, séquence)"""
        return not (self.is_position_track or self.is_gobo_track)

    def _build_drag_ghosts(self, delta):
        """Place les fantômes d'Alt+glisser à la position visée par la copie.

        Un fantôme par bloc entraîné, sur la piste cible s'il y a un survol
        cross-track, sinon sur la piste du bloc. La position affichée est la
        position BRUTE du curseur : la résolution des chevauchements n'a lieu
        qu'au relâché, la simuler ici ferait sautiller le fantôme.
        """
        target = self._cross_track_target
        ghosts = {}
        for track in self.parent_editor.tracks:
            if not (track is self or self._cross_compatible(track)):
                continue
            for sel_clip in track.selected_clips:
                orig = self.drag_start_positions.get(sel_clip)
                if orig is None:
                    continue
                dest = target if target is not None else track
                ghosts.setdefault(dest, []).append(
                    (max(0, orig + delta), sel_clip.duration, QColor(sel_clip.color)))
        # Le bloc saisi n'est pas forcément dans une sélection (clic simple)
        clip = self.dragging_clip
        if clip is not None and clip not in self.selected_clips:
            orig = self.drag_start_positions.get(clip)
            if orig is not None:
                dest = target if target is not None else self
                ghosts.setdefault(dest, []).append(
                    (max(0, orig + delta), clip.duration, QColor(clip.color)))

        for track in self.parent_editor.tracks:
            new = ghosts.get(track, [])
            if new or track._drag_ghosts:
                track._drag_ghosts = new
                track.update()

    def _clear_drag_ghosts(self):
        """Retire les fantômes de copie de toutes les pistes."""
        for track in self.parent_editor.tracks:
            if track._drag_ghosts:
                track._drag_ghosts = []
                track.update()

    def mousePressEvent(self, event):
        """Gere clic souris pour drag/resize/fade/menu + CUT MODE"""
        x = event.position().x()
        y = event.position().y()

        # ── En-tête (colonne gelée) : cadenas / oeil ─────────────────────
        # Testé AVANT tout le reste, verrou compris : c'est le seul moyen de
        # déverrouiller une piste, il ne doit jamais être bloqué par le verrou.
        if event.button() == Qt.LeftButton:
            zone = self.header_hit(x, y)
            if zone == 'lock':
                self.set_locked(not self.locked)
                event.accept()
                return
            if zone in ('add', 'del'):
                self.run_header_action(zone)
                event.accept()
                return
            if zone == 'fold':
                ed = self.parent_editor
                if hasattr(ed, 'toggle_group_fold'):
                    ed.toggle_group_fold(self.name)
                event.accept()
                return

        # Piste verrouillée : rien de ce qui suit ne doit pouvoir la modifier.
        # On laisse passer le clic droit (menu, donc « Déverrouiller ») et le
        # clic molette (déplacement dans la timeline, qui ne modifie rien).
        if self.locked and event.button() == Qt.LeftButton:
            event.accept()
            return

        # Pan (clic molette) : se déplacer sur la timeline sans attraper de bloc.
        # (Au trackpad, utiliser le défilement à deux doigts - vertical/horizontal.)
        if event.button() == Qt.MiddleButton:
            self._panning   = True
            self._pan_start = event.globalPosition().toPoint()
            _sc = self.parent_editor.tracks_scroll
            self._pan_h0 = _sc.horizontalScrollBar().value()
            self._pan_v0 = _sc.verticalScrollBar().value()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        # === MODE PAINT ACTIF ===
        if hasattr(self.parent_editor, 'paint_mode') and self.parent_editor.paint_mode:
            brush = getattr(self.parent_editor, 'paint_brush', None)
            btype = (brush or {}).get("type")
            is_seq   = getattr(self, 'is_sequence_track', False)
            is_eff   = getattr(self, 'is_effect_track', False)
            is_pos   = getattr(self, 'is_position_track', False)
            is_gob   = getattr(self, 'is_gobo_track', False)
            is_group = not (is_seq or is_eff or is_pos or is_gob or self.name == "Audio")
            # Compatibilité brosse ↔ piste : une mémoire/REC se pose sur la piste
            # Séquence, un effet sur une piste Effet, une couleur sur un groupe.
            if btype == "mem":
                allowed = is_seq
            elif btype == "effect":
                allowed = is_eff
            elif btype in ("color", "bicolor"):
                allowed = is_group
            else:
                allowed = False
            if allowed and brush and not self.get_clip_at_pos(x, y):
                click_time = max(0, (x - 145) / self.pixels_per_ms)
                if btype in ("color", "bicolor") and (event.modifiers() & Qt.ShiftModifier):
                    # Shift+clic = poser le bloc sur TOUTES les pistes de groupe
                    # d'un coup (couleur commune à plusieurs groupes).
                    painted = False
                    for track in self.parent_editor.tracks:
                        if (getattr(track, 'is_effect_track', False) or
                                getattr(track, 'is_sequence_track', False) or
                                getattr(track, 'is_position_track', False) or
                                getattr(track, 'is_gobo_track', False) or
                                getattr(track, 'is_projector_track', False) or
                                track.name == "Audio"):
                            continue
                        # ne pas superposer si un clip couvre déjà ce temps
                        if any(c.start_time <= click_time <= c.start_time + c.duration
                               for c in track.clips):
                            continue
                        track._paint_brush_at(click_time, brush)
                        painted = True
                    if painted and hasattr(self.parent_editor, 'save_state'):
                        self.parent_editor.save_state()
                else:
                    self._paint_brush_at(click_time, brush)
                    if hasattr(self.parent_editor, 'save_state'):
                        self.parent_editor.save_state()
            return

        # === MODE CUT ACTIVE ===
        if hasattr(self.parent_editor, 'cut_mode') and self.parent_editor.cut_mode:
            result = self.get_clip_at_pos(x, y)
            if result:
                clip, clip_x, clip_width = result
                click_time_in_clip = (x - clip_x) / self.pixels_per_ms
                self.cut_clip_at_position(clip, click_time_in_clip)
                self.parent_editor.cut_mode = False
                self.parent_editor.cut_btn.setChecked(False)
                self.parent_editor.setCursor(Qt.ArrowCursor)
                for track in self.parent_editor.tracks:
                    track.setCursor(Qt.ArrowCursor)
            return

        # === REDIMENSION D'UN FONDU ENCHAÎNÉ (drag sur le marqueur) ===
        # Prioritaire sur le drag de bloc : on saisit le marqueur (demi-hauteur)
        # et on tire pour élargir/réduire le fondu (centré → xfade = 2×|curseur−coupe|).
        if event.button() == Qt.LeftButton:
            _xr = self._xfade_marker_at(x, y)
            if _xr is not None:
                self.resizing_xfade = _xr
                self._xfade_junction_x = 145 + int(_xr.start_time * self.pixels_per_ms)
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()
                self.setCursor(Qt.SizeHorCursor)
                event.accept()
                return

        result = self.get_clip_at_pos(x, y)

        if result:
            clip, clip_x, clip_width = result
            modifiers = event.modifiers()

            if modifiers & Qt.ControlModifier:
                if clip in self.selected_clips:
                    self.selected_clips.remove(clip)
                else:
                    self.selected_clips.append(clip)
                self.update()
                return
            elif modifiers & Qt.ShiftModifier:
                if self.selected_clips:
                    last_selected = self.selected_clips[-1]
                    if last_selected in self.clips:
                        start_idx = self.clips.index(last_selected)
                        end_idx = self.clips.index(clip)
                        if start_idx > end_idx:
                            start_idx, end_idx = end_idx, start_idx
                        for i in range(start_idx, end_idx + 1):
                            if self.clips[i] not in self.selected_clips:
                                self.selected_clips.append(self.clips[i])
                else:
                    self.selected_clips = [clip]
                self.update()
                return
            else:
                # Clic simple - verifier si le clip est deja selectionne (multi-pistes)
                all_selected = self.get_all_selected_clips()
                if clip not in all_selected:
                    if hasattr(self.parent_editor, 'clear_all_selections'):
                        self.parent_editor.clear_all_selections()
                    self.selected_clips = [clip]

            # Calculer positions des fades
            fade_in_px = int(clip.fade_in_duration * self.pixels_per_ms) if clip.fade_in_duration > 0 else 0
            fade_out_px = int(clip.fade_out_duration * self.pixels_per_ms) if clip.fade_out_duration > 0 else 0

            # Priorité aux bords EXTRÊMES (5 px) = redimension de la DURÉE. Le
            # handle de fade est à l'intérieur (au-delà des 5 px) : ça évite de
            # « manger » le fade quand on veut juste changer la durée du bloc.
            if x < clip_x + 5:
                self.resizing_clip = clip
                self.resize_edge = 'left'
                self._save_resize_positions(clip)
            elif x > clip_x + clip_width - 5:
                self.resizing_clip = clip
                self.resize_edge = 'right'
                self._save_resize_positions(clip)
            elif (fade_in_px > 0 and x < clip_x + fade_in_px
                  and self.clip_top() <= y <= self.clip_bottom()):
                self.resizing_clip = clip
                self.resize_edge = 'fade_in'
                self.saved_positions = {clip: (clip.start_time, clip.duration)}
            elif (fade_out_px > 0 and x > clip_x + clip_width - fade_out_px
                  and self.clip_top() <= y <= self.clip_bottom()):
                self.resizing_clip = clip
                self.resize_edge = 'fade_out'
                self.saved_positions = {clip: (clip.start_time, clip.duration)}
            else:
                # Drag - sauvegarder positions de TOUS les clips selectionnes (multi-pistes)
                self.dragging_clip = clip
                self.drag_offset = x - clip_x

                # Sauvegarder les positions de depart de tous les clips selectionnes
                self.drag_start_positions = {}
                for track in self.parent_editor.tracks:
                    for sel_clip in track.selected_clips:
                        self.drag_start_positions[sel_clip] = sel_clip.start_time

                # Ajouter le clip actuel si pas deja selectionne
                if clip not in self.drag_start_positions:
                    self.drag_start_positions[clip] = clip.start_time

                # Sauvegarder pour undo
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()

            # Clip trouve -> accepter l'event, ne PAS propager au parent (evite rubber band)
            event.accept()
            return

        # Zone vide -> laisser le parent gerer (rubber band selection)
        super().mousePressEvent(event)

    def get_all_selected_clips(self):
        """Retourne tous les clips selectionnes sur toutes les pistes"""
        all_clips = []
        if hasattr(self.parent_editor, 'tracks'):
            for track in self.parent_editor.tracks:
                all_clips.extend(track.selected_clips)
        return all_clips

    def _save_resize_positions(self, clip):
        """Sauve (start, durée) de TOUS les clips sélectionnés → redimension
        groupée : tirer un bord réduit/agrandit toute la sélection du même delta."""
        self.saved_positions = {}
        for track in self.parent_editor.tracks:
            for sc in track.selected_clips:
                self.saved_positions[sc] = (sc.start_time, sc.duration)
        self.saved_positions[clip] = (clip.start_time, clip.duration)
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def _apply_snap(self, time_ms, exclude_clip=None):
        """Retourne time_ms snappé au point le plus proche (playhead + bords clips).
        Active self._snap_active et self._snap_x si le magnétisme s'applique."""
        SNAP_PX = 10  # seuil en pixels
        threshold_ms = SNAP_PX / max(self.pixels_per_ms, 1e-6)

        snap_points = []

        # Playhead
        if hasattr(self.parent_editor, 'playback_position'):
            snap_points.append(self.parent_editor.playback_position)

        # Bords de tous les clips sur toutes les pistes
        for track in self.parent_editor.tracks:
            for clip in track.clips:
                if clip is exclude_clip:
                    continue
                snap_points.append(clip.start_time)
                snap_points.append(clip.start_time + clip.duration)

        best = None
        best_dist = threshold_ms
        for pt in snap_points:
            d = abs(time_ms - pt)
            if d < best_dist:
                best_dist = d
                best = pt

        if best is not None:
            self._snap_active = True
            self._snap_x = 145 + int(best * self.pixels_per_ms)
            return best
        else:
            self._snap_active = False
            return time_ms

    def mouseMoveEvent(self, event):
        """Gere drag et resize + ANTI-COLLISION + DRAG MULTI-CLIPS"""
        # Survol du cadenas : hors glisser/redimensionnement, pour ne pas
        # payer un test de plus dans le chemin chaud du déplacement de blocs.
        if not (self.dragging_clip or self.resizing_clip or self.resizing_xfade):
            self.update_header_hover(event.position().x(), event.position().y())

        x = event.position().x()

        # Pan en cours (clic molette) → défiler la vue, ne rien attraper
        if getattr(self, '_panning', False):
            _sc = self.parent_editor.tracks_scroll
            cur = event.globalPosition().toPoint()
            _sc.horizontalScrollBar().setValue(self._pan_h0 - (cur.x() - self._pan_start.x()))
            _sc.verticalScrollBar().setValue(self._pan_v0 - (cur.y() - self._pan_start.y()))
            return

        # Si mode cut actif
        if hasattr(self.parent_editor, 'cut_mode') and self.parent_editor.cut_mode:
            result = self.get_clip_at_pos(x, event.position().y())
            if result:
                self.setCursor(Qt.SplitHCursor)
            else:
                self.setCursor(Qt.ForbiddenCursor)
            return

        # Redimension d'un fondu enchaîné en cours (drag du marqueur)
        if getattr(self, 'resizing_xfade', None) is not None:
            rc = self.resizing_xfade
            half_px = abs(x - self._xfade_junction_x)
            new_ms = int((half_px / max(self.pixels_per_ms, 1e-6)) * 2)
            _prev = self._adjacent_prev_clip(rc)
            _limit = int(rc.duration)
            if _prev is not None:
                _limit = min(_limit, int(_prev.duration))
            rc.xfade = max(0, min(new_ms, _limit))
            self.setCursor(Qt.SizeHorCursor)
            self.update()
            return

        if self.dragging_clip:
            # Calculer le delta de deplacement
            new_x = max(145, x - self.drag_offset)
            new_start = (new_x - 145) / self.pixels_per_ms
            new_start = self._apply_snap(new_start, exclude_clip=self.dragging_clip)
            delta = new_start - self.drag_start_positions.get(self.dragging_clip, self.dragging_clip.start_time)

            # Déplacer librement - la résolution des chevauchements se fait au relâché
            clamped_delta = delta

            # Clamp uniquement pour ne pas aller sous 0
            for track in self.parent_editor.tracks:
                for sel_clip in track.selected_clips:
                    if sel_clip not in self.drag_start_positions:
                        continue
                    original_start = self.drag_start_positions[sel_clip]
                    if original_start + clamped_delta < 0:
                        clamped_delta = -original_start

            # Alt = COPIE : les blocs d'origine ne bougent plus d'un pixel, un
            # fantôme suit le curseur à leur place (cf. `_build_drag_ghosts`).
            # Avant, l'original partait avec la souris et ne revenait à sa place
            # qu'au relâché : impossible de viser la copie par rapport au bloc
            # qu'on duplique.
            copy_mode = bool(event.modifiers() & Qt.AltModifier)
            self._drag_delta = clamped_delta

            if copy_mode:
                # Ramener les originaux (l'Alt peut être enfoncé en cours de drag)
                for track in self.parent_editor.tracks:
                    _moved = False
                    for sel_clip in track.selected_clips:
                        _orig = self.drag_start_positions.get(sel_clip)
                        if _orig is not None and sel_clip.start_time != _orig:
                            sel_clip.start_time = _orig
                            _moved = True
                    if _moved:
                        track.update()
                _orig = self.drag_start_positions.get(self.dragging_clip)
                if _orig is not None and self.dragging_clip.start_time != _orig:
                    self.dragging_clip.start_time = _orig
                    self.update()
            elif abs(clamped_delta) > 0.1:
                for track in self.parent_editor.tracks:
                    for sel_clip in track.selected_clips:
                        if sel_clip in self.drag_start_positions:
                            sel_clip.start_time = max(0, self.drag_start_positions[sel_clip] + clamped_delta)
                    track.update()

            # Curseur visuel : main fermée ou copie (Alt)
            if copy_mode:
                self.setCursor(Qt.DragCopyCursor)
            else:
                self.setCursor(Qt.ClosedHandCursor)

            # Détection cross-track : piste compatible sous le curseur
            # (couleur→couleur ET effet→effet)
            if self._cross_drag_enabled():
                global_pos = event.globalPosition().toPoint()
                new_target = None
                for track in self.parent_editor.tracks:
                    # Piste cachée (oeil, paquet de projecteurs replié) : un
                    # widget masqué garde sa DERNIÈRE géométrie, il « recouvre »
                    # donc encore les lignes qui ont pris sa place à l'écran.
                    # Sans ce filtre, un bloc glissé sur sa propre piste partait
                    # sur une piste projecteur invisible - il semblait effacé.
                    if not track.isVisible() or not self._cross_compatible(track):
                        continue
                    local_y = track.mapFromGlobal(global_pos).y()
                    if 0 <= local_y <= track.height():
                        new_target = track
                        break
                if new_target is not self._cross_track_target:
                    if self._cross_track_target:
                        self._cross_track_target._cross_target_active = False
                        self._cross_track_target.update()
                    self._cross_track_target = new_target
                    if new_target:
                        new_target._cross_target_active = True
                        new_target.update()

            # Après la détection cross-track : le fantôme doit apparaître sur la
            # piste réellement visée, pas sur celle de l'image précédente.
            if copy_mode:
                self._build_drag_ghosts(clamped_delta)
            else:
                self._clear_drag_ghosts()

        elif self.resizing_clip:
            clip_x = 145 + int(self.resizing_clip.start_time * self.pixels_per_ms)

            if self.resize_edge == 'fade_in':
                new_fade = max(0, (x - clip_x) / self.pixels_per_ms)
                max_fade_in = self.resizing_clip.duration - self.resizing_clip.fade_out_duration
                self.resizing_clip.fade_in_duration = min(new_fade, max_fade_in)
            elif self.resize_edge == 'fade_out':
                clip_end = clip_x + int(self.resizing_clip.duration * self.pixels_per_ms)
                new_fade = max(0, (clip_end - x) / self.pixels_per_ms)
                max_fade_out = self.resizing_clip.duration - self.resizing_clip.fade_in_duration
                self.resizing_clip.fade_out_duration = min(new_fade, max_fade_out)
            elif self.resize_edge == 'left':
                new_start_ms = max(0, (x - 145) / self.pixels_per_ms)
                new_start_ms = self._apply_snap(new_start_ms, exclude_clip=self.resizing_clip)
                old_end_ms = self.resizing_clip.start_time + self.resizing_clip.duration

                for clip in self.clips:
                    if clip == self.resizing_clip:
                        continue
                    if clip.start_time < self.resizing_clip.start_time:
                        clip_end_ms = clip.start_time + clip.duration
                        if new_start_ms < clip_end_ms:
                            new_start_ms = clip_end_ms

                if new_start_ms < old_end_ms - 100:
                    self.resizing_clip.start_time = new_start_ms
                    self.resizing_clip.duration = old_end_ms - new_start_ms
            else:  # right
                new_end_ms = self.resizing_clip.start_time + (x - clip_x) / self.pixels_per_ms
                new_end_ms = self._apply_snap(new_end_ms, exclude_clip=self.resizing_clip)
                new_duration_ms = new_end_ms - self.resizing_clip.start_time

                for clip in self.clips:
                    if clip == self.resizing_clip:
                        continue
                    if clip.start_time > self.resizing_clip.start_time:
                        if new_end_ms > clip.start_time:
                            new_duration_ms = clip.start_time - self.resizing_clip.start_time
                            break

                self.resizing_clip.duration = max(100, new_duration_ms)

            # Redimension GROUPÉE : appliquer le même delta à TOUS les clips
            # sélectionnés (réduire/agrandir la sélection en une fois).
            if self.resize_edge in ('left', 'right') and len(self.saved_positions) > 1:
                rc = self.resizing_clip
                rc_s0, rc_d0 = self.saved_positions.get(rc, (rc.start_time, rc.duration))
                d_start = rc.start_time - rc_s0
                d_dur   = rc.duration - rc_d0
                for sc, (s0, d0) in self.saved_positions.items():
                    if sc is rc:
                        continue
                    if self.resize_edge == 'right':
                        sc.duration = max(100, d0 + d_dur)
                    else:  # left : décale le bord gauche (start + durée compensée)
                        new_s = max(0, s0 + d_start)
                        sc.duration   = max(100, d0 - (new_s - s0))
                        sc.start_time = new_s

            # Après un changement de DURÉE, re-clamper les fades de TOUS les clips
            # redimensionnés pour qu'ils ne débordent jamais (sinon ils "disparaissent").
            if self.resize_edge in ('left', 'right'):
                _resized = (list(self.saved_positions.keys())
                            if len(self.saved_positions) > 1 else [self.resizing_clip])
                for c in _resized:
                    if c.fade_in_duration + c.fade_out_duration > c.duration:
                        c.fade_out_duration = max(0, min(c.fade_out_duration, c.duration))
                        c.fade_in_duration  = max(0, min(c.fade_in_duration, c.duration - c.fade_out_duration))

            # Rafraîchir toutes les pistes (les clips redimensionnés sont ailleurs)
            for track in self.parent_editor.tracks:
                track.update()
            self.update()

        else:
            # Survol d'un marqueur de fondu enchaîné → curseur de redimension
            if self._xfade_marker_at(x, event.position().y()) is not None:
                self.setCursor(Qt.SizeHorCursor)
                QToolTip.hideText()
                super().mouseMoveEvent(event)
                return
            result = self.get_clip_at_pos(x, event.position().y())
            if result:
                clip, clip_x, clip_width = result
                if x < clip_x + 5 or x > clip_x + clip_width - 5:
                    self.setCursor(Qt.SizeHorCursor)
                else:
                    self.setCursor(Qt.OpenHandCursor)

                # Tooltip pour les clips de séquence
                if getattr(clip, 'memory_ref', None) and self.is_sequence_track:
                    mem_ref = clip.memory_ref
                    label = getattr(clip, 'memory_label', f"MEM {mem_ref[0]+1}.{mem_ref[1]+1}")
                    tip = f"<b>{label}</b>"
                    # Chercher l'effet associé dans la mémoire
                    mw = getattr(self.parent_editor, 'main_window', None)
                    if mw:
                        memories = getattr(mw, 'memories', None)
                        if memories:
                            mc, rw = mem_ref
                            mem = memories[mc][rw] if mc < len(memories) and rw < len(memories[mc]) else None
                            if mem:
                                eff = mem.get("effect")
                                if eff and eff.get("layers"):
                                    eff_name = eff.get("name") or tr("lt_custom_effect")
                                    tip += f"<br><small>⚡ {tr_name(eff_name)}</small>"
                                else:
                                    tip += f"<br><small>{tr('lt_no_effect')}</small>"
                    QToolTip.showText(event.globalPosition().toPoint(), tip, self)
                else:
                    QToolTip.hideText()
            else:
                self.setCursor(Qt.ArrowCursor)
                QToolTip.hideText()

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        """Fin drag/resize - résout les chevauchements éventuels."""
        if getattr(self, '_panning', False):
            self._panning = False
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return

        # Fin de redimension d'un fondu enchaîné (drag du marqueur)
        if getattr(self, 'resizing_xfade', None) is not None:
            self.resizing_xfade = None
            self.setCursor(Qt.ArrowCursor)
            if hasattr(self.parent_editor, '_save_sequence_no_close'):
                self.parent_editor._save_sequence_no_close()
            self.update()
            event.accept()
            return

        if self.dragging_clip:
            target    = self._cross_track_target
            clip      = self.dragging_clip
            copy_mode = bool(event.modifiers() & Qt.AltModifier)

            # Réinitialiser l'indicateur visuel cross-track
            if target:
                target._cross_target_active = False
                target.update()
            self._cross_track_target = None

            if target and self._cross_compatible(target):
                # ── Cross-track (couleur→couleur ou effet→effet) ──────────
                global_pos = event.globalPosition().toPoint()
                target_local_x = target.mapFromGlobal(global_pos).x() - self.drag_offset
                primary_target_time = max(0, (target_local_x - 145) / self.pixels_per_ms)
                primary_orig = self.drag_start_positions.get(clip, clip.start_time)
                delta = primary_target_time - primary_orig

                # Collecter les clips à déplacer : uniquement ceux des pistes
                # compatibles avec la cible (une piste effet ne draine que des
                # clips effet, une couleur que des clips couleur).
                to_act = []
                for track in self.parent_editor.tracks:
                    if not (track is self or self._cross_compatible(track)):
                        continue
                    for sel_clip in list(track.selected_clips):
                        if sel_clip in self.drag_start_positions:
                            to_act.append((track, sel_clip))
                if not any(c is clip for _, c in to_act):
                    to_act.append((self, clip))

                if copy_mode:
                    # COPIE cross-track : cloner vers la cible, restaurer originaux
                    for src_track, mv_clip in to_act:
                        orig      = self.drag_start_positions.get(mv_clip, mv_clip.start_time)
                        new_start = max(0, orig + delta)
                        mv_clip.start_time = orig   # restaurer l'original
                        src_track.update()
                        new_clip = self._clone_clip(mv_clip, target)
                        free_start = target.find_free_position(new_start, new_clip.duration)
                        new_clip.start_time = free_start
                        target.clips.append(new_clip)
                        target.selected_clips.append(new_clip)
                else:
                    # DÉPLACE cross-track
                    for src_track, mv_clip in to_act:
                        orig      = self.drag_start_positions.get(mv_clip, mv_clip.start_time)
                        new_start = max(0, orig + delta)
                        if mv_clip in src_track.clips:
                            src_track.clips.remove(mv_clip)
                        if mv_clip in src_track.selected_clips:
                            src_track.selected_clips.remove(mv_clip)
                        src_track.update()
                        mv_clip.parent_track = target
                        free_start = target.find_free_position(new_start, mv_clip.duration)
                        mv_clip.start_time = free_start
                        target.clips.append(mv_clip)
                        target.selected_clips.append(mv_clip)

                target.update()
                self.update()

            else:
                # ── Même piste ────────────────────────────────────────────
                if copy_mode:
                    # COPIE : cloner à la position draggée, restaurer originaux
                    for track in self.parent_editor.tracks:
                        dragged = [c for c in track.selected_clips if c in self.drag_start_positions]
                        for c in dragged:
                            # Position visée = origine + décalage parcouru. Ne PAS
                            # lire c.start_time : en copie l'original n'a jamais
                            # bougé, le clone se poserait pile dessus.
                            dragged_pos = max(0, self.drag_start_positions[c] + self._drag_delta)
                            c.start_time = self.drag_start_positions[c]  # restaurer original
                            new_clip = self._clone_clip(c, track)
                            new_clip.start_time = dragged_pos
                            track.clips.append(new_clip)
                            self._resolve_overlap(track, new_clip)
                        track.update()
                else:
                    # DÉPLACE normal - résoudre les chevauchements
                    for track in self.parent_editor.tracks:
                        dragged = [c for c in track.selected_clips if c in self.drag_start_positions]
                        for c in dragged:
                            self._resolve_overlap(track, c)

        was_resizing = self.resizing_clip is not None

        self._clear_drag_ghosts()
        self._drag_delta = 0.0
        self.dragging_clip = None
        self.drag_start_positions = {}
        self.resizing_clip = None
        self.resize_edge = None
        self._snap_active = False
        self.update()

        if was_resizing:
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            if hasattr(self.parent_editor, '_save_sequence_no_close'):
                self.parent_editor._save_sequence_no_close()

        if not (hasattr(self.parent_editor, 'cut_mode') and self.parent_editor.cut_mode):
            self.setCursor(Qt.ArrowCursor)

        super().mouseReleaseEvent(event)

    def _resolve_overlap(self, track, clip):
        """Après un drag libre, place le clip dans le gap le plus proche si chevauchement."""
        others = [c for c in track.clips if c is not clip]

        def overlaps(start_ms):
            end_ms = start_ms + clip.duration
            return any(
                start_ms < o.start_time + o.duration and end_ms > o.start_time
                for o in others
            )

        if not overlaps(clip.start_time):
            return  # Position valide, rien à faire

        # Candidats : début de timeline + juste après / juste avant chaque clip
        candidates = [0.0]
        for o in others:
            candidates.append(o.start_time + o.duration)
            before = o.start_time - clip.duration
            if before >= 0:
                candidates.append(before)

        best_pos, best_dist = None, float('inf')
        for pos in candidates:
            if not overlaps(pos):
                dist = abs(pos - clip.start_time)
                if dist < best_dist:
                    best_dist = dist
                    best_pos = pos

        if best_pos is not None:
            clip.start_time = best_pos
        track.update()

    def contextMenuEvent(self, event):
        """Menu contextuel sur l'en-tête, sur un clip, ou sur la zone vide"""
        if hasattr(self.parent_editor, 'cut_mode') and self.parent_editor.cut_mode:
            return

        offset = self._scroll_offset()
        if offset <= event.pos().x() < offset + self.HEADER_W:
            self.show_header_menu(event.globalPos())
            return

        # Verrouillée : un seul choix possible, la déverrouiller. Sans ça les
        # menus de bloc offriraient couper/supprimer/recolorer sur une piste
        # qu'on vient justement de protéger.
        if self.locked:
            self.show_header_menu(event.globalPos())
            return

        # Sauvegarder la position du clic pour "Couper ici"
        self.last_context_click_x = event.pos().x()

        result = self.get_clip_at_pos(event.pos().x(), event.pos().y())

        if self.is_effect_track:
            if result:
                clip, clip_x, _ = result
                click_pos_in_clip = (event.pos().x() - clip_x) / self.pixels_per_ms
                self.show_effect_clip_menu(clip, event.globalPos(), click_pos_in_clip)
            else:
                self.show_effect_empty_menu(event.pos(), event.globalPos())
        elif self.is_sequence_track:
            if result:
                clip, clip_x, _ = result
                self.show_sequence_clip_menu(clip, event.globalPos())
            else:
                self.show_sequence_empty_menu(event.pos(), event.globalPos())
        elif self.is_gobo_track:
            if result:
                clip, clip_x, _ = result
                self.show_gobo_clip_menu(clip, event.globalPos())
            else:
                # Pas de menu de création dans le vide sur la piste Gobo (les
                # gobos se déposent depuis la bibliothèque) : le clic droit n'y
                # ouvrait rien du tout. Il donne au moins de quoi la vider.
                self.show_clear_only_menu(event.globalPos())
        elif self.is_position_track:
            if result:
                clip, clip_x, _ = result
                self.show_position_clip_menu(clip, event.globalPos())
            else:
                click_time = max(0, (event.pos().x() - 145) / self.pixels_per_ms)
                self.show_position_empty_menu(event.pos(), event.globalPos(), click_time)
        elif result:
            clip, clip_x, _ = result
            _mk = self._xfade_marker_at(event.pos().x(), event.pos().y())
            _junc = self._junction_near_x(event.pos().x())
            if _mk is not None:
                # Clic droit SUR un fondu existant → menu d'ajustement/retrait.
                self.show_xfade_junction_menu(_mk, event.globalPos())
            elif _junc is not None and getattr(_junc, 'xfade', 0) > 0:
                self.show_xfade_junction_menu(_junc, event.globalPos())
            elif _junc is not None:
                # Clic droit sur une couture nue → fondu enchaîné DIRECT 1 s
                # (par défaut), ensuite réglable au drag ou via clic droit.
                self.set_clip_xfade(_junc, 1000)
            else:
                click_pos_in_clip = (event.pos().x() - clip_x) / self.pixels_per_ms
                self.show_clip_menu(clip, event.globalPos(), click_pos_in_clip)
        else:
            self.show_empty_menu(event.pos(), event.globalPos())

        super().contextMenuEvent(event)

    # ── Menus piste Effet ─────────────────────────────────────────────────────

    def show_header_menu(self, global_pos):
        """Menu de l'en-tête : verrou, masquage, ajout de piste.

        Il remplace les boutons « ＋ Effet » / « ＋ Séquence » qui traînaient
        sous les pistes : les actions restent à portée de clic droit là où on
        travaille, sans meubler la timeline en permanence.
        """
        from PySide6.QtWidgets import QMenu
        ed = self.parent_editor
        menu = QMenu(self)

        if self.lockable:
            act_lock = menu.addAction(
                tr("lt_hdr_unlock") if self.locked else tr("lt_hdr_lock"))
            act_lock.triggered.connect(lambda: self.set_locked(not self.locked))

        if hasattr(ed, 'set_track_row_visible'):
            act_hide = menu.addAction(tr("lt_hdr_hide"))
            act_hide.triggered.connect(lambda: ed.set_track_row_visible(self, False))

        # Vider : ici aussi, pas seulement dans le vide de la piste - une piste
        # remplie de bout en bout n'offre plus un pixel où faire ce clic droit.
        self._add_clear_track_action(menu)

        if hasattr(ed, '_add_effect_track') or hasattr(ed, '_add_sequence_track'):
            menu.addSeparator()
        if hasattr(ed, '_add_effect_track'):
            menu.addAction(tr("tle_add_effect_track")).triggered.connect(ed._add_effect_track)
        if hasattr(ed, '_add_sequence_track'):
            menu.addAction(tr("te2_add_sequence_track")).triggered.connect(ed._add_sequence_track)
        # Retirer une piste ajoutée : le « × » de l'en-tête disparaissait avec
        # elle en 3.1.89, on pouvait empiler des pistes sans jamais en enlever.
        if 'del' in self._header_actions():
            menu.addAction(tr("lt_hdr_del_track")).triggered.connect(
                lambda: self.run_header_action('del'))

        # Piste orpheline (fixture retirée du patch) : la seule qu'on supprime.
        if (getattr(self, 'is_projector_track', False)
                and getattr(self, '_orphelin', False)
                and hasattr(ed, '_remove_projector_track')):
            menu.addSeparator()
            menu.addAction(tr("tle_del_proj_track")).triggered.connect(
                lambda: ed._remove_projector_track(self))

        menu.exec(global_pos)

    def show_clear_only_menu(self, global_pos):
        """Menu réduit à « Vider la piste » - pistes sans menu de création."""
        menu = QMenu(self)
        menu.setStyleSheet(self._EFFECT_MENU_STYLE)
        if self._add_clear_track_action(menu):
            menu.exec(global_pos)

    def _add_clear_track_action(self, menu, top=False):
        """Ajoute « Vider la piste (n blocs) » à un menu contextuel.

        Branchée sur les menus de zone vide de TOUTES les pistes (couleur,
        Effet, Séquence, Position, Gobo) et sur le menu de l'en-tête - ce
        dernier est le seul accessible quand la piste est pleine de bout en
        bout : il n'y a alors plus un pixel de vide où faire un clic droit.

        `top=True` pour les menus de sélection (effets, mémoires) : ils listent
        des dizaines d'entrées, l'action serait injoignable en bas.

        Rien n'est ajouté sur une piste vide (pas de faux bouton) ni sur une
        piste verrouillée - le cadenas garde tous les autres chemins d'écriture.
        """
        from PySide6.QtGui import QAction
        if self.locked or not self.clips:
            return False
        act = QAction(tr("lt_f_clear_track", n=len(self.clips)), menu)
        act.triggered.connect(self.clear_all_clips)
        actions = menu.actions()
        if top and actions:
            menu.insertAction(actions[0], act)
            menu.insertSeparator(actions[0])
        else:
            if actions:
                menu.addSeparator()
            menu.addAction(act)
        return True

    @staticmethod
    def _auto_target_groups(layers):
        """Extrait les lettres-groupe cibles des couches d'un effet.
        Retourne [] (= Tous) dès qu'une couche cible 'Tous', 'Pair' ou 'Impair'.
        """
        letters = set()
        for ld in (layers or []):
            if isinstance(ld, dict):
                preset = ld.get("target_preset", "Tous")
                grps   = ld.get("target_groups", [])
            else:
                preset = getattr(ld, 'target_preset', 'Tous')
                grps   = getattr(ld, 'target_groups', [])
            # Cible « Sélection » : par projecteur, pas par groupe → ne contribue
            # à aucune lettre-groupe (elle prime sur le groupe du clip ailleurs).
            if preset == "Selection":
                continue
            if preset in ("Tous", "Pair", "Impair", ""):
                return []
            if preset:
                letters.add(preset)
            letters.update(grps)
        return sorted(letters)

    @staticmethod
    def _load_all_effects():
        """Charge BUILTIN_EFFECTS + effets custom (fichiers .mystrow_custom_effects.json)."""
        try:
            from effect_editor import BUILTIN_EFFECTS
            effects = list(BUILTIN_EFFECTS)
        except Exception:
            effects = []
        try:
            import json as _j
            from pathlib import Path as _P
            f = _P.home() / ".mystrow_custom_effects.json"
            if f.exists():
                custom = _j.loads(f.read_text(encoding="utf-8"))
                existing = {e.get("name") for e in effects}
                for e in custom:
                    if e.get("name") not in existing:
                        effects.append(e)
        except Exception:
            pass
        return effects

    _EFFECT_MENU_STYLE = """
        QMenu {
            background: #1a1a1a; border: 1px solid #3a3a3a;
            padding: 4px; font-size: 12px;
        }
        QMenu::item { padding: 6px 16px; border-radius: 3px; color: #e0e0e0; }
        QMenu::item:selected { background: #2a2a4a; color: #fff; }
        QMenu::item:disabled { color: #555; font-size: 10px; letter-spacing: 1px; }
        QMenu::separator { background: #333; height: 1px; margin: 3px 8px; }
    """

    def _build_effect_picker_menu(self, on_select):
        """Construit un QMenu de sélection d'effet avec barre de recherche."""
        from PySide6.QtWidgets import QWidgetAction, QLineEdit

        all_effects = self._load_all_effects()
        menu = QMenu(self)
        menu.setStyleSheet(self._EFFECT_MENU_STYLE)

        # ── Barre de recherche ────────────────────────────────────────────
        search_w = QWidget()
        search_w.setStyleSheet("background: transparent;")
        sl = QHBoxLayout(search_w)
        sl.setContentsMargins(6, 4, 6, 4)
        search_input = QLineEdit()
        search_input.setPlaceholderText(tr("lt_search_effect_placeholder"))
        search_input.setClearButtonEnabled(True)
        search_input.setStyleSheet("""
            QLineEdit {
                background: #111; color: #e0e0e0;
                border: 1px solid #444; border-radius: 4px;
                padding: 4px 8px; font-size: 12px;
            }
            QLineEdit:focus { border-color: #cc44ff; }
        """)
        sl.addWidget(search_input)
        wa = QWidgetAction(menu)
        wa.setDefaultWidget(search_w)
        menu.addAction(wa)
        menu.addSeparator()

        # ── Effets par catégorie ──────────────────────────────────────────
        categories = {}
        for eff in all_effects:
            cat = eff.get("category", tr("lt_category_others"))
            categories.setdefault(cat, []).append(eff)

        actions_by_name = {}  # name -> QAction

        for cat, effs in categories.items():
            hdr = menu.addAction(tr_name(cat).upper())
            hdr.setEnabled(False)
            for eff in effs:
                nm = tr_name(eff.get("name", ""))
                act = menu.addAction(f"   {eff.get('emoji', '✨')}  {nm}")
                act.triggered.connect(lambda _, e=eff: on_select(e))
                actions_by_name[nm.lower()] = act
            menu.addSeparator()

        # ── Filtrage par recherche ────────────────────────────────────────
        def _filter(text):
            txt = text.strip().lower()
            for nm_lower, act in actions_by_name.items():
                act.setVisible(not txt or txt in nm_lower)

        search_input.textChanged.connect(_filter)
        return menu

    def show_effect_empty_menu(self, local_pos, global_pos):
        """Menu clic droit sur zone vide de la piste Effet."""
        def _select(eff):
            self._fill_effect_at_pos(eff, local_pos)

        menu = self._build_effect_picker_menu(_select)
        self._add_clear_track_action(menu, top=True)
        menu.exec(global_pos)

    def show_effect_clip_menu(self, clip, global_pos, click_pos_in_clip):
        """Menu clic droit sur un clip d'effet existant."""
        menu = QMenu(self)
        menu.setStyleSheet(self._EFFECT_MENU_STYLE)

        # Éditeur d'effet (ouvre la config complète du clip dans l'éditeur)
        act_editor = menu.addAction(tr("lt_effect_editor"))
        def _open_editor():
            mw = getattr(getattr(self, 'parent_editor', None), 'main_window', None)
            if mw is None:
                return
            try:
                from effect_editor import EffectEditorDialog
                dlg = EffectEditorDialog(clips=[clip], main_window=mw, parent=self,
                                         initial_effect=getattr(clip, 'effect_name', None))
                dlg.exec()
            except Exception as _e:
                print(f"Erreur ouverture éditeur effet: {_e}")
                return
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
        act_editor.triggered.connect(_open_editor)

        # Changer l'effet → sous-menu picker identique à la page d'accueil
        cur_name = getattr(clip, 'effect_name', '') or ''
        changer_label = tr("lt_menu_change_effect_named", name=cur_name) if cur_name else tr("lt_menu_change_effect")
        act_change = menu.addAction(changer_label)
        def _open_picker():
            def _select(eff):
                clip.effect_name          = eff.get("name", "")
                clip.effect_layers        = eff.get("layers", [])
                clip.effect_type          = eff.get("type", "")
                clip.effect_target_groups = LightTrack._auto_target_groups(clip.effect_layers)
                self.update()
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()
            m = self._build_effect_picker_menu(_select)
            m.exec(global_pos)
        act_change.triggered.connect(_open_picker)

        menu.addSeparator()

        # Groupe cible
        cur_groups = getattr(clip, 'effect_target_groups', [])
        grp_label_str = ", ".join(cur_groups) if cur_groups else tr("lt3_064")
        act_grp = menu.addAction(tr("lt_f_groups", grp_label_str=grp_label_str))
        act_grp.triggered.connect(lambda: self._edit_effect_target_groups(clip))

        # Vitesse
        cur_speed = getattr(clip, 'effect_speed', 50)
        act_speed = menu.addAction(tr("lt_f_speed", cur_speed=cur_speed))
        act_speed.triggered.connect(lambda: self.edit_clip_effect_speed(clip))

        menu.addSeparator()

        # Couper ici (si le clic est à plus de 200ms des bords)
        if click_pos_in_clip is not None and 200 < click_pos_in_clip < clip.duration - 200:
            act_cut = menu.addAction(tr("lt_menu_cut_here"))
            act_cut.triggered.connect(lambda: self.cut_clip_at_position(clip, click_pos_in_clip))
            menu.addSeparator()

        act_del = menu.addAction(tr("lt_menu_delete"))
        act_del.triggered.connect(lambda: self._delete_effect_clip(clip))
        menu.exec(global_pos)

    # ── Menus piste Séquence ──────────────────────────────────────────────────

    _SEQ_MENU_STYLE = """
        QMenu {
            background: #1a1a1a; border: 1px solid #3a3a3a;
            padding: 4px; font-size: 12px;
        }
        QMenu::item { padding: 6px 16px; border-radius: 3px; color: #e0e0e0; }
        QMenu::item:selected { background: #003355; color: #fff; }
        QMenu::item:disabled { color: #555; font-size: 10px; letter-spacing: 1px; }
        QMenu::separator { background: #333; height: 1px; margin: 3px 8px; }
    """

    def _build_memory_picker_menu(self, on_select):
        """Construit un QMenu de sélection de mémoire."""
        from PySide6.QtWidgets import QWidgetAction, QLineEdit

        mw       = getattr(self.parent_editor, 'main_window', None)
        memories = getattr(mw, 'memories', None) if mw else None

        menu = QMenu(self)
        menu.setStyleSheet(self._SEQ_MENU_STYLE)

        if not memories:
            act = menu.addAction(tr("lt_no_memory"))
            act.setEnabled(False)
            return menu

        # Barre de recherche
        search_w = QWidget()
        search_w.setStyleSheet("background: transparent;")
        sl = QHBoxLayout(search_w)
        sl.setContentsMargins(6, 4, 6, 4)
        search_input = QLineEdit()
        search_input.setPlaceholderText(tr("lt2_search_memory"))
        search_input.setClearButtonEnabled(True)
        search_input.setStyleSheet("""
            QLineEdit {
                background: #111; color: #e0e0e0;
                border: 1px solid #444; border-radius: 4px;
                padding: 4px 8px; font-size: 12px;
            }
            QLineEdit:focus { border-color: #00d4ff; }
        """)
        sl.addWidget(search_input)
        wa = QWidgetAction(menu)
        wa.setDefaultWidget(search_w)
        menu.addAction(wa)
        menu.addSeparator()

        actions_by_label = {}
        for mem_col, col_mems in enumerate(memories):
            for row_idx, mem in enumerate(col_mems):
                if mem is None:
                    continue
                color  = PalettePanel._dominant_color(mem, mw, mem_col, row_idx)
                label  = f"MEM {mem_col + 1}.{row_idx + 1}"
                # Icône couleur
                pix = QPixmap(14, 14)
                pix.fill(color)
                act = menu.addAction(QIcon(pix), f"  {label}")
                act.triggered.connect(
                    lambda _, mc=mem_col, ri=row_idx, lbl=label, c=color:
                        on_select(mc, ri, lbl, c)
                )
                actions_by_label[label.lower()] = act

        def _filter(text):
            txt = text.strip().lower()
            for lbl_lower, act in actions_by_label.items():
                act.setVisible(not txt or txt in lbl_lower)

        search_input.textChanged.connect(_filter)
        return menu

    def show_sequence_empty_menu(self, local_pos, global_pos):
        """Menu clic droit sur zone vide de la piste Séquence."""
        def _select(mem_col, row_idx, label, color):
            drop_x     = local_pos.x() - 145
            start_time = max(0, drop_x / self.pixels_per_ms)
            _dur = self._default_block_dur_ms()
            start_time = self.find_free_position(start_time, _dur)
            clip = self.add_clip_direct(start_time, _dur, color, 100)
            clip.memory_ref   = (mem_col, row_idx)
            clip.memory_label = label
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

        menu = self._build_memory_picker_menu(_select)
        self._add_clear_track_action(menu, top=True)
        menu.exec(global_pos)

    def show_sequence_clip_menu(self, clip, global_pos):
        """Menu clic droit sur un clip de séquence AKAI."""
        menu = QMenu(self)
        menu.setStyleSheet(self._SEQ_MENU_STYLE)

        # ── Info : ce que la mémoire va imposer ────────────────────────
        act_info = menu.addAction(tr("lt_seq_info_action"))
        act_info.triggered.connect(lambda: self.show_sequence_info(clip))
        menu.addSeparator()

        # ── Changer la mémoire ─────────────────────────────────────────
        cur_label = getattr(clip, 'memory_label', '') or ''
        changer_lbl = tr("lt3_066", cur_label=cur_label) if cur_label else tr("lt3_067")
        act_change = menu.addAction(changer_lbl)

        def _open_mem_picker():
            def _select(mem_col, row_idx, label, color):
                clip.color        = color
                clip.memory_ref   = (mem_col, row_idx)
                clip.memory_label = label
                self.update()
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()
            m = self._build_memory_picker_menu(_select)
            m.exec(global_pos)

        act_change.triggered.connect(_open_mem_picker)

        # ── Fondus : montée/descente d'intensité de la mémoire rappelée ────
        # Le moteur applique déjà le fade (il multiplie les niveaux de la
        # mémoire par l'intensité fadée) ; il ne manquait que le moyen de le
        # poser. Mêmes actions que sur un bloc couleur.
        menu.addSeparator()
        act_fi = menu.addAction(tr("lt_menu_fade_in"))
        act_fi.triggered.connect(lambda: self.add_clip_fade_in(clip))
        act_fo = menu.addAction(tr("lt_menu_fade_out"))
        act_fo.triggered.connect(lambda: self.add_clip_fade_out(clip))
        if getattr(clip, 'fade_in_duration', 0) > 0 or getattr(clip, 'fade_out_duration', 0) > 0:
            act_cf = menu.addAction(tr("lt_menu_clear_fades"))
            act_cf.triggered.connect(lambda: self.clear_clip_fades(clip))

        menu.addSeparator()
        act_del = menu.addAction(tr("lt_menu_delete"))
        act_del.triggered.connect(lambda: self._delete_clip(clip))
        menu.exec(global_pos)

    # ── Info d'un clip Séquence ─────────────────────────────────────────────

    def show_sequence_info(self, clip):
        """Fenêtre « Info » d'un clip Séquence : contenu de la mémoire rappelée.

        Le tableau, ses critères de filtrage et la suppression d'un projecteur
        vivent dans `SequenceInfoDialog` - partagés avec le clic droit sur un
        pad mémoire de l'AKAI, qui regarde exactement la même mémoire.
        """
        SequenceInfoDialog(
            self,
            getattr(self.parent_editor, 'main_window', None),
            memory_ref=getattr(clip, 'memory_ref', None),
            cue_index=getattr(clip, 'cue_index', 0),
            label=getattr(clip, 'memory_label', '') or tr("lt_seq_info_no_mem"),
            intensity=getattr(clip, 'intensity', 100),
            fades=(getattr(clip, 'fade_in_duration', 0),
                   getattr(clip, 'fade_out_duration', 0)),
            on_change=self.update,
        ).exec()

    def show_gobo_clip_menu(self, clip, global_pos):
        """Menu clic droit sur un clip de gobo : changer le gobo, régler la rotation."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a1a1a; border:1px solid #3a3a3a; padding:2px; font-size:11px; }"
            "QMenu::item { padding:4px 12px; border-radius:3px; color:#e0e0e0; }"
            "QMenu::item:selected { background:#4a3c14; color:#fff; }"
            "QMenu::item:disabled { color:#555; font-size:9px; letter-spacing:1px; }"
            "QMenu::separator { background:#333; height:1px; margin:2px 6px; }"
        )
        cur = getattr(clip, 'gobo_name', '') or '-'
        hdr = menu.addAction(tr("lt_f_gobo", cur=cur))
        hdr.setEnabled(False)
        menu.addSeparator()

        mw = getattr(getattr(self, 'parent_editor', None), 'main_window', None)
        gobos = LibraryPanel._available_gobos(mw) if mw else []
        if gobos:
            chg = menu.addAction(tr("lt_change_gobo"))
            sub = QMenu(menu)
            sub.setStyleSheet(menu.styleSheet())
            for dmx, nom, _c in gobos:
                coche = "✓ " if getattr(clip, 'gobo_dmx', None) == dmx else "    "
                a = sub.addAction(coche + nom)
                a.triggered.connect(
                    lambda _, d=dmx, n=nom: self._set_clip_gobo(clip, d, n))
            chg.setMenu(sub)

        rot = getattr(clip, 'gobo_rotation', 0) or 0
        act_rot = menu.addAction(tr("lt_f_gobo_rot", rot=rot))
        act_rot.triggered.connect(lambda: self._edit_gobo_rotation(clip))
        if rot:
            act_stop = menu.addAction(tr("lt_stop_rotation"))
            act_stop.triggered.connect(lambda: self._set_gobo_rotation(clip, 0))

        menu.addSeparator()
        act_del = menu.addAction(tr("lt_menu_delete"))
        act_del.triggered.connect(lambda: self._delete_clip(clip))
        menu.exec(global_pos)

    def _set_clip_gobo(self, clip, dmx, nom):
        clip.gobo_dmx  = dmx
        clip.gobo_name = nom
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def _set_gobo_rotation(self, clip, valeur):
        clip.gobo_rotation = max(0, min(255, int(valeur)))
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def _edit_gobo_rotation(self, clip):
        """Curseur 0-255 sur le canal Gobo1Rot, avec aperçu en direct.

        Valeur BRUTE volontairement : chaque constructeur découpe ce canal en
        plages différentes (index, rotation horaire, antihoraire, vitesses).
        Proposer « lent / rapide » supposerait des plages qu'on ne connaît pas
        et afficherait des libellés faux sur la moitié des lyres.
        """
        from PySide6.QtWidgets import QDialog, QVBoxLayout, QSlider, QDialogButtonBox
        depart = getattr(clip, 'gobo_rotation', 0) or 0

        dlg = QDialog(self)
        dlg.setWindowTitle(tr("lt2_gobo_rotation"))
        dlg.setStyleSheet("QDialog { background:#141414; } QLabel { color:#ddd; }")
        lay = QVBoxLayout(dlg)

        info = QLabel(tr("lt_gobo_rot_hint"))
        info.setStyleSheet("color:#777; font-size:10px;")
        lay.addWidget(info)

        val_lbl = QLabel(str(depart))
        val_lbl.setAlignment(Qt.AlignCenter)
        val_lbl.setStyleSheet("color:#e6c060; font-size:20px; font-weight:bold;")
        lay.addWidget(val_lbl)

        sli = QSlider(Qt.Horizontal)
        sli.setRange(0, 255)
        sli.setValue(depart)
        lay.addWidget(sli)

        def _preview(v):
            val_lbl.setText(str(v))
            mw = getattr(getattr(self, 'parent_editor', None), 'main_window', None)
            for proj in (getattr(mw, 'projectors', []) or []):
                if 'Gobo1' in (getattr(proj, 'dmx_profile', None) or []):
                    proj.gobo_rotation = v
        sli.valueChanged.connect(_preview)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)

        if dlg.exec() == QDialog.Accepted:
            self._set_gobo_rotation(clip, sli.value())
        else:
            _preview(depart)   # l'aperçu ne doit rien laisser derrière lui

    def show_position_clip_menu(self, clip, global_pos):
        """Menu clic droit sur un clip de position lyre."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a1a1a; border:1px solid #3a3a3a; padding:2px; font-size:11px; }"
            "QMenu::item { padding:4px 12px; border-radius:3px; color:#e0e0e0; }"
            "QMenu::item:selected { background:#1a2a4a; color:#fff; }"
            "QMenu::item:disabled { color:#555; font-size:9px; letter-spacing:1px; }"
            "QMenu::separator { background:#333; height:1px; margin:2px 6px; }"
        )

        cur_name = getattr(clip, 'position_preset_name', '') or '-'
        hdr = menu.addAction(tr("lt_pos_ctx_header", name=cur_name))
        hdr.setEnabled(False)
        menu.addSeparator()

        # Liste des presets disponibles
        presets = []
        try:
            ed = self.parent_editor
            if ed and hasattr(ed, 'main_window'):
                presets = getattr(ed.main_window, 'position_presets', [])
        except Exception:
            pass

        def _do_assign_preset(idx, p_name):
            clip.position_preset_idx  = idx
            clip.position_preset_name = p_name
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

        if presets:
            chg = menu.addAction(tr("lt_pos_ctx_change"))
            sub = QMenu(menu)
            sub.setStyleSheet(menu.styleSheet())
            for i, preset in enumerate(presets):
                a = sub.addAction(("✓ " if getattr(clip, 'position_preset_idx', None) == i else "    ") + preset["name"])
                a.triggered.connect(lambda _, idx=i, p=preset: _do_assign_preset(idx, p["name"]))
            chg.setMenu(sub)

        # ── Presets Plan de Feu ───────────────────────────────────────────────
        mw = getattr(getattr(self, 'parent_editor', None), 'main_window', None)
        pdf_presets = mw._load_pdf_presets() if mw and hasattr(mw, '_load_pdf_presets') else []
        if pdf_presets:
            pdf_sub_act = menu.addAction(tr("lt_light_plan_r"))
            pdf_sub = QMenu(menu)
            pdf_sub.setStyleSheet(menu.styleSheet())
            for pp in pdf_presets:
                def _assign_pdf(_, pdf=pp):
                    akai = mw._pdf_preset_to_akai(pdf)
                    # Chercher ou créer dans position_presets
                    target_idx = None
                    for ei, ep in enumerate(getattr(mw, 'position_presets', [])):
                        if ep["name"] == akai["name"]:
                            target_idx = ei
                            break
                    if target_idx is None:
                        mw.position_presets.append(akai)
                        target_idx = len(mw.position_presets) - 1
                        mw._save_akai_config_auto()
                    _do_assign_preset(target_idx, akai["name"])
                cur_ok = getattr(clip, 'position_preset_name', '') == pp["name"]
                a2 = pdf_sub.addAction(("✓ " if cur_ok else "    ") + pp["name"])
                a2.triggered.connect(_assign_pdf)
            pdf_sub_act.setMenu(pdf_sub)

        menu.addSeparator()
        act_del = menu.addAction(tr("lt_menu_delete"))
        act_del.triggered.connect(lambda: self._delete_clip(clip))
        menu.exec(global_pos)

    def show_position_empty_menu(self, local_pos, global_pos, click_time_ms):
        """Menu clic droit sur zone vide de la piste Position - créer un clip depuis un preset."""
        menu = QMenu(self)
        _style = (
            "QMenu { background:#1a1a1a; border:1px solid #3a3a3a; padding:2px; font-size:11px; }"
            "QMenu::item { padding:4px 12px; border-radius:3px; color:#e0e0e0; }"
            "QMenu::item:selected { background:#1a2a4a; color:#fff; }"
            "QMenu::item:disabled { color:#555; font-size:9px; letter-spacing:1px; }"
            "QMenu::separator { background:#333; height:1px; margin:2px 6px; }"
        )
        menu.setStyleSheet(_style)
        hdr = menu.addAction(tr("lt_add_position"))
        hdr.setEnabled(False)
        menu.addSeparator()

        mw = getattr(getattr(self, 'parent_editor', None), 'main_window', None)
        _DEFAULT_DUR = self._default_block_dur_ms()  # taille par défaut des blocs (spinner éditeur)

        def _add_clip_with_preset(idx, name):
            clip = self.add_clip(click_time_ms, _DEFAULT_DUR, QColor("#2255ee"), 100)
            clip.position_preset_idx  = idx
            clip.position_preset_name = name
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

        # Presets AKAI existants
        akai_presets = getattr(mw, 'position_presets', []) if mw else []
        if akai_presets:
            for i, preset in enumerate(akai_presets):
                a = menu.addAction("    " + preset["name"])
                a.triggered.connect(lambda _, idx=i, n=preset["name"]: _add_clip_with_preset(idx, n))
            menu.addSeparator()

        # Presets Plan de Feu
        pdf_presets = mw._load_pdf_presets() if mw and hasattr(mw, '_load_pdf_presets') else []
        if pdf_presets:
            pdf_hdr = menu.addAction(tr("lt_light_plan_l"))
            pdf_hdr.setEnabled(False)
            for pp in pdf_presets:
                def _add_from_pdf(_, pdf=pp):
                    akai = mw._pdf_preset_to_akai(pdf)
                    target_idx = None
                    for ei, ep in enumerate(getattr(mw, 'position_presets', [])):
                        if ep["name"] == akai["name"]:
                            target_idx = ei
                            break
                    if target_idx is None:
                        mw.position_presets.append(akai)
                        target_idx = len(mw.position_presets) - 1
                        mw._save_akai_config_auto()
                    _add_clip_with_preset(target_idx, akai["name"])
                a2 = menu.addAction("    " + pp["name"])
                a2.triggered.connect(_add_from_pdf)

        if not akai_presets and not pdf_presets:
            no_act = menu.addAction(tr("lt_no_pos_preset"))
            no_act.setEnabled(False)

        self._add_clear_track_action(menu)
        menu.exec(global_pos)

    def _delete_clip(self, clip):
        """Supprime un clip générique."""
        if clip in self.clips:
            self.clips.remove(clip)
            if clip in self.selected_clips:
                self.selected_clips.remove(clip)
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def _fill_effect_at_pos(self, eff, local_pos):
        """Crée un clip d'effet dans le vide à la position cliquée."""
        drop_x = local_pos.x() - 145
        click_time = max(0, drop_x / self.pixels_per_ms)

        sorted_clips = sorted(self.clips, key=lambda c: c.start_time)
        gap_start = 0
        gap_end = self.total_duration
        for c in sorted_clips:
            if c.start_time + c.duration <= click_time:
                gap_start = c.start_time + c.duration
            elif c.start_time >= click_time:
                gap_end = c.start_time
                break

        gap_duration = gap_end - gap_start
        if gap_duration > 100:
            clip_duration = min(gap_duration, 10_000)  # 10 secondes max par défaut
            clip = self.add_clip(gap_start, clip_duration, QColor("#1a0a2e"), 100)
            clip.effect_name          = eff.get("name", "")
            clip.effect_layers        = eff.get("layers", [])
            clip.effect_type          = eff.get("type", "")
            clip.effect_target_groups = LightTrack._auto_target_groups(clip.effect_layers)
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def _delete_effect_clip(self, clip):
        """Supprime un clip d'effet."""
        if clip in self.clips:
            self.clips.remove(clip)
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    # ─────────────────────────────────────────────────────────────────────────

    def show_empty_menu(self, local_pos, global_pos):
        """Menu sur zone vide"""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background: #2a2a2a;
                color: white;
                border: 2px solid #00d4ff;
                padding: 5px;
                font-size: 13px;
            }
            QMenu::item {
                padding: 8px 30px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background: #00d4ff;
                color: black;
            }
            QMenu::separator {
                background: #4a4a4a;
                height: 1px;
                margin: 5px 10px;
            }
        """)

        colors = [
            ("Rouge", QColor(255, 0, 0)),
            ("Vert", QColor(0, 255, 0)),
            ("Bleu", QColor(0, 0, 255)),
            ("Jaune", QColor(200, 200, 0)),
            ("Magenta", QColor(255, 0, 255)),
            ("Cyan", QColor(0, 255, 255)),
            ("Blanc", QColor(255, 255, 255)),
            ("Orange", QColor(255, 128, 0)),
            ("Black Light", QColor(100, 0, 255)),
        ]

        bicolors = [
            ("Rouge/Bleu", QColor(255, 0, 0), QColor(0, 0, 255)),
            ("Vert/Magenta", QColor(0, 255, 0), QColor(255, 0, 255)),
            ("Jaune/Cyan", QColor(200, 200, 0), QColor(0, 255, 255)),
            ("Rouge/Blanc", QColor(255, 0, 0), QColor(255, 255, 255)),
            ("Bleu/Blanc", QColor(0, 0, 255), QColor(255, 255, 255)),
        ]

        fill_gap_menu = menu.addMenu(tr("lt_menu_create_block"))

        for name, col in colors:
            action = fill_gap_menu.addAction(f"■ {_cn(name)}")
            action.triggered.connect(lambda checked=False, c=col, p=local_pos: self.fill_gap_at_pos(c, p))

        fill_gap_menu.addSeparator()

        for name, col1, col2 in bicolors:
            action = fill_gap_menu.addAction(f"■■ {_cn(name)}")
            action.triggered.connect(lambda checked=False, c1=col1, c2=col2, p=local_pos: self.fill_gap_bicolor_at_pos(c1, c2, p))

        act_del_gap = menu.addAction(tr("lt_remove_gap"))
        act_del_gap.triggered.connect(lambda checked=False, p=local_pos: self.delete_gap_at_pos(p))

        self._add_clear_track_action(menu)
        menu.exec(global_pos)

    def fill_gap_at_pos(self, color, pos):
        """Comble le vide a la position cliquee"""
        drop_x = pos.x() - 145
        click_time = max(0, drop_x / self.pixels_per_ms)

        sorted_clips = sorted(self.clips, key=lambda c: c.start_time)

        gap_start = 0
        gap_end = self.total_duration

        for clip in sorted_clips:
            clip_end = clip.start_time + clip.duration

            if clip_end <= click_time:
                gap_start = clip_end
            elif clip.start_time >= click_time:
                gap_end = clip.start_time
                break

        gap_duration = gap_end - gap_start

        if gap_duration > 100:
            self.add_clip(gap_start, gap_duration, color, 100)
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def fill_gap_bicolor_at_pos(self, color1, color2, pos):
        """Comble le vide avec un bicolore"""
        drop_x = pos.x() - 145
        click_time = max(0, drop_x / self.pixels_per_ms)

        sorted_clips = sorted(self.clips, key=lambda c: c.start_time)

        gap_start = 0
        gap_end = self.total_duration

        for clip in sorted_clips:
            clip_end = clip.start_time + clip.duration

            if clip_end <= click_time:
                gap_start = clip_end
            elif clip.start_time >= click_time:
                gap_end = clip.start_time
                break

        gap_duration = gap_end - gap_start

        if gap_duration > 100:
            clip = self.add_clip(gap_start, gap_duration, color1, 100)
            clip.color2 = color2
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def delete_gap_at_pos(self, pos):
        """Supprime le vide à la position cliquée et rapproche tous les blocs à droite."""
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

        click_time = max(0, (pos.x() - 145) / self.pixels_per_ms)
        sorted_clips = sorted(self.clips, key=lambda c: c.start_time)

        gap_start = 0
        gap_end = None

        for clip in sorted_clips:
            clip_end = clip.start_time + clip.duration
            if clip_end <= click_time:
                gap_start = clip_end
            elif clip.start_time > click_time:
                gap_end = clip.start_time
                break

        # Pas de clip à droite = rien à faire
        if gap_end is None:
            return

        gap_duration = gap_end - gap_start
        if gap_duration < 1:
            return

        # Décaler tous les clips dont le début est >= gap_end vers la gauche
        for clip in self.clips:
            if clip.start_time >= gap_end:
                clip.start_time = max(0, clip.start_time - gap_duration)

        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def show_clip_menu(self, clip, global_pos, click_pos_in_clip=None):
        """Affiche le menu contextuel d'un clip"""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background: #2a2a2a;
                color: white;
                border: 2px solid #00d4ff;
                padding: 5px;
                font-size: 13px;
            }
            QMenu::item {
                padding: 8px 30px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background: #00d4ff;
                color: black;
            }
            QMenu::separator {
                background: #4a4a4a;
                height: 1px;
                margin: 5px 10px;
            }
        """)

        # === SÉLECTION MULTIPLE : menu « groupe » dédié ===
        # Si plusieurs blocs sont sélectionnés et que le bloc cliqué en fait
        # partie, on affiche UNIQUEMENT les actions de groupe. Les actions
        # par-bloc (couleur unique, couper ici, copier vers…) n'auraient pas de
        # sens sur une sélection → on ne les mélange pas.
        selected = self.get_all_selected_clips()
        if len(selected) > 1 and clip in selected:
            n = len(selected)
            hdr = menu.addAction(tr("lt_f_selection", n=n))
            hdr.setEnabled(False)
            menu.addSeparator()

            sel_int = menu.addMenu(tr("lt_f_intensity_n", n=n))
            for val in [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]:
                a = sel_int.addAction(f"{val}%")
                a.triggered.connect(lambda checked=False, v=val: self.set_selection_intensity(v))
            sel_int.addSeparator()
            a = sel_int.addAction(tr("lt_menu_custom"))
            a.triggered.connect(lambda: self.edit_selection_intensity())

            sel_col = menu.addMenu(tr("lt_f_color_n", n=n))
            for name, col in [("Rouge", QColor(255, 0, 0)), ("Vert", QColor(0, 255, 0)),
                              ("Bleu", QColor(0, 0, 255)), ("Jaune", QColor(200, 200, 0)),
                              ("Magenta", QColor(255, 0, 255)), ("Cyan", QColor(0, 255, 255)),
                              ("Blanc", QColor(255, 255, 255)), ("Black Light", QColor(100, 0, 255))]:
                pix = QPixmap(16, 16); pix.fill(col)
                a = sel_col.addAction(QIcon(pix), _cn(name))
                a.triggered.connect(lambda checked=False, c=col: self.set_selection_color(c))

            sel_fi = menu.addMenu(tr("lt_f_fadein_n", n=n))
            sel_fo = menu.addMenu(tr("lt_f_fadeout_n", n=n))
            for label, ms in [("250 ms", 250), ("500 ms", 500), ("1 s", 1000),
                              ("2 s", 2000), ("3 s", 3000)]:
                ai = sel_fi.addAction(label)
                ai.triggered.connect(lambda checked=False, m=ms: self.add_selection_fade_in(m))
                ao = sel_fo.addAction(label)
                ao.triggered.connect(lambda checked=False, m=ms: self.add_selection_fade_out(m))

            # « Retirer les fades » : uniquement si au moins un bloc en a un
            if any(getattr(c, 'fade_in_duration', 0) > 0 or getattr(c, 'fade_out_duration', 0) > 0
                   for c in selected):
                clr = menu.addAction(tr("lt_remove_fades"))
                clr.triggered.connect(lambda: self.clear_selection_fades())

            # Fondu enchaîné : si EXACTEMENT 2 blocs adjacents sélectionnés sur la
            # même piste → morph couleur à la jointure (posé sur le bloc de droite).
            if n == 2:
                _a, _b = sorted(selected, key=lambda c: c.start_time)
                _same_track = getattr(_a, 'parent_track', None) is getattr(_b, 'parent_track', None)
                _adj = abs((_a.start_time + _a.duration) - _b.start_time) <= 5
                if _same_track and _adj:
                    menu.addSeparator()
                    m_xf = menu.addMenu(tr("lt_crossfade_between"))
                    for _lbl, _ms in [("250 ms", 250), ("500 ms", 500), ("1 s", 1000), ("2 s", 2000)]:
                        a = m_xf.addAction(_lbl)
                        a.triggered.connect(lambda checked=False, c=_b, m=_ms:
                                            _b.parent_track.set_clip_xfade(c, m))
                    if getattr(_b, 'xfade', 0) > 0:
                        a = m_xf.addAction(tr("lt_remove"))
                        a.triggered.connect(lambda checked=False, c=_b:
                                            _b.parent_track.set_clip_xfade(c, 0))

            menu.addSeparator()
            dele = menu.addAction(tr("lt_f_delete_n", n=n))
            dele.triggered.connect(lambda: self.parent_editor.delete_selected_clips())

            menu.exec(global_pos)
            return

        # === INTENSITE ===
        intensity_menu = menu.addMenu(tr("lt_menu_intensity"))
        for val in [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]:
            action = intensity_menu.addAction(f"{val}%")
            action.triggered.connect(lambda checked=False, v=val, cl=clip: self.set_clip_intensity(cl, v))
        intensity_menu.addSeparator()
        custom_action = intensity_menu.addAction(tr("lt_menu_custom"))
        custom_action.triggered.connect(lambda: self.edit_clip_intensity(clip))

        # === COULEUR ===
        color_menu = menu.addMenu(tr("lt_menu_color"))
        colors = [
            ("Rouge", QColor(255, 0, 0)),
            ("Vert", QColor(0, 255, 0)),
            ("Bleu", QColor(0, 0, 255)),
            ("Jaune", QColor(200, 200, 0)),
            ("Magenta", QColor(255, 0, 255)),
            ("Cyan", QColor(0, 255, 255)),
            ("Blanc", QColor(255, 255, 255)),
            ("Black Light", QColor(100, 0, 255)),
        ]
        for name, col in colors:
            pixmap = QPixmap(16, 16)
            pixmap.fill(col)
            icon = QIcon(pixmap)
            action = color_menu.addAction(icon, _cn(name))
            action.triggered.connect(lambda checked=False, c=col, cl=clip: self.set_clip_color(cl, c))

        # Bicolores
        color_menu.addSeparator()
        bicolors = [
            ("Rouge/Vert", QColor(255, 0, 0), QColor(0, 200, 0)),
            ("Rouge/Bleu", QColor(255, 0, 0), QColor(0, 0, 255)),
            ("Rouge/Orange", QColor(255, 0, 0), QColor(255, 128, 0)),
            ("Rouge/Rose", QColor(255, 0, 0), QColor(255, 105, 180)),
            ("Bleu/Cyan", QColor(0, 0, 255), QColor(0, 255, 255)),
            ("Vert/Jaune", QColor(0, 200, 0), QColor(255, 255, 0)),
            ("Bleu/Violet", QColor(0, 0, 255), QColor(128, 0, 255)),
            ("Orange/Jaune", QColor(255, 128, 0), QColor(255, 255, 0)),
            ("Cyan/Violet", QColor(0, 255, 255), QColor(128, 0, 255)),
        ]
        for name, col1, col2 in bicolors:
            pixmap = QPixmap(16, 16)
            p = QPainter(pixmap)
            p.fillRect(0, 0, 8, 16, col1)
            p.fillRect(8, 0, 8, 16, col2)
            p.end()
            icon = QIcon(pixmap)
            action = color_menu.addAction(icon, _cn(name))
            action.triggered.connect(lambda checked=False, c1=col1, c2=col2, cl=clip: self.set_clip_bicolor(cl, c1, c2))

        # === MOUVEMENT (toute piste qui vise une lyre) ===
        if self.targets_moving_head():
            menu.addSeparator()
            move_label = tr("lt_menu_movement")
            if clip.move_effect:
                eff_icons = {"cercle":"⭕","figure8":"∞","balayage_h":"↔","balayage_v":"↕","aleatoire":"✦"}
                move_label = tr("lt_menu_movement_named", icon=eff_icons.get(clip.move_effect, clip.move_effect))
            elif clip.pan_start != clip.pan_end or clip.tilt_start != clip.tilt_end:
                move_label = tr("lt_menu_movement_traj")
            move_act = menu.addAction(move_label)
            move_act.triggered.connect(lambda: self.edit_clip_movement(clip))

        # === FADES ===
        menu.addSeparator()
        fade_in_action = menu.addAction(tr("lt_menu_fade_in"))
        fade_in_action.triggered.connect(lambda: self.add_clip_fade_in(clip))
        fade_out_action = menu.addAction(tr("lt_menu_fade_out"))
        fade_out_action.triggered.connect(lambda: self.add_clip_fade_out(clip))

        if clip.fade_in_duration > 0 or clip.fade_out_duration > 0:
            clear_fades = menu.addAction(tr("lt_menu_clear_fades"))
            clear_fades.triggered.connect(lambda: self.clear_clip_fades(clip))

        # Fondu enchaîné : géré par le menu dédié en cliquant droit SUR la couture
        # entre 2 blocs (show_xfade_junction_menu). Un rappel discret ici quand le
        # bloc a déjà un fondu, pour pouvoir le retirer/régler depuis le bloc.
        if getattr(clip, 'xfade', 0) > 0:
            menu.addSeparator()
            a = menu.addAction(tr("lt_f_crossfade_ms", a0=int(clip.xfade)))
            a.triggered.connect(lambda checked=False, c=clip: self.edit_clip_xfade(c))

        # === COPIER VERS ===
        menu.addSeparator()
        if hasattr(self.parent_editor, 'tracks'):
            copy_menu = menu.addMenu(tr("lt_menu_copy_to"))
            for track in self.parent_editor.tracks:
                if track != self and not track.is_sequence_track and not track.is_effect_track:
                    action = copy_menu.addAction(track.display_name())
                    action.triggered.connect(lambda checked=False, cl=clip, t=track: self.copy_clip_to_track(cl, t))

        # === COUPER ICI / BASCULER ===
        menu.addSeparator()
        coupable = (click_pos_in_clip is not None
                    and 200 < click_pos_in_clip < clip.duration - 200)
        if coupable:
            cut_here_action = menu.addAction(tr("lt_menu_cut_here"))
            cut_here_action.triggered.connect(lambda: self.cut_clip_at_position(clip, click_pos_in_clip))
        else:
            cut_action = menu.addAction(tr("lt_menu_cut_in_two"))
            cut_action.triggered.connect(lambda: self.cut_clip_in_two(clip))

        # Couper ici PUIS pousser la suite d'une ligne : le geste de montage.
        # Proposé seulement s'il existe vraiment une voisine où poser le bloc.
        dessous = self.voisine(1)
        dessus  = self.voisine(-1)
        if coupable and dessous is not None:
            a = menu.addAction(tr("lt_menu_cut_push_down", name=dessous.display_name()))
            a.triggered.connect(
                lambda checked=False, c=clip, pos=click_pos_in_clip:
                self.cut_and_push(c, pos, 1))
        if dessous is not None or dessus is not None:
            menu.addSeparator()
        if dessous is not None:
            a = menu.addAction(tr("lt_menu_push_down", name=dessous.display_name()))
            a.triggered.connect(
                lambda checked=False, c=clip: self.push_clip(c, 1))
        if dessus is not None:
            a = menu.addAction(tr("lt_menu_push_up", name=dessus.display_name()))
            a.triggered.connect(
                lambda checked=False, c=clip: self.push_clip(c, -1))

        # === SUPPRIMER ===
        delete_action = menu.addAction(tr("lt_menu_delete_clip"))
        delete_action.triggered.connect(lambda: self.delete_clip(clip))

        menu.exec(global_pos)

    def set_clip_intensity(self, clip, value):
        clip.intensity = value
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def edit_clip_intensity(self, clip):
        """Edite intensite avec dialog style"""
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("lt_dlg_intensity_title"))
        dialog.setFixedSize(350, 200)
        dialog.setStyleSheet("""
            QDialog { background: #1a1a1a; }
            QLabel { color: white; }
            QPushButton {
                background: #cccccc;
                color: black;
                border: 1px solid #999999;
                border-radius: 6px;
                padding: 10px 20px;
                font-weight: bold;
            }
            QPushButton:hover { background: #00d4ff; }
        """)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(30, 30, 30, 30)

        value_label = QLabel(f"{clip.intensity}%")
        value_label.setStyleSheet("color: white; font-size: 32px; font-weight: bold;")
        value_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(value_label)

        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(clip.intensity)
        slider.valueChanged.connect(lambda v: value_label.setText(f"{v}%"))
        layout.addWidget(slider)

        btn_layout = QHBoxLayout()
        cancel = QPushButton(tr("btn_cancel_x"))
        cancel.clicked.connect(dialog.reject)
        btn_layout.addWidget(cancel)
        ok = QPushButton("✅ OK")
        ok.clicked.connect(dialog.accept)
        ok.setStyleSheet("background: #00d4ff; color: black; font-weight: bold;")
        btn_layout.addWidget(ok)
        layout.addLayout(btn_layout)

        if dialog.exec() == QDialog.Accepted:
            clip.intensity = slider.value()
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def _adjacent_next_clip(self, clip):
        """Bloc de CETTE piste dont le début touche la fin de `clip` (jointure droite)."""
        for c in self.clips:
            if c is not clip and abs(c.start_time - (clip.start_time + clip.duration)) <= 5:
                return c
        return None

    def _adjacent_prev_clip(self, clip):
        """Bloc de CETTE piste dont la fin touche le début de `clip` (jointure gauche)."""
        for c in self.clips:
            if c is not clip and abs((c.start_time + c.duration) - clip.start_time) <= 5:
                return c
        return None

    def _junction_near_x(self, x, px_threshold=9):
        """Si `x` est à ≤ threshold px d'une couture entre 2 blocs adjacents de
        cette piste, retourne le bloc de DROITE (porteur du xfade). Sinon None."""
        best, best_d = None, px_threshold
        for c in self.clips:
            if self._adjacent_prev_clip(c) is None:
                continue
            jx = 145 + int(c.start_time * self.pixels_per_ms)
            d = abs(x - jx)
            if d <= best_d:
                best_d = d
                best = c
        return best

    def _xfade_marker_at(self, x, y, tol=6):
        """Si (x, y) est SUR un marqueur de fondu enchaîné existant (moitié BASSE
        du bloc), retourne le bloc de DROITE porteur du xfade. Sinon None."""
        # Moitié basse du bloc, quelle que soit la densité de la timeline.
        if y < self.clip_top() + self.clip_h() // 2 or y > self.clip_bottom():
            return None
        for c in self.clips:
            xf = getattr(c, 'xfade', 0)
            if xf <= 0 or self._adjacent_prev_clip(c) is None:
                continue
            jx = 145 + int(c.start_time * self.pixels_per_ms)
            half = int((xf / 2.0) * self.pixels_per_ms)
            if (jx - half - tol) <= x <= (jx + half + tol):
                return c
        return None

    def show_xfade_junction_menu(self, right_clip, global_pos):
        """Menu affiché sur une couture : UNIQUEMENT le fondu enchaîné couleur."""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background:#2a2a2a; color:white; border:2px solid #00d4ff;
                    padding:5px; font-size:13px; }
            QMenu::item { padding:8px 30px; border-radius:4px; }
            QMenu::item:selected { background:#00d4ff; color:black; }
            QMenu::separator { background:#4a4a4a; height:1px; margin:5px 10px; }
        """)
        hdr = menu.addAction(tr("lt_crossfade"))
        hdr.setEnabled(False)
        menu.addSeparator()
        cur = getattr(right_clip, 'xfade', 0)
        for lbl, ms in [(tr("lt3_068"), 250), (tr("lt3_069"), 500),
                        (tr("lt3_070"), 1000), (tr("lt3_071"), 2000)]:
            a = menu.addAction(("● " if cur == ms else "○  ") + lbl)
            a.triggered.connect(lambda checked=False, c=right_clip, m=ms: self.set_clip_xfade(c, m))
        a = menu.addAction(tr("lt_custom"))
        a.triggered.connect(lambda checked=False, c=right_clip: self.edit_clip_xfade(c))
        if cur > 0:
            menu.addSeparator()
            a = menu.addAction(tr("lt_remove_crossfade"))
            a.triggered.connect(lambda checked=False, c=right_clip: self.set_clip_xfade(c, 0))
        menu.exec(global_pos)

    def edit_clip_xfade(self, clip):
        """Dialog curseur pour régler la durée du fondu enchaîné (ms)."""
        _prev = self._adjacent_prev_clip(clip)
        _max = int(clip.duration)
        if _prev is not None:
            _max = min(_max, int(_prev.duration))
        _max = max(50, min(_max, 5000))
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("lt2_crossfade"))
        dialog.setFixedSize(360, 190)
        dialog.setStyleSheet("""
            QDialog { background:#1a1a1a; } QLabel { color:white; }
            QPushButton { background:#ccc; color:black; border:1px solid #999;
                          border-radius:6px; padding:10px 20px; font-weight:bold; }
            QPushButton:hover { background:#00d4ff; }
        """)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(30, 24, 30, 24)
        val_lbl = QLabel(f"{getattr(clip, 'xfade', 0)} ms")
        val_lbl.setStyleSheet("color:white; font-size:30px; font-weight:bold;")
        val_lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(val_lbl)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, _max)
        slider.setValue(min(int(getattr(clip, 'xfade', 0)), _max))
        slider.valueChanged.connect(lambda v: val_lbl.setText(f"{v} ms"))
        layout.addWidget(slider)
        btns = QHBoxLayout()
        cancel = QPushButton(tr("btn_cancel_x"))
        cancel.clicked.connect(dialog.reject)
        btns.addWidget(cancel)
        ok = QPushButton("✅ OK")
        ok.setStyleSheet("background:#00d4ff; color:black; font-weight:bold;")
        ok.clicked.connect(dialog.accept)
        btns.addWidget(ok)
        layout.addLayout(btns)
        if dialog.exec() == QDialog.Accepted:
            self.set_clip_xfade(clip, slider.value())

    def _paint_xfade_markers(self, painter):
        """Dessine les marqueurs de fondu enchaîné centrés sur les jointures.

        Le xfade est porté par le bloc de DROITE ; le marqueur est centré sur la
        coupe (moitié sur chaque bloc), avec dégradé de morph + icône « nœud
        papillon » (X) façon Premiere. Peint en 2e passe → jamais écrasé par
        l'ordre de dessin des clips."""
        # Marqueur sur la MOITIÉ BASSE du bloc : le fondu classique occupe la
        # moitié haute, le fondu enchaîné la moitié basse (zones distinctes).
        top = self.clip_top() + self.clip_h() // 2
        bot = self.clip_bottom()
        for clip in self.clips:
            xf = getattr(clip, 'xfade', 0)
            if xf <= 0:
                continue
            prev = self._adjacent_prev_clip(clip)
            if prev is None:
                continue
            jx = 145 + int(clip.start_time * self.pixels_per_ms)   # jointure
            half_px = int((xf / 2.0) * self.pixels_per_ms)
            if half_px < 2:
                continue
            x0, x1 = jx - half_px, jx + half_px
            w = x1 - x0
            hh = bot - top
            # Fond dégradé prev.color → clip.color = aperçu du morph
            grad = QLinearGradient(float(x0), 0.0, float(x1), 0.0)
            grad.setColorAt(0.0, prev.color)
            grad.setColorAt(1.0, clip.color)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawRoundedRect(x0, top, w, hh, 4, 4)
            # Icône transition : nœud papillon (2 diagonales) + cadre
            painter.setPen(QPen(QColor(255, 255, 255, 220), 2))
            painter.drawLine(x0, top, x1, bot)
            painter.drawLine(x0, bot, x1, top)
            painter.setPen(QPen(QColor(255, 255, 255, 170), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(x0, top, w, hh, 4, 4)
            # Poignées de bord (repères de saisie pour le drag)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255, 230))
            for _hx in (x0, x1):
                painter.drawRect(_hx - 1, top + 3, 2, hh - 6)

    def set_clip_xfade(self, clip, duration):
        """Active/retire le fondu enchaîné couleur à la jointure GAUCHE de `clip`.

        Le fondu est CENTRÉ sur la coupe (moitié sur chaque bloc) et morphe la
        couleur + l'intensité depuis le bloc précédent adjacent. On borne la
        durée à celle du plus petit des 2 blocs (le fondu déborde de xfade/2 de
        chaque côté : xfade ≤ min(durée bloc gauche, bloc droit))."""
        d = int(duration)
        if d > 0:
            _prev = self._adjacent_prev_clip(clip)
            _limit = int(clip.duration)
            if _prev is not None:
                _limit = min(_limit, int(_prev.duration))
            d = max(0, min(d, _limit))
        clip.xfade = d
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()
        if hasattr(self.parent_editor, '_save_sequence_no_close'):
            self.parent_editor._save_sequence_no_close()

    def set_clip_color(self, clip, color):
        clip.color = color
        clip.color2 = None
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def set_clip_bicolor(self, clip, color1, color2):
        """Remplace la couleur du clip par une bicolore"""
        clip.color = color1
        clip.color2 = color2
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def set_clip_effect(self, clip, effect):
        clip.effect = effect
        self.update()

    def _clear_clip_effect(self, clip):
        """Supprime l'effet du clip (legacy + nouveau système)."""
        clip.effect      = None
        clip.effect_name  = ""
        clip.effect_layers = []
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def _apply_builtin_effect_to_clip(self, clip, eff_dict: dict):
        """Applique un effet builtin/custom au clip depuis le menu contextuel.
        Charge les layers depuis la config sauvegardée (bouton/bibliothèque) ou depuis le builtin."""
        from effect_editor import EffectLayer
        name = eff_dict.get("name", "")
        clip.effect_name = name
        clip.effect = None  # désactiver l'ancien système

        # Chercher les layers sauvegardés (config bouton ou bibliothèque)
        mw = getattr(self.parent_editor, 'main_window', None)
        saved_cfg = {}
        if mw:
            for cfg in getattr(mw, '_button_effect_configs', {}).values():
                if isinstance(cfg, dict) and cfg.get("name") == name:
                    saved_cfg = cfg
                    break
            if not saved_cfg:
                saved_cfg = getattr(mw, '_effect_library_configs', {}).get(name, {})

        if saved_cfg.get("layers"):
            clip.effect_layers    = list(saved_cfg["layers"])
            clip.effect_play_mode = saved_cfg.get("play_mode", "loop")
            clip.effect_duration  = saved_cfg.get("duration", 0)
        else:
            # Fallback : layers par défaut du builtin
            layers = EffectLayer.layers_from_builtin(eff_dict)
            clip.effect_layers    = [l.to_dict() for l in layers]
            clip.effect_play_mode = "loop"
            clip.effect_duration  = 0

        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def _open_effect_editor_for_clip(self, clip):
        """Ouvre l'éditeur d'effets complet avec ce clip comme cible."""
        try:
            from effect_editor import EffectEditorDialog
            mw = getattr(self.parent_editor, 'main_window', None)
            dlg = EffectEditorDialog(clips=[clip], main_window=mw, parent=self)
            if dlg.exec():
                self.update()
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()
        except Exception as _e:
            pass

    def edit_clip_movement(self, clip):
        """Ouvre le dialog d'édition mouvement Pan/Tilt pour un clip Lyres."""
        dlg = MovementEditorDialog(clip, self)
        if dlg.exec() == QDialog.Accepted:
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()

    def _edit_effect_target_groups(self, clip):
        """Dialogue cases à cocher A-F pour cibler des groupes spécifiques."""
        from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QGridLayout,
                                       QCheckBox, QPushButton, QLabel, QFrame)
        from PySide6.QtCore import Qt
        _LETTERS = [("A", tr("lt3_073")), ("B", tr("lt3_075")), ("C", tr("lt3_077")),
                    ("D", tr("lt3_079")), ("E", tr("lt3_081")), ("F", tr("lt3_083")),
                    ("G", tr("lt3_085")), ("H", tr("lt3_087"))]
        cur = list(getattr(clip, 'effect_target_groups', []))

        dlg = QDialog(self)
        dlg.setWindowTitle(tr("lt2_target_groups"))
        dlg.setFixedSize(380, 220)
        dlg.setStyleSheet("""
            QDialog { background:#1a1a1a; }
            QCheckBox {
                color:#e0e0e0; font-size:20px; font-weight:bold;
                spacing:6px;
            }
            QCheckBox::indicator { width:22px; height:22px; border-radius:4px; }
            QCheckBox::indicator:unchecked { background:#2a2a2a; border:1px solid #555; }
            QCheckBox::indicator:checked   { background:#00d4ff; border:1px solid #00d4ff; }
        """)
        vl = QVBoxLayout(dlg)
        vl.setContentsMargins(20, 14, 20, 14)
        vl.setSpacing(10)

        lbl = QLabel(tr("lt2_groups_hint"))
        lbl.setStyleSheet("color:#888; font-size:11px;")
        vl.addWidget(lbl)

        checks = {}
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        for i, (letter, group_name) in enumerate(_LETTERS):
            col = i % 3
            row_base = (i // 3) * 2

            cb = QCheckBox(letter)
            cb.setChecked(letter in cur)
            checks[letter] = cb
            grid.addWidget(cb, row_base, col, alignment=Qt.AlignHCenter)

            name_lbl = QLabel(group_name)
            name_lbl.setAlignment(Qt.AlignHCenter)
            name_lbl.setStyleSheet("color:#aaa; font-size:10px; font-weight:normal;")
            grid.addWidget(name_lbl, row_base + 1, col, alignment=Qt.AlignHCenter)

        vl.addLayout(grid)
        vl.addStretch()

        btns = QHBoxLayout()
        btn_all = QPushButton(tr("lt_all"))
        btn_all.setStyleSheet("background:#2a2a2a;color:#e0e0e0;border:1px solid #444;border-radius:4px;padding:6px 12px;")
        btn_all.clicked.connect(lambda: [cb.setChecked(False) for cb in checks.values()])
        btns.addWidget(btn_all)
        btn_ok = QPushButton("OK")
        btn_ok.setStyleSheet("background:#00d4ff;color:#000;font-weight:bold;border-radius:4px;padding:6px 12px;")
        btn_ok.clicked.connect(dlg.accept)
        btns.addWidget(btn_ok)
        vl.addLayout(btns)

        if dlg.exec() == QDialog.Accepted:
            clip.effect_target_groups = [l for l, _ in _LETTERS if checks[l].isChecked()]
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            if hasattr(self.parent_editor, '_save_sequence_no_close'):
                self.parent_editor._save_sequence_no_close()

    def edit_clip_effect_speed(self, clip):
        """Dialog pour regler la vitesse de l'effet (0=lent, 100=rapide)"""
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("lt_dlg_effect_speed_title"))
        dialog.setFixedSize(360, 210)
        dialog.setStyleSheet("""
            QDialog { background: #1a1a1a; }
            QLabel { color: white; border: none; }
            QPushButton {
                background: #cccccc; color: black;
                border: 1px solid #999; border-radius: 6px;
                padding: 10px 20px; font-weight: bold;
            }
            QPushButton:hover { background: #00d4ff; }
            QSlider::groove:horizontal { background: #3a3a3a; height: 8px; border-radius: 4px; }
            QSlider::handle:horizontal {
                background: #00d4ff; width: 18px; height: 18px;
                margin: -5px 0; border-radius: 9px;
            }
            QSlider::sub-page:horizontal { background: #00d4ff; border-radius: 4px; }
        """)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(30, 25, 30, 20)
        layout.setSpacing(12)

        value_label = QLabel(tr("lt_speed_value", v=clip.effect_speed))
        value_label.setStyleSheet("color: white; font-size: 26px; font-weight: bold;")
        value_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(value_label)

        lbl_row = QHBoxLayout()
        lbl_slow = QLabel(tr("lt_speed_slow"))
        lbl_slow.setStyleSheet("color: #888; font-size: 11px;")
        lbl_fast = QLabel(tr("lt_speed_fast"))
        lbl_fast.setStyleSheet("color: #888; font-size: 11px;")
        lbl_row.addWidget(lbl_slow)
        lbl_row.addStretch()
        lbl_row.addWidget(lbl_fast)
        layout.addLayout(lbl_row)

        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(clip.effect_speed)
        slider.valueChanged.connect(lambda v: value_label.setText(tr("lt_speed_value", v=v)))
        layout.addWidget(slider)

        btn_layout = QHBoxLayout()
        cancel = QPushButton(tr("btn_cancel"))
        cancel.clicked.connect(dialog.reject)
        btn_layout.addWidget(cancel)
        ok = QPushButton("OK")
        ok.clicked.connect(dialog.accept)
        ok.setStyleSheet("background: #00d4ff; color: black; font-weight: bold; padding: 10px 20px; border-radius: 6px;")
        btn_layout.addWidget(ok)
        layout.addLayout(btn_layout)

        if dialog.exec() == QDialog.Accepted:
            clip.effect_speed = slider.value()
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            if hasattr(self.parent_editor, '_save_sequence_no_close'):
                self.parent_editor._save_sequence_no_close()

    def delete_clip(self, clip):
        """Supprime le(s) clip(s)"""
        clips_to_delete = self.selected_clips if len(self.selected_clips) > 1 else [clip]

        for c in clips_to_delete:
            if c in self.clips:
                self.clips.remove(c)

        self.selected_clips.clear()
        self.update()

        # Sauvegarder APRES suppression
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def clear_all_clips(self):
        """Vide la piste de TOUS ses blocs (clic droit dans le vide / en-tête).

        Le lasso + Suppr faisait déjà le travail, mais seulement sur ce qui est
        à l'écran : sur un show généré ou importé, il fallait dézoomer et
        recommencer. Ici la piste entière part d'un coup - et elle seule.

        Annulable : `save_state()` empile l'état APRÈS coup (même convention que
        `delete_clip`), donc Ctrl+Z ramène les blocs.
        """
        n = len(self.clips)
        if not n or self.locked:
            return
        if QMessageBox.question(
                self, tr("lt_clear_track_title"),
                tr("lt_f_clear_track_confirm", n=n, name=self.display_name()),
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self.clips.clear()
        self.selected_clips.clear()
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def cut_clip_in_two(self, clip):
        """Coupe un clip en deux parties egales"""
        if clip not in self.clips:
            return
        self.cut_clip_at_position(clip, clip.duration / 2)

    def cut_clip_at_position(self, clip, position_in_clip):
        """Coupe un clip a une position precise"""
        if clip not in self.clips:
            return

        min_duration = 200
        if position_in_clip < min_duration or position_in_clip > clip.duration - min_duration:
            print(f"⚠️ Position de coupe invalide: {position_in_clip:.0f}ms")
            return

        cut_point = clip.start_time + position_in_clip
        first_duration = position_in_clip
        second_duration = clip.duration - position_in_clip

        print(f"✂️ CUT: Clip {clip.start_time/1000:.2f}s → coupe a {cut_point/1000:.2f}s")

        # Seconde moitié = clone COMPLET du clip (couleur, memory_ref séquence,
        # effets, mouvement lyre, fondus…). Indispensable : sans ça, couper un REC
        # perd son memory_ref et la moitié droite s'affiche en bloc rouge « vide ».
        new_clip = self._clone_clip(clip, self)
        new_clip.start_time       = cut_point
        new_clip.duration         = second_duration
        new_clip.fade_in_duration = 0     # pas de refondu au point de coupe
        new_clip.xfade            = 0
        self.clips.append(new_clip)

        # Première moitié = clip tronqué ; le fondu de sortie passe à la 2e moitié.
        clip.duration          = first_duration
        clip.fade_out_duration = 0

        self.update()
        print(f"   ✅ Clip coupe en 2 parties")

        # Sauvegarder APRES la coupe
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def voisine(self, sens=1):
        """Piste où pousser un bloc : la suivante (sens=1) ou la précédente.

        « En dessous » au sens de ce qu'on VOIT : on saute les lignes masquées,
        les pistes spécialisées (Effet, Séquence, Position, Gobo) et celles
        qu'un cadenas protège. Y pousser un bloc échouerait en silence, et le
        menu ne doit proposer que ce qui va marcher.
        """
        pistes = getattr(self.parent_editor, 'tracks', []) or []
        if self not in pistes:
            return None
        i = pistes.index(self) + sens
        while 0 <= i < len(pistes):
            t = pistes[i]
            if (self._cross_compatible(t) and not t.isHidden()
                    and not getattr(t, 'locked', False)):
                return t
            i += sens
        return None

    def _poser_sur(self, clip, cible, depart):
        """Pose une COPIE de `clip` sur `cible` à `depart`, sans chevauchement.

        La copie passe par `_clone_clip`, seul cloneur de l'éditeur : couleur,
        fondus, effet, mouvement, mémoire, gobo - tout suit. Le placement passe
        par `_resolve_overlap`, la même résolution qu'un glisser cross-piste :
        si la place est prise, le bloc se range dans le trou le plus proche
        plutôt que de se superposer en silence.
        """
        neuf = self._clone_clip(clip, cible)
        neuf.start_time = depart
        cible.clips.append(neuf)
        self._resolve_overlap(cible, neuf)
        cible.update()
        return neuf

    def cut_and_push(self, clip, position_in_clip, sens=1):
        """Coupe le bloc à `position_in_clip` et bascule la SUITE sur la voisine.

        Le geste de montage classique : la tête reste en place, la queue part
        sur la ligne d'à côté. Sur une piste de groupe suivie de ses
        projecteurs, cela revient à détacher la fin d'un bloc pour ne la garder
        que sur un projecteur - d'où l'intérêt de l'avoir sous le clic droit.
        """
        if clip not in self.clips:
            return
        mini = 200
        if not (mini <= position_in_clip <= clip.duration - mini):
            return
        cible = self.voisine(sens)
        if cible is None:
            return

        coupe = clip.start_time + position_in_clip
        reste = clip.duration - position_in_clip
        queue = self._clone_clip(clip, self)
        queue.start_time       = coupe
        queue.duration         = reste
        queue.fade_in_duration = 0     # pas de refondu au point de coupe
        queue.xfade            = 0

        clip.duration          = position_in_clip
        clip.fade_out_duration = 0

        self._poser_sur(queue, cible, coupe)
        self.selected_clips.clear()
        self.update()
        self._apres_edition()

    def push_clip(self, clip, sens=1):
        """Bascule le bloc ENTIER sur la piste voisine (il quitte celle-ci)."""
        if clip not in self.clips:
            return
        cible = self.voisine(sens)
        if cible is None:
            return
        self._poser_sur(clip, cible, clip.start_time)
        self.clips.remove(clip)
        if clip in self.selected_clips:
            self.selected_clips.remove(clip)
        self.update()
        self._apres_edition()

    def _apres_edition(self):
        """Historique d'annulation + écriture dans seq.sequences (restitution)."""
        ed = self.parent_editor
        if hasattr(ed, 'save_state'):
            ed.save_state()
        if hasattr(ed, '_save_sequence_no_close'):
            ed._save_sequence_no_close()

    def copy_clip_to_track(self, clip, target_track):
        """Copie le(s) clip(s) vers une autre piste"""
        clips_to_copy = self.selected_clips if len(self.selected_clips) > 1 else [clip]

        for source_clip in clips_to_copy:
            # Clone COMPLET : cette copie ne reprenait que couleur/fondus/effet,
            # donc un bloc de position (ou de mémoire, ou de gobo) copié vers une
            # autre piste perdait son preset - plus de titre, plus de visée.
            new_clip = self._clone_clip(source_clip, target_track)
            new_clip.start_time = target_track.find_free_position(
                source_clip.start_time, source_clip.duration)
            target_track.clips.append(new_clip)

        target_track.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

    def add_clip_fade_in(self, clip):
        clip.fade_in_duration = 1000
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()
        if hasattr(self.parent_editor, '_save_sequence_no_close'):
            self.parent_editor._save_sequence_no_close()

    def add_clip_fade_out(self, clip):
        clip.fade_out_duration = 1000
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()
        if hasattr(self.parent_editor, '_save_sequence_no_close'):
            self.parent_editor._save_sequence_no_close()

    def clear_clip_fades(self, clip):
        clip.fade_in_duration = 0
        clip.fade_out_duration = 0
        self.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()
        if hasattr(self.parent_editor, '_save_sequence_no_close'):
            self.parent_editor._save_sequence_no_close()

    # ── Application groupée à la sélection multiple ────────────────────────────
    def _refresh_after_selection_change(self):
        """Repeint toutes les pistes + sauvegarde (undo + persistance)."""
        for track in getattr(self.parent_editor, 'tracks', [self]):
            track.update()
        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()
        if hasattr(self.parent_editor, '_save_sequence_no_close'):
            self.parent_editor._save_sequence_no_close()

    def set_selection_intensity(self, value):
        """Applique une intensité (dimmer) à tous les blocs sélectionnés."""
        for cl in self.get_all_selected_clips():
            cl.intensity = int(value)
        self._refresh_after_selection_change()

    def set_selection_color(self, color):
        """Applique une couleur commune à tous les blocs sélectionnés."""
        for cl in self.get_all_selected_clips():
            cl.color = QColor(color)
            cl.color2 = None
        self._refresh_after_selection_change()

    def add_selection_fade_in(self, ms):
        """Applique un fade in à tous les blocs sélectionnés (borné à leur durée)."""
        for cl in self.get_all_selected_clips():
            cl.fade_in_duration = min(int(ms), int(cl.duration))
        self._refresh_after_selection_change()

    def add_selection_fade_out(self, ms):
        """Applique un fade out à tous les blocs sélectionnés (borné à leur durée)."""
        for cl in self.get_all_selected_clips():
            cl.fade_out_duration = min(int(ms), int(cl.duration))
        self._refresh_after_selection_change()

    def clear_selection_fades(self):
        """Retire les fades de tous les blocs sélectionnés."""
        for cl in self.get_all_selected_clips():
            cl.fade_in_duration = 0
            cl.fade_out_duration = 0
        self._refresh_after_selection_change()

    def edit_selection_intensity(self):
        """Dialogue slider pour appliquer une intensité commune à la sélection."""
        selected = self.get_all_selected_clips()
        if not selected:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("lt_dlg_intensity_title"))
        dialog.setFixedSize(360, 210)
        dialog.setStyleSheet("""
            QDialog { background: #1a1a1a; }
            QLabel { color: white; }
            QPushButton {
                background: #cccccc; color: black;
                border: 1px solid #999999; border-radius: 6px;
                padding: 10px 20px; font-weight: bold;
            }
            QPushButton:hover { background: #00d4ff; }
        """)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(30, 24, 30, 24)

        title = QLabel(tr("lt_f_intensity_blocks", a0=len(selected)))
        title.setStyleSheet("color:#00d4ff; font-size:13px; font-weight:bold;")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        init = int(selected[0].intensity)
        value_label = QLabel(f"{init}%")
        value_label.setStyleSheet("color: white; font-size: 32px; font-weight: bold;")
        value_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(value_label)

        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(init)
        slider.valueChanged.connect(lambda v: value_label.setText(f"{v}%"))
        layout.addWidget(slider)

        btn_layout = QHBoxLayout()
        cancel = QPushButton(tr("btn_cancel_x"))
        cancel.clicked.connect(dialog.reject)
        btn_layout.addWidget(cancel)
        ok = QPushButton("✅ OK")
        ok.clicked.connect(dialog.accept)
        ok.setStyleSheet("background: #00d4ff; color: black; font-weight: bold;")
        btn_layout.addWidget(ok)
        layout.addLayout(btn_layout)

        if dialog.exec() == QDialog.Accepted:
            self.set_selection_intensity(slider.value())

    def dragEnterEvent(self, event):
        mime = event.mimeData()

        # ── Multi-drag depuis la bibliothèque ─────────────────────────────
        if mime.hasFormat('application/x-multi-library'):
            types_raw = bytes(mime.data('application/x-multi-library-types')).decode() \
                        if mime.hasFormat('application/x-multi-library-types') else ''
            types = set(types_raw.split(',')) if types_raw else set()
            if self.is_effect_track:
                accepted = 'effect' in types
            elif self.is_sequence_track:
                accepted = 'memory' in types
            elif self.is_position_track:
                accepted = 'position' in types
            else:
                accepted = bool(types & {'color', 'bicolor'})
            if accepted:
                event.acceptProposedAction()
            else:
                event.ignore()
            self._drag_active = accepted
            self.update()
            return

        if self.locked:
            event.ignore()
            self._drag_active = False
            self.update()
            return

        is_seq = mime.hasFormat('application/x-sequence')
        is_eff = mime.hasFormat('application/x-effect')
        is_pos = mime.hasFormat('application/x-position')
        is_gob = mime.hasFormat('application/x-gobo')
        accepted = False
        if self.is_gobo_track:
            if is_gob:
                event.acceptProposedAction(); accepted = True
            else:
                event.ignore()
        elif self.is_effect_track:
            if is_eff:
                event.acceptProposedAction(); accepted = True
            else:
                event.ignore()
        elif self.is_sequence_track:
            if is_seq:
                event.acceptProposedAction(); accepted = True
            else:
                event.ignore()
        elif self.is_position_track:
            if is_pos:
                event.acceptProposedAction(); accepted = True
            else:
                event.ignore()
        else:
            if not is_seq and not is_pos and not is_gob and mime.hasText():
                event.acceptProposedAction(); accepted = True
            else:
                event.ignore()
        self._drag_active = accepted
        self.update()

    def dragLeaveEvent(self, event):
        self._drag_active = False
        self.update()

    def _default_block_dur_ms(self):
        """Durée par défaut d'un bloc déposé, lue depuis le spinner de l'éditeur
        (défaut 5 s). Utilisée par TOUS les chemins de drop pour que le réglage
        « taille par défaut des blocs » s'applique réellement."""
        _spin = getattr(self.parent_editor, '_default_block_dur_spin', None)
        try:
            return int(_spin.value() * 1000) if _spin else 5000
        except Exception:
            return 5000

    def dropEvent(self, event):
        """Drop d'une couleur, séquence ou effet sur la piste"""
        self._drag_active = False
        self.update()

        if self.locked:
            event.ignore()
            return

        # ── Multi-drop depuis la bibliothèque ─────────────────────────────
        if event.mimeData().hasFormat('application/x-multi-library'):
            import json as _json
            raw   = bytes(event.mimeData().data('application/x-multi-library')).decode()
            items = _json.loads(raw)
            drop_x       = event.position().x() - 145
            drop_time    = max(0, drop_x / self.pixels_per_ms)
            # Durée par défaut depuis le spinner de l'éditeur
            _spin = getattr(self.parent_editor, '_default_block_dur_spin', None)
            _default_dur = int(_spin.value() * 1000) if _spin else 5000
            # Premier item : trouver la première position libre
            # Suivants : enchaîner directement (bout à bout, sans gaps)
            first_item   = True
            current_time = drop_time

            for itd in items:
                typ = itd.get('type', '')
                val = itd.get('value', '')

                if typ in ('color', 'bicolor') and not self.is_sequence_track and not self.is_effect_track:
                    if first_item:
                        start, dur = self.place_dropped_block(current_time, _default_dur)
                    else:
                        start, dur = current_time, _default_dur
                    if val.count('#') >= 2:
                        # Bicolore : format "#rrggbb#rrggbb"
                        c1h, c2h = val[1:].split('#', 1)
                        clip = self.add_clip(start, dur, QColor('#' + c1h), 100)
                        clip.color2 = QColor('#' + c2h)
                    else:
                        clip = self.add_clip(start, dur, QColor(val), 100)
                    current_time = start + dur
                    first_item   = False

                elif typ == 'memory' and self.is_sequence_track:
                    parts = val.split(',', 3)
                    if len(parts) == 4:
                        mc, ri, label, chex = int(parts[0]), int(parts[1]), parts[2], parts[3]
                        if first_item:
                            start, dur = self.place_dropped_block(current_time, _default_dur)
                        else:
                            start, dur = current_time, _default_dur
                        clip  = self.add_clip_direct(start, dur, QColor(chex), 100)
                        clip.memory_ref   = (mc, ri)
                        clip.memory_label = label
                        current_time = start + dur
                        first_item   = False

                elif typ == 'effect' and self.is_effect_track:
                    eff   = _json.loads(val)
                    _want = max(_default_dur, 10_000)   # effets : min 10s
                    if first_item:
                        start, dur = self.place_dropped_block(current_time, _want)
                    else:
                        start, dur = current_time, _want
                    clip  = self.add_clip(start, dur, QColor("#1a0a2e"), 100)
                    clip.effect_name   = eff.get('name', '')
                    clip.effect_type   = eff.get('type', '')
                    clip.effect_layers = eff.get('layers', [])
                    current_time = start + dur
                    first_item   = False

                elif typ == 'position' and self.is_position_track:
                    pos   = _json.loads(val)
                    if first_item:
                        start, dur = self.place_dropped_block(current_time, _default_dur)
                    else:
                        start, dur = current_time, _default_dur
                    clip  = self.add_clip_direct(start, dur, QColor("#0d2a5c"), 0)
                    clip.position_preset_idx  = pos.get('idx')
                    clip.position_preset_name = pos.get('name', '')
                    current_time = start + dur
                    first_item   = False

            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            event.acceptProposedAction()
            return

        # ── Drop position sur piste Position ───────────────────────────
        if self.is_position_track and event.mimeData().hasFormat('application/x-position'):
            import json as _json
            raw = bytes(event.mimeData().data('application/x-position')).decode()
            try:
                data = _json.loads(raw)
            except Exception:
                data = {}
            drop_x     = event.position().x() - 145
            click_time = max(0, drop_x / self.pixels_per_ms)
            start_time, _dur = self.place_dropped_block(
                click_time, self._default_block_dur_ms())
            clip = self.add_clip_direct(start_time, _dur, QColor("#0d2a5c"), 0)
            clip.position_preset_idx  = data.get('idx')
            clip.position_preset_name = data.get('name', '')
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            event.acceptProposedAction()
            return

        # ── Drop gobo sur piste Gobo ────────────────────────────────────
        if self.is_gobo_track and event.mimeData().hasFormat('application/x-gobo'):
            import json as _json
            raw = bytes(event.mimeData().data('application/x-gobo')).decode()
            try:
                data = _json.loads(raw)
            except Exception:
                data = {}
            drop_x     = event.position().x() - 145
            click_time = max(0, drop_x / self.pixels_per_ms)
            start_time, _dur = self.place_dropped_block(
                click_time, self._default_block_dur_ms())
            clip = self.add_clip_direct(start_time, _dur, QColor("#4a3c14"), 0)
            clip.gobo_dmx      = data.get('dmx')
            clip.gobo_name     = data.get('name', '')
            clip.gobo_rotation = 0
            self.update()
            if hasattr(self.parent_editor, 'save_state'):
                self.parent_editor.save_state()
            event.acceptProposedAction()
            return

        # ── Drop effet sur piste Effet ──────────────────────────────────
        if self.is_effect_track and event.mimeData().hasFormat('application/x-effect'):
            import json as _json
            raw = bytes(event.mimeData().data('application/x-effect')).decode()
            try:
                data = _json.loads(raw)
            except Exception:
                data = {}
            eff_name = data.get("name", "")
            if eff_name:
                drop_x    = event.position().x() - 145
                click_time = max(0, drop_x / self.pixels_per_ms)
                # Même règle que les couleurs, mémoires et positions : le clip
                # démarre LÀ OÙ on lâche, et n'est repoussé que s'il chevauche
                # un clip existant. L'effet était auparavant recalé au début du
                # trou courant (fin du clip précédent) : lâché au milieu d'une
                # zone vide, il sautait en arrière - d'où l'impression que le
                # drop ne se comporte pas pareil selon ce qu'on glisse.
                wanted = max(self._default_block_dur_ms(), 10_000)
                start, clip_duration = self.place_dropped_block(click_time, wanted)
                if clip_duration > 100:
                    clip = self.add_clip(start, clip_duration, QColor("#1a0a2e"), 100)
                    clip.effect_name   = eff_name
                    clip.effect_type   = data.get("type", "")
                    clip.effect_layers = data.get("layers", [])
                    self.update()
                    if hasattr(self.parent_editor, 'save_state'):
                        self.parent_editor.save_state()
            event.acceptProposedAction()
            return

        # ── Drop séquence AKAI ──────────────────────────────────────────
        if self.is_sequence_track and event.mimeData().hasFormat('application/x-sequence'):
            raw = bytes(event.mimeData().data('application/x-sequence')).decode()
            parts = raw.split(',', 3)
            if len(parts) == 4:
                mem_col, row_idx = int(parts[0]), int(parts[1])
                label, color_hex = parts[2], parts[3]
                drop_x = event.position().x() - 145
                start_time = max(0, drop_x / self.pixels_per_ms)

                # Récupérer les cues depuis la mémoire
                mw = getattr(self.parent_editor, 'main_window', None)
                memories = getattr(mw, 'memories', None) if mw else None
                cues = []
                if memories and mem_col < len(memories) and row_idx < len(memories[mem_col]):
                    mem = memories[mem_col][row_idx]
                    if mem:
                        if mw and hasattr(mw, '_mem_ensure_cues'):
                            mw._mem_ensure_cues(mem)
                        cues = mem.get("cues", [])

                if len(cues) <= 1:
                    # Cue unique → un seul clip
                    start_time, _dur = self.place_dropped_block(
                        start_time, self._default_block_dur_ms())
                    clip = self.add_clip_direct(start_time, _dur, QColor(color_hex), 100)
                    clip.memory_ref   = (mem_col, row_idx)
                    clip.memory_label = label
                else:
                    # Multi-cue → expansion en N clips consécutifs
                    cue_dur = self._default_block_dur_ms()
                    total   = cue_dur * len(cues)
                    start_time = self.find_free_position(start_time, total)
                    t = start_time
                    for i, cue in enumerate(cues):
                        # Couleur dominante du cue
                        proj_states = cue.get("projectors", [])
                        cue_color = QColor(color_hex)
                        if proj_states:
                            levels = [ps.get("level", 0) for ps in proj_states]
                            max_lv = max(levels) if levels else 0
                            if max_lv > 0:
                                best = proj_states[levels.index(max_lv)]
                                bc = QColor(best.get("base_color", color_hex))
                                lv = best.get("level", 100) / 100.0
                                cue_color = QColor(
                                    int(bc.red() * lv), int(bc.green() * lv), int(bc.blue() * lv)
                                )
                        c = self.add_clip_direct(t, cue_dur, cue_color, 100)
                        c.memory_ref   = (mem_col, row_idx)
                        c.cue_index    = i
                        c.memory_label = f"{label}  ›  {cue.get('label', f'Cue {i+1}')}"
                        t += cue_dur

                self.update()
                if hasattr(self.parent_editor, 'save_state'):
                    self.parent_editor.save_state()
            event.acceptProposedAction()
            return

        # ── Drop couleur (pistes normales) ──────────────────────────────
        color_data = event.mimeData().text()

        drop_x = event.position().x() - 145
        start_time = max(0, drop_x / self.pixels_per_ms)
        start_time, clip_duration = self.place_dropped_block(
            start_time, self._default_block_dur_ms())

        if '#' in color_data and color_data.count('#') >= 2:
            parts = color_data.split('#')
            parts = [p for p in parts if p]

            if len(parts) >= 2:
                color1 = QColor('#' + parts[0])
                color2 = QColor('#' + parts[1])

                if color1.isValid() and color2.isValid():
                    clip = self.add_clip(start_time, clip_duration, color1, 100)
                    clip.color2 = color2
                    self.update()
        else:
            color = QColor(color_data)
            self.add_clip(start_time, clip_duration, color, 100)

        if hasattr(self.parent_editor, 'save_state'):
            self.parent_editor.save_state()

        event.acceptProposedAction()

    def add_clip(self, start_time, duration, color, intensity):
        """Ajoute un clip avec anti-collision"""
        free_start = self.find_free_position(start_time, duration)
        clip = LightClip(free_start, duration, color, intensity, self)
        self.clips.append(clip)
        self.update()
        return clip

    def add_clip_direct(self, start_time, duration, color, intensity):
        """Ajoute un clip SANS anti-collision"""
        clip = LightClip(start_time, duration, color, intensity, self)
        self.clips.append(clip)
        self.update()
        return clip

    def _clone_clip(self, clip, dest_track):
        """Copie COMPLÈTE d'un clip - Alt+drag, coupe, copie vers une autre piste.

        Seul cloneur en mémoire de l'éditeur : toute duplication passe par ici.
        Ce qui manque à cette liste est silencieusement perdu par la copie, et
        un bloc qui perd son identité (position, mémoire, gobo) retombe en
        simple bloc couleur - d'où le doublon qui n'avait « ni le bon titre ni
        la bonne position ».
        """
        new_clip = LightClip(clip.start_time, clip.duration, QColor(clip.color), clip.intensity, dest_track)
        new_clip.color2 = QColor(clip.color2) if clip.color2 else None
        new_clip.fade_in_duration  = clip.fade_in_duration
        new_clip.fade_out_duration = clip.fade_out_duration
        new_clip.xfade             = getattr(clip, 'xfade', 0)
        new_clip.effect            = clip.effect
        new_clip.effect_speed      = clip.effect_speed
        new_clip.effect_layers     = copy.deepcopy(clip.effect_layers)
        new_clip.effect_play_mode  = clip.effect_play_mode
        new_clip.effect_duration   = clip.effect_duration
        new_clip.effect_name       = clip.effect_name
        new_clip.effect_type       = getattr(clip, 'effect_type', '')
        new_clip.effect_target_groups = list(clip.effect_target_groups)
        for attr in ('memory_ref', 'cue_index', 'memory_label',
                     'pan_start', 'tilt_start', 'pan_end', 'tilt_end',
                     'move_effect', 'move_speed', 'move_amplitude',
                     'strobe_speed', 'position_preset_idx', 'position_preset_name',
                     'gobo_dmx', 'gobo_name', 'gobo_rotation'):
            if hasattr(clip, attr):
                setattr(new_clip, attr, getattr(clip, attr))
        return new_clip

    def _paint_brush_at(self, start_time, brush):
        """Place un clip à start_time selon le pinceau paint_brush actif."""
        dur = self._default_block_dur_ms()  # taille par défaut des blocs (spinner éditeur)
        btype = brush.get("type", "color")
        if btype == "color":
            self.add_clip(start_time, dur, brush["color"], 100)
        elif btype == "bicolor":
            clip = self.add_clip(start_time, dur, brush["c1"], 100)
            clip.color2 = brush["c2"]
            self.update()
        elif btype == "mem":
            # Mémoire / REC → vrai bloc de séquence pointant sur la mémoire.
            col, row = brush.get("col"), brush.get("row")
            clip = self.add_clip(start_time, dur,
                                 brush.get("color") or QColor("#888888"), 100)
            if col is not None and row is not None:
                clip.memory_ref   = (col, row)
                clip.memory_label = brush.get("label", "")
            self.update()
        elif btype == "effect":
            # Effet → vrai clip d'effet (layers), pas un simple bloc coloré.
            eff = brush.get("eff", {}) or {}
            clip = self.add_clip(start_time, dur, QColor("#1a0a2e"), 100)
            clip.effect_name          = eff.get("name", "")
            clip.effect_layers        = eff.get("layers", [])
            clip.effect_type          = eff.get("type", "")
            clip.effect_target_groups = LightTrack._auto_target_groups(clip.effect_layers)
            self.update()

    def update_clips(self):
        """Met a jour la position/taille de tous les clips"""
        for clip in self.clips:
            x = 145 + int(clip.start_time * self.pixels_per_ms)
            width = int(clip.duration * self.pixels_per_ms)
            clip.x_pos = x
            clip.width_val = max(20, width)
        self.update()

    def update_zoom(self, pixels_per_ms):
        """Met a jour le zoom"""
        self.pixels_per_ms = pixels_per_ms
        total_width = 145 + int(self.total_duration * pixels_per_ms) + 50
        self.setMinimumWidth(total_width)
        self.update_clips()
        self.update()

    def set_zoom(self, pixels_per_ms):
        """Change le niveau de zoom"""
        self.pixels_per_ms = pixels_per_ms
        self.update_clips()

    def _render_waveform(self, painter, paint_rect):
        """Dessine la couche waveform (extraite de paintEvent pour mise en cache).
        `paint_rect` = zone à peindre (en coordonnées widget)."""
        if self.waveform_data:
            timeline_width_px = int(self.total_duration * self.pixels_per_ms)
            pixels_per_sample = timeline_width_px / len(self.waveform_data) if self.waveform_data else 1
            y_center = self.height() // 2

            # Bornes de samples limitées à la zone à peindre (paint_rect) et non à
            # toute la timeline → coût borné au viewport (zoom bien plus rapide).
            _left  = max(145, paint_rect.left())
            _right = min(self.width() + 10, paint_rect.right() + 10)
            visible_start = max(0, int((_left - 145) / pixels_per_sample))
            visible_end = min(len(self.waveform_data),
                              int((_right - 145) / pixels_per_sample) + 1)

            if self.name == "Audio":
                # ── Piste Audio : waveform pixel-parfaite (1 valeur / pixel) ──
                try:
                    max_height = (self.height() // 2) - 4

                    # Plage visible exacte via clip rect (scroll pris en compte)
                    clip = paint_rect
                    px_start = max(145, clip.left())
                    px_end   = min(self.width(), clip.right() + 1)

                    if px_end > px_start:
                        amps = []
                        xs   = []
                        data = self.waveform_data
                        n    = len(data)

                        for px in range(px_start, px_end):
                            sample_pos = (px - 145) / pixels_per_sample
                            if sample_pos < 0:
                                continue

                            if pixels_per_sample >= 1.0:
                                # Zoom avant : interpolation lineaire entre samples
                                i    = int(sample_pos)
                                frac = sample_pos - i
                                if i + 1 < n:
                                    amp = data[i] * (1.0 - frac) + data[i + 1] * frac
                                elif i < n:
                                    amp = data[i]
                                else:
                                    break
                            else:
                                # Zoom arriere : peak de tous les samples du pixel
                                i0 = max(0, int(sample_pos))
                                i1 = min(n, int((px + 1 - 145) / pixels_per_sample) + 1)
                                if i0 >= n:
                                    break
                                amp = max(data[i0:i1]) if i0 < i1 else 0.0

                            amps.append(float(amp))
                            xs.append(float(px))

                        if len(xs) >= 2:
                            # ── Polygone précis (lineTo : pas de lissage artificiel) ──
                            painter.setRenderHint(QPainter.Antialiasing, False)

                            path_top = QPainterPath()
                            path_top.moveTo(xs[0], float(y_center))
                            for x, a in zip(xs, amps):
                                path_top.lineTo(x, y_center - max(1.0, a * max_height))
                            path_top.lineTo(xs[-1], float(y_center))
                            path_top.closeSubpath()

                            path_bot = QPainterPath()
                            path_bot.moveTo(xs[0], float(y_center))
                            for x, a in zip(xs, amps):
                                path_bot.lineTo(x, y_center + max(1.0, a * max_height))
                            path_bot.lineTo(xs[-1], float(y_center))
                            path_bot.closeSubpath()

                            # Gradient haut : sombre centre → cyan → blanc aux peaks
                            grad_top = QLinearGradient(0, y_center, 0, y_center - max_height)
                            grad_top.setColorAt(0.00, QColor(3,   18,  36, 210))
                            grad_top.setColorAt(0.18, QColor(0,   52, 112, 228))
                            grad_top.setColorAt(0.42, QColor(0,  130, 192, 244))
                            grad_top.setColorAt(0.68, QColor(0,  200, 246, 255))
                            grad_top.setColorAt(0.86, QColor(80, 228, 255, 255))
                            grad_top.setColorAt(1.00, QColor(185, 247, 255, 255))

                            # Gradient bas : miroir légèrement plus froid
                            grad_bot = QLinearGradient(0, y_center, 0, y_center + max_height)
                            grad_bot.setColorAt(0.00, QColor(3,   18,  36, 210))
                            grad_bot.setColorAt(0.18, QColor(0,   42, 100, 218))
                            grad_bot.setColorAt(0.42, QColor(0,  102, 175, 234))
                            grad_bot.setColorAt(0.68, QColor(0,  162, 220, 248))
                            grad_bot.setColorAt(0.86, QColor(50, 196, 242, 255))
                            grad_bot.setColorAt(1.00, QColor(135, 228, 255, 255))

                            painter.setPen(Qt.NoPen)
                            painter.setBrush(QBrush(grad_top))
                            painter.drawPath(path_top)
                            painter.setBrush(QBrush(grad_bot))
                            painter.drawPath(path_bot)

                            # Glow ligne centrale (4 passes concentriques)
                            x0, x1 = int(xs[0]), int(xs[-1])
                            painter.setBrush(Qt.NoBrush)
                            for pen_w, alpha in ((14, 10), (8, 26), (4, 60), (1, 180)):
                                painter.setPen(QPen(QColor(0, 218, 255, alpha), pen_w))
                                painter.drawLine(x0, y_center, x1, y_center)

                            # Contours précis haut + bas (antialiasing léger pour le polish)
                            painter.setRenderHint(QPainter.Antialiasing, True)
                            painter.setBrush(Qt.NoBrush)
                            painter.setOpacity(0.55)

                            edge_t = QPainterPath()
                            edge_t.moveTo(xs[0], y_center - max(1.0, amps[0] * max_height))
                            for x, a in zip(xs[1:], amps[1:]):
                                edge_t.lineTo(x, y_center - max(1.0, a * max_height))
                            painter.setPen(QPen(QColor(155, 235, 255), 1.2))
                            painter.drawPath(edge_t)

                            edge_b = QPainterPath()
                            edge_b.moveTo(xs[0], y_center + max(1.0, amps[0] * max_height))
                            for x, a in zip(xs[1:], amps[1:]):
                                edge_b.lineTo(x, y_center + max(1.0, a * max_height))
                            painter.setPen(QPen(QColor(110, 210, 250), 1.0))
                            painter.drawPath(edge_b)

                            painter.setOpacity(1.0)

                except Exception as e:
                    print(f"❌ ERREUR paintEvent Audio: {e}")
                    import traceback
                    traceback.print_exc()

            else:
                # ── Pistes lumiere : barres colorées selon la couleur de piste ──
                max_h = max(4, (self.height() // 2) - 10)
                tc = self.track_color
                n_vis = max(1, visible_end - visible_start)
                SKIP = max(1, n_vis // max(1, self.width() - 145))

                painter.setRenderHint(QPainter.Antialiasing, False)
                painter.setPen(Qt.NoPen)
                for i in range(visible_start, visible_end, SKIP):
                    end_i = min(i + SKIP, len(self.waveform_data))
                    amp = max(self.waveform_data[i:end_i])
                    if amp < 0.04:
                        continue
                    h = max(1, int(amp * max_h))
                    x = int(145 + i * pixels_per_sample)
                    bar_w = max(1, int(pixels_per_sample * SKIP))
                    alpha = int(22 + amp * 52)
                    painter.setBrush(QBrush(QColor(tc.red(), tc.green(), tc.blue(), alpha)))
                    painter.drawRect(x, y_center - h, bar_w, h * 2)
                painter.setRenderHint(QPainter.Antialiasing, True)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)

        # Barre accent coloree (5px, cote gauche, hauteur totale de la piste)
        bar_color = QColor(self.track_color)
        bar_color.setAlpha(220)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(bar_color))
        painter.drawRect(0, 0, 5, self.height())

        # Separateur haut de piste
        painter.setPen(QPen(QColor("#3a3a3a"), 1))
        painter.drawLine(0, 0, self.width(), 0)

        # === FORME D'ONDE (avec cache pixmap) ===
        # La waveform est une couche statique coûteuse : on la rend une fois dans
        # un QPixmap (par zoom/taille), puis on blitte uniquement la zone exposée.
        # Le cache est invalidé automatiquement via la clé (taille, zoom, id data).
        if self.waveform_data:
            # Cache borné à la ZONE EXPOSÉE (viewport), pas à toute la timeline :
            # au zoom, on n'alloue/rend plus qu'un pixmap de la taille visible
            # (~largeur du viewport) au lieu de jusqu'à 30000 px de large par piste.
            er = event.rect()
            ew, eh = er.width(), er.height()
            key = (er.x(), er.y(), ew, eh, round(self.pixels_per_ms, 9),
                   id(self.waveform_data), self.name)
            if 0 < ew <= 8000 and eh > 0:
                if self._wave_cache_key != key or self._wave_cache is None:
                    pm = QPixmap(ew, eh)
                    pm.fill(Qt.transparent)
                    cp = QPainter(pm)
                    cp.translate(-er.x(), -er.y())   # dessiner en coords widget
                    self._render_waveform(cp, er)
                    cp.end()
                    self._wave_cache = pm
                    self._wave_cache_key = key
                painter.drawPixmap(er.topLeft(), self._wave_cache)
            else:
                # Zone hors limites (cas extrême) : rendu direct sans cache
                self._wave_cache = None
                self._wave_cache_key = None
                self._render_waveform(painter, er)

        # Grille temporelle - seulement les lignes visibles, avec pas ADAPTATIF :
        # à fort dézoom (vidéo 1h30 = 5400 s), 1 trait/seconde donnerait des
        # milliers de traits collés et illisibles. On garde >= ~10 px entre deux
        # traits, calé sur des intervalles "propres" (1,5,10,30,60 s…).
        if self.pixels_per_ms > 0:
            px_per_sec = 1000.0 * self.pixels_per_ms
            step = 3600
            for _ns in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600):
                if _ns * px_per_sec >= 10:
                    step = _ns
                    break
            visible_left  = event.rect().left()
            visible_right = event.rect().right()
            sec_start = max(0, int((visible_left  - 145) / px_per_sec))
            sec_start -= sec_start % step
            sec_end   = int((visible_right - 145) / px_per_sec) + 2
            painter.setPen(QPen(QColor("#2a2a2a"), 1, Qt.SolidLine))
            for sec in range(sec_start, sec_end, step):
                x = 145 + int(sec * px_per_sec)
                if 145 <= x <= self.width():
                    painter.drawLine(x, 0, x, self.height())

        # === DESSINER LES CLIPS ===
        painter.setRenderHint(QPainter.Antialiasing)
        _ev_left  = event.rect().left()
        _ev_right = event.rect().right()
        for clip in self.clips:
            x = 145 + int(clip.start_time * self.pixels_per_ms)
            width = int(clip.duration * self.pixels_per_ms)
            # Ignorer les clips entièrement hors de la zone visible
            if x + max(20, width) < _ev_left or x > _ev_right:
                continue
            y = self.clip_top()
            height = self.clip_h()

            clip_rect = QRect(x, y, max(20, width), height)

            if getattr(self, 'is_gobo_track', False):
                # ── Clip de gobo ───────────────────────────────────────
                ACCENT = QColor("#e6c060")
                path = QPainterPath()
                path.addRoundedRect(clip_rect.x(), clip_rect.y(), clip_rect.width(), clip_rect.height(), 5, 5)
                painter.setClipPath(path)
                painter.fillRect(clip_rect, QColor("#171205"))
                grad = QLinearGradient(float(clip_rect.left()), 0, float(clip_rect.right()), 0)
                grad.setColorAt(0.0, QColor(230, 192, 96, 70))
                grad.setColorAt(1.0, QColor(230, 192, 96, 12))
                painter.fillRect(clip_rect, QBrush(grad))
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), 5, clip_rect.height()), ACCENT)
                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(180, 150, 70, 160), 1))
                painter.drawRoundedRect(clip_rect, 5, 5)
                if width > 30 and self.font_px(13):
                    font = painter.font()
                    font.setBold(True)
                    font.setPixelSize(self.font_px(13))
                    painter.setFont(font)
                    painter.setPen(QColor(240, 220, 160, 235))
                    nom = getattr(clip, 'gobo_name', '') or 'Gobo'
                    # La rotation est invisible autrement : sans ce rappel, deux
                    # blocs du même gobo à vitesses différentes sont identiques.
                    rot = getattr(clip, 'gobo_rotation', 0) or 0
                    txt = f"◍  {nom}" + (f"   ↻ {rot}" if rot else "")
                    painter.drawText(clip_rect.adjusted(10, 0, -4, 0),
                                     Qt.AlignVCenter | Qt.AlignLeft, txt)

            elif getattr(clip, 'position_preset_idx', None) is not None or getattr(self, 'is_position_track', False):
                # ── Clip de position lyre ──────────────────────────────
                ACCENT = QColor("#2255ee")
                path = QPainterPath()
                path.addRoundedRect(clip_rect.x(), clip_rect.y(), clip_rect.width(), clip_rect.height(), 5, 5)
                painter.setClipPath(path)
                painter.fillRect(clip_rect, QColor("#070f22"))
                grad = QLinearGradient(float(clip_rect.left()), 0, float(clip_rect.right()), 0)
                grad.setColorAt(0.0, QColor(30, 80, 220, 80))
                grad.setColorAt(1.0, QColor(30, 80, 220, 15))
                painter.fillRect(clip_rect, QBrush(grad))
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), 5, clip_rect.height()), ACCENT)
                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(40, 100, 200, 160), 1))
                painter.drawRoundedRect(clip_rect, 5, 5)
                if width > 30 and self.font_px(13):
                    font = painter.font()
                    font.setBold(True)
                    font.setPixelSize(self.font_px(13))
                    painter.setFont(font)
                    painter.setPen(QColor(160, 200, 255, 230))
                    pos_name = getattr(clip, 'position_preset_name', '') or 'Position'
                    painter.drawText(clip_rect.adjusted(10, 0, -4, 0),
                                     Qt.AlignVCenter | Qt.AlignLeft,
                                     f"↕  {pos_name}")

            elif getattr(self, 'is_effect_track', False):
                # ── Clip d'effet (piste Effet) ─────────────────────────
                ACCENT = QColor("#cc44ff")
                path = QPainterPath()
                path.addRoundedRect(clip_rect.x(), clip_rect.y(), clip_rect.width(), clip_rect.height(), 5, 5)
                painter.setClipPath(path)

                # Fond sombre violet
                painter.fillRect(clip_rect, QColor("#1a0a2e"))
                grad = QLinearGradient(float(clip_rect.left()), 0, float(clip_rect.right()), 0)
                grad.setColorAt(0.0, QColor(180, 60, 255, 70))
                grad.setColorAt(1.0, QColor(180, 60, 255, 15))
                painter.fillRect(clip_rect, QBrush(grad))

                # Barre d'accent gauche
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), 5, clip_rect.height()), ACCENT)

                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(150, 30, 200, 180), 1))
                painter.drawRoundedRect(clip_rect, 5, 5)

                if width > 30 and self.font_px(13):
                    # Retrouver l'emoji depuis BUILTIN_EFFECTS (cache module-level)
                    eff_name = getattr(clip, 'effect_name', '') or ''
                    eff_emoji = '✨'
                    try:
                        for _e in _get_builtin_effects():
                            if _e.get('name') == eff_name:
                                eff_emoji = _e.get('emoji', '✨')
                                break
                    except Exception:
                        pass
                    font = painter.font()
                    font.setBold(True)
                    font.setPixelSize(self.font_px(13))
                    painter.setFont(font)
                    tgt = getattr(clip, 'effect_target_groups', [])
                    grp_str = (" [" + ",".join(tgt) + "]") if tgt else ""
                    spd = getattr(clip, 'effect_speed', 50)
                    spd_str = f"  {spd}%" if spd != 50 else ""
                    painter.setPen(QColor(230, 200, 255, 230))
                    painter.drawText(clip_rect.adjusted(10, 0, -4, 0),
                                     Qt.AlignVCenter | Qt.AlignLeft,
                                     f"{eff_emoji}  {tr_name(eff_name)}{grp_str}{spd_str}" if eff_name else tr("lt3_089"))

            elif getattr(clip, 'memory_ref', None):
                # ── Clip de séquence AKAI ──────────────────────────────
                accent = clip.color   # couleur dominante de la mémoire
                path = QPainterPath()
                path.addRoundedRect(clip_rect.x(), clip_rect.y(), clip_rect.width(), clip_rect.height(), 5, 5)
                painter.setClipPath(path)

                # Fond sombre avec léger dégradé de la couleur accent
                grad = QLinearGradient(float(clip_rect.left()), 0, float(clip_rect.right()), 0)
                a = QColor(accent); a.setAlpha(80)
                b = QColor(accent); b.setAlpha(20)
                grad.setColorAt(0.0, a)
                grad.setColorAt(1.0, b)
                painter.fillRect(clip_rect, QColor("#111111"))
                painter.fillRect(clip_rect, QBrush(grad))

                # Barre colorée à gauche (identifiant visuel)
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), 5, clip_rect.height()), accent)

                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(accent.darker(150), 1))
                painter.drawRoundedRect(clip_rect, 5, 5)

                if width > 30 and self.font_px(13):
                    font = painter.font()
                    font.setBold(True)
                    font.setPixelSize(self.font_px(13))
                    painter.setFont(font)
                    painter.setPen(QColor(255, 255, 255, 220))
                    lbl = getattr(clip, 'memory_label', '') or '⚡'
                    cue_i = getattr(clip, 'cue_index', None)
                    prefix = f"[{cue_i + 1}] " if cue_i is not None else ""
                    painter.drawText(clip_rect.adjusted(8, 0, -4, 0), Qt.AlignVCenter | Qt.AlignLeft, f"⚡ {prefix}{lbl}")
            elif clip.color2:
                # ── Bicolore premium ──────────────────────────────────
                r = 5
                path = QPainterPath()
                path.addRoundedRect(float(clip_rect.x()), float(clip_rect.y()),
                                    float(clip_rect.width()), float(clip_rect.height()), r, r)
                painter.setClipPath(path)

                mid = clip_rect.left() + clip_rect.width() // 2
                # Moitié gauche
                left_r = QRect(clip_rect.left(), clip_rect.top(), clip_rect.width() // 2, clip_rect.height())
                painter.fillRect(left_r, clip.color)
                # Moitié droite
                right_r = QRect(mid, clip_rect.top(), clip_rect.width() - clip_rect.width() // 2, clip_rect.height())
                painter.fillRect(right_r, clip.color2)
                # Ligne séparatrice
                painter.setPen(QPen(QColor(0, 0, 0, 60), 1))
                painter.drawLine(mid, clip_rect.top(), mid, clip_rect.bottom())

                # Gradient brillance commun (haut → bas)
                grad = QLinearGradient(0.0, float(clip_rect.top()), 0.0, float(clip_rect.bottom()))
                grad.setColorAt(0.0,  QColor(255, 255, 255, 65))
                grad.setColorAt(0.45, QColor(255, 255, 255, 0))
                grad.setColorAt(1.0,  QColor(0,   0,   0,  50))
                painter.fillRect(clip_rect, QBrush(grad))

                # Shine coin haut-gauche
                shine_w = min(clip_rect.width() // 2, int(clip_rect.width() * 0.55))
                shine_h = int(clip_rect.height() * 0.5)
                shine = QLinearGradient(float(clip_rect.left()), float(clip_rect.top()),
                                        float(clip_rect.left() + shine_w), float(clip_rect.top() + shine_h))
                shine.setColorAt(0.0, QColor(255, 255, 255, 75))
                shine.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), shine_w, shine_h), QBrush(shine))

                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(0, 0, 0, 80), 1))
                painter.drawRoundedRect(clip_rect, r, r)
            else:
                # ── Couleur simple premium ────────────────────────────
                r = 5
                path = QPainterPath()
                path.addRoundedRect(float(clip_rect.x()), float(clip_rect.y()),
                                    float(clip_rect.width()), float(clip_rect.height()), r, r)
                painter.setClipPath(path)

                # Fond couleur
                painter.fillRect(clip_rect, clip.color)

                # Gradient brillance (haut → bas)
                grad = QLinearGradient(0.0, float(clip_rect.top()), 0.0, float(clip_rect.bottom()))
                grad.setColorAt(0.0,  QColor(255, 255, 255, 65))
                grad.setColorAt(0.45, QColor(255, 255, 255, 0))
                grad.setColorAt(1.0,  QColor(0,   0,   0,  50))
                painter.fillRect(clip_rect, QBrush(grad))

                # Shine coin haut-gauche
                shine_w = int(clip_rect.width() * 0.55)
                shine_h = int(clip_rect.height() * 0.5)
                shine = QLinearGradient(float(clip_rect.left()), float(clip_rect.top()),
                                        float(clip_rect.left() + shine_w), float(clip_rect.top() + shine_h))
                shine.setColorAt(0.0, QColor(255, 255, 255, 75))
                shine.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.fillRect(QRect(clip_rect.left(), clip_rect.top(), shine_w, shine_h), QBrush(shine))

                painter.setClipRect(self.rect())
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(0, 0, 0, 80), 1))
                painter.drawRoundedRect(clip_rect, r, r)

            # Étiquette « intensité % » des blocs couleur. Les pistes qui
            # dessinent DÉJÀ leur propre libellé (aligné à gauche) doivent être
            # exclues, sinon les deux textes se superposent dès que le bloc est
            # trop étroit pour les séparer - c'est ce qui arrivait à la piste
            # Gobo au dézoom. Un gobo n'a de toute façon pas d'intensité.
            if (not getattr(self, 'is_effect_track', False) and
                    not getattr(self, 'is_position_track', False) and
                    not getattr(self, 'is_gobo_track', False) and
                    not getattr(clip, 'memory_ref', None) and width > 40
                    and self.font_px(13)):
                luminance = (clip.color.red() * 0.299 + clip.color.green() * 0.587 + clip.color.blue() * 0.114)
                txt_color = QColor(0, 0, 0, 200) if luminance > 140 else QColor(255, 255, 255, 220)
                painter.setPen(txt_color)

                font = painter.font()
                font.setBold(True)
                font.setPixelSize(self.font_px(13))
                painter.setFont(font)
                text = f"{clip.intensity}%"
                if clip.effect:
                    text += f" • {clip.effect}"
                painter.drawText(clip_rect, Qt.AlignCenter, text)

            # Indicateur mouvement Pan/Tilt (piste Lyres)
            has_move = (clip.move_effect or
                        clip.pan_start != clip.pan_end or
                        clip.tilt_start != clip.tilt_end)
            if has_move and width > 20:
                painter.save()
                painter.setClipRect(clip_rect.adjusted(2, 2, -2, -2))
                if clip.move_effect:
                    # Icône de l'effet
                    icons = {"cercle":"⭕","figure8":"∞","balayage_h":"↔",
                             "balayage_v":"↕","aleatoire":"✦"}
                    icon_txt = icons.get(clip.move_effect, "↺")
                    _px = self.font_px(11)
                    if _px:
                        f2 = painter.font(); f2.setPixelSize(_px); painter.setFont(f2)
                        painter.setPen(QColor(255, 220, 100, 200))
                        painter.drawText(clip_rect.adjusted(3, 0, -3, -2),
                                         Qt.AlignBottom | Qt.AlignLeft, icon_txt)
                else:
                    # Flèche de trajectoire
                    sx = clip_rect.left()  + 4
                    ex = clip_rect.right() - 4
                    h  = clip_rect.height()
                    sy = clip_rect.top() + int((clip.tilt_start / 255.0) * h)
                    ey = clip_rect.top() + int((clip.tilt_end   / 255.0) * h)
                    sy = max(clip_rect.top() + 3, min(clip_rect.bottom() - 3, sy))
                    ey = max(clip_rect.top() + 3, min(clip_rect.bottom() - 3, ey))
                    painter.setPen(QPen(QColor(255, 220, 100, 180), 2))
                    painter.drawLine(sx, sy, ex, ey)
                    # Tête de flèche
                    ang = math.atan2(ey - sy, ex - sx)
                    for da in (0.4, -0.4):
                        ax = int(ex - 7 * math.cos(ang + da))
                        ay = int(ey - 7 * math.sin(ang + da))
                        painter.drawLine(ex, ey, ax, ay)
                painter.restore()

            # Fades - couleur adaptee selon luminance du clip
            fade_in_px = int(clip.fade_in_duration * self.pixels_per_ms) if clip.fade_in_duration > 0 else 0
            fade_out_px = int(clip.fade_out_duration * self.pixels_per_ms) if clip.fade_out_duration > 0 else 0

            clip_lum = clip.color.red() * 0.299 + clip.color.green() * 0.587 + clip.color.blue() * 0.114
            is_bright = clip_lum > 180
            fade_fill = QColor(0, 0, 0, 120) if is_bright else QColor(255, 255, 255, 100)
            fade_line = QColor(0, 0, 0) if is_bright else QColor(255, 255, 255)
            fade_handle = QColor(80, 80, 80) if is_bright else QColor(0, 0, 0)

            # Fondu classique : MÊME design que le fondu enchaîné, et MÊME zone
            # (moitié BASSE du bloc) : boîte arrondie + dégradé sombre→transparent
            # (aperçu de la montée d'intensité) + diagonale d'enveloppe + poignée
            # de bord. Les fondus in/out sont aux extrémités, le fondu enchaîné à
            # la couture → ils ne se chevauchent pas en pratique.
            _fh_top = clip_rect.top() + clip_rect.height() // 2
            _fh_bot = clip_rect.bottom()     # demi-hauteur basse
            _fh_h   = _fh_bot - _fh_top
            if fade_in_px > 3:
                grad = QLinearGradient(float(clip_rect.left()), 0.0,
                                       float(clip_rect.left() + fade_in_px), 0.0)
                grad.setColorAt(0.0, QColor(0, 0, 0, 150))   # début sombre (0 %)
                grad.setColorAt(1.0, QColor(0, 0, 0, 0))     # fin pleine intensité
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(grad))
                painter.drawRoundedRect(clip_rect.left(), _fh_top, fade_in_px, _fh_h, 4, 4)
                painter.setPen(QPen(fade_line, 1.6))
                painter.drawLine(clip_rect.left(), _fh_bot,
                                 clip_rect.left() + fade_in_px, _fh_top)
                painter.setPen(QPen(fade_line, 1))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(clip_rect.left(), _fh_top, fade_in_px, _fh_h, 4, 4)
                painter.setPen(Qt.NoPen)
                painter.setBrush(fade_line)
                painter.drawRect(clip_rect.left() + fade_in_px - 1, _fh_top + 2, 2, _fh_h - 4)

            if fade_out_px > 3:
                grad = QLinearGradient(float(clip_rect.right() - fade_out_px), 0.0,
                                       float(clip_rect.right()), 0.0)
                grad.setColorAt(0.0, QColor(0, 0, 0, 0))     # début pleine intensité
                grad.setColorAt(1.0, QColor(0, 0, 0, 150))   # fin sombre (0 %)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(grad))
                painter.drawRoundedRect(clip_rect.right() - fade_out_px, _fh_top, fade_out_px, _fh_h, 4, 4)
                painter.setPen(QPen(fade_line, 1.6))
                painter.drawLine(clip_rect.right() - fade_out_px, _fh_top,
                                 clip_rect.right(), _fh_bot)
                painter.setPen(QPen(fade_line, 1))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(clip_rect.right() - fade_out_px, _fh_top, fade_out_px, _fh_h, 4, 4)
                painter.setPen(Qt.NoPen)
                painter.setBrush(fade_line)
                painter.drawRect(clip_rect.right() - fade_out_px - 1, _fh_top + 2, 2, _fh_h - 4)

            # Selection
            if clip in self.selected_clips:
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor("#00d4ff"), 3))
                painter.drawRoundedRect(clip_rect, 6, 6)

        # Fantômes d'Alt+glisser : aperçu de la copie à venir, en pointillés,
        # pendant que les blocs d'origine restent visibles à leur place.
        for _g_start, _g_dur, _g_col in self._drag_ghosts:
            gx = 145 + int(_g_start * self.pixels_per_ms)
            gw = max(20, int(_g_dur * self.pixels_per_ms))
            if gx + gw < _ev_left or gx > _ev_right:
                continue
            g_rect = QRect(gx, self.clip_top(), gw, self.clip_h())
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(QColor(_g_col.red(), _g_col.green(), _g_col.blue(), 70)))
            painter.drawRoundedRect(g_rect, 6, 6)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor("#ffffff"), 2, Qt.DashLine))
            painter.drawRoundedRect(g_rect, 6, 6)

        # Marqueurs de fondu enchaîné (2e passe : PAR-DESSUS les 2 blocs) -
        # centrés sur la jointure, façon transition Premiere.
        self._paint_xfade_markers(painter)

        # Curseur de lecture
        if hasattr(self.parent_editor, 'playback_position'):
            cursor_x = 145 + int(self.parent_editor.playback_position * self.pixels_per_ms)
            if 145 <= cursor_x < self.width():
                painter.setPen(QPen(QColor("#ff0000"), 3))
                painter.drawLine(cursor_x, 0, cursor_x, self.height())

        # Ligne de magnétisme
        if self._snap_active and 145 <= self._snap_x < self.width():
            pen = QPen(QColor("#ffdd00"), 1, Qt.DashLine)
            painter.setPen(pen)
            painter.drawLine(self._snap_x, 0, self._snap_x, self.height())

        # Surlignage drop zone (drag depuis bibliothèque)
        if self._drag_active:
            painter.fillRect(self.rect(), QColor(0, 220, 80, 28))
            painter.setPen(QPen(QColor(0, 220, 80, 200), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(1, 1, self.width() - 2, self.height() - 2)

        # En-tête gelé - peint EN DERNIER pour couvrir tous les clips
        self._paint_header(painter, self._scroll_offset())

        # Surlignage cible cross-track drag
        if self._cross_target_active:
            painter.fillRect(self.rect(), QColor(255, 165, 0, 22))
            painter.setPen(QPen(QColor(255, 165, 0, 210), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(1, 1, self.width() - 2, self.height() - 2)

        painter.end()

    def get_clips_data(self):
        """Retourne les donnees des clips pour sauvegarde"""
        return [
            {
                'start': clip.start_time,
                'duration': clip.duration,
                'color': clip.color.name(),
                'color2': clip.color2.name() if clip.color2 else None,
                'intensity': clip.intensity,
                'fade_in': clip.fade_in_duration,
                'fade_out': clip.fade_out_duration,
                'effect': clip.effect,
                'effect_speed': clip.effect_speed,
                'track': self.name
            }
            for clip in self.clips
        ]


# Ce contenu sera appendé à light_timeline.py

class MovementEditorDialog(QDialog):
    """Éditeur de mouvement Pan/Tilt pour un clip de la piste Lyres."""

    _DIALOG_STYLE = """
        QDialog, QWidget { background: #1a1a1a; color: #cccccc; }
        QLabel { color: #cccccc; border: none; background: transparent; }
        QTabWidget::pane { border: 1px solid #333; background: #111; }
        QTabBar::tab { background: #222; color: #888; padding: 6px 14px;
                       border: 1px solid #333; border-bottom: none; border-radius: 4px 4px 0 0; }
        QTabBar::tab:selected { background: #1a1a1a; color: #00d4ff; }
        QPushButton { background: #2a2a2a; color: #ccc; border: 1px solid #444;
                      border-radius: 4px; padding: 6px 16px; }
        QPushButton:hover { background: #333; color: white; }
        QPushButton:checked { background: #005577; color: #00d4ff; border-color: #00d4ff; }
        QSlider::groove:horizontal { background: #333; height: 6px; border-radius: 3px; }
        QSlider::handle:horizontal { background: #00d4ff; width: 14px; height: 14px;
                                      margin: -4px 0; border-radius: 7px; }
        QSlider::sub-page:horizontal { background: #005577; border-radius: 3px; }
        QSpinBox { background: #222; color: #ccc; border: 1px solid #444;
                   border-radius: 4px; padding: 3px; min-width: 55px; }
    """

    _EFFECTS = [
        ("⭕", "cercle",     tr("lt3_092")),
        ("∞",  "figure8",   tr("lt3_095")),
        ("↔",  "balayage_h",tr("lt3_098")),
        ("↕",  "balayage_v",tr("lt3_101")),
        ("✦",  "aleatoire", tr("lt3_104")),
    ]

    def __init__(self, clip, parent=None):
        super().__init__(parent)
        self.clip = clip
        self.setWindowTitle(tr("lt_dlg_movement_title"))
        self.setFixedSize(480, 400)
        self.setStyleSheet(self._DIALOG_STYLE)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        tabs = QTabWidget()
        root.addWidget(tabs)

        # ── Onglet Trajectoire ──────────────────────────────────────────
        traj_tab = QWidget()
        traj_tab.setAttribute(Qt.WA_StyledBackground, True)
        tl = QVBoxLayout(traj_tab)
        tl.setContentsMargins(12, 12, 12, 12)
        tl.setSpacing(10)

        grid = QGridLayout()
        grid.setSpacing(10)

        def _pad(pan, tilt):
            """Mini PanTiltPad 160×130."""
            from plan_de_feu import PanTiltPad
            return PanTiltPad(pan=pan, tilt=tilt)

        # Départ
        grid.addWidget(QLabel(tr("lt_move_start_pos")), 0, 0, Qt.AlignCenter)
        self._pad_start = _pad(self.clip.pan_start, self.clip.tilt_start)
        grid.addWidget(self._pad_start, 1, 0, Qt.AlignCenter)

        arrow = QLabel("→")
        arrow.setStyleSheet("color:#00d4ff; font-size:24px;")
        arrow.setAlignment(Qt.AlignCenter)
        grid.addWidget(arrow, 1, 1)

        # Arrivée
        grid.addWidget(QLabel(tr("lt_move_end_pos")), 0, 2, Qt.AlignCenter)
        self._pad_end = _pad(self.clip.pan_end, self.clip.tilt_end)
        grid.addWidget(self._pad_end, 1, 2, Qt.AlignCenter)

        tl.addLayout(grid)

        # Bouton "Même position"
        same_btn = QPushButton(tr("lt_move_same_pos"))
        same_btn.clicked.connect(self._same_position)
        tl.addWidget(same_btn)

        tabs.addTab(traj_tab, tr("lt_tab_trajectory"))

        # ── Onglet Effet auto ────────────────────────────────────────────
        eff_tab = QWidget()
        eff_tab.setAttribute(Qt.WA_StyledBackground, True)
        el = QVBoxLayout(eff_tab)
        el.setContentsMargins(12, 12, 12, 12)
        el.setSpacing(12)

        # Boutons effets
        eff_row = QHBoxLayout()
        eff_row.setSpacing(6)
        self._eff_btns = {}
        none_btn = QPushButton(tr("lt_move_none"))
        none_btn.setCheckable(True)
        none_btn.setChecked(self.clip.move_effect is None)
        none_btn.clicked.connect(lambda: self._select_effect(None))
        eff_row.addWidget(none_btn)
        self._eff_btns[None] = none_btn

        for icon, key, label in self._EFFECTS:
            btn = QPushButton(f"{icon} {label}")
            btn.setCheckable(True)
            btn.setChecked(self.clip.move_effect == key)
            btn.clicked.connect(lambda _, k=key: self._select_effect(k))
            eff_row.addWidget(btn)
            self._eff_btns[key] = btn
        el.addLayout(eff_row)

        # Vitesse
        spd_row = QHBoxLayout()
        spd_lbl = QLabel(tr("lt_move_speed"))
        spd_lbl.setFixedWidth(55)
        self._spd_slider = QSlider(Qt.Horizontal)
        self._spd_slider.setRange(1, 30)
        self._spd_slider.setValue(int(self.clip.move_speed * 10))
        self._spd_val = QLabel(f"{self.clip.move_speed:.1f} Hz")
        self._spd_val.setFixedWidth(44)
        self._spd_slider.valueChanged.connect(
            lambda v: self._spd_val.setText(f"{v/10:.1f} Hz"))
        spd_row.addWidget(spd_lbl)
        spd_row.addWidget(self._spd_slider)
        spd_row.addWidget(self._spd_val)
        el.addLayout(spd_row)

        # Amplitude
        amp_row = QHBoxLayout()
        amp_lbl = QLabel(tr("lt_move_amplitude"))
        amp_lbl.setFixedWidth(55)
        self._amp_slider = QSlider(Qt.Horizontal)
        self._amp_slider.setRange(5, 120)
        self._amp_slider.setValue(self.clip.move_amplitude)
        self._amp_val = QLabel(str(self.clip.move_amplitude))
        self._amp_val.setFixedWidth(44)
        self._amp_slider.valueChanged.connect(
            lambda v: self._amp_val.setText(str(v)))
        amp_row.addWidget(amp_lbl)
        amp_row.addWidget(self._amp_slider)
        amp_row.addWidget(self._amp_val)
        el.addLayout(amp_row)

        # Centre de l'effet
        ctr_row = QHBoxLayout()
        ctr_row.setSpacing(16)
        ctr_row.addWidget(QLabel(tr("lt_move_center_pan")))
        self._ctr_pan = QSpinBox()
        self._ctr_pan.setRange(0, 255)
        self._ctr_pan.setValue(self.clip.pan_start)
        ctr_row.addWidget(self._ctr_pan)
        ctr_row.addWidget(QLabel(tr("lt_move_center_tilt")))
        self._ctr_tilt = QSpinBox()
        self._ctr_tilt.setRange(0, 255)
        self._ctr_tilt.setValue(self.clip.tilt_start)
        ctr_row.addWidget(self._ctr_tilt)
        ctr_row.addStretch()
        el.addLayout(ctr_row)
        el.addStretch()

        tabs.addTab(eff_tab, tr("lt_tab_auto_effect"))

        # Sélectionner l'onglet actif
        tabs.setCurrentIndex(1 if self.clip.move_effect else 0)

        # ── Boutons OK/Annuler ──────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel = QPushButton(tr("btn_cancel"))
        cancel.clicked.connect(self.reject)
        ok = QPushButton(tr("lt_btn_apply"))
        ok.setStyleSheet("QPushButton{background:#005577;color:#00d4ff;border:1px solid #00d4ff;border-radius:4px;padding:6px 20px;font-weight:bold;} QPushButton:hover{background:#006688;}")
        ok.clicked.connect(self._apply)
        btn_row.addWidget(cancel)
        btn_row.addWidget(ok)
        root.addLayout(btn_row)

    def _select_effect(self, key):
        for k, b in self._eff_btns.items():
            b.setChecked(k == key)

    def _same_position(self):
        pan = self._pad_start._pan
        tilt = self._pad_start._tilt
        self._pad_end.set_values(pan, tilt)

    def _current_effect(self):
        for k, b in self._eff_btns.items():
            if b.isChecked():
                return k
        return None

    def _apply(self):
        self.clip.pan_start    = self._pad_start._pan
        self.clip.tilt_start   = self._pad_start._tilt
        self.clip.pan_end      = self._pad_end._pan
        self.clip.tilt_end     = self._pad_end._tilt
        self.clip.move_effect  = self._current_effect()
        self.clip.move_speed   = self._spd_slider.value() / 10.0
        self.clip.move_amplitude = self._amp_slider.value()
        # Centre de l'effet = pad_start quand effet auto
        if self.clip.move_effect:
            self.clip.pan_start  = self._ctr_pan.value()
            self.clip.tilt_start = self._ctr_tilt.value()
        self.accept()
