"""
Plan de Feu - Visualisation des projecteurs (canvas 2D libre)
"""
import math
import json
import os
import copy
import time as _time
from collections import Counter
from i18n import tr, tr_name
from core import (PRISM_ON_DMX, projector_selection_keys, ComboSansMolette, cw_slot_for_color,
                  rest_pantilt, mount_is_hung, pantilt_offset,
                  fixture_motor_only,
                  CW_DEFAULT_SLOTS, cw_slot_at as _cw_slot_at,
                  color_wheel_display_color, white_display_color, fixture_projects_gobo,
                  GOBO_SLOT_NAMES, GOBO_SLOT_ICONS, GOBO_SLOT_COUNT,
                  gobo_slot_index, gobo_slot_dmx, gobo_display_slot,
                  effect_channel_value,
                  emitted_brightness,
                  FX_MACHINE_TYPES, fixture_is_fx_machine, fixture_is_pyro,
                  strobe_speed_from_dmx, displayed_strobe_speed,
                  laser_pattern_count, laser_pattern_index, laser_pattern_dmx,
                  short_channel_label)
from artnet_dmx import PRESET_TYPES
from PySide6.QtWidgets import (
    QFrame, QWidget, QVBoxLayout, QGridLayout, QHBoxLayout,
    QLabel, QMenu, QWidgetAction, QPushButton, QSlider,
    QDialog, QTabWidget, QListWidget, QListWidgetItem, QSplitter,
    QFormLayout, QLineEdit, QComboBox, QSpinBox, QDialogButtonBox,
    QMessageBox, QSizePolicy, QApplication, QStackedWidget, QScrollArea
)
from PySide6.QtCore import Qt, QTimer, QPoint, QPointF, QRect, QSize, Signal, QRectF, QObject, QEvent
from PySide6.QtGui import (
    QColor, QFont, QImage, QPainter, QPen, QBrush, QPainterPath, QPolygon,
    QLinearGradient, QRadialGradient, QCursor, QMouseEvent, QPolygonF,
)


import math as _math_eff
import pixel_map as _pixel_map
import pixel_map_panel as _pixel_map_panel

# ─────────────────────────────────────────────────────────────────────────────
# Motifs de gobo de la tache au sol
# ─────────────────────────────────────────────────────────────────────────────
def _draw_gobo_pattern(painter, slot, ox, oy, iw, ih, col, rot_deg=0.0):
    """Dessine le motif du slot `slot` dans la tache au sol d'une lyre.

    ⚠️ CES SEIZE MOTIFS SONT DESSINES DEUX FOIS. Ici au QPainter, et au canvas
    dans `_createGoboTexture` (`plan_3d_web.html`). L'ordre vient de
    `core.GOBO_SLOT_NAMES` et fait foi : les deux listes avaient DIVERGE, et le
    meme show ne se lisait pas pareil selon le plan ouvert. Toucher a l'un
    oblige a toucher a l'autre.

    Sorti de `_draw_fixture` en meme temps que le passage de 8 a 16 motifs :
    cent lignes de trace de plus au milieu du dessin d'une lyre rendaient la
    methode illisible, et la fonction se rend maintenant au banc d'essai sans
    instancier tout le plan.

    ⚠️ La tache est vue de DESSUS, donc tres aplatie (`ih` vaut environ `iw/3`).
    Tout se trace en coordonnees normalisees -1..1 via `_pt()`, mises a
    l'echelle par `iw` en x et `ih` en y : un motif dessine rond sortirait de
    l'ellipse. C'est aussi pourquoi les epaisseurs de trait se calculent sur
    `iw` - a quinze pixels de large, un trait de plus d'`iw//5` boucherait tout.

    `ox`/`oy` sont le centre de la tache dans le repere DEJA translate et pivote
    par l'appelant (l'axe y descend le long du faisceau).

    `rot_deg` : rotation du gobo (canal `Gobo1Rot`), appliquee dans le disque
    normalise puis re-etiree a l'ellipse - le motif tourne « a plat » au sol
    comme en 3D, au lieu de pivoter l'ellipse elle-meme.
    """
    if slot <= 0:
        return

    def _pt(ux, uy):
        """Point du motif en coordonnees normalisees (-1..1)."""
        return QPoint(int(ox + ux * iw), int(oy + uy * ih))

    def _set_pen(frac=1.0, cap=Qt.RoundCap):
        pen = QPen(col, max(1, int(iw * frac / 6.0)))
        pen.setCapStyle(cap)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

    def _fill_blobs(table):
        """Pastilles pleines : (x, y, rayon) en coordonnees normalisees."""
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(col))
        for ux, uy, ur in table:
            painter.drawEllipse(_pt(ux, uy),
                                max(1, int(ur * iw)), max(1, int(ur * ih)))

    center = QPoint(int(ox), int(oy))

    # Ombre portée par les parties PLEINES du gobo (Anneau, Feuillage,
    # Breakup...) : la 3D perce du noir dans un disque éclairé, le 2D fait pareil
    # en assombrissant la tache déjà peinte.
    shadow = QColor(0, 0, 0, 200)

    def _fill_norm(path, color):
        """Remplit `path`, tracé en coordonnées normalisées -1..1 (comme le
        canvas 3D, rayon 1), étiré à l'ellipse de la tache."""
        painter.save()
        painter.translate(float(ox), float(oy))
        painter.scale(float(iw), float(ih))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(color))
        painter.drawPath(path)
        painter.restore()

    def _disc(r, cx=0.0, cy=0.0):
        p = QPainterPath()
        p.addEllipse(QPointF(cx, cy), r, r)
        return p

    # ⚠️ Decoupe a l'ellipse d'impact - l'equivalent du `destination-in` qui
    # termine `_createGoboTexture` en 3D. Sans elle, la barre, l'etoile, le
    # vitrail et les triangles (traces jusqu'au rayon 1,0) debordaient de la
    # tache et bavaient sur le plateau : un gobo eclaire l'interieur du
    # faisceau, jamais au-dela.
    _clip = QPainterPath()
    _clip.addEllipse(QPointF(ox, oy), float(iw), float(ih))
    painter.save()
    painter.setClipPath(_clip, Qt.IntersectClip)
    if rot_deg and iw > 0 and ih > 0:
        painter.translate(float(ox), float(oy))
        painter.scale(float(iw), float(ih))
        painter.rotate(rot_deg)
        painter.scale(1.0 / iw, 1.0 / ih)
        painter.translate(-float(ox), -float(oy))
    _set_pen()

    if slot == 1:        # Barre - une seule fente en travers du faisceau
        # Le trait EST le motif : son epaisseur vaut 40 % de la hauteur de la
        # tache, comme la fente du gobo 3D.
        bar = QPen(col, max(2, int(ih * 0.8)))
        bar.setCapStyle(Qt.FlatCap)
        painter.setPen(bar)
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(_pt(-0.92, 0.0), _pt(0.92, 0.0))

    elif slot == 2:      # Anneau - comme la 3D : couronne pleine 0,52 → 1
        _fill_norm(_disc(1.0), col)
        _fill_norm(_disc(0.52), shadow)

    elif slot == 3:      # Logo MyStrow
        # Anneau coupe en deux par l'encoche verticale, plus la hampe. Les
        # angles viennent du releve sur `logo.png` : l'encoche occupe une
        # quinzaine de degres de part et d'autre de la verticale, sur un anneau
        # de rayon moyen 0,80.
        _set_pen(1.2)
        rect = QRect(int(ox - iw * 0.80), int(oy - ih * 0.80),
                     int(iw * 1.60), int(ih * 1.60))
        painter.drawArc(rect, -76 * 16, 152 * 16)    # moitie droite
        painter.drawArc(rect, 104 * 16, 152 * 16)    # moitie gauche
        painter.drawLine(_pt(0.0, -0.55), _pt(0.0, 0.02))

    elif slot == 4:      # Etoile 4 branches - pleine, pointes en diagonale
        star = QPolygonF()
        for i in range(8):
            a = (i / 8.0) * 2 * math.pi - math.pi / 4
            rr = 1.0 if i % 2 == 0 else 0.32
            star.append(QPointF(math.cos(a) * rr, math.sin(a) * rr))
        path = QPainterPath()
        path.addPolygon(star)
        path.closeSubpath()
        _fill_norm(path, col)

    elif slot == 5:      # Nuee de points
        # En flottants : arrondis au pixel, 37 points de 2 px font une bouillie.
        path = QPainterPath()
        for ux, uy, ur in _GOBO_POINTS:
            path.addPath(_disc(ur, ux, uy))
        _fill_norm(path, col)

    elif slot == 6:      # Trois cercles - disques pleins, comme la 3D
        path = QPainterPath()
        for i in range(3):
            a = (i / 3.0) * 2 * math.pi - math.pi / 2
            path.addPath(_disc(0.28, math.cos(a) * 0.52, math.sin(a) * 0.52))
        _fill_norm(path, col)

    elif slot == 7:      # Feuillage
        # Même polarité que la 3D : disque éclairé PERCÉ d'ombres de feuilles
        # (mêmes ellipses que `_createGoboTexture`).
        _fill_norm(_disc(1.0), col)
        for ux, uy, rx, ry, rot in _GOBO_LEAVES:
            painter.save()
            painter.translate(float(ox), float(oy))
            painter.scale(float(iw), float(ih))
            painter.translate(ux, uy)
            painter.rotate(math.degrees(rot))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(shadow))
            painter.drawEllipse(QPointF(0.0, 0.0), rx, ry)
            painter.restore()

    elif slot == 8:      # Trois palmes (helice) - trois pétales pleins
        for i in range(3):
            painter.save()
            painter.translate(float(ox), float(oy))
            painter.scale(float(iw), float(ih))
            painter.rotate(i * 120.0)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(col))
            painter.drawEllipse(QPointF(0.0, -0.45), 0.28, 0.40)
            painter.restore()

    elif slot == 9:      # Vitrail
        # Moins de facettes qu'en 3D (4/6/8 au lieu de 5/8/11) et un trait plus
        # fin : la tache du plan fait une cinquantaine de pixels de large, et la
        # decoupe complete s'y refermait en boule herissee.
        _set_pen(0.6)
        for rr in (0.40, 0.75):
            painter.drawEllipse(center,
                                max(1, int(iw * rr)), max(1, int(ih * rr)))
        for r0, r1, n, off in ((0.0, 0.40, 4, 0.0),
                               (0.40, 0.75, 6, 0.3),
                               (0.75, 1.0, 8, 0.55)):
            for i in range(n):
                a = ((i + off) / n) * 2 * math.pi
                painter.drawLine(_pt(math.cos(a) * r0, math.sin(a) * r0),
                                 _pt(math.cos(a) * r1, math.sin(a) * r1))

    elif slot == 10:     # Breakup - disque percé de six secteurs sombres
        _fill_norm(_disc(1.0), col)
        cuts = QPainterPath()
        for st in (0.05, 0.22, 0.40, 0.58, 0.75, 0.90):
            # Canvas : angle compté en sens horaire (y vers le bas) ; Qt compte
            # en sens trigonométrique, d'où le signe moins.
            cuts.moveTo(0.0, 0.0)
            cuts.arcTo(QRectF(-1.0, -1.0, 2.0, 2.0), -st * 360.0, -0.06 * 360.0)
            cuts.closeSubpath()
        _fill_norm(cuts, shadow)

    elif slot == 11:     # Spirale
        path = QPainterPath()
        tmax = 2.4 * 2 * math.pi
        for i in range(61):
            t  = (i / 60.0) * tmax
            rr = 0.10 + 0.82 * (t / tmax)
            p  = _pt(math.cos(t) * rr, math.sin(t) * rr)
            if i == 0:
                path.moveTo(p)
            else:
                path.lineTo(p)
        painter.drawPath(path)

    elif slot == 12:     # Six rayons
        for i in range(6):
            rad = math.radians(i * 60)
            painter.drawLine(center, _pt(math.cos(rad), math.sin(rad)))

    elif slot == 13:     # Triangles
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(col))
        for i in range(3):
            base = i * 2 * math.pi / 3.0

            def _rot(ux, uy, b=base):
                return _pt(ux * math.cos(b) - uy * math.sin(b),
                           ux * math.sin(b) + uy * math.cos(b))

            painter.drawPolygon(QPolygon([_rot(0.0, -1.0),
                                          _rot(0.38, -0.34),
                                          _rot(-0.38, -0.34)]))

    elif slot == 14:     # Bull's-eye - couronne 0,68 → 1 + point central 0,30
        _fill_norm(_disc(1.0), col)
        _fill_norm(_disc(0.68), shadow)
        _fill_norm(_disc(0.30), col)

    elif slot == 15:     # Nuages
        _fill_blobs(_GOBO_CLOUDS)

    painter.restore()


# Nuée de points : (x, y, rayon). Même formule que le slot 5 de
# `_createGoboTexture` (plan_3d_web.html) - toucher à l'une oblige à l'autre.
def _gobo_points():
    pts = []
    for k in range(37):
        a, d = k * 2.399963, 0.90 * math.sqrt((k + 0.5) / 37)
        pts.append((math.cos(a) * d, math.sin(a) * d, 0.060 + 0.032 * ((k * 7) % 5) / 4))
    return tuple(pts)


_GOBO_POINTS = _gobo_points()

# Feuilles (ombres) : (x, y, demi-axe x, demi-axe y, rotation en radians) -
# mêmes valeurs que le `case 7` de `_createGoboTexture`.
_GOBO_LEAVES = (
    (-0.35, -0.46, 0.34, 0.15, 0.6), (0.41, -0.36, 0.30, 0.14, -0.5),
    (0.09, 0.04, 0.38, 0.15, 0.2), (-0.51, 0.26, 0.26, 0.12, -0.8),
    (0.45, 0.41, 0.32, 0.14, 0.9), (-0.09, 0.63, 0.28, 0.12, -0.3),
    (0.63, 0.01, 0.20, 0.09, 1.2), (-0.69, -0.13, 0.18, 0.08, 0.3),
)

_GOBO_CLOUDS = (
    (-0.44, -0.34, 0.30), (-0.16, -0.46, 0.24), (-0.62, -0.16, 0.20),
    (0.42, -0.40, 0.26), (0.66, -0.18, 0.19), (0.20, -0.30, 0.17),
    (-0.06, 0.32, 0.32), (0.32, 0.46, 0.25), (-0.40, 0.48, 0.22),
    (0.62, 0.30, 0.16),
)


# ─────────────────────────────────────────────────────────────────────────────
# EFFETS AUTOMATIQUES MOVING HEAD
# ─────────────────────────────────────────────────────────────────────────────

def _bar_angle_2d(proj) -> float:
    """Angle (degrés) d'une barre LED SIMPLE sur le plan 2D = son RY de la 3D
    (`body_rotation`). Les barres à pixels ont leur propre rotation
    (`_rotate_matrix`, positions des pixels) : 0 ici.

    Sens : le plan 2D voit la scène d'en haut, X et Z tous deux inversés par
    rapport à la 3D (`plan_3d_webwindow._pos3d_from_canvas`). Un RY de +θ
    (x' = x·cos θ + z·sin θ) fait donc tourner la barre de θ dans le sens
    INVERSE des aiguilles d'une montre à l'écran → `painter.rotate(-θ)`.
    """
    if getattr(proj, 'matrix_id', None) is not None:
        return 0.0
    try:
        return float(getattr(proj, 'body_rotation', 0.0) or 0.0) % 360.0
    except (TypeError, ValueError):
        return 0.0


def rotate_simple_bars(projs, step):
    """Pivote de `step` degrés les barres LED SIMPLES de `projs` (RY =
    body_rotation, partagé avec la 3D). Les barres à pixels sont ignorées :
    elles ont `_rotate_matrix`."""
    for p in projs:
        if (getattr(p, 'fixture_type', '') == 'Barre LED'
                and getattr(p, 'matrix_id', None) is None):
            p.body_rotation = (float(getattr(p, 'body_rotation', 0.0) or 0.0) + step) % 360.0


def _bar_local(dx, dy, angle_deg):
    """Vecteur écran (dx, dy) ramené dans le repère d'une barre dessinée avec
    `painter.rotate(-angle_deg)` (inverse de cette rotation)."""
    if not angle_deg:
        return dx, dy
    a = math.radians(angle_deg)
    c, s = math.cos(a), math.sin(a)
    return dx * c - dy * s, dx * s + dy * c


class _EffectState:
    """État d'un effet automatique Pan/Tilt sur une fixture."""

    DT = 0.1  # secondes (timer 100 ms)

    def __init__(self, effect, speed, amplitude, center_pan, center_tilt):
        self.effect       = effect        # "cercle","figure8","balayage_h","balayage_v","aleatoire"
        self.speed        = speed         # Hz (0.1 – 3.0)
        self.base_speed   = speed         # vitesse "naturelle" - sert de référence au slider VITESSE
        self.amplitude    = amplitude     # 0-120
        self.base_amplitude = amplitude   # amplitude "naturelle" - référence du slider AMPLITUDE
        self.center_pan   = center_pan
        self.center_tilt  = center_tilt
        self.phase        = 0.0           # radians
        self.phase_offset = 0.0           # déphasage par fixture (slider DÉPHASAGE)
        # Pour l'effet aléatoire
        self._r_pan   = float(center_pan)
        self._r_tilt  = float(center_tilt)
        self._r_tpan  = float(center_pan)
        self._r_ttilt = float(center_tilt)
        self._r_steps = 1
        self._r_step  = 0

    def tick(self, dt=DT):
        """Avance la phase de `dt` secondes RÉELLES et retourne (pan, tilt)
        clampé 0-65535. Un DT fixe faisait varier la vitesse avec la cadence du
        timer (100 ms, 40 ms dès qu'un strobe tourne, plus la gigue de Qt)."""
        import random
        self.phase += 2 * _math_eff.pi * self.speed * dt
        a = self.amplitude
        ph = self.phase + self.phase_offset   # déphasage par fixture

        if self.effect == "cercle":
            pan  = self.center_pan  + a * _math_eff.sin(ph)
            tilt = self.center_tilt + a * _math_eff.cos(ph)

        elif self.effect == "figure8":
            pan  = self.center_pan  + a * _math_eff.sin(ph)
            tilt = self.center_tilt + (a / 2) * _math_eff.sin(2 * ph)

        elif self.effect == "balayage_h":
            pan  = self.center_pan  + a * _math_eff.sin(ph)
            tilt = self.center_tilt

        elif self.effect == "balayage_v":
            pan  = self.center_pan
            tilt = self.center_tilt + a * _math_eff.sin(ph)

        elif self.effect == "aleatoire":
            if self._r_step >= self._r_steps:
                self._r_tpan   = self.center_pan  + random.uniform(-a, a)
                self._r_ttilt  = self.center_tilt + random.uniform(-a, a)
                self._r_steps  = max(1, int(random.uniform(0.3, 1.5) / (self.speed * max(dt, 1e-3))))
                self._r_step   = 0
            t = self._r_step / self._r_steps
            self._r_pan  += (self._r_tpan  - self._r_pan)  * 0.15
            self._r_tilt += (self._r_ttilt - self._r_tilt) * 0.15
            self._r_step += 1
            pan, tilt = self._r_pan, self._r_tilt

        else:
            pan, tilt = self.center_pan, self.center_tilt

        return int(max(0, min(65535, pan))), int(max(0, min(65535, tilt)))


_PRESETS_FILE = os.path.expanduser("~/.mystrow_moving_presets.json")

# Roue de couleurs générique et lecture du slot actif : définies dans `core`,
# point unique partagé avec la 3D (cf. `core.color_wheel_display_color`). Les
# noms restent exposés ici, le reste du module les utilise sous cette forme.
# Position 0 = « Open » : une roue est toujours sur un slot, elle ne peut pas
# être noire. Sans ce repli, la lyre s'affichait éteinte sur le plan 2D tant
# qu'aucune couleur n'avait été posée à la main.
_CW_DEFAULT_SLOTS = CW_DEFAULT_SLOTS
cw_slot_at = _cw_slot_at


_DEFAULT_PRESETS = [
    {"name": "Centre",  "pan": 32768, "tilt": 32768},
    {"name": "Face",    "pan": 32768, "tilt": 46080},
    {"name": "Sol",     "pan": 32768, "tilt": 58880},
    {"name": "Plafond", "pan": 32768, "tilt":  7680},
    {"name": "Gauche",  "pan": 15360, "tilt": 32768},
    {"name": "Droite",  "pan": 49920, "tilt": 32768},
]


class _InlineNameEdit(QLineEdit):
    """Champ de renommage inline posé dans un QMenu.

    QLineEdit émet returnPressed puis **laisse remonter** l'événement Return :
    c'est ce qui permet à Entrée de valider un QDialog. Ici le parent est un
    QMenu, qui interprète Return comme « activer l'action courante » et se
    ferme - le renommage était donc impossible à valider sans perdre le menu.
    On consomme Return/Échap pour qu'ils n'atteignent jamais le menu.
    """

    def __init__(self, text, parent, on_commit, on_cancel):
        super().__init__(text, parent)
        self._on_commit = on_commit
        self._on_cancel = on_cancel

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._on_commit()
            event.accept()
            return
        if event.key() == Qt.Key_Escape:
            self._on_cancel()
            event.accept()
            return
        super().keyPressEvent(event)


def _grab_move(projs):
    """Marque un pan/tilt comme pris en main depuis le plan 2D.

    Sans ça, les mémoires réécrivent la position : au prochain mouvement de
    fader (_recompute_memory_mix) ou au prochain changement de cue - y compris
    automatique (_apply_memory_to_projectors) - la lyre repart toute seule.
    Libéré par CLEAR.
    """
    for p in projs:
        p._manual_move = True


def _load_presets():
    try:
        with open(_PRESETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list) or not data:
            return [dict(p) for p in _DEFAULT_PRESETS]
        # Migration 8-bit → 16-bit : si toutes les valeurs pan/tilt sont ≤ 255
        # c'est un fichier de l'ancienne version (0-255) ; on reporte sur 0-65535.
        all_8bit = all(
            p.get("pan", 32768) <= 255 and p.get("tilt", 32768) <= 255
            for p in data
        )
        if all_8bit:
            for p in data:
                p["pan"]  = int(p.get("pan",  128) * 257)
                p["tilt"] = int(p.get("tilt", 128) * 257)
                for v in p.get("per_proj", {}).values():
                    v["pan"]  = int(v.get("pan",  128) * 257)
                    v["tilt"] = int(v.get("tilt", 128) * 257)
            _save_presets(data)   # réécrire le fichier migré
        return data
    except Exception:
        return [dict(p) for p in _DEFAULT_PRESETS]


def _save_presets(presets):
    try:
        with open(_PRESETS_FILE, "w", encoding="utf-8") as f:
            json.dump(presets, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


class PresetBar(QWidget):
    """Colonne presets Pan/Tilt - scrollable, style sombre."""

    preset_selected = Signal(object)   # preset dict

    _BTN_H   = 26
    _WIDTH   = 152
    _MAX_VIS = 7   # presets visibles avant scroll

    _BTN_STYLE = (
        "QPushButton{"
        "background:#181818;border:none;border-left:3px solid #00d4ff;"
        "color:#e8e8e8;font-size:11px;padding:2px 8px;text-align:left;}"
        "QPushButton:hover{background:#222;color:#fff;}"
        "QPushButton:pressed{background:#0d1f2a;color:#00d4ff;}"
    )

    def __init__(self, get_current_pan_tilt, get_targets=None, get_all_lyres=None, parent=None):
        super().__init__(parent)
        self._get_current   = get_current_pan_tilt
        self._get_targets   = get_targets    # () -> [(proj, group, local_idx)] sélectionnés
        self._get_all_lyres = get_all_lyres  # () -> [(proj, group, local_idx)] toutes les lyres
        self._presets = _load_presets()
        self.setFixedWidth(self._WIDTH)
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 4)
        root.setSpacing(3)

        # ── En-tête ──────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        hdr.setContentsMargins(8, 0, 6, 0)
        lbl = QLabel(tr("pdf_presets_label"))
        lbl.setStyleSheet(
            "color:#555;font-size:8px;font-weight:bold;letter-spacing:1px;"
        )
        hdr.addWidget(lbl)
        hdr.addStretch()
        add_btn = QPushButton("+")
        add_btn.setFixedSize(20, 20)
        add_btn.setToolTip(tr("pdf_tooltip_save_preset"))
        add_btn.setStyleSheet(
            "QPushButton{background:#0d2a0d;color:#4CAF50;border:1px solid #2a5a2a;"
            "border-radius:4px;font-weight:bold;font-size:13px;}"
            "QPushButton:hover{background:#1a4a1a;color:#fff;}"
        )
        add_btn.clicked.connect(self._add_preset)
        hdr.addWidget(add_btn)

        rst_btn = QPushButton("↺")
        rst_btn.setFixedSize(20, 20)
        rst_btn.setToolTip(tr("pdf2_reset_presets"))
        rst_btn.setStyleSheet(
            "QPushButton{background:#1a1a2a;color:#555;border:1px solid #2a2a3a;"
            "border-radius:4px;font-size:11px;}"
            "QPushButton:hover{background:#222244;color:#aaa;}"
        )
        rst_btn.clicked.connect(self._reset_to_defaults)
        hdr.addWidget(rst_btn)
        root.addLayout(hdr)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("color:#2a2a2a;margin:0 4px;")
        root.addWidget(sep)

        # ── Zone scrollable ──────────────────────────────────────────────
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setStyleSheet(
            "QScrollArea{border:none;background:transparent;}"
            "QScrollBar:vertical{background:#141414;width:5px;margin:0;}"
            "QScrollBar::handle:vertical{background:#333;border-radius:2px;min-height:16px;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
        )
        self._scroll.setMaximumHeight(self._MAX_VIS * (self._BTN_H + 1))

        self._inner = QWidget()
        self._inner.setStyleSheet("background:transparent;")
        self._inner_lay = QVBoxLayout(self._inner)
        self._inner_lay.setContentsMargins(0, 0, 0, 0)
        self._inner_lay.setSpacing(1)
        self._scroll.setWidget(self._inner)
        root.addWidget(self._scroll)

        self._rebuild_buttons()

    def _rebuild_buttons(self):
        while self._inner_lay.count():
            item = self._inner_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._btns = []

        for i, preset in enumerate(self._presets):
            btn = QPushButton(preset["name"])
            btn.setFixedHeight(self._BTN_H)
            btn.setStyleSheet(self._BTN_STYLE)
            n_per = len(preset.get("per_proj", {}))
            tip = tr("pdf_tooltip_preset_btn", pan=preset['pan'], tilt=preset['tilt'])
            if n_per:
                tip += tr("pdf3_001", n_per=n_per)
            btn.setToolTip(tip)
            btn.clicked.connect(
                lambda _, p=preset: self.preset_selected.emit(p)
            )
            btn.setContextMenuPolicy(Qt.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda _, idx=i: self._ctx_preset(idx)
            )
            self._inner_lay.addWidget(btn)
            self._btns.append(btn)

        self._inner_lay.addStretch()

    def _ctx_preset(self, idx):
        # Guard : évite qu'un MouseButtonRelease résiduel (dispatché par _PersistentMenu
        # après la fermeture du sous-menu) ne rouvre le contexte une 2ème fois.
        if getattr(self, '_ctx_preset_active', False):
            return
        self._ctx_preset_active = True
        try:
            pan, tilt = self._get_current()
            targets = self._get_targets() if self._get_targets else []
            m = QMenu(self)
            m.setStyleSheet(
                "QMenu{background:#1a1a1a;color:#ccc;border:1px solid #2a2a2a;"
                "border-radius:4px;padding:2px;}"
                "QMenu::item{padding:6px 16px;font-size:11px;}"
                "QMenu::item:selected{background:#252525;color:#fff;}"
                "QMenu::separator{height:1px;background:#2a2a2a;margin:2px 0;}"
            )
            if targets:
                n = len(targets)
                memo_label = tr("pdf_ctx_memorize_sel", n=n)
            else:
                memo_label = tr("pdf_ctx_memorize", pan=pan, tilt=tilt)
            m.addAction(memo_label, lambda: self._memorize(idx))
            m.addSeparator()
            m.addAction(tr("pdf_ctx_rename", name=self._presets[idx]["name"]), lambda: self._start_inline_rename(idx))
            if len(self._presets) > 1:
                m.addAction(tr("pdf_ctx_delete"), lambda: self._delete(idx))
            m.exec(QCursor.pos())
        finally:
            self._ctx_preset_active = False

    def _memorize(self, idx):
        preset = self._presets[idx]
        targets  = self._get_targets()   if self._get_targets   else []
        all_lyres = self._get_all_lyres() if self._get_all_lyres else targets
        if all_lyres:
            # Stocker la position actuelle de TOUTES les lyres individuellement
            per_proj = preset.setdefault("per_proj", {})
            per_proj.clear()
            for proj, _g, _i in all_lyres:
                per_proj[str(proj.start_address)] = {"pan": proj.pan, "tilt": proj.tilt}
            # Pan/tilt global = position de la première lyre sélectionnée (fallback)
            p0 = (targets or all_lyres)[0][0]
            preset["pan"]  = p0.pan
            preset["tilt"] = p0.tilt
        else:
            pan, tilt = self._get_current()
            preset["pan"]  = pan
            preset["tilt"] = tilt
        _save_presets(self._presets)
        self._rebuild_buttons()

    def _start_inline_rename(self, idx):
        """Renomme le preset via un QLineEdit en overlay sur le bouton."""
        if idx >= len(self._presets) or idx >= len(getattr(self, '_btns', [])):
            return

        # Bloquer les événements souris résiduels du menu contextuel
        self._ctx_preset_active = True
        QTimer.singleShot(300, lambda: setattr(self, '_ctx_preset_active', False))

        preset = self._presets[idx]
        btn = self._btns[idx]

        committed = [False]

        def _commit():
            if committed[0]:
                return
            committed[0] = True
            name = editor.text().strip() or preset["name"]
            preset["name"] = name
            _save_presets(self._presets)
            btn.setText(name)
            editor.hide()
            editor.deleteLater()

        def _cancel():
            if committed[0]:
                return
            committed[0] = True
            editor.hide()
            editor.deleteLater()

        # Overlay positionné exactement sur le bouton, dans _inner
        editor = _InlineNameEdit(preset["name"], self._inner, _commit, _cancel)
        editor.setGeometry(btn.geometry())
        editor.setStyleSheet(
            "QLineEdit{"
            "background:#0d1f2a;border:none;border-left:3px solid #00d4ff;"
            "color:#fff;font-size:11px;padding:2px 8px;"
            "selection-background-color:#005577;}"
        )
        editor.show()
        editor.selectAll()
        editor.setFocus()

        # editingFinished couvre la perte de focus (clic ailleurs). Return passe
        # par keyPressEvent ci-dessus, qui consomme la touche.
        editor.editingFinished.connect(_commit)

    def _add_preset(self):
        """Enregistre immédiatement la position courante puis ouvre le renommage inline."""
        default_name = f"Pos {len(self._presets) + 1}"
        targets   = self._get_targets()   if self._get_targets   else []
        all_lyres = self._get_all_lyres() if self._get_all_lyres else targets
        if all_lyres:
            per_proj = {str(p.start_address): {"pan": p.pan, "tilt": p.tilt}
                        for p, _g, _i in all_lyres}
            p0 = (targets or all_lyres)[0][0]
            self._presets.append({"name": default_name, "pan": p0.pan, "tilt": p0.tilt,
                                   "per_proj": per_proj})
        else:
            pan, tilt = self._get_current()
            self._presets.append({"name": default_name, "pan": pan, "tilt": tilt})
        _save_presets(self._presets)
        self._rebuild_buttons()
        new_idx = len(self._presets) - 1

        # Le scroll doit se faire APRÈS que Qt ait redimensionné le widget
        # interne : la QScrollArea recalcule la plage de sa barre sur un
        # événement posté, et tout setValue() fait avant est écrasé (on
        # retombait à 0). D'où le report, dans le même coup que le renommage.
        self._inner_lay.activate()

        def _reveal_and_rename():
            sb = self._scroll.verticalScrollBar()
            sb.setValue(sb.maximum())
            if new_idx < len(self._btns):
                self._scroll.ensureWidgetVisible(self._btns[new_idx])
            self._start_inline_rename(new_idx)

        QTimer.singleShot(30, _reveal_and_rename)

    def _delete(self, idx):
        if 0 <= idx < len(self._presets):
            self._presets.pop(idx)
            _save_presets(self._presets)
            self._rebuild_buttons()

    def _reset_to_defaults(self):
        from PySide6.QtWidgets import QMessageBox
        if QMessageBox.question(
            self, tr("pdf_reset_presets"),
            tr("pdf_reset_presets_confirm"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes:
            self._presets = [dict(p) for p in _DEFAULT_PRESETS]
            _save_presets(self._presets)
            self._rebuild_buttons()


class PanTiltPad(QWidget):
    """Pad XY interactif pour contrôler Pan/Tilt d'une Moving Head."""

    changed = Signal(int, int)  # pan, tilt (0-65535)

    _PAD_W = 200
    _PAD_H = 160
    _MARGIN = 10

    def __init__(self, pan=32768, tilt=32768, parent=None):
        super().__init__(parent)
        self._pan  = max(0, min(65535, pan))
        self._tilt = max(0, min(65535, tilt))
        self._dragging = False

        total_w = self._PAD_W + self._MARGIN * 2
        total_h = self._PAD_H + self._MARGIN * 2 + 40  # +40 : labels + hints double-clic + scroll
        self.setFixedSize(total_w, total_h)
        self.setMouseTracking(True)

    # ── Coordonnées ─────────────────────────────────────────────────────
    def _val_to_px(self):
        """Retourne (px, py) en pixels absolus dans le widget."""
        m = self._MARGIN
        px = m + int((1.0 - self._pan  / 65535.0) * self._PAD_W)
        py = m + int(self._tilt / 65535.0 * self._PAD_H)
        return px, py

    def _px_to_val(self, x, y):
        m = self._MARGIN
        pan  = int(max(0, min(65535, (1.0 - (x - m) / self._PAD_W) * 65535)))
        tilt = int(max(0, min(65535, (y - m) / self._PAD_H * 65535)))
        return pan, tilt

    # ── Souris ──────────────────────────────────────────────────────────
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._update_from_mouse(event.position())

    def mouseMoveEvent(self, event):
        if self._dragging:
            self._update_from_mouse(event.position())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = False

    def mouseDoubleClickEvent(self, event):
        """Double-clic = centre (32768, 32768)"""
        self._pan, self._tilt = 32768, 32768
        self.changed.emit(self._pan, self._tilt)
        self.update()

    def wheelEvent(self, event):
        """Scroll → Tilt  |  Ctrl+Scroll → Pan  (512 DMX par cran)"""
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        step = 512 * (1 if delta > 0 else -1)
        if event.modifiers() & Qt.ControlModifier:
            self._pan = max(0, min(65535, self._pan - step))
        else:
            self._tilt = max(0, min(65535, self._tilt - step))
        self.changed.emit(self._pan, self._tilt)
        self.update()
        event.accept()

    def _update_from_mouse(self, pos):
        pan, tilt = self._px_to_val(pos.x(), pos.y())
        if pan != self._pan or tilt != self._tilt:
            self._pan, self._tilt = pan, tilt
            self.changed.emit(self._pan, self._tilt)
            self.update()

    def set_values(self, pan, tilt, emit=False):
        self._pan  = max(0, min(65535, pan))
        self._tilt = max(0, min(65535, tilt))
        if emit:
            self.changed.emit(self._pan, self._tilt)
        self.update()

    # ── Dessin ──────────────────────────────────────────────────────────
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        m = self._MARGIN

        # Fond du pad
        pad_rect = QRect(m, m, self._PAD_W, self._PAD_H)
        painter.fillRect(pad_rect, QColor("#1a1a2e"))

        # Grille
        painter.setPen(QPen(QColor("#2a2a4a"), 1))
        step_x = self._PAD_W // 4
        step_y = self._PAD_H // 4
        for i in range(1, 4):
            painter.drawLine(m + i * step_x, m, m + i * step_x, m + self._PAD_H)
            painter.drawLine(m, m + i * step_y, m + self._PAD_W, m + i * step_y)

        # Axes centraux
        painter.setPen(QPen(QColor("#3a3a6a"), 1, Qt.DashLine))
        cx = m + self._PAD_W // 2
        cy = m + self._PAD_H // 2
        painter.drawLine(cx, m, cx, m + self._PAD_H)
        painter.drawLine(m, cy, m + self._PAD_W, cy)

        # Bordure
        painter.setPen(QPen(QColor("#00d4ff"), 1))
        painter.drawRect(pad_rect)

        # Curseur (croix + cercle)
        px, py = self._val_to_px()
        painter.setPen(QPen(QColor("#00d4ff"), 1))
        painter.drawLine(px - 8, py, px + 8, py)
        painter.drawLine(px, py - 8, px, py + 8)
        painter.setPen(QPen(QColor("#00d4ff"), 2))
        painter.setBrush(QColor(0, 212, 255, 60))
        painter.drawEllipse(QRect(px - 7, py - 7, 14, 14))

        # Labels Pan / Tilt
        painter.setPen(QColor("#888888"))
        painter.setFont(QFont("Segoe UI", 8))
        label_y = m + self._PAD_H + 6
        painter.drawText(QRect(m, label_y, self._PAD_W // 2, 18),
                         Qt.AlignLeft | Qt.AlignVCenter,
                         f"Pan: {self._pan}")
        painter.drawText(QRect(m + self._PAD_W // 2, label_y, self._PAD_W // 2, 18),
                         Qt.AlignRight | Qt.AlignVCenter,
                         f"Tilt: {self._tilt}")

        # Hints double-clic + scroll
        painter.setPen(QColor("#444"))
        painter.setFont(QFont("Segoe UI", 7))
        painter.drawText(QRect(m, label_y + 14, self._PAD_W, 12),
                         Qt.AlignCenter, tr("pdf_hint_double_click"))
        painter.drawText(QRect(m, label_y + 26, self._PAD_W, 12),
                         Qt.AlignCenter, tr("pdf_hint_scroll"))

        painter.end()


class EffectPanel(QWidget):
    """Panneau d'effets automatiques Pan/Tilt pour Moving Head."""

    effect_started = Signal(str, float, int)   # effect, speed, amplitude
    effect_stopped = Signal()

    _EFFECTS = [
        ("⭕", "cercle",     tr("pdf3_004")),
        ("∞",  "figure8",   tr("pdf3_007")),
        ("↔",  "balayage_h",tr("pdf3_010")),
        ("↕",  "balayage_v",tr("pdf3_013")),
        ("✦",  "aleatoire", tr("pdf3_016")),
    ]

    _BTN_ON  = "QPushButton { background:#005577; color:#00d4ff; border:1px solid #00d4ff; border-radius:4px; font-size:14px; font-weight:bold; min-width:32px; min-height:28px; }"
    _BTN_OFF = "QPushButton { background:#222; color:#666; border:1px solid #333; border-radius:4px; font-size:14px; min-width:32px; min-height:28px; } QPushButton:hover{color:#ccc;border-color:#555;}"

    def __init__(self, active_effect=None, active_speed=0.5, active_amplitude=60, parent=None):
        super().__init__(parent)
        self._current = active_effect
        self._build(active_speed, active_amplitude)

    def _build(self, speed, amplitude):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)

        # Titre
        title = QLabel(tr("pdf_auto_effects_title"))
        title.setStyleSheet("color:#888; font-size:9px; font-weight:bold;")
        root.addWidget(title)

        # Boutons effets
        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self._eff_btns = {}
        for icon, key, tooltip in self._EFFECTS:
            btn = QPushButton(icon)
            btn.setToolTip(tooltip)
            btn.setStyleSheet(self._BTN_ON if key == self._current else self._BTN_OFF)
            btn.clicked.connect(lambda _, k=key: self._on_effect(k))
            btn_row.addWidget(btn)
            self._eff_btns[key] = btn

        stop_btn = QPushButton("■")
        stop_btn.setToolTip(tr("pdf_tooltip_stop_effect"))
        stop_btn.setStyleSheet("QPushButton{background:#3a1a1a;color:#f44;border:1px solid #622;border-radius:4px;font-size:14px;min-width:32px;min-height:28px;} QPushButton:hover{background:#4a2a2a;}")
        stop_btn.clicked.connect(self._on_stop)
        btn_row.addWidget(stop_btn)
        root.addLayout(btn_row)

        # Vitesse
        spd_row = QHBoxLayout()
        spd_row.setSpacing(6)
        spd_lbl = QLabel(tr("pdf_speed_label"))
        spd_lbl.setStyleSheet("color:#888; font-size:9px;")
        spd_lbl.setFixedWidth(44)
        spd_row.addWidget(spd_lbl)
        self._spd_slider = QSlider(Qt.Horizontal)
        self._spd_slider.setRange(1, 30)  # 0.1–3.0 Hz ×10
        self._spd_slider.setValue(int(speed * 10))
        self._spd_slider.setFixedWidth(120)
        self._spd_slider.setStyleSheet("""
            QSlider::groove:horizontal{background:#333;height:6px;border-radius:3px;}
            QSlider::handle:horizontal{background:#00d4ff;width:14px;height:14px;margin:-4px 0;border-radius:7px;}
            QSlider::sub-page:horizontal{background:#005577;border-radius:3px;}
        """)
        self._spd_val = QLabel(f"{speed:.1f} Hz")
        self._spd_val.setStyleSheet("color:#ccc; font-size:9px; min-width:36px;")
        self._spd_slider.valueChanged.connect(
            lambda v: (self._spd_val.setText(f"{v/10:.1f} Hz"), self._emit_if_active()))
        spd_row.addWidget(self._spd_slider)
        spd_row.addWidget(self._spd_val)
        root.addLayout(spd_row)

        # Amplitude
        amp_row = QHBoxLayout()
        amp_row.setSpacing(6)
        amp_lbl = QLabel(tr("pdf_amplitude_label"))
        amp_lbl.setStyleSheet("color:#888; font-size:9px;")
        amp_lbl.setFixedWidth(44)
        amp_row.addWidget(amp_lbl)
        self._amp_slider = QSlider(Qt.Horizontal)
        self._amp_slider.setRange(5, 120)
        self._amp_slider.setValue(amplitude)
        self._amp_slider.setFixedWidth(120)
        self._amp_slider.setStyleSheet(self._spd_slider.styleSheet())
        self._amp_val = QLabel(f"{amplitude}")
        self._amp_val.setStyleSheet("color:#ccc; font-size:9px; min-width:36px;")
        self._amp_slider.valueChanged.connect(
            lambda v: (self._amp_val.setText(str(v)), self._emit_if_active()))
        amp_row.addWidget(self._amp_slider)
        amp_row.addWidget(self._amp_val)
        root.addLayout(amp_row)

    def _on_effect(self, key):
        self._current = key
        for k, b in self._eff_btns.items():
            b.setStyleSheet(self._BTN_ON if k == key else self._BTN_OFF)
        self._emit_if_active()

    def _on_stop(self):
        self._current = None
        for b in self._eff_btns.values():
            b.setStyleSheet(self._BTN_OFF)
        self.effect_stopped.emit()

    def _emit_if_active(self):
        if self._current:
            self.effect_started.emit(
                self._current,
                self._spd_slider.value() / 10.0,
                self._amp_slider.value()
            )

    def get_speed(self):
        return self._spd_slider.value() / 10.0

    def get_amplitude(self):
        return self._amp_slider.value()


class ColorPickerWidget(QWidget):
    """Gradient HSV cliquable/draggable - integre dans un menu contextuel"""

    colorSelected = Signal(QColor)

    def __init__(self, width=230, height=140, parent=None):
        super().__init__(parent)
        self.setFixedSize(width, height)
        self.setCursor(Qt.CrossCursor)
        self._image = None
        self._marker_pos = None
        self._generate_gradient()

    def _generate_gradient(self):
        """Genere le gradient HSV: hue horizontal, blanc en haut, noir en bas"""
        w, h = self.width(), self.height()
        self._image = QImage(w, h, QImage.Format_RGB32)
        mid = h / 2.0
        for x in range(w):
            hue = x / w
            for y in range(h):
                if y <= mid:
                    sat = y / mid if mid > 0 else 1.0
                    val = 1.0
                else:
                    sat = 1.0
                    val = (h - y) / mid if mid > 0 else 0.0
                color = QColor.fromHsvF(
                    min(hue, 1.0), min(sat, 1.0), min(val, 1.0)
                )
                self._image.setPixelColor(x, y, color)

    def paintEvent(self, event):
        if not self._image:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.drawImage(0, 0, self._image)
        # Marqueur de position
        if self._marker_pos:
            x, y = self._marker_pos
            pen = QPen(QColor("white"), 2)
            painter.setPen(pen)
            painter.drawEllipse(QPoint(x, y), 6, 6)
            pen.setColor(QColor("black"))
            pen.setWidth(1)
            painter.setPen(pen)
            painter.drawEllipse(QPoint(x, y), 7, 7)
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pick_color(event.pos())

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            self._pick_color(event.pos())

    def _pick_color(self, pos):
        x = max(0, min(pos.x(), self.width() - 1))
        y = max(0, min(pos.y(), self.height() - 1))
        self._marker_pos = (x, y)
        color = QColor(self._image.pixelColor(x, y))
        self.colorSelected.emit(color)
        self.update()


# Couleurs predefinies = meme ordre que les pads AKAI (sans noir)
PRESET_COLORS = [
    ("Blanc", QColor(255, 255, 255)),
    ("Rouge", QColor(255, 0, 0)),
    ("Orange", QColor(255, 136, 0)),
    ("Jaune", QColor(255, 221, 0)),
    ("Vert", QColor(0, 255, 0)),
    ("Cyan", QColor(0, 221, 221)),
    ("Bleu", QColor(0, 0, 255)),
    ("Magenta", QColor(255, 0, 255)),
]


class _HSVSlider(QWidget):
    """Slider horizontal avec fond dégradé et marqueur circulaire (style HSV)."""

    valueChanged = Signal(float)   # 0.0 – 1.0
    _R = 9                         # rayon du handle

    def __init__(self, parent=None):
        super().__init__(parent)
        self._value: float = 0.0
        self._stops: list = []
        self.setFixedHeight(28)
        self.setCursor(Qt.PointingHandCursor)

    def set_stops(self, stops: list):
        self._stops = stops
        self.update()

    def set_value(self, v: float):
        self._value = max(0.0, min(1.0, v))
        self.update()

    def value(self) -> float:
        return self._value

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        bar_h = 10
        bar_y = (h - bar_h) // 2

        if self._stops:
            grad = QLinearGradient(0, 0, w, 0)
            for pos, color in self._stops:
                grad.setColorAt(pos, color)
            painter.setBrush(grad)
        else:
            painter.setBrush(QColor("#333"))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(0, bar_y, w, bar_h, 5, 5)

        # Handle circulaire blanc
        hx = int(self._value * w)
        hy = h // 2
        painter.setBrush(QColor("white"))
        painter.setPen(QPen(QColor(60, 60, 60), 1.5))
        painter.drawEllipse(QPoint(hx, hy), self._R, self._R)
        painter.end()

    def _pick(self, pos):
        w = self.width()
        v = max(0.0, min(1.0, pos.x() / w if w else 0.0))
        if v != self._value:
            self._value = v
            self.valueChanged.emit(v)
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pick(event.pos())

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton:
            self._pick(event.pos())


class ColorPickerBlock(QFrame):
    """Color picker HSV avec sliders Teinte/Luminosité."""

    color_changed = Signal(object)   # QColor - émis à chaque changement de couleur

    def __init__(self, plan_de_feu, parent=None):
        super().__init__(parent)
        self.plan_de_feu = plan_de_feu
        self._h = 0.0
        self._s = 1.0
        self._v = 1.0
        self._cw_locked = False

        self.setStyleSheet("ColorPickerBlock { border: none; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)

        # ── Hue ──────────────────────────────────────────────────────────
        self._hue_val_lbl = self._add_row(layout, tr("pdf3_017"), "0°")
        self._hue_slider = _HSVSlider()
        self._hue_slider.set_stops(
            [(i / 6, QColor.fromHsvF(i / 6, 1.0, 1.0)) for i in range(7)]
        )
        self._hue_slider.valueChanged.connect(self._on_hue)
        layout.addWidget(self._hue_slider)

        # ── Saturation : retirée de l'UI, verrouillée à fond (100%) pour gagner de la place ──
        self._sat_val_lbl = QLabel("100%")   # conservé (référencé ailleurs), non affiché
        self._sat_slider  = _HSVSlider()     # conservé, non ajouté au layout
        self._sat_slider.set_value(1.0)

        # ── Luminosité ───────────────────────────────────────────────────
        self._bri_val_lbl = self._add_row(layout, tr("pdf3_019"), "100%")
        self._bri_slider = _HSVSlider()
        self._bri_slider.set_value(1.0)
        self._bri_slider.valueChanged.connect(self._on_bri)
        layout.addWidget(self._bri_slider)

        self._update_sat_stops()
        self._update_bri_stops()

        # Indicateur roue couleur (caché par défaut)
        # IMPORTANT : doit être ajouté au layout, sinon (parent=None) un
        # setVisible(True) l'affiche comme une fenêtre top-level vide « MyStrow ».
        self._cw_hint_lbl = QLabel()
        self._cw_hint_lbl.setStyleSheet("color:#888; font-size:9px; background:transparent;")
        self._cw_hint_lbl.setVisible(False)
        layout.addWidget(self._cw_hint_lbl)

    # ── Helpers ───────────────────────────────────────────────────────────────
    @staticmethod
    def _add_row(layout, text: str, value: str) -> QLabel:
        row = QHBoxLayout()
        row.setContentsMargins(0, 4, 0, 0)
        lbl = QLabel(text)
        lbl.setStyleSheet("color: #aaa; font-size: 11px;")
        val = QLabel(value)
        val.setStyleSheet("color: #ddd; font-size: 11px;")
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(lbl)
        row.addStretch()
        row.addWidget(val)
        layout.addLayout(row)
        return val

    def _current_qcolor(self) -> QColor:
        return QColor.fromHsvF(self._h, self._s, self._v)

    def set_color(self, c: QColor):
        """Met à jour les sliders visuellement SANS émettre de signal ni envoyer de couleur."""
        self._h = max(0.0, c.hsvHueF()) if c.hsvHueF() >= 0 else 0.0
        self._s = 1.0                       # saturation verrouillée à fond
        self._v = c.valueF()
        for sl in (self._hue_slider, self._sat_slider, self._bri_slider):
            sl.blockSignals(True)
        self._hue_slider.set_value(self._h)
        self._sat_slider.set_value(self._s)
        self._bri_slider.set_value(self._v)
        for sl in (self._hue_slider, self._sat_slider, self._bri_slider):
            sl.blockSignals(False)
        self._hue_val_lbl.setText(f"{int(self._h * 359)}°")
        self._sat_val_lbl.setText(f"{int(self._s * 100)}%")
        self._bri_val_lbl.setText(f"{int(self._v * 100)}%")
        self._update_sat_stops()
        self._update_bri_stops()

    def _update_sat_stops(self):
        white = QColor(255, 255, 255)
        full  = QColor.fromHsvF(self._h, 1.0, 1.0)
        self._sat_slider.set_stops([(0.0, white), (1.0, full)])

    def _update_bri_stops(self):
        black = QColor(0, 0, 0)
        full  = QColor.fromHsvF(self._h, self._s, 1.0)
        self._bri_slider.set_stops([(0.0, black), (1.0, full)])

    # ── Slider callbacks ──────────────────────────────────────────────────────
    def _on_hue(self, v: float):
        self._h = v
        self._hue_val_lbl.setText(f"{int(v * 359)}°")
        self._update_sat_stops()
        self._update_bri_stops()
        self._send_color(self._current_qcolor())

    def _on_sat(self, v: float):
        self._s = v
        self._sat_val_lbl.setText(f"{int(v * 100)}%")
        self._update_bri_stops()
        self._send_color(self._current_qcolor())

    def _on_bri(self, v: float):
        self._v = v
        self._bri_val_lbl.setText(f"{int(v * 100)}%")
        self._send_color(self._current_qcolor())

    # ── Color Wheel detection ────────────────────────────────────────────────
    @staticmethod
    def _is_cw_only(proj) -> bool:
        # « Lyre » : ancien libellé produit par l'import QLC+. Les fixtures déjà
        # patchées le portent encore - les rejeter obligerait à tout réimporter.
        if getattr(proj, 'fixture_type', '') not in ('Moving Head', 'Lyre', 'Laser'):
            return False
        profile = getattr(proj, 'dmx_profile', None) or []
        if not profile:
            return False
        has_rgb = 'R' in profile and 'G' in profile and 'B' in profile
        has_cw  = 'ColorWheel' in profile
        return has_cw and not has_rgb

    def update_selection_state(self):
        pdf = self.plan_de_feu
        if not pdf:
            return
        has_rgb = False
        has_cw_only = False
        if getattr(pdf, 'selected_lamps', None):
            for g, i in pdf.selected_lamps:
                projs = [p for p in pdf.projectors if p.group == g]
                if i < len(projs):
                    if self._is_cw_only(projs[i]):
                        has_cw_only = True
                    else:
                        has_rgb = True
        # Grisé seulement si 100% Color Wheel (aucun RGB dans la sélection)
        is_cw = has_cw_only and not has_rgb
        self._cw_locked = is_cw
        # Tous les sliders actifs - pour la roue couleur, la teinte est mappée au slot le plus proche
        for w in (self._hue_slider, self._sat_slider, self._bri_slider):
            w.setEnabled(True)
            w.setGraphicsEffect(None)

        # Indicateur roue couleur
        if hasattr(self, '_cw_hint_lbl'):
            self._cw_hint_lbl.setVisible(is_cw)

    # ── DMX output ────────────────────────────────────────────────────────────
    def _send_color(self, color: QColor):
        self.color_changed.emit(color)
        pdf = self.plan_de_feu
        if not pdf or not getattr(pdf, 'selected_lamps', None):
            return
        targets = []
        for g, i in pdf.selected_lamps:
            projs = [p for p in pdf.projectors if p.group == g]
            if i < len(projs):
                targets.append((projs[i], g, i))
        _cw_matched_name = None
        for proj, g, i in targets:
            # Prise en main manuelle, comme le fait déjà le clic droit
            # « appliquer une couleur » (_apply_color_to_targets). Sans ce
            # drapeau, la restitution HTP des mémoires réécrit la fixture
            # ~40 fois par seconde et efface aussitôt la couleur choisie -
            # le curseur semblait alors sans effet. Libéré par CLEAR.
            proj._manual_color = True
            proj.release_color_overrides()   # la couleur reprend la main sur R/G/B/W
            if self._is_cw_only(proj):
                # Color Wheel : mapper la couleur choisie vers le slot le plus proche
                slots = getattr(proj, 'color_wheel_slots', [])
                # Le niveau vient du curseur de luminosité (une roue ne peut pas
                # porter l'intensité dans sa couleur, contrairement au RGB).
                # Mais un niveau hérité à 0 rendait la lyre noire alors qu'on ne
                # touchait que la teinte : on remonte à 100, comme le fait
                # _apply_color_to_targets.
                proj.level = max(0, min(100, int(self._v * 100)))
                if proj.level == 0:
                    proj.level = 100
                # Métrique unique de l'app (`core.cw_slot_for_color`), et on lui
                # donne la TEINTE PURE du sélecteur, pas `color` : `color` est
                # déjà atténuée par le curseur de luminosité, et la distance RVB
                # brute qui servait ici était dominée par cette luminosité - la
                # roue sautait sur le slot le plus SOMBRE (le vert de la table)
                # quelle que soit la teinte choisie, jusqu'au vert plein à
                # luminosité 0. La position d'une roue ne dépend que de la teinte.
                _teinte = QColor.fromHsvF(self._h, self._s, 1.0)
                best = cw_slot_for_color(slots, _teinte)
                if best is not None:
                    proj.color_wheel = int(best.get('dmx', 0))
                    # Feedback visuel : base_color = couleur réelle du slot
                    slot_color = QColor(best.get('color', '#ffffff'))
                    proj.base_color = slot_color
                    br = proj.level / 100.0
                    proj.color = QColor(int(slot_color.red() * br),
                                        int(slot_color.green() * br),
                                        int(slot_color.blue() * br))
                    _cw_matched_name = best.get('name', '')
                else:
                    br = proj.level / 100.0
                    # Roue non renseignée : on ignore quelle valeur DMX donne
                    # quelle couleur. On délègue à _update_color_wheel, qui
                    # porte la table générique teinte → DMX et sert déjà aux
                    # mémoires et au show - même source de vérité.
                    # Avant, cette branche ne faisait que redimensionner la
                    # luminosité : le curseur semblait sans effet sur une lyre
                    # dont la roue n'avait pas été décrite (import QLC+ ancien).
                    proj.base_color = color
                    proj.color = QColor(int(color.red() * br),
                                        int(color.green() * br),
                                        int(color.blue() * br))
                    _mw = getattr(pdf, 'main_window', None)
                    if _mw is not None and hasattr(_mw, '_update_color_wheel'):
                        _mw._update_color_wheel(proj, color)
                continue
            proj.base_color = color
            proj.level = 100
            proj.color = QColor(color.red(), color.green(), color.blue())

        # Afficher le nom du slot matchédans l'indicateur
        if _cw_matched_name is not None and hasattr(self, '_cw_hint_lbl'):
            self._cw_hint_lbl.setText(tr("pdf_f_wheel", _cw_matched_name=_cw_matched_name))
            self._cw_hint_lbl.setVisible(True)
        if pdf.main_window and hasattr(pdf.main_window, 'dmx') and pdf.main_window.dmx:
            pdf.main_window.dmx.update_from_projectors(pdf.projectors)
        pdf.refresh()


# ── Bibliotheque de fixtures ─────────────────────────────────────────────────

FIXTURE_LIBRARY = {
    "PAR LED": [
        {"name": "PAR LED 5CH (RGB+Dim+Strobe)", "fixture_type": "PAR LED", "group": "face", "profile": "RGBDS"},
        {"name": "PAR LED 4CH (RGB+Dim)", "fixture_type": "PAR LED", "group": "face", "profile": "RGBD"},
        {"name": "PAR LED 3CH (RGB)", "fixture_type": "PAR LED", "group": "face", "profile": "RGB"},
        {"name": "PAR LED RGBW 4CH", "fixture_type": "PAR LED", "group": "face", "profile": "RGBW"},
        {"name": "PAR LED RGBW+Dim 5CH", "fixture_type": "PAR LED", "group": "face", "profile": "RGBWD"},
        {"name": "PAR contre 5CH", "fixture_type": "PAR LED", "group": "face", "profile": "RGBDS"},
    ],
    "Moving Head": [
        {"name": "Moving Head 8CH", "fixture_type": "Moving Head", "group": "face", "profile": "MOVING_8CH"},
        {"name": "Moving Head RGB 9CH", "fixture_type": "Moving Head", "group": "face", "profile": "MOVING_RGB"},
        {"name": "Moving Head RGBW 9CH", "fixture_type": "Moving Head", "group": "face", "profile": "MOVING_RGBW"},
    ],
    "Laser": [
        {"name": "Laser 8CH", "fixture_type": "Laser", "group": "face", "profile": "LASER_8CH"},
        {"name": "Laser 5CH", "fixture_type": "Laser", "group": "face", "profile": "LASER_5CH"},
    ],
    "Barre LED": [
        {"name": "Barre LED RGB 5CH", "fixture_type": "Barre LED", "group": "face", "profile": "LED_BAR_RGB"},
    ],
    "Stroboscope": [
        {"name": "Stroboscope 2CH", "fixture_type": "Stroboscope", "group": "face", "profile": "STROBE_2CH"},
    ],
    "Machine a fumee": [
        {"name": "Machine a fumee 2CH", "fixture_type": "Machine a fumee", "group": "face", "profile": "2CH_FUMEE"},
    ],
    "Machine a brouillard": [
        {"name": "Machine a brouillard 1CH", "fixture_type": "Machine a brouillard", "group": "face", "profile": "1CH_BROUILLARD"},
        {"name": "Machine a brouillard 2CH", "fixture_type": "Machine a brouillard", "group": "face", "profile": "2CH_BROUILLARD"},
    ],
    "Machine a etincelles": [
        {"name": "Machine a etincelles 1CH", "fixture_type": "Machine a etincelles", "group": "face", "profile": "1CH_ETINCELLE"},
        {"name": "Machine a etincelles 2CH", "fixture_type": "Machine a etincelles", "group": "face", "profile": "2CH_ETINCELLE"},
    ],
    "Lance-flamme": [
        {"name": "Lance-flamme 1CH", "fixture_type": "Lance-flamme", "group": "face", "profile": "1CH_FLAMME"},
        {"name": "Lance-flamme 2CH", "fixture_type": "Lance-flamme", "group": "face", "profile": "2CH_FLAMME"},
    ],
    "Gradateur": [
        {"name": "Gradateur 1CH", "fixture_type": "Gradateur", "group": "face", "profile": "DIM"},
    ],
}

_qlc_fixtures_cache = None

def _load_qlc_fixtures():
    global _qlc_fixtures_cache
    if _qlc_fixtures_cache is None:
        import sys as _sys
        base = getattr(_sys, "_MEIPASS", os.path.dirname(__file__))
        path = os.path.join(base, "fixtures_qlcplus.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                _qlc_fixtures_cache = json.load(f)
            # « A » / « Effect » / « GoboRot » : noms que le moteur DMX ne
            # connaît pas (canal mort). Remis aux noms MyStrow dès le chargement.
            from artnet_dmx import QLC_CHANNEL_ALIASES as _AL
            for fx in _qlc_fixtures_cache:
                for m in fx.get("modes", []):
                    if "channels" in m:
                        m["channels"] = [_AL.get(c, c) for c in m["channels"]]
        except Exception:
            _qlc_fixtures_cache = []
    return _qlc_fixtures_cache


# Positions par defaut sur le canvas (coordonnees normalisees 0-1)
_DEFAULT_POSITIONS = {
    # canvas_y → z = (cy - 0.5) * 10 m  (0=arrière-scène, 1=avant-scène)
    "face":     lambda li, n: (0.20 + li * 0.60 / max(n - 1, 1), 0.80),  # z=+3.0 m
    "contre":   lambda li, n: (0.15 + li * 0.70 / max(n - 1, 1), 0.10),  # z=-4.0 m
    "douche1":  lambda li, n: (0.20 + li * 0.20 / max(n - 1, 1), 0.50),  # gauche  z=0
    "douche2":  lambda li, n: (0.40 + li * 0.20 / max(n - 1, 1), 0.50),  # centre  z=0
    "douche3":  lambda li, n: (0.60 + li * 0.20 / max(n - 1, 1), 0.50),  # droite  z=0
    "lat":      lambda li, n: (0.07 if li == 0 else 0.93, 0.50),          # z=  0  m
    "public":   lambda li, n: (0.50, 0.90),
    "fumee":    lambda li, n: (0.10, 0.90),
    "lyre":     lambda li, n: (0.15 + li * 0.70 / max(n - 1, 1), 0.25),  # z=-2.5 m
    "barre":    lambda li, n: (0.15 + li * 0.70 / max(n - 1, 1), 0.35),  # z=-1.5 m
    "strobe":   lambda li, n: (0.15 + li * 0.70 / max(n - 1, 1), 0.45),  # z=-0.5 m
    "groupe_g": lambda li, n: (0.20 + li * 0.60 / max(n - 1, 1), 0.62),
    "groupe_h": lambda li, n: (0.20 + li * 0.60 / max(n - 1, 1), 0.46),
}


def _pan_span(proj):
    """Course Pan utile d'une lyre, bornes remises dans l'ordre."""
    lo = getattr(proj, 'pan_min', 0) or 0
    hi = getattr(proj, 'pan_max', 65535)
    hi = 65535 if hi is None else hi
    return (hi, lo) if hi < lo else (lo, hi)


def pan_clamp(proj, pan):
    """Borne une valeur Pan à la course utile de la lyre."""
    lo, hi = _pan_span(proj)
    return int(max(lo, min(hi, int(pan))))


def sym_norm_x(proj, all_projectors=()):
    """Abscisse normalisée (0-1) d'un projecteur sur le plan.

    Même repli que FixtureCanvas._get_canvas_pos quand la fixture n'a jamais
    été déplacée : position par défaut du groupe.
    """
    cx = getattr(proj, 'canvas_x', None)
    if cx is not None:
        return float(cx)
    group = getattr(proj, 'group', None)
    idxs  = [j for j, p in enumerate(all_projectors) if p.group == group]
    li = 0
    for k, j in enumerate(idxs):
        if all_projectors[j] is proj:
            li = k
            break
    fx, _fy = _DEFAULT_POSITIONS.get(
        group, lambda li, n: (0.5, 0.5))(li, max(len(idxs), 1))
    return float(fx)


def sym_mirror_ids(projs, all_projectors=()):
    """{id(proj)} des lyres qui doivent partir en Pan miroir.

    Le tri se fait sur la POSITION des lyres sur le plan, pas sur l'ordre de
    sélection ni sur l'index : « symétrie » veut dire « celles de l'autre côté
    de l'axe partent dans l'autre sens ». L'axe est le milieu de l'étendue en x
    de l'ensemble considéré ; avec un nombre impair, celle du centre reste en
    Pan normal.

    Fonction de MODULE et non méthode : les deux moteurs d'effets en ont besoin
    aussi (couche Pan/Tilt avec SYM coché), et ils n'ont pas de PlanDeFeu sous
    la main.
    """
    projs = [p for p in projs if p is not None]
    if len(projs) < 2:
        return set()
    xs = [(id(p), sym_norm_x(p, all_projectors)) for p in projs]
    lo = min(x for _i, x in xs)
    hi = max(x for _i, x in xs)
    if hi - lo < 1e-6:
        # Toutes au même x (positions par défaut jamais personnalisées) : la
        # position ne discrimine rien, on retombe sur l'ordre.
        return {id(p) for p in projs[len(projs) // 2:]}
    axis = (lo + hi) / 2.0
    tol  = (hi - lo) * 0.02
    return {i for i, x in xs if x > axis + tol}


def sym_apply(proj, origin, d_pan, d_tilt, mirror):
    """Position Pan/Tilt d'une lyre en mode symétrie.

    Modèle RELATIF : la lyre part de SA visée (`origin`) et se déplace du delta
    du pad, inversé en Pan pour celles du côté miroir. C'est déjà le modèle du
    drag de faisceau et du pad quand un effet tourne.

    Remplace un calcul ABSOLU qui posait la lyre miroir sur
    `(pan_min + pan_max) - pad_pan`, soit un miroir autour du centre MÉCANIQUE
    (DMX 32768). Sur une lyre 540° ce point est à une demi-course de chaque
    butée et n'a aucun rapport avec l'axe du plateau : les deux lyres
    perdaient leur visée et partaient dans des directions sans rapport dès
    qu'on touchait le pad.
    """
    return (pan_clamp(proj, origin[0] + (-d_pan if mirror else d_pan)),
            int(max(0, min(65535, origin[1] + d_tilt))))


def apply_pan_tilt(main_window, proj, pan, tilt):
    """Pose une visée sur la lyre ET recale le centre mémorisé de l'effet.

    Les deux écritures sont nécessaires, chacune couvre un cas que l'autre rate :

    • `proj.pan/tilt` seul : un effet qui pilote le mouvement le réécrit à la
      frame suivante depuis son centre capturé - la lyre revient sur place.
    • `effect_saved_colors` (le centre) seul : un effet de COULEUR (Rainbow) ne
      touche jamais `proj.pan`, donc plus rien ne reporte le centre déplacé sur
      la lyre - le pad et les presets du plan 2D devenaient inertes, et la
      position n'apparaissait qu'à l'arrêt de l'effet, qui restaure ce centre.

    Écrire les deux donne le même résultat dans les deux cas.
    """
    pan  = int(max(0, min(65535, pan)))
    tilt = int(max(0, min(65535, tilt)))
    proj.pan, proj.tilt = pan, tilt
    esc = getattr(main_window, 'effect_saved_colors', None) if main_window else None
    if esc and id(proj) in esc:
        sv = esc[id(proj)]
        # sv[5:] : white_boost, amber_boost, uv, color_wheel… Reconstruire un
        # tuple de 5 éléments les perdait, et l'arrêt de l'effet ne les
        # restituait plus.
        esc[id(proj)] = sv[:3] + (pan, tilt) + sv[5:]


class _PersistentMenu(QMenu):
    """QMenu qui ne se ferme pas quand on clique sur un QWidgetAction.

    Qt6 traite les events souris dans QMenu::event() (via QMenuPrivate) avant
    d'appeler mouseReleaseEvent(), donc il faut surcharger event() - pas les
    handlers individuels - pour intercepter les clics sur les zones QWidgetAction.
    """

    def keyPressEvent(self, e):
        # ← / → / ↑ : Préc. / Suiv. / Tous, quand le menu porte la barre de
        # parcours (`_step_cb`). Sinon QMenu garde ses flèches habituelles.
        cb = getattr(self, '_step_cb', None)
        if cb is not None and not e.modifiers():
            pas = {Qt.Key_Left: -1, Qt.Key_Right: +1, Qt.Key_Up: 0}.get(e.key())
            if pas is not None:
                cb(pas)
                return
        super().keyPressEvent(e)

    def event(self, e):
        t = e.type()
        if t == QEvent.Type.Wheel and self._faire_defiler(e):
            return True
        if t in (QEvent.Type.MouseButtonPress,
                 QEvent.Type.MouseButtonRelease,
                 QEvent.Type.MouseMove):
            # Récupérer l'action sous le curseur en coordonnées menu
            try:
                pos_pt = e.pos()
                if hasattr(pos_pt, 'toPoint'):
                    pos_pt = pos_pt.toPoint()
                action = self.actionAt(pos_pt)
            except (AttributeError, TypeError):
                return super().event(e)
            if isinstance(action, QWidgetAction):
                self._dispatch_to_widget(e, action)
                return True   # Consommé → menu reste ouvert
        return super().event(e)

    def _faire_defiler(self, e):
        """Molette dans la vue « Curseurs » : régler, ou faire défiler.

        QMenu garde la molette pour son propre défilement et ne la transmet
        jamais aux QWidgetAction : sans ça, ni les curseurs ni la liste ne
        répondraient à la molette. Deux cibles, dans cet ordre :
          • sur un curseur  → il règle sa valeur (le geste attendu quand on est
                              dessus) ;
          • ailleurs dans la liste → la liste défile.
        On ne détourne l'événement que dans ces deux cas, pour ne rien changer
        au reste du menu. Renvoie True si l'événement a été traité.
        """
        try:
            gpos = e.globalPosition().toPoint()
        except AttributeError:
            return False
        w = QApplication.widgetAt(gpos)
        while w is not None and w is not self:
            if isinstance(w, _CurseurCanal):
                return w.appliquer_molette(e.angleDelta().y(), e.modifiers())
            if isinstance(w, QScrollArea):
                barre = w.verticalScrollBar()
                # `maximum` plutôt que `isVisible` : rien à faire défiler = on
                # laisse l'événement au menu, et le test ne dépend pas de
                # l'instant où Qt décide d'afficher la barre.
                if barre is None or barre.maximum() <= 0:
                    return False
                crans = e.angleDelta().y() / 120.0
                barre.setValue(int(barre.value() - crans * 3 * max(1, barre.singleStep())))
                return True
            w = w.parentWidget()
        return False

    def _dispatch_to_widget(self, event, action):
        """Achemine l'événement vers le bon widget enfant de la QWidgetAction."""
        w = action.defaultWidget()
        if not w:
            return
        # widgetAt(global) est la méthode la plus fiable : ne dépend d'aucun
        # mapping de coordonnées et ignore le mouse-grab du menu.
        try:
            gpos = event.globalPosition().toPoint()
        except AttributeError:
            return
        target = QApplication.widgetAt(gpos)
        # Fallback si widgetAt ne trouve rien (widget caché / hors écran)
        if target is None or target is self:
            local = w.mapFromGlobal(gpos)
            target = w.childAt(local) or w
        if target is None:
            return
        if isinstance(target, QPushButton):
            if event.type() == QEvent.Type.MouseButtonRelease:
                if event.button() == Qt.MouseButton.LeftButton:
                    target.click()
                elif event.button() == Qt.MouseButton.RightButton:
                    if target.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu:
                        target.customContextMenuRequested.emit(
                            target.mapFromGlobal(gpos)
                        )
        else:
            local_f = QPointF(target.mapFromGlobal(gpos))
            synthetic = QMouseEvent(
                event.type(), local_f, event.globalPosition(),
                event.button(), event.buttons(), event.modifiers(),
            )
            QApplication.sendEvent(target, synthetic)


# ─────────────────────────────────────────────────────────────────────────────
# VUE « CURSEURS » (canaux bruts) - habillage
# ─────────────────────────────────────────────────────────────────────────────
# La couleur dit CE QUE fait le canal, l'intensité dit QUI le pilote :
# terne = calculé par le moteur, vif = forcé à la main. Sur une barre de 165
# canaux, c'est ce qui permet de retrouver « le rouge » ou « le pan » d'un coup
# d'oeil sans lire les libellés un par un.
_TEINTE_CANAL = {
    "R": "#ff5252", "G": "#4ade80", "B": "#4d8dff", "W": "#f0f0f0",
    "Ambre": "#ffb340", "Orange": "#ff8a3d", "UV": "#a06bff", "Lime": "#c6ff4d",
    "C": "#4ddbff", "M": "#ff5ce0", "Y": "#ffe14d",
    "Dim": "#ffd166", "Strobe": "#ff6b6b", "Shutter": "#ff6b6b", "DimStrobe": "#ffb347",
    "Pan": "#00d4ff", "PanFine": "#0e8fac", "Tilt": "#00d4ff", "TiltFine": "#0e8fac",
    "Gobo1": "#b388ff", "Gobo2": "#b388ff", "Gobo1Rot": "#8c68d0",
    "Prism": "#7fd7ff", "PrismRot": "#5fb0d8",
    "Focus": "#8fa6c8", "Zoom": "#8fa6c8", "Iris": "#8fa6c8",
    "ColorWheel": "#ff9de0", "CTO": "#ffcf9e", "CTB": "#9ecbff",
    "Effects": "#c8a0ff", "Speed": "#9a9a9a", "Mode": "#9a9a9a",
    "Smoke": "#bdbdbd", "Fan": "#bdbdbd", "Reset": "#ff7043",
    "Spark": "#ffcc33", "Flame": "#ff5511",
    "Preset1": "#00cc99", "Preset2": "#00b389",
    "Preset3": "#009a78", "Preset4": "#008168",
    # Gris franc et non anthracite : c'est justement sur ces canaux-là qu'on
    # force à la main, et un liseré « forcé » en #4a4a4a ne se voyait pas.
    "Unused": "#7f8891",
}
_TEINTE_DEFAUT = "#00d4ff"

# Nom affiché d'un type de canal, quand la fixture n'a pas de libellé
# constructeur (`channel_labels`). Volontairement dans le vocabulaire des
# notices de fixtures - « Pan Fine », « Gobo Rot », « Color Wheel » - plutôt que
# traduit : c'est écrit ainsi sur les appareils et dans leurs manuels, dans les
# cinq langues de l'app. À ne pas confondre avec `CHANNEL_DISPLAY`, qui abrège
# pour les listes serrées (« PanF ») ; ici on a la place de lire.
_NOM_CANAL = {
    "R": "Red", "G": "Green", "B": "Blue", "W": "White",
    "Ambre": "Amber", "Orange": "Orange", "UV": "UV", "Lime": "Lime",
    "C": "Cyan", "M": "Magenta", "Y": "Yellow",
    "Dim": "Dimmer", "Dim2": "Dimmer 2", "Strobe": "Strobe", "Shutter": "Shutter",
    "DimStrobe": "Dimmer + Strobe",
    "Pan": "Pan", "PanFine": "Pan Fine", "Tilt": "Tilt", "TiltFine": "Tilt Fine",
    "Gobo1": "Gobo", "Gobo1Rot": "Gobo Rot", "Gobo2": "Gobo 2",
    "Prism": "Prism", "PrismRot": "Prism Rot",
    "Focus": "Focus", "Zoom": "Zoom", "Iris": "Iris",
    "ColorWheel": "Color Wheel", "CTO": "CTO", "CTB": "CTB",
    "Effects": "Effects", "Speed": "Speed", "Mode": "Mode", "Reset": "Reset",
    "Smoke": "Smoke", "Fan": "Fan",
    "Spark": "Spark", "Flame": "Flame", "Unused": "-",
    "Preset1": "Preset 1", "Preset2": "Preset 2",
    "Preset3": "Preset 3", "Preset4": "Preset 4",
}


def _nom_lisible(ctype):
    """« PanFine » → « Pan Fine ». Repli en coupant le chameau pour les types
    qui arriveraient d'un import sans passer par la table."""
    nom = _NOM_CANAL.get(ctype)
    if nom:
        return nom
    coupe = ''.join(f" {c}" if (c.isupper() and i) else c
                    for i, c in enumerate(str(ctype)))
    return ' '.join(coupe.split())


def _rgba_hex(hexcol, alpha):
    """« #ff5252 » + 0.22 → « rgba(255,82,82,0.22) ».

    ⚠️ Toujours passer par ici pour teinter : concaténer un suffixe alpha à une
    couleur courte (« #555 » + « 55 ») produit « #55555 », que Qt refuse en
    répétant `parseHexColor: Unknown color name` à chaque ligne de canal.
    """
    h = hexcol.lstrip('#')
    if len(h) == 3:
        h = ''.join(c * 2 for c in h)
    return f"rgba({int(h[0:2], 16)},{int(h[2:4], 16)},{int(h[4:6], 16)},{alpha})"


_CANAL_ATTR_SIMPLE = {
    "UV": "uv", "W": "white_boost", "Ambre": "amber_boost", "Orange": "orange_boost",
    "Zoom": "zoom", "Iris": "iris", "Focus": "focus",
    "Gobo1": "gobo", "Gobo1Rot": "gobo_rotation", "Gobo2": "gobo2",
    "ColorWheel": "color_wheel", "Prism": "prism", "PrismRot": "prism_rotation",
    "Effects": "effects", "Speed": "speed", "Mode": "mode_value",
    "Fan": "fan_speed",
    # Presets : la vue « Curseurs » ecrit donc le MEME attribut que la section
    # Presets du menu. Un seul writer par canal - sans cette entree, le curseur
    # brut passerait par `channel_extras` et les deux chemins divergeraient.
    "Preset1": "preset1", "Preset2": "preset2",
    "Preset3": "preset3", "Preset4": "preset4",
}


def _ecrire_canal_modele(proj, ctype, valeur):
    """Écrit une valeur DMX brute (0-255) dans la propriété qui pilote ce canal.

    C'est le chemin INVERSE de `ArtNetDMX._update_from_projectors_locked`, et
    la raison d'être des curseurs bruts : sans lui, bouger « Pan » en vue
    brute écrivait un forçage (`channel_extras`) qui court-circuite le modèle.
    Le pad Pan du panneau normal restait alors sur l'ancienne position - et
    réciproquement, le pad ne pouvait plus rien bouger puisque le forçage
    gagne. Les deux vues montraient deux vérités différentes du même canal.

    En passant par la propriété, il n'y a plus qu'un seul état : la vue brute
    et la vue métier écrivent au même endroit et se suivent l'une l'autre.

    Renvoie False si le type n'a aucune représentation dans le modèle (Unused,
    CTO, Lime, roues additives…) : l'appelant retombe alors sur le forçage par
    numéro de canal, qui reste le seul moyen d'atteindre ces canaux-là.
    """
    v = max(0, min(255, int(valeur)))

    if ctype in _CANAL_ATTR_SIMPLE:
        setattr(proj, _CANAL_ATTR_SIMPLE[ctype], v)
        return True

    if ctype in ("R", "G", "B"):
        base = getattr(proj, 'base_color', None)
        col  = QColor(base) if base else QColor(0, 0, 0)

        # Sans canal Dim, le moteur n'émet PAS la couleur pure : il émet
        # `base_color x level`, car ce sont les canaux couleur qui portent
        # l'intensité (`_update_from_projectors_locked`, branche « pas de canal
        # Dim »). Écrire seulement la couleur ne ressortait donc jamais telle
        # quelle : à niveau 0 le canal restait à 0 quoi qu'on pousse, à 50 % on
        # n'obtenait que la moitié - et le suivi live ramenait le curseur sous
        # les doigts 0,4 s plus tard (remontée utilisateur, 17/08/2026).
        #
        # L'inverse exact du moteur est ici de replier le niveau dans la
        # couleur : les deux autres composantes gardent EXACTEMENT la valeur
        # qu'elles émettaient, celle qu'on tient sort telle quelle. Rien ne
        # change sur scène, et le curseur tient.
        niveau = int(getattr(proj, 'level', 100) or 0)
        if niveau != 100 and "Dim" not in (getattr(proj, 'dmx_profile', None) or []):
            f = niveau / 100.0
            col = QColor(int(col.red() * f), int(col.green() * f), int(col.blue() * f))
            proj.level = 100

        (col.setRed if ctype == "R" else
         col.setGreen if ctype == "G" else col.setBlue)(v)
        proj.set_color(col)
        proj._manual_color = True     # sinon la mémoire active la réécrit aussitôt
        return True

    if ctype in ("Dim", "Dim2", "Smoke", "Spark", "Flame"):
        # Smoke / Spark / Flame : sur une machine à effet, le débit EST le
        # niveau (branche dédiée du moteur, qui ignore les forçages - d'où le
        # passage obligé par le modèle ici).
        proj.set_level(round(v / 255 * 100))
        return True

    if ctype == "Strobe":
        # Le moteur étale 0-100 % sur 16-250 ; en dessous de 16, strobe éteint.
        # La valeur brute est gardée à côté : sans elle, 255 ressortait 250
        # (plafond de l'étalement) et le suivi live ramenait le curseur à 250
        # sous les doigts - « je le règle à 255, il redescend à 250 ». Le
        # moteur ne l'émet que tant que `strobe_speed` est celle qu'elle a
        # produite : un pad ou un effet qui change la vitesse reprend la main.
        proj.strobe_speed = strobe_speed_from_dmx(v)
        proj.strobe_dmx_raw = v
        return True

    if ctype == "Shutter":
        proj.shutter = (255 - v) if getattr(proj, 'shutter_inverted', False) else v
        return True

    if ctype in ("Pan", "PanFine", "Tilt", "TiltFine"):
        fin  = ctype.endswith("Fine")
        # L'axe du CÂBLAGE n'est pas l'axe du MODÈLE quand le swap est actif,
        # et l'inversion, elle, porte toujours sur l'axe du câblage (le moteur
        # l'applique après le swap). Confondre les deux renvoyait la lyre à
        # l'opposé dès qu'une des deux options était cochée.
        axe_dmx = "pan" if ctype.startswith("Pan") else "tilt"
        axe_mod = axe_dmx
        if getattr(proj, 'pan_tilt_swap', False):
            axe_mod = "tilt" if axe_dmx == "pan" else "pan"
        inverse = getattr(proj, f"{axe_dmx}_invert", False)

        # Le centre calibré (cf. `core.pantilt_offset`) s'ajoute en sortie
        # avant l'inversion : on le retire au retour.
        decal  = pantilt_offset(proj, axe_mod)
        sortie = max(0, min(65535, int(getattr(proj, axe_mod, 32768)) + decal))
        if inverse:
            sortie = 65535 - sortie
        sortie = (sortie & 0xFF00) | v if fin else (sortie & 0x00FF) | (v << 8)
        if inverse:
            sortie = 65535 - sortie
        setattr(proj, axe_mod, max(0, min(65535, sortie - decal)))
        proj._manual_move = True
        return True

    return False


# Types dont `_ecrire_canal_modele` sait faire quelque chose. Sert à choisir la
# voie d'écriture SANS tenter l'écriture pour voir : la vue brute doit savoir
# dès l'affichage si une ligne pilote le modèle (les deux vues restent alors
# d'accord) ou si elle force un canal (état « FORCÉ », rendu par ↺).
_CANAUX_MODELE = set(_CANAL_ATTR_SIMPLE) | {
    "R", "G", "B", "Dim", "Dim2", "Smoke", "Spark", "Flame", "Strobe", "Shutter",
    "Pan", "PanFine", "Tilt", "TiltFine",
}


def _feuille_curseur(plein, teinte):
    """Feuille de style d'un curseur de canal, teintée.

    Partagée par les DEUX vues du menu contextuel - la vue « Curseurs » et le
    panneau métier (Dim, Strobe, UV/Blanc/Ambre, gobo, prisme, réglages
    d'effet) : deux jeux de curseurs côte à côte dans le même menu n'ont aucune
    raison de se ressembler « à peu près ».

    `plein` = valeur menée par l'utilisateur (poignée teintée, remplissage
    franc) ; sinon la variante sourde, que la vue brute donne aux canaux
    qu'elle laisse au moteur.
    """
    if plein:
        remplissage = ("qlineargradient(x1:0,y1:0,x2:1,y2:0,"
                       f"stop:0 {_rgba_hex(teinte, 0.45)},stop:1 {teinte})")
        poignee, bord = teinte, "#0b0b0b"
    else:
        remplissage = ("qlineargradient(x1:0,y1:0,x2:1,y2:0,"
                       f"stop:0 {_rgba_hex(teinte, 0.18)},"
                       f"stop:1 {_rgba_hex(teinte, 0.62)})")
        poignee, bord = "#6e6e6e", "#0b0b0b"
    return (
        "QSlider{background:transparent;}"
        "QSlider::groove:horizontal{background:#141414;height:9px;border-radius:4px;"
        "border:1px solid #2a2a2a;}"
        f"QSlider::sub-page:horizontal{{background:{remplissage};border-radius:4px;}}"
        f"QSlider::handle:horizontal{{background:{poignee};width:12px;height:20px;"
        f"margin:-7px 0;border-radius:3px;border:1px solid {bord};}}"
        f"QSlider::handle:horizontal:hover{{background:{teinte};}}"
    )


class _CurseurCanal(QSlider):
    """Curseur d'un canal DMX, taillé pour une liste longue dans un QMenu.

    Deux écarts volontaires avec QSlider :
      • la molette règle par pas de 5 (Ctrl = 1, Maj = 25) au lieu du pas de
        page, illisible sur 0-255. Elle ne fait défiler la liste que si le
        curseur de souris est AILLEURS que sur un curseur - voir
        `_PersistentMenu._faire_defiler`.
      • un clic sur la barre saute à la valeur cliquée puis enchaîne sur le
        glisser, comme sur un pupitre. Le comportement Qt par défaut (avancer
        d'une page) demande dix clics pour traverser 0→255.
    """

    LARG_POIGNEE = 12
    PAS_MOLETTE  = 5

    def _marquer(self):
        """Horodate le dernier geste : le suivi live laisse la ligne tranquille
        juste après, sinon la valeur ressort sous les doigts entre deux crans."""
        self._touche_a = _time.time()

    def appliquer_molette(self, angle_y, modificateurs):
        """Un cran = PAS_MOLETTE. Appelée aussi par le menu, qui capte la
        molette avant nous (QMenu la traite dans son propre `event()`)."""
        crans = angle_y / 120.0
        if not crans:
            return False
        if modificateurs & Qt.ControlModifier:
            pas = 1
        elif modificateurs & Qt.ShiftModifier:
            pas = 25
        else:
            pas = self.PAS_MOLETTE
        self._marquer()
        self.setValue(max(self.minimum(),
                          min(self.maximum(), self.value() + round(crans * pas))))
        return True

    def wheelEvent(self, e):
        if self.appliquer_molette(e.angleDelta().y(), e.modifiers()):
            e.accept()
        else:
            e.ignore()

    def _valeur_au_x(self, x):
        util = max(1, self.width() - self.LARG_POIGNEE)
        frac = (x - self.LARG_POIGNEE / 2) / util
        frac = max(0.0, min(1.0, frac))
        return self.minimum() + round((self.maximum() - self.minimum()) * frac)

    def _x_de(self, e):
        pos = e.position() if hasattr(e, 'position') else e.pos()
        return pos.x()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.setSliderDown(True)
            self._marquer()
            self.setValue(int(self._valeur_au_x(self._x_de(e))))
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self.isSliderDown():
            self._marquer()
            self.setValue(int(self._valeur_au_x(self._x_de(e))))
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self.isSliderDown():
            self.setSliderDown(False)
            e.accept()
            return
        super().mouseReleaseEvent(e)


_MENU_STYLE = """
QMenu {
    background: #1e1e1e;
    border: 1px solid #3a3a3a;
    border-radius: 6px;
    padding: 6px;
    color: white;
    font-size: 11px;
}
QMenu::item {
    padding: 6px 20px;
    border-radius: 3px;
}
QMenu::item:selected {
    background: #333;
}
QMenu::separator {
    height: 1px;
    background: #3a3a3a;
    margin: 4px 8px;
}
"""


# Couleurs de groupe pour les anneaux indicateurs
_GROUP_COLORS = {
    "face":     "#ff8844",
    "contre":   "#4488ff",
    "douche1":  "#44cc88",
    "douche2":  "#ffcc44",
    "douche3":  "#ff4488",
    "lat":      "#aa55ff",
    "lyre":     "#ff44cc",
    "barre":    "#44aaff",
    "strobe":   "#ffee44",
    "fumee":    "#88aaaa",
    "public":   "#ff6655",
    "groupe_g": "#22ddcc",
    "groupe_h": "#ff7722",
}

# ── Helpers de positionnement ─────────────────────────────────────────────────

def _find_free_canvas_pos(projectors, pref_x, pref_y, min_dist=0.13):
    """Retourne une position (x, y) normalisée libre autour de (pref_x, pref_y).

    Fait une recherche en cercles concentriques jusqu'à trouver un emplacement
    qui ne chevauche pas les fixtures existantes.
    """
    import math as _m
    occupied = [
        (p.canvas_x, p.canvas_y)
        for p in projectors
        if p.canvas_x is not None and p.canvas_y is not None
    ]

    def _clear(x, y):
        return all((x - ox) ** 2 + (y - oy) ** 2 >= min_dist ** 2
                   for ox, oy in occupied)

    pref_x = max(0.05, min(0.95, pref_x))
    pref_y = max(0.05, min(0.95, pref_y))

    if not occupied or _clear(pref_x, pref_y):
        return pref_x, pref_y

    for r in range(1, 20):
        n_angles = max(8, r * 8)
        candidates = []
        for k in range(n_angles):
            angle = 2 * _m.pi * k / n_angles
            nx = max(0.05, min(0.95, pref_x + r * min_dist * _m.cos(angle)))
            ny = max(0.05, min(0.95, pref_y + r * min_dist * _m.sin(angle)))
            if _clear(nx, ny):
                candidates.append((nx, ny))
        if candidates:
            return min(candidates, key=lambda p: (p[0] - pref_x) ** 2 + (p[1] - pref_y) ** 2)

    return pref_x, pref_y  # Dernier recours


# ── FixtureCanvas ─────────────────────────────────────────────────────────────

# Viser une lyre en glissant la souris sur son faisceau ou son corps dans le
# plan 2D. Désactivé : le geste entrait sans cesse en conflit avec la simple
# sélection de projecteurs - un clic un peu appuyé déplaçait le faisceau au
# lieu de sélectionner. Le pan/tilt reste réglable au contrôleur, aux faders
# et dans les propriétés du projecteur.
# Repasser à True suffit à tout réactiver : rien d'autre n'a été supprimé.
BEAM_MOUSE_AIM = False


class _PanTiltFloater(QFrame):
    """Panneau flottant Pan/Tilt qui s'accroche à une Moving Head dans le canvas."""

    closed = Signal()

    def __init__(self, canvas):
        super().__init__(canvas)
        self._canvas  = canvas
        self._targets = []   # liste de Projector à contrôler

        self.setWindowFlags(Qt.SubWindow)
        self.setStyleSheet("""
            _PanTiltFloater, QFrame {
                background: #0e0e0e;
                border: 1px solid #00d4ff44;
                border-radius: 8px;
            }
        """)
        self.setStyleSheet(
            "background:#0e0e0e; border:1px solid #00d4ff55; border-radius:8px;"
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(6)

        # Header
        hdr = QHBoxLayout()
        lbl = QLabel("Pan / Tilt")
        lbl.setFont(QFont("Segoe UI", 9, QFont.Bold))
        lbl.setStyleSheet("color:#00d4ff; background:transparent; border:none;")
        hdr.addWidget(lbl)
        hdr.addStretch()
        self._lbl_vals = QLabel("P:128  T:128")
        self._lbl_vals.setFont(QFont("Segoe UI", 8))
        self._lbl_vals.setStyleSheet("color:#444; background:transparent; border:none;")
        hdr.addWidget(self._lbl_vals)
        btn_close = QPushButton("✕")
        btn_close.setFixedSize(16, 16)
        btn_close.setStyleSheet(
            "QPushButton{background:transparent;color:#444;border:none;font-size:10px;}"
            "QPushButton:hover{color:#f44336;}"
        )
        btn_close.clicked.connect(self.hide_floater)
        hdr.addWidget(btn_close)
        lay.addLayout(hdr)

        # Pad XY
        self._pad = PanTiltPad(128, 128)
        self._pad.changed.connect(self._on_changed)
        lay.addWidget(self._pad, 0, Qt.AlignHCenter)

        # Presets compacts
        self._presets = _load_presets()
        preset_row = QHBoxLayout()
        preset_row.setSpacing(4)
        colors = ["#00d4ff", "#ff9800", "#4CAF50", "#e91e63", "#9c27b0", "#ff5722"]
        for i, pr in enumerate(self._presets[:6]):
            c = QColor(colors[i % len(colors)])
            b = QPushButton(pr["name"])
            b.setFixedHeight(20)
            b.setStyleSheet(
                f"QPushButton{{background:#1a1a1a;color:{c.name()};"
                f"border:1px solid {c.name()}44;border-radius:3px;font-size:9px;}}"
                f"QPushButton:hover{{border-color:{c.name()};}}"
            )
            b.clicked.connect(lambda _, p=pr: self._apply_preset(p))
            preset_row.addWidget(b)
        lay.addLayout(preset_row)

        # Bouton centre
        btn_center = QPushButton(tr("pdf_center"))
        btn_center.setFixedHeight(22)
        btn_center.setStyleSheet(
            "QPushButton{background:#1a1a1a;color:#555;border:1px solid #222;"
            "border-radius:4px;font-size:9px;}"
            "QPushButton:hover{color:#00d4ff;border-color:#00d4ff44;}"
        )
        btn_center.clicked.connect(lambda: self._apply_preset({"pan": 32768, "tilt": 32768}))
        ctr_row = QHBoxLayout()
        ctr_row.setSpacing(4)
        ctr_row.addWidget(btn_center, 1)

        lay.addLayout(ctr_row)

        self.adjustSize()
        self.hide()

    def show_for(self, idx, canvas_pos):
        """Affiche le floater près de la fixture idx."""
        lyre_sel = self._ordered_lyre_targets()
        if len(lyre_sel) >= 2:
            projs = lyre_sel
        else:
            projs = self.get_group_projs(idx)

        self._targets = projs
        if projs:
            pan  = getattr(projs[0], 'pan', 32768)
            tilt = getattr(projs[0], 'tilt', 32768)
        else:
            pan, tilt = 32768, 32768

        # Ancrage de la symétrie : visée de chaque lyre à l'ouverture du
        # floater, et valeur du pad correspondante. Sert à calculer le delta.
        self._sym_origin = {id(p): (getattr(p, 'pan', 32768),
                                    getattr(p, 'tilt', 32768)) for p in projs}
        self._sym_pad0 = (pan, tilt)

        self._pad.set_values(pan, tilt)
        self._lbl_vals.setText(f"P:{pan}  T:{tilt}")

        # Positionner à côté de la fixture sans sortir du canvas
        self.adjustSize()
        fw, fh = self.sizeHint().width(), self.sizeHint().height()
        cw, ch = self._canvas.width(), self._canvas.height()
        x = canvas_pos.x() + 20
        y = canvas_pos.y() - fh // 2
        x = max(4, min(x, cw - fw - 4))
        y = max(4, min(y, ch - fh - 4))
        self.move(x, y)
        self.raise_()
        self.show()

    def get_group_projs(self, idx):
        """Retourne tous les Moving Head du même groupe que idx."""
        proj = self._canvas.pdf.projectors[idx]
        group = proj.group
        return [
            p for p in self._canvas.pdf.projectors
            if p.group == group and getattr(p, 'fixture_type', '') in ('Moving Head', 'Laser')
        ] or [proj]

    def _ordered_lyre_targets(self):
        """Retourne les Moving Head sélectionnées dans l'ordre de sélection."""
        pdf = self._canvas.pdf
        ordered = getattr(pdf, 'selected_lamps_ordered', [])
        # Construire le mapping (group, local_idx) → projector
        g_cnt = {}
        proj_map = {}
        for p in pdf.projectors:
            g = p.group; li = g_cnt.get(g, 0); g_cnt[g] = li + 1
            proj_map[(g, li)] = p
        result = []
        seen = set()
        for key in ordered:
            if key in pdf.selected_lamps and key not in seen:
                p = proj_map.get(key)
                if p and getattr(p, 'fixture_type', '') in ('Moving Head', 'Laser'):
                    result.append(p)
                    seen.add(key)
        return result

    def _on_changed(self, pan, tilt):
        _grab_move(self._targets)
        _pdf = self._canvas.pdf
        mir  = (_pdf.sym_mirror_ids(self._targets)
                if getattr(_pdf, 'sym_mode', False) else set())
        if mir:
            pad0   = getattr(self, '_sym_pad0', (pan, tilt))
            origin = getattr(self, '_sym_origin', {})
            d_pan, d_tilt = pan - pad0[0], tilt - pad0[1]
            for p in self._targets:
                p.pan, p.tilt = sym_apply(
                    p, origin.get(id(p), (32768, 32768)),
                    d_pan, d_tilt, id(p) in mir)
        else:
            for p in self._targets:
                p.pan  = pan
                p.tilt = tilt
        self._lbl_vals.setText(f"P:{pan}  T:{tilt}")
        self._canvas.update()
        pdf = self._canvas.pdf
        if hasattr(pdf, '_flush_dmx'):
            pdf._flush_dmx()

    def _apply_preset(self, pr):
        self._pad.set_values(pr["pan"], pr["tilt"], emit=True)

    def hide_floater(self):
        self._targets = []
        self.hide()
        self.closed.emit()


# ─────────────────────────────────────────────────────────────────────────────
# Géométrie du faisceau 2D d'une lyre
# ─────────────────────────────────────────────────────────────────────────────
# Point UNIQUE de la relation (pan, tilt) → cône dessiné. Trois consommateurs en
# dépendent - le rendu (`_draw_fixture`), la prise du faisceau à la souris
# (`_beam_at`) et le ciblage inverse (`_apply_target`) - et ils en avaient
# chacun une version DIFFÉRENTE : on attrapait un faisceau là où rien n'était
# dessiné, et viser un point posait un tilt qui n'y menait pas.
#
# ⚠️ La pointe du cône doit être une fonction CONTINUE de (pan, tilt).
# `beam_len` portait un plancher de 2r : sur un effet de Tilt seul, l'angle ne
# prend que deux valeurs (0° ou 180°, la composante Pan étant nulle) et la
# pointe sautait de +2r à −2r au franchissement du centre, sans jamais passer
# par les positions intermédiaires - « ça bouge, mais c'est tout ou rien ».
# Le biais +0,015 qui traînait sur `fdy` était un pansement sur ce symptôme
# (« évite le battement visuel quand tilt est neutre »).
#
# La longueur part donc de zéro : la pointe vaut `(−fdx, fdy) × k`, fonction
# linéaire de la déflexion, continue par construction. C'est aussi la géométrie
# juste - vue de dessus, une lyre qui vise droit en bas n'a pas de faisceau
# latéral. Le facteur passe de 6 à 10 pour conserver l'amplitude que le plancher
# apportait. Même famille de bug que le faisceau 3D qui sautait à l'horizontale :
# la discontinuité vit dans une BORNE, pas dans la trigonométrie.
_BEAM_K = 10.0          # longueur du cône, en rayons d'icône, à déflexion max
_BEAM_TILT_SPAN = 0.75  # course de tilt représentée : ±0,75·π (= 270°)


def beam_geometry(pan_val, tilt_val, r):
    """(angle en degrés, longueur, demi-largeur) du cône d'une lyre.

    Modèle linéaire indépendant : Pan → X, Tilt → profondeur scène - un cercle
    en pan/tilt donne un cercle à l'écran, un huit donne un huit.
    """
    fdx  = math.sin((pan_val  - 32768) / 32768.0 * math.pi)
    fdy  = math.sin((tilt_val - 32768) / 32768.0 * math.pi * _BEAM_TILT_SPAN)
    defl = math.sqrt(fdx * fdx + fdy * fdy)          # 0..√2
    angle = math.degrees(math.atan2(fdx, fdy)) if defl > 1e-4 else 0.0
    return (angle,
            int(defl / math.sqrt(2) * r * _BEAM_K),
            int(r * 0.5 + defl / math.sqrt(2) * r * 2.0))


def beam_aim(dx, dy, r):
    """Inverse de `beam_geometry` : (pan, tilt) pour poser la pointe sur (dx, dy).

    `dx`/`dy` sont en pixels canvas depuis la lyre, dézoomés. Qt tourne dans le
    sens horaire sur un axe Y vers le bas : la pointe d'un cône de longueur L
    tombe en (−L·sin θ, L·cos θ), d'où le signe sur X. Hors de portée, l'asin
    est borné : la lyre part à sa déflexion maximale dans la bonne direction.
    """
    k = r * _BEAM_K / math.sqrt(2)
    fdx = max(-1.0, min(1.0, -dx / k))
    fdy = max(-1.0, min(1.0,  dy / k))
    pan  = 32768 + int(math.asin(fdx) / math.pi * 32768)
    tilt = 32768 + int(math.asin(fdy) / (math.pi * _BEAM_TILT_SPAN) * 32768)
    return max(0, min(65535, pan)), max(0, min(65535, tilt))


class FixtureCanvas(QWidget):
    """Canvas 2D libre - toutes les fixtures sont dessinees via paintEvent"""

    def __init__(self, pdf, parent=None):
        super().__init__(parent)
        self.pdf = pdf
        self.setFocusPolicy(Qt.ClickFocus)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

        # Mode edition : True dans le dialog Patch DMX, False sur la vue principale
        self._editable = getattr(pdf, '_canvas_editable', True)

        # Mode compact : icones plus petites, sans labels (utilisé dans la vue principale)
        self.compact = False

        # Masquer la barre de statut (n fixtures / vue uniquement) si non nécessaire
        self.show_statusbar = True

        # Mode lecture seule : aucune interaction souris (utilisé dans REC Lumière)
        self._read_only = False
        # Sélection autorisée (clic + lasso) mais aucune édition (drag pan/tilt,
        # menus couleur) : pour un plan « sélecteur » comme dans l'éditeur d'effet.
        self._select_only = False
        # Numéroter les fixtures sélectionnées (1, 2, 3…) dans l'ordre des clics.
        # C'est cet ordre que la cible « Sélection » d'un effet rejoue : sans le
        # voir, impossible de savoir dans quel sens partira un chenillard.
        self.show_selection_order = False

        self._guides      = []   # Smart Guides temporaires pendant le drag

        # ── Piles (totems) ───────────────────────────────────────────
        # Plusieurs appareils sur le MÊME point du plan : un pied, un totem,
        # deux ponts superposés. Rien n'est stocké - une pile, c'est simplement
        # des fixtures qui partagent la même position. Aucun champ nouveau,
        # donc aucune migration des shows ni du patch.
        # Pastilles « nombre d'appareils » posées au dernier paintEvent :
        # [(QRect, [indices])]. Cliquer dessus ouvre la liste des membres.
        self._stack_badges = []
        # Cible d'aimantation pendant un glisser (index), ou None. Déposer un
        # appareil sur un autre les empile au lieu de les écarter.
        self._stack_snap   = None
        # Appareil VISÉ, plus large que l'aimantation : il cesse d'être repoussé
        # par l'anti-chevauchement et s'entoure d'un cercle « lâchez ici ».
        # Sans lui, empiler était impossible - la cible reculait à 32 px alors
        # que l'aimantation n'opère qu'à 13, elle fuyait donc toujours avant
        # d'être atteinte.
        self._stack_hint   = None

        self._drag_index  = None
        self._drag_offset = QPoint()

        # Drag direct du faisceau Pan/Tilt (Moving Head)
        self._beam_drag_idx     = None   # index de la fixture cliquée
        self._beam_drag_start   = None   # QPoint origin du drag
        self._beam_drag_pt0     = None   # (pan0, tilt0) au début du drag
        self._beam_drag_targets = []     # [(proj, pan0, tilt0)] à modifier
        self._beam_drag_mirror  = set()  # {id(proj)} en Pan miroir (⇄ SYM)
        self._drag_starts = {}         # {proj_idx: (norm_x, norm_y)} pour multi-drag
        self._hover_index = None
        self._rubber_origin = None
        self._rubber_rect   = None
        # Beam "en attente" : press sur faisceau sans drag → rubber band prioritaire
        self._pending_beam  = None       # dict {beam_idx, pos, targets} ou None
        self._pt_floater    = _PanTiltFloater(self)

        self._locate_key    = None   # (group, local_idx) en cours de localisation
        self._locate_anim_t = 0.0
        self._locate_timer  = None

        self._target_mode       = False   # Mode ciblage pan/tilt actif
        self._target_cursor_pos = None   # QPoint sous le curseur (pour dessin croix)

        # ── Vue (zoom / déplacement) ────────────────────────────────
        # Le zoom écarte les POSITIONS sans grossir les icônes : c'est ce qui
        # sépare des fixtures serrées. Une loupe classique (painter.scale) les
        # aurait grossies avec l'écart - aussi collées, juste plus grosses.
        # Les positions du modèle (canvas_x/canvas_y, normalisées 0-1) ne sont
        # jamais touchées : le zoom est purement une transformation d'affichage.
        self._zoom      = 1.0
        self._pan       = QPointF(0.0, 0.0)   # décalage en pixels écran
        self._pan_start = None                # (QPoint souris, QPointF pan) pendant un déplacement

    # ── Vue : zoom et déplacement ───────────────────────────────────

    ZOOM_MIN = 1.0
    ZOOM_MAX = 8.0

    def _scene_size(self):
        """Taille du plan à zoom 1, en pixels (repère des positions 0-1)."""
        return max(self.width(), 1), max(self.height(), 1)

    def _norm_to_px(self, nx, ny):
        """Position normalisée 0-1 → pixels écran (zoom + déplacement appliqués)."""
        w, h = self._scene_size()
        return (nx * w * self._zoom + self._pan.x(),
                ny * h * self._zoom + self._pan.y())

    def _px_to_norm(self, px, py):
        """Pixels écran → position normalisée 0-1 (inverse de _norm_to_px)."""
        w, h = self._scene_size()
        return ((px - self._pan.x()) / (w * self._zoom),
                (py - self._pan.y()) / (h * self._zoom))

    def _clamp_pan(self):
        """Empêche de pousser le plan hors du widget (et force pan=0 à zoom 1)."""
        w, h = self._scene_size()
        self._pan.setX(min(0.0, max(w - w * self._zoom, self._pan.x())))
        self._pan.setY(min(0.0, max(h - h * self._zoom, self._pan.y())))

    def set_zoom(self, z, anchor=None):
        """Règle le zoom en gardant fixe le point `anchor` (pixels écran)."""
        z = max(self.ZOOM_MIN, min(self.ZOOM_MAX, float(z)))
        if abs(z - self._zoom) < 1e-6:
            return
        w, h = self._scene_size()
        if anchor is None:
            anchor = QPointF(self.width() / 2.0, self.height() / 2.0)
        nx, ny = self._px_to_norm(anchor.x(), anchor.y())
        self._zoom = z
        self._pan  = QPointF(anchor.x() - nx * w * z, anchor.y() - ny * h * z)
        self._clamp_pan()
        self.update()

    def reset_view(self):
        """Retour au plan entier (zoom 1, sans décalage)."""
        if self._zoom == 1.0 and self._pan.isNull():
            return
        self._zoom = 1.0
        self._pan  = QPointF(0.0, 0.0)
        self.update()

    def wheelEvent(self, event):
        d = event.angleDelta().y()
        if not d:
            super().wheelEvent(event)
            return
        try:
            anchor = QPointF(event.position())
        except (AttributeError, TypeError):
            anchor = QPointF(event.pos())
        # ~1,2× par cran de molette, proportionnel pour un pavé tactile
        self.set_zoom(self._zoom * (1.0015 ** d), anchor)
        event.accept()

    def resizeEvent(self, event):
        # La scène change de taille avec le widget : un décalage valide avant
        # l'agrandissement laisserait sinon une bande vide sur un bord.
        super().resizeEvent(event)
        if self._zoom != 1.0:
            self._clamp_pan()

    # ── Localisation (cercle pulsé) ─────────────────────────────────
    def start_locate(self, group, local_idx):
        """Démarre l'animation de localisation autour d'une fixture (2,5 s)."""
        self._locate_key    = (group, local_idx)
        self._locate_anim_t = 0.0
        if self._locate_timer is None:
            self._locate_timer = QTimer(self)
            self._locate_timer.timeout.connect(self._locate_tick)
        self._locate_timer.start(33)   # ~30 fps

    def _locate_tick(self):
        self._locate_anim_t += 33 / 2500.0   # 2,5 secondes totales
        if self._locate_anim_t >= 1.0:
            self._locate_timer.stop()
            self._locate_key    = None
            self._locate_anim_t = 0.0
        self.update()

    # ── Mode ciblage pan/tilt ───────────────────────────────────────

    def set_target_mode(self, active: bool):
        self._target_mode = active
        self._target_cursor_pos = None
        self.setCursor(Qt.CrossCursor if active else Qt.ArrowCursor)
        self.update()

    def _apply_target(self, pos):
        """Oriente les lyres sélectionnées vers le point pos (pixels canvas).

        Travaille en pixels - même repère que le rendu visuel du faisceau :
        `beam_aim` est l'inverse exact de `beam_geometry`, donc la pointe du
        cône dessiné tombe sur le point cliqué.
        """
        if not self.pdf.selected_lamps:
            return

        tx, ty = float(pos.x()), float(pos.y())
        r = 9 if self.compact else 13   # rayon icône (idem _draw_fixture)

        for i, proj in enumerate(self.pdf.projectors):
            if getattr(proj, 'fixture_type', '') not in ('Moving Head', 'Laser'):
                continue
            group, li = self._local_idx(i)
            if (group, li) not in self.pdf.selected_lamps:
                continue

            lx, ly = self._get_canvas_pos(i)
            dx = tx - lx
            dy = ty - ly   # positif = vers l'avant-scène (bas du canvas)

            dist = math.sqrt(dx * dx + dy * dy)
            if dist < 1:
                continue

            # Allumer la lyre si elle est éteinte (au premier clic)
            if proj.level == 0:
                proj.set_color(QColor("white"), brightness=100)

            # Inverse EXACT de la géométrie du dessin : la pointe du cône
            # tombe sur le point cliqué. Les deux formules d'avant étaient
            # approchées et divergentes (pan sur une course de 135°, tilt sur
            # une rampe linéaire de la distance) : viser le bord du plan
            # posait un tilt dont le faisceau s'arrêtait 40 px trop court.
            #
            # Coordonnées dézoomées : sans ça, viser le même point du plan
            # donnait un tilt différent selon le zoom.
            pan_val, tilt_val = beam_aim(dx / self._zoom, dy / self._zoom, r)
            # Le mode cible ne vise que l'avant-scène : on ne renvoie jamais
            # la lyre vers le fond (tilt < 32768).
            #
            # Le plafond était 49152 (192/255) en dur : le plan 2D ne connaît
            # ni la hauteur de la lyre ni la distance de la piste, et une lyre
            # posée bas (pied, totem) devait dépasser 192 pour éclairer la
            # piste - le ciblage la calait en butée (client FuraxX, 13/11/2026).
            # Désormais : la portée naturelle de `beam_aim` (l'horizontale,
            # ≈ 213/255) et, si elle est réglée, la zone de la lyre
            # (« Limites de mouvement »), seul garde-fou qui connaît le matériel.
            tilt_val = max(32768, tilt_val)
            if not mount_is_hung(proj):
                # Lyre posée : profondeur miroir (cf. dessin du faisceau).
                tilt_val = min(65535, 65536 - tilt_val)
            _t_lo = getattr(proj, 'tilt_min', 0)
            _t_hi = getattr(proj, 'tilt_max', 65535)
            if isinstance(_t_lo, (int, float)) and isinstance(_t_hi, (int, float)) and _t_hi > _t_lo:
                tilt_val = int(max(_t_lo, min(_t_hi, tilt_val)))

            # Appliquer le swap si actif : artnet_dmx va re-swapper, donc on
            # pre-swap ici pour que les bons axes arrivent sur les bons canaux.
            # Pan_invert / tilt_invert sont gérés par artnet_dmx directement -
            # il ne faut PAS les appliquer ici (ce serait une double inversion).
            if getattr(proj, 'pan_tilt_swap', False):
                pan_val, tilt_val = tilt_val, pan_val

            _grab_move((proj,))
            proj.pan  = pan_val
            proj.tilt = tilt_val

        if hasattr(self.pdf, '_flush_dmx'):
            self.pdf._flush_dmx()
        self.update()

    # ── Helpers de position ─────────────────────────────────────────

    def _get_canvas_pos(self, i):
        """Retourne (px, py) en pixels ECRAN pour la fixture i (zoom compris)"""
        px, py = self._norm_to_px(*self._get_norm_pos(i))
        return int(px), int(py)

    def _get_norm_pos(self, i):
        """Retourne la position normalisee (0-1) de la fixture i

        Position stockée si elle existe, sinon la place par défaut du groupe.
        Indépendante du zoom : c'est le repère du modèle.
        """
        proj = self.pdf.projectors[i]
        cx = getattr(proj, 'canvas_x', None)
        cy = getattr(proj, 'canvas_y', None)
        if cx is not None and cy is not None:
            return cx, cy
        group = proj.group
        group_indices = [j for j, p in enumerate(self.pdf.projectors) if p.group == group]
        li = group_indices.index(i) if i in group_indices else 0
        n = len(group_indices)
        pos_fn = _DEFAULT_POSITIONS.get(group, lambda li, n: (0.5, 0.5))
        return pos_fn(li, n)

    def _local_idx(self, i):
        """Retourne (group, local_idx) pour la fixture i"""
        proj = self.pdf.projectors[i]
        group = proj.group
        group_indices = [j for j, p in enumerate(self.pdf.projectors) if p.group == group]
        li = group_indices.index(i) if i in group_indices else 0
        return group, li

    # ── Piles (totems) ──────────────────────────────────────────────
    # Un totem, c'est N appareils sur UN point du plateau, à des hauteurs
    # différentes. Le plan de feu est vu de dessus : ils se superposent, et la
    # hauteur (`fixture_height`) se règle dans la fenêtre 3D, où elle est de
    # toute façon le seul endroit qui la montre.
    #
    # Une pile n'est PAS un objet : c'est une position partagée. Rien à
    # enregistrer, rien à migrer, et défaire une pile revient simplement à en
    # sortir un appareil.

    # Tolérance de regroupement, en unités de plan (0-1). Deux positions à
    # moins de ça sont le même point. Volontairement minuscule - 0,02 % de
    # plan, soit 3 mm en X : l'empilement se fait par AIMANTATION au dépôt
    # (cf. `_stack_snap_target`), qui recopie la position à l'identique. Cette
    # marge n'est là que pour absorber les arrondis d'un aller-retour par la
    # 3D, jamais pour attraper deux appareils simplement voisins.
    _STACK_EPS = 2e-4

    def _stacks(self):
        """{clé de position: [indices]} pour les points portant ≥ 2 appareils.

        Les membres de barre/matrice en sont exclus : leur position est celle
        du bloc, ils se traitent déjà comme un appareil unique ailleurs.
        """
        buckets = {}
        for i, p in enumerate(self.pdf.projectors):
            if getattr(p, 'matrix_id', None) is not None:
                continue
            # Position NON stockée = fixture placée d'office par le canvas :
            # ce n'est pas un empilement voulu. L'écarter ferme aussi la porte
            # au coût quadratique - `_get_norm_pos` reparcourt toute la liste
            # pour retrouver le rang d'une fixture dans son groupe, et cette
            # méthode est appelée à chaque mouvement de souris.
            nx, ny = p.canvas_x, p.canvas_y
            if nx is None or ny is None:
                continue
            buckets.setdefault((round(nx / self._STACK_EPS),
                                round(ny / self._STACK_EPS)), []).append(i)
        return {k: v for k, v in buckets.items() if len(v) > 1}

    def _stack_members(self, i):
        """Les indices empilés avec `i` (lui compris), du plus haut au plus bas.

        Liste vide si `i` est seul sur son point : l'appelant distingue ainsi
        « pas une pile » de « une pile d'un seul appareil », qui n'existe pas.
        """
        p = self.pdf.projectors[i]
        if getattr(p, 'matrix_id', None) is not None:
            return []
        nx, ny = p.canvas_x, p.canvas_y
        if nx is None or ny is None:
            return []
        key = (round(nx / self._STACK_EPS), round(ny / self._STACK_EPS))
        membres = self._stacks().get(key, [])
        if len(membres) < 2:
            return []
        # Du haut vers le bas : c'est l'ordre où on les voit sur le totem, donc
        # celui qu'on attend dans la liste déroulante. Hauteur absente = au sol.
        return sorted(membres,
                      key=lambda j: -float(
                          getattr(self.pdf.projectors[j], 'fixture_height', None) or 0.0))

    def _stack_rep(self, membres):
        """Le membre qui porte le dessin et la pastille. Le plus petit index,
        pour que l'icône ne saute pas d'un appareil à l'autre quand on change
        une hauteur."""
        return min(membres)

    # Rayon de VISÉE, en pixels écran. Volontairement plus grand que l'écart
    # minimum de l'anti-chevauchement (32 px écran, quel que soit le zoom) :
    # c'est ce qui empêche la cible de reculer quand on s'en approche. En
    # dessous de ce rayon, elle est figée et signalée ; sous le rayon d'icône,
    # elle aimante pour de bon.
    _STACK_HINT_PX = 34

    def _stack_snap_target(self, idx, px, py, radius=None):
        """Index de l'appareil sur lequel `idx` s'aimanterait s'il était lâché
        en (px, py), ou None.

        C'est le seul geste qui crée une pile : déposer un appareil sur un
        autre. Sans lui, l'anti-chevauchement écarte les deux et un totem est
        impossible à composer à la souris.
        """
        r = radius if radius is not None else (9 if self.compact else 13)
        best, best_d2 = None, (r * r)
        for j, pj in enumerate(self.pdf.projectors):
            if j == idx or j in self._drag_starts:
                continue
            if getattr(pj, 'matrix_id', None) is not None:
                continue
            # Fixture jamais placée : sa position est recalculée à partir de la
            # composition de son groupe. S'aimanter dessus donnerait une pile
            # qui se déferait toute seule au prochain ajout de projecteur.
            if pj.canvas_x is None or pj.canvas_y is None:
                continue
            jx, jy = self._get_canvas_pos(j)
            d2 = (px - jx) ** 2 + (py - jy) ** 2
            if d2 < best_d2:
                best, best_d2 = j, d2
        return best

    def _matrix_hit(self, px, py):
        """
        Index d'un pixel si (px, py) tombe dans le cadre d'une barre/matrice.

        Sans ça seules les cellules seraient cliquables : entre elles et dans la
        marge du cadre, le clic tombait dans le vide et l'appareil paraissait
        impossible à attraper, alors qu'un PAR se prend n'importe où.
        """
        blocks = {}
        for i, p in enumerate(self.pdf.projectors):
            mid = getattr(p, 'matrix_id', None)
            if mid is None or getattr(p, 'matrix_role', None) == 'master':
                continue
            blocks.setdefault(mid, []).append(i)

        best = None
        _shifts = getattr(self, '_matrix_draw_shift', {}) or {}
        _hidden = getattr(self, '_matrix_hidden', set()) or set()
        for mid, idxs in blocks.items():
            if mid in _hidden:
                continue
            _dx, _dy = _shifts.get(mid, (0.0, 0.0))
            pts = [(q[0] + _dx, q[1] + _dy) for q in
                   (self._get_canvas_pos(i) for i in idxs)]
            xs = [q[0] for q in pts]
            ys = [q[1] for q in pts]
            pad = 10 if self.compact else 12
            if (min(xs) - pad <= px <= max(xs) + pad
                    and min(ys) - pad <= py <= max(ys) + pad):
                # Le pixel le plus proche du clic : Ctrl+clic reste précis
                d, near = min(
                    (((px - q[0]) ** 2 + (py - q[1]) ** 2), i)
                    for i, q in zip(idxs, pts)
                )
                if best is None or d < best[0]:
                    best = (d, near)
        return best[1] if best else None

    def _fixture_at(self, pos):
        """Retourne l'index de la fixture sous pos, ou None"""
        px, py = pos.x(), pos.y()
        for i in range(len(self.pdf.projectors) - 1, -1, -1):
            proj_i = self.pdf.projectors[i]
            # Membres de matrice : traités en bloc plus bas. Le master n'est
            # jamais cliquable (il n'a pas de représentation visuelle).
            if getattr(proj_i, 'matrix_id', None) is not None:
                continue
            cx, cy = self._get_canvas_pos(i)
            ftype = getattr(proj_i, 'fixture_type', 'PAR LED')
            if ftype == "Barre LED":
                _br = 9 if self.compact else 13
                # Point ramené dans le repère de la barre (inverse du dessin).
                _lx, _ly = _bar_local(px - cx, py - cy, _bar_angle_2d(proj_i))
                if abs(_lx) <= int(_br * 2.4) and abs(_ly) <= max(6, int(_br * 0.46)):
                    return i
            elif ftype in ("Machine a fumee", "Machine a brouillard"):
                if abs(px - cx) <= 13 and abs(py - cy) <= 7:
                    return i
            elif ftype in ("Machine a etincelles", "Lance-flamme"):
                if abs(px - cx) <= 11 and abs(py - cy) <= 8:
                    return i
            elif ftype == "Stroboscope":
                _sr = 9 if self.compact else 13
                if abs(px - cx) <= int(_sr * 1.18) and abs(py - cy) <= int(_sr * 0.62):
                    return i
            else:
                if (px - cx) ** 2 + (py - cy) ** 2 <= 13 * 13:
                    # Pile : renvoyer le membre qui PORTE le dessin. Les autres
                    # sont exactement dessous et ne sont jamais peints - sans
                    # ça, le survol et l'étiquette annonceraient un appareil
                    # que rien à l'écran ne représente.
                    _membres = self._stack_members(i)
                    return self._stack_rep(_membres) if _membres else i
        # Les fixtures classiques priment ; sinon on teste les blocs pixel
        return self._matrix_hit(px, py)

    def _beam_at(self, pos):
        """Retourne l'index d'une Moving Head dont le faisceau est sous pos, ou None."""
        import math as _m
        px, py = pos.x(), pos.y()
        r = 9 if self.compact else 13
        TOL = 12  # px de tolérance latérale pour faciliter la prise
        for i in range(len(self.pdf.projectors) - 1, -1, -1):
            proj = self.pdf.projectors[i]
            if getattr(proj, 'fixture_type', '') not in ('Moving Head', 'Laser'):
                continue
            cx, cy = self._get_canvas_pos(i)
            # Même géométrie que le dessin : sans ça on attrape le faisceau
            # là où il n'est pas (l'ancien calcul avait sa propre formule,
            # avec un tilt ramené sur 0..1 au lieu d'un écart au centre -
            # une lyre au repos se voyait attribuer un cône de 71 px).
            pan_angle, beam_len, beam_hw = beam_geometry(
                getattr(proj, 'pan', 32768),
                getattr(proj, 'tilt', 32768), r)

            # Transformer dans le repère local (centré + rotation inverse)
            rad = _m.radians(-pan_angle)
            dx, dy = px - cx, py - cy
            lx =  dx * _m.cos(rad) - dy * _m.sin(rad)
            ly =  dx * _m.sin(rad) + dy * _m.cos(rad)

            # Zone : de la sortie de la fixture jusqu'au bout du faisceau + impact
            base_hw = r // 2
            if 0 < ly <= beam_len + beam_hw + TOL:
                t = max(0.0, min(1.0, (ly - r) / max(1, beam_len - r)))
                hw_at_ly = base_hw + (beam_hw - base_hw) * t
                if abs(lx) <= hw_at_ly + TOL:
                    return i
        return None

    def _build_mh_targets(self, ref_idx):
        """Retourne la liste des Moving Heads à inclure dans un drag pan/tilt.
        Si la fixture ref_idx est dans la sélection multi, retourne toutes les MH sélectionnées.
        Sinon, retourne uniquement cette fixture."""
        proj = self.pdf.projectors[ref_idx]
        group, local_idx = self._local_idx(ref_idx)
        key = (group, local_idx)
        if key in self.pdf.selected_lamps and self.pdf.selected_lamps:
            ordered = getattr(self.pdf, 'selected_lamps_ordered', [])
            g_cnt = {}
            proj_map = {}
            for _p in self.pdf.projectors:
                _g = _p.group; _li = g_cnt.get(_g, 0); g_cnt[_g] = _li + 1
                proj_map[(_g, _li)] = _p
            targets = []
            seen_keys = set()
            for _key in ordered:
                if _key in self.pdf.selected_lamps and _key not in seen_keys:
                    _p = proj_map.get(_key)
                    if _p and getattr(_p, 'fixture_type', '') in ('Moving Head', 'Laser'):
                        targets.append(_p)
                        seen_keys.add(_key)
            for j, _p in enumerate(self.pdf.projectors):
                gj, lj = self._local_idx(j)
                if (gj, lj) in self.pdf.selected_lamps and (gj, lj) not in seen_keys:
                    if getattr(_p, 'fixture_type', '') in ('Moving Head', 'Laser'):
                        targets.append(_p)
        else:
            targets = [proj]
        return targets

    # ── Dessin ─────────────────────────────────────────────────────

    def _get_fill_color(self, proj):
        _solo = getattr(self.pdf, '_kill_display', None)
        if _solo is not None and proj.group not in _solo:
            return QColor("#1a1a1a")   # solo FLASH KILL : coupe hors du groupe tenu
        htp = self.pdf._htp_overrides
        if htp and id(proj) in htp:
            level, color = htp[id(proj)][:2]
            if level > 0 and not proj.muted:
                # ⚠️ `color` est DÉJÀ la couleur ÉMISE : `_compute_htp_overrides`
                # la calcule en `base × niveau / 100`. La remultiplier par
                # `level` - qui vaut 0-100, pas 0-1 - sortait de 0-255 et
                # QColor rendait alors une couleur INVALIDE, c'est-à-dire NOIRE.
                # Une seule mémoire levée sur des fixtures RVB suffisait à le
                # déclencher : le mix additif reconstruit `proj.level` depuis les
                # couleurs et y perd un point d'arrondi, donc à environ une
                # position de fader sur cinq la mémoire dépasse le modèle d'un
                # cran et pose un override. Monter un fader faisait clignoter le
                # plan 2D, et s'arrêter sur une de ces positions (dont 100 %)
                # éteignait les fixtures à l'écran - sorties DMX et 3D correctes,
                # elles ne passent pas par ici.
                _blanc = white_display_color(proj, QColor(color))
                return _blanc if _blanc is not None else QColor(color)
            return QColor("#1a1a1a")
        if proj.muted:
            return QColor("#1a1a1a")
        # Canaux couleur repris à la main (vue « Curseurs ») : ils ne passent
        # plus par `color`/`level`, la fixture restait donc noire à l'écran
        # alors qu'elle sortait du rouge - et sur un PAR sans canal Dim, son
        # niveau vaut 0 en permanence, si bien que le test juste en dessous la
        # déclarait éteinte quoi qu'on règle. À placer AVANT ce test, mais après
        # le mute, qui lui coupe vraiment tout (le moteur zérote alors la
        # fixture entière, forçages compris).
        _forcee = (proj.display_color_override()
                   if hasattr(proj, 'display_color_override') else None)
        if _forcee is not None and (_forcee.red() or _forcee.green() or _forcee.blue()):
            return _forcee
        if proj.level == 0:
            return QColor("#1a1a1a")
        # Strobe visuel : clignotement selon strobe_speed (ou couche « Canal »)
        strobe_spd = displayed_strobe_speed(proj)
        if strobe_spd > 0:
            freq = 1.0 + (strobe_spd / 100.0) * 14.0  # 1 Hz → 15 Hz
            if int(_time.time() * freq * 2) % 2 == 1:
                return QColor("#1a1a1a")  # phase éteinte
        # Gradateur incandescent : couleur ambre chaude proportionnelle au niveau
        # (sauf si une teinte de blanc a été choisie dans le patch)
        if (getattr(proj, 'fixture_type', '') == 'Gradateur'
                and not getattr(proj, 'white_tint', '')):
            br = proj.level / 100.0
            return QColor(255, int(220 * br), int(100 * br))
        # Projecteur blanc (blinder…) : du blanc, quelle que soit la couleur demandée.
        _blanc = white_display_color(proj)
        if _blanc is not None:
            return _blanc

        # Lyre à roue de couleurs : la couleur affichée vient de la POSITION DE
        # LA ROUE, pas de base_color. Une roue est toujours sur un slot - elle
        # ne peut pas être noire. Se fier à base_color affichait la fixture
        # éteinte tant qu'aucune couleur n'avait été posée à la main, alors
        # qu'elle sort bel et bien du blanc.
        # Repli sur la roue générique si la fixture ne déclare pas ses slots
        # (bibliothèque intégrée) : sinon on retombait sur proj.color, noir
        # tant qu'aucune couleur n'avait été posée à la main.
        # Intensité : `emitted_brightness` et non `proj.level`, qui vaut 100 en
        # permanence dès qu'un effet couleur tourne (toute la brillance est
        # alors encodée dans `proj.color`) - une couche RVB sur une lyre à roue
        # s'affichait donc à intensité fixe pendant que la vraie lyre pulsait.
        _cwc = color_wheel_display_color(proj, emitted_brightness(proj))
        if _cwc is not None:
            return _cwc

        _c = QColor(proj.color)
        # Fixture allumée uniquement sur un canal dédié (bloc UV / Ambre du REC
        # Lumière) : son RVB est volontairement à zéro, elle s'afficherait donc
        # ÉTEINTE alors qu'elle éclaire pour de vrai. Teinte d'AFFICHAGE seule :
        # proj.color reste la valeur RVB réellement envoyée en DMX.
        if not (_c.red() or _c.green() or _c.blue()):
            from core import special_tint_color
            return special_tint_color(proj)
        return _c

    def _draw_fixture(self, painter, cx, cy, proj, is_selected, is_hover):
        """Dessine une fixture avec glow, forme adaptee et indicateurs visuels"""
        ftype      = getattr(proj, 'fixture_type', 'PAR LED')
        fill_color = self._get_fill_color(proj)
        r          = 9 if self.compact else 13
        _htp       = self.pdf._htp_overrides
        _htp_e     = _htp.get(id(proj)) if _htp else None
        # `fill_color` vaut déjà la couleur émise, canaux repris à la main
        # compris : une fixture pilotée uniquement par ces canaux-là a un niveau
        # de 0 et s'affichait éteinte. On l'allume sur la couleur, pas sur le
        # niveau, dès qu'elle sort autre chose que du noir.
        _solo      = getattr(self.pdf, '_kill_display', None)
        is_lit     = not proj.muted and (_solo is None or proj.group in _solo) and (
            proj.level > 0
            or (_htp_e is not None and _htp_e[0] > 0)
            or (hasattr(proj, 'display_color_override')
                and proj.display_color_override() is not None
                and (fill_color.red() or fill_color.green() or fill_color.blue())))
        gc         = QColor(_GROUP_COLORS.get(proj.group, "#555555"))

        # Dimensions dérivées de r pour barre et fumee
        barre_hw = int(r * 2.4); barre_hh = max(4, int(r * 0.46))
        fumee_hw = int(r * 0.92); fumee_hh = max(3, int(r * 0.46))

        # ── Halo de lumiere (quand allumee) ─────────────────────
        if is_lit:
            fc      = fill_color
            glow_r  = r + 9 if self.compact else r + 14
            grad    = QRadialGradient(float(cx), float(cy), float(glow_r))
            grad.setColorAt(0.0, QColor(fc.red(), fc.green(), fc.blue(), 110))
            grad.setColorAt(0.5, QColor(fc.red(), fc.green(), fc.blue(), 35))
            grad.setColorAt(1.0, QColor(fc.red(), fc.green(), fc.blue(), 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawEllipse(QPoint(cx, cy), glow_r, glow_r)

        # ── Contour (selection / survol / groupe) ────────────────
        if is_selected:
            pen = QPen(QColor("#00d4ff"), 3)
        elif is_hover:
            pen = QPen(QColor("#cccccc"), 2)
        else:
            pen = QPen(gc, 1)

        painter.setPen(pen)
        painter.setBrush(QBrush(fill_color))

        if ftype in ("Moving Head", "Laser"):
            pan_val  = _htp_e[2] if (_htp_e and len(_htp_e) >= 4) else getattr(proj, 'pan',  32768)
            tilt_val = _htp_e[3] if (_htp_e and len(_htp_e) >= 4) else getattr(proj, 'tilt', 32768)
            # Lyre posée (retournée) : même pan, profondeur inversée - miroir
            # de la géométrie 3D (rotation X de 180° : z → −z).
            if not mount_is_hung(proj):
                tilt_val = 65536 - tilt_val
            pan_angle, beam_len, beam_hw = beam_geometry(
                pan_val, tilt_val, r)
            # Base du cône : au bord de l'icône quand le faisceau est franc,
            # ramenée vers le centre quand il se rétracte - sans quoi un cône
            # plus court que `r` se dessinerait à l'envers (base au-delà de la
            # pointe). Le corps de la lyre, dessiné par-dessus, masque ce qui
            # reste sous l'icône.
            _beam_y0   = min(r, max(1, beam_len // 2))

            # ── Laser : rayons fins en éventail, pas un cône ─────────────
            # Un laser ne fait pas de faisceau large et doux : il trace des
            # TRAITS fins et nets qui finissent en points. C'est ce qui le
            # distingue d'une lyre au premier coup d'œil sur le plan.
            if is_lit and ftype == "Laser":
                painter.save()
                painter.translate(cx, cy)
                painter.rotate(pan_angle)
                fr, fg, fb = fill_color.red(), fill_color.green(), fill_color.blue()
                hr, hg, hb = min(255, fr + 110), min(255, fg + 110), min(255, fb + 110)
                _n_rays = 5
                _spread = max(4, int(beam_hw * 1.9))
                for _k in range(_n_rays):
                    _t  = -1.0 + 2.0 * _k / (_n_rays - 1)
                    _ex = int(_t * _spread)
                    _ey = int(beam_len * (1.0 - 0.10 * abs(_t)))
                    _g  = QLinearGradient(0.0, float(_beam_y0), float(_ex), float(_ey))
                    _g.setColorAt(0.0, QColor(hr, hg, hb, 250))
                    _g.setColorAt(1.0, QColor(fr, fg, fb, 70))
                    _pen = QPen(QBrush(_g), 1.6)
                    _pen.setCapStyle(Qt.RoundCap)
                    painter.setPen(_pen)
                    painter.drawLine(QPointF(0, _beam_y0), QPointF(_ex, _ey))
                    # Point d'impact net au bout de chaque rayon
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QColor(fr, fg, fb, 90))
                    painter.drawEllipse(QPointF(_ex, _ey), 3.2, 3.2)
                    painter.setBrush(QColor(hr, hg, hb, 235))
                    painter.drawEllipse(QPointF(_ex, _ey), 1.6, 1.6)
                painter.restore()

            # Cone de faisceau orienté - gradient lumineux à la source
            if is_lit and ftype != "Laser":
                # 0 = ouvert, 1-15 = motif. `fixture_projects_gobo` ferme la
                # porte aux fixtures SANS optique de projection : sur un PAR LED
                # dont le canal `Gobo1` sert en realite de canal de programme,
                # la valeur ne doit ni dessiner de motif ni assombrir le cone
                # (`haze_alpha`/`alpha_src` ci-dessous en dependent aussi).
                # Meme porte qu'en 3D - cf. `core.fixture_projects_gobo`.
                # Valeur posee par un effet « Canal » d'abord, comme la 3D
                # (`Plan3DWebWindow._to_data`) : sans ca, pendant un effet de
                # gobo, les deux plans montraient deux motifs differents.
                gobo_val = effect_channel_value(proj, 'Gobo1',
                                                getattr(proj, 'gobo', 0)) or 0
                # Forme choisie dans la calibration de la roue si elle existe,
                # sinon découpage symbolique - cf. `core.gobo_display_slot`.
                gobo_idx = (gobo_display_slot(proj, gobo_val)
                            if fixture_projects_gobo(proj) else 0)

                painter.save()
                painter.translate(cx, cy)
                painter.rotate(pan_angle)
                painter.setPen(Qt.NoPen)

                fr, fg, fb = fill_color.red(), fill_color.green(), fill_color.blue()

                # Halo extérieur (large et très doux)
                haze_alpha = 55 if gobo_idx > 0 else 100
                haze_grad = QLinearGradient(0, float(_beam_y0), 0, float(beam_len))
                haze_grad.setColorAt(0.0, QColor(fr, fg, fb, haze_alpha))
                haze_grad.setColorAt(1.0, QColor(fr, fg, fb, 0))
                painter.setBrush(QBrush(haze_grad))
                painter.drawPolygon(QPolygon([
                    QPoint(-beam_hw,          _beam_y0),
                    QPoint( beam_hw,          _beam_y0),
                    QPoint( int(beam_hw * 2.2), beam_len),
                    QPoint(-int(beam_hw * 2.2), beam_len),
                ]))

                # Cône principal
                alpha_src = 90 if gobo_idx > 0 else 195
                beam_grad = QLinearGradient(0, float(_beam_y0), 0, float(beam_len))
                beam_grad.setColorAt(0.0, QColor(fr, fg, fb, alpha_src))
                beam_grad.setColorAt(0.65, QColor(fr, fg, fb, alpha_src // 5))
                beam_grad.setColorAt(1.0, QColor(fr, fg, fb, 0))
                painter.setBrush(QBrush(beam_grad))
                painter.drawPolygon(QPolygon([
                    QPoint(-r // 2, _beam_y0),
                    QPoint( r // 2, _beam_y0),
                    QPoint( beam_hw, beam_len),
                    QPoint(-beam_hw, beam_len),
                ]))

                # Cœur brillant (fin, très lumineux près de la source)
                cr, cg, cb = min(255, fr + 90), min(255, fg + 90), min(255, fb + 90)
                core_hw   = max(1, r // 6)
                core_stop = int(beam_len * 0.65)
                core_grad = QLinearGradient(0, float(_beam_y0), 0, float(core_stop))
                core_grad.setColorAt(0.0, QColor(cr, cg, cb, 240))
                core_grad.setColorAt(1.0, QColor(cr, cg, cb, 0))
                painter.setBrush(QBrush(core_grad))
                painter.drawPolygon(QPolygon([
                    QPoint(-core_hw, _beam_y0),
                    QPoint( core_hw, _beam_y0),
                    QPoint( core_hw, core_stop),
                    QPoint(-core_hw, core_stop),
                ]))

                # Impact au sol
                impact_col = QColor(fill_color)
                impact_col.setAlpha(95)
                iw = beam_hw; ih = max(3, beam_hw // 3)
                painter.setBrush(QBrush(impact_col))
                painter.drawEllipse(QPoint(0, beam_len), iw, ih)

                # Motif gobo dans l'impact - cf. `_draw_gobo_pattern`.
                if gobo_idx > 0:
                    pat_col = QColor(fill_color)
                    pat_col.setAlpha(160)
                    # Rotation continue, valeur DMX = vitesse : meme loi
                    # que la 3D (`animate()`, 2,4 rad/s a 255).
                    _grv = effect_channel_value(
                        proj, 'Gobo1Rot', getattr(proj, 'gobo_rotation', 0)) or 0
                    _grot = (math.degrees(_time.time() * (_grv / 255.0) * 2.4)
                             % 360.0) if _grv > 0 else 0.0
                    _draw_gobo_pattern(painter, gobo_idx, 0, beam_len, iw, ih,
                                       pat_col, _grot)

                painter.restore()
            if ftype == "Laser":
                # ── Laser : boîtier sombre + pictogramme laser + ouverture ──
                # L'ancien boîtier à ailettes, peint dans la couleur du groupe,
                # se lisait comme « un PAR rectangulaire ». Deux signes que tout
                # le monde reconnaît font le travail : le TRIANGLE JAUNE du
                # danger laser, et une OUVERTURE RONDE qui prend la couleur de
                # sortie. Le groupe reste lisible par le liseré.
                lw = int(r * 1.35)
                lh = int(r * 0.80)
                body_g = QLinearGradient(cx, cy - lh, cx, cy + lh)
                body_g.setColorAt(0.0, QColor("#3a3d44"))
                body_g.setColorAt(1.0, QColor("#16181c"))
                painter.setPen(pen if (is_selected or is_hover) else QPen(gc, 1.6))
                painter.setBrush(QBrush(body_g))
                painter.drawRoundedRect(QRectF(cx - lw, cy - lh, lw * 2, lh * 2), 4, 4)

                # Triangle « danger laser » (jaune, liseré noir)
                tri_cx = cx - lw * 0.42
                tri_h  = lh * 1.25
                tri_w  = tri_h * 1.12
                tri = QPolygonF([
                    QPointF(tri_cx,             cy - tri_h * 0.55),
                    QPointF(tri_cx + tri_w / 2, cy + tri_h * 0.45),
                    QPointF(tri_cx - tri_w / 2, cy + tri_h * 0.45),
                ])
                painter.setPen(QPen(QColor("#111111"), 1))
                painter.setBrush(QColor("#ffd21f"))
                painter.drawPolygon(tri)
                # Étoile du pictogramme, réduite à un point et 4 traits
                painter.setPen(QPen(QColor("#111111"), max(1.0, r * 0.07)))
                _sy = cy + tri_h * 0.12
                _sr = tri_h * 0.17
                painter.drawLine(QPointF(tri_cx - _sr, _sy), QPointF(tri_cx + _sr, _sy))
                painter.drawLine(QPointF(tri_cx, _sy - _sr), QPointF(tri_cx, _sy + _sr))
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#111111"))
                painter.drawEllipse(QPointF(tri_cx, _sy), _sr * 0.45, _sr * 0.45)

                # Ouverture de sortie : ronde, dans la couleur émise
                ap_cx = cx + lw * 0.45
                ap_r  = lh * 0.48
                if is_lit:
                    _glow = QRadialGradient(ap_cx, float(cy), ap_r * 2.6)
                    _gc = QColor(fill_color); _gc.setAlpha(150)
                    _glow.setColorAt(0.0, _gc)
                    _gc0 = QColor(fill_color); _gc0.setAlpha(0)
                    _glow.setColorAt(1.0, _gc0)
                    painter.setBrush(QBrush(_glow))
                    painter.drawEllipse(QPointF(ap_cx, cy), ap_r * 2.6, ap_r * 2.6)
                painter.setPen(QPen(QColor("#0a0a0a"), 1.2))
                painter.setBrush(QBrush(fill_color if is_lit else QColor("#22252b")))
                painter.drawEllipse(QPointF(ap_cx, cy), ap_r, ap_r)
                if is_lit:
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QColor(255, 255, 255, 210))
                    painter.drawEllipse(QPointF(ap_cx, cy), ap_r * 0.38, ap_r * 0.38)
            else:
                # ── Lyre / Moving Head ───────────────────────────────────────────────
                # Posée au sol (RX du plan 3D ≈ 180°) : dessin retourné, socle
                # en bas. Restauré après la tête (cf. `_flip_restore`).
                _flip_restore = not mount_is_hung(proj)
                if _flip_restore:
                    painter.save()
                    painter.translate(cx, cy)
                    painter.scale(1, -1)
                    painter.translate(-cx, -cy)
                lr          = int(r * 1.4)
                yoke_top_hw = int(lr * 0.88)
                yoke_bot_hw = int(lr * 0.54)
                bar_t       = max(3, int(lr * 0.26))
                arm_t_top   = max(3, int(lr * 0.26))
                arm_t_bot   = max(2, int(lr * 0.20))
                arm_bot_y   = cy + int(lr * 0.08)
                head_r      = int(lr * 0.46)
                head_cy     = arm_bot_y
                pivot_r     = max(2, int(lr * 0.17))
                lens_ring_r = int(lr * 0.30)
                lens_dot_r  = max(1, int(lr * 0.15))

                # Barre de fixation (accroche truss)
                bar_g = QLinearGradient(cx, cy - lr, cx, cy - lr + bar_t)
                bar_g.setColorAt(0.0, gc.lighter(162))
                bar_g.setColorAt(1.0, gc.darker(132))
                painter.setBrush(QBrush(bar_g))
                painter.setPen(pen)
                painter.drawRoundedRect(cx - yoke_top_hw, cy - lr,
                                        yoke_top_hw * 2, bar_t,
                                        bar_t // 2, bar_t // 2)

                # Bras gauche (trapèze) avec gradient latéral métallique
                arm_left = QPolygon([
                    QPoint(cx - yoke_top_hw,             cy - lr + bar_t),
                    QPoint(cx - yoke_top_hw + arm_t_top, cy - lr + bar_t),
                    QPoint(cx - yoke_bot_hw + arm_t_bot, arm_bot_y),
                    QPoint(cx - yoke_bot_hw,             arm_bot_y),
                ])
                arm_lg = QLinearGradient(cx - yoke_top_hw, 0,
                                         cx - yoke_top_hw + arm_t_top * 2, 0)
                arm_lg.setColorAt(0.0, gc.darker(138))
                arm_lg.setColorAt(0.4, gc.lighter(128))
                arm_lg.setColorAt(1.0, gc.darker(122))
                painter.setBrush(QBrush(arm_lg))
                painter.drawPolygon(arm_left)

                # Bras droit (trapèze) avec gradient latéral métallique
                arm_right = QPolygon([
                    QPoint(cx + yoke_top_hw - arm_t_top, cy - lr + bar_t),
                    QPoint(cx + yoke_top_hw,             cy - lr + bar_t),
                    QPoint(cx + yoke_bot_hw,             arm_bot_y),
                    QPoint(cx + yoke_bot_hw - arm_t_bot, arm_bot_y),
                ])
                arm_rg = QLinearGradient(cx + yoke_top_hw - arm_t_top * 2, 0,
                                         cx + yoke_top_hw, 0)
                arm_rg.setColorAt(0.0, gc.darker(122))
                arm_rg.setColorAt(0.6, gc.lighter(128))
                arm_rg.setColorAt(1.0, gc.darker(138))
                painter.setBrush(QBrush(arm_rg))
                painter.drawPolygon(arm_right)

                # Points pivot (vis de rotation)
                painter.setPen(QPen(gc.darker(160), 1))
                painter.setBrush(QBrush(gc.lighter(195)))
                painter.drawEllipse(QPoint(cx - yoke_bot_hw + arm_t_bot // 2, head_cy),
                                    pivot_r, pivot_r)
                painter.drawEllipse(QPoint(cx + yoke_bot_hw - arm_t_bot // 2, head_cy),
                                    pivot_r, pivot_r)

                # Tête (cercle - la tête de la lyre)
                head_grad = QRadialGradient(
                    float(cx - head_r * 0.28), float(head_cy - head_r * 0.28),
                    float(head_r * 1.5))
                head_grad.setColorAt(0.0, fill_color.lighter(165))
                head_grad.setColorAt(0.55, fill_color)
                head_grad.setColorAt(1.0, fill_color.darker(155))
                painter.setPen(pen)
                painter.setBrush(QBrush(head_grad))
                painter.drawEllipse(QPoint(cx, head_cy), head_r, head_r)

                # Anneau réflecteur
                painter.setPen(QPen(fill_color.darker(180), max(1, int(lr * 0.09))))
                painter.setBrush(Qt.NoBrush)
                painter.drawEllipse(QPoint(cx, head_cy), lens_ring_r, lens_ring_r)

                # Lentille sombre
                lens_g = QRadialGradient(float(cx), float(head_cy), float(lens_dot_r * 2.5))
                lens_g.setColorAt(0.0, fill_color.darker(100))
                lens_g.setColorAt(1.0, fill_color.darker(200))
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(lens_g))
                painter.drawEllipse(QPoint(cx, head_cy), lens_dot_r, lens_dot_r)

                # Point brillant (reflet lentille)
                painter.setBrush(QBrush(QColor(255, 255, 255, 210)))
                hl_r = max(1, int(lens_dot_r * 0.45))
                painter.drawEllipse(
                    QPoint(cx - int(lens_dot_r * 0.35), head_cy - int(lens_dot_r * 0.35)),
                    hl_r, hl_r)
                if _flip_restore:
                    painter.restore()

        elif ftype == "Barre LED":
            # Orientation = RY de la 3D (body_rotation) : pivoter en 2D tourne
            # la 3D et inversement (cf. _bar_angle_2d pour le sens).
            painter.save()
            painter.translate(cx, cy)
            painter.rotate(-_bar_angle_2d(proj))
            painter.drawRoundedRect(QRect(-barre_hw, -barre_hh, barre_hw * 2, barre_hh * 2), 3, 3)
            # Segments internes
            if is_lit:
                seg_col = QColor(fill_color)
                seg_col.setAlpha(160)
                painter.setPen(QPen(seg_col, 1))
                seg_step = max(4, barre_hw * 2 // 4)
                for seg in range(1, 4):
                    sx = -barre_hw + seg * seg_step
                    painter.drawLine(sx, -barre_hh + 1, sx, barre_hh - 1)
            painter.restore()

        elif ftype == "Stroboscope":
            sw = int(r * 1.18)   # demi-largeur boîtier
            sh = int(r * 0.62)   # demi-hauteur boîtier
            m  = 2               # marge intérieure

            # ── Boîtier extérieur (métal sombre) ───────────────────
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor(38, 38, 48)))
            painter.drawRoundedRect(QRect(cx - sw, cy - sh, sw * 2, sh * 2), 3, 3)

            # ── Panneau de flash intérieur ──────────────────────────
            inner_rect = QRect(cx - sw + m, cy - sh + m, sw * 2 - m * 2, sh * 2 - m * 2)
            if is_lit:
                fc2 = fill_color
                ref_g = QRadialGradient(float(cx), float(cy), float(sw))
                ref_g.setColorAt(0.0, QColor(fc2.red(), fc2.green(), fc2.blue(), 230))
                ref_g.setColorAt(0.7, QColor(fc2.red(), fc2.green(), fc2.blue(), 120))
                ref_g.setColorAt(1.0, QColor(fc2.red(), fc2.green(), fc2.blue(),  30))
                painter.setBrush(QBrush(ref_g))
            else:
                painter.setBrush(QBrush(QColor(26, 26, 34)))
            painter.setPen(QPen(QColor(55, 55, 68), 1))
            painter.drawRoundedRect(inner_rect, 2, 2)

            # ── Cellules flash (grille LED) ─────────────────────────
            cols = 3 if self.compact else 4
            rows = 2
            iw   = sw * 2 - m * 2 - 2
            ih   = sh * 2 - m * 2 - 2
            cw   = iw // cols
            ch_  = ih // rows
            cell_r = max(1, min(cw, ch_) // 2 - 1)
            for row in range(rows):
                for col in range(cols):
                    ccx = cx - sw + m + 1 + col * cw + cw // 2
                    ccy = cy - sh + m + 1 + row * ch_ + ch_ // 2
                    if is_lit:
                        cell_c = QColor(
                            min(255, fill_color.red()   + 110),
                            min(255, fill_color.green() + 110),
                            min(255, fill_color.blue()  + 110), 230)
                    else:
                        cell_c = QColor(48, 48, 60)
                    painter.setBrush(QBrush(cell_c))
                    painter.setPen(QPen(QColor(20, 20, 28), 1))
                    painter.drawEllipse(QPoint(ccx, ccy), cell_r, cell_r)

            # ── Vis de fixation (coins) ─────────────────────────────
            if not self.compact:
                painter.setBrush(QBrush(QColor(60, 60, 75)))
                painter.setPen(QPen(QColor(30, 30, 40), 1))
                for vx, vy in [(cx - sw + 3, cy - sh + 3), (cx + sw - 3, cy - sh + 3),
                               (cx - sw + 3, cy + sh - 3), (cx + sw - 3, cy + sh - 3)]:
                    painter.drawEllipse(QPoint(vx, vy), 2, 2)

        elif ftype == "Machine a fumee":
            painter.drawEllipse(QRect(cx - fumee_hw, cy - fumee_hh, fumee_hw * 2, fumee_hh * 2))
            # Nuages de fumee (petits cercles)
            if is_lit:
                smoke_col = QColor(200, 200, 200, 40)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QBrush(smoke_col))
                for ox, oy, sr in [(-7, -10, 5), (0, -12, 6), (7, -10, 5), (-4, -16, 4), (4, -16, 4)]:
                    painter.drawEllipse(QPoint(cx + ox, cy + oy), sr, sr)

        elif ftype == "Machine a brouillard":
            # Même corps que la fumée, nappe différente : une brume ne fait pas
            # de volutes, elle NOIE l'espace. D'où des bandes larges et basses
            # au lieu des petits nuages qui montent - c'est ce qui distingue
            # les deux machines d'un coup d'œil sur le plan.
            painter.drawEllipse(QRect(cx - fumee_hw, cy - fumee_hh, fumee_hw * 2, fumee_hh * 2))
            if is_lit:
                painter.setPen(Qt.NoPen)
                for oy, hw, a in ((-6, 13, 38), (-10, 17, 26), (-14, 21, 16)):
                    painter.setBrush(QBrush(QColor(214, 226, 236, a)))
                    painter.drawEllipse(QRect(cx - hw, cy + oy - 3, hw * 2, 7))

        elif ftype == "Machine a etincelles":
            # Boîtier trapu + gerbe. La gerbe MONTE avec le niveau : à 20 % c'est
            # une étincelle de confort, à 100 % une colonne de plusieurs mètres.
            # La différence doit se voir sur le plan, sinon le plan ment sur ce
            # qui va se passer sur le plateau.
            #
            # ⚠️ Motif FIXE, jamais tiré au hasard : `paintEvent` est rappelé à
            # chaque rafraîchissement, un aléa scintillerait sans rapport avec
            # la machine.
            _sw = max(4, int(r * 0.78)); _sh = max(3, int(r * 0.52))
            painter.setBrush(QBrush(QColor(42, 39, 30)))
            painter.drawRoundedRect(QRect(cx - _sw, cy - _sh, _sw * 2, _sh * 2), 3, 3)
            if is_lit:
                _lvl = max(0.0, min(1.0, getattr(proj, 'level', 0) / 100.0))
                _h   = int(6 + 26 * _lvl)
                painter.setPen(Qt.NoPen)
                for _dx, _f, _rad in ((0, 1.00, 2), (-3, 0.86, 2), (3, 0.86, 2),
                                      (-6, 0.62, 2), (6, 0.62, 2),
                                      (-2, 0.46, 1), (2, 0.46, 1),
                                      (-8, 0.30, 1), (8, 0.30, 1)):
                    _y = cy - _sh - int(_h * _f)
                    painter.setBrush(QBrush(QColor(
                        255, 235 - int(70 * _f), 90, int(70 + 150 * (1.0 - _f)))))
                    painter.drawEllipse(QPoint(cx + int(_dx * (0.5 + _lvl)), _y),
                                        _rad, _rad)

        elif ftype == "Lance-flamme":
            # Trois langues emboîtées, de la plus large et rouge à la plus fine
            # et jaune : c'est ce dégradé qui fait lire « flamme » et non
            # « cône de lumière orange ». Hauteur pilotée par le niveau, comme
            # la gerbe d'étincelles.
            _sw = max(3, int(r * 0.60)); _sh = max(3, int(r * 0.48))
            painter.setBrush(QBrush(QColor(48, 33, 28)))
            painter.drawRoundedRect(QRect(cx - _sw, cy - _sh, _sw * 2, _sh * 2), 3, 3)
            if is_lit:
                _lvl  = max(0.0, min(1.0, getattr(proj, 'level', 0) / 100.0))
                _h    = int(8 + 30 * _lvl)
                _w    = max(3, int(4 + 6 * _lvl))
                _base = cy - _sh
                painter.setPen(Qt.NoPen)
                for _fw, _fh, _col in ((_w, _h, QColor(255, 70, 10, 150)),
                                       (max(2, int(_w * 0.62)), int(_h * 0.72),
                                        QColor(255, 150, 20, 190)),
                                       (max(1, int(_w * 0.30)), int(_h * 0.42),
                                        QColor(255, 235, 140, 220))):
                    _pth = QPainterPath()
                    _pth.moveTo(cx - _fw, _base)
                    _pth.quadTo(cx - _fw, _base - _fh * 0.6, cx, _base - _fh)
                    _pth.quadTo(cx + _fw, _base - _fh * 0.6, cx + _fw, _base)
                    _pth.closeSubpath()
                    painter.setBrush(QBrush(_col))
                    painter.drawPath(_pth)

        elif ftype == "Gradateur":
            painter.drawEllipse(QPoint(cx, cy), r, r)
            # Lettre "T" (TRAD) au centre pour distinguer d'un PAR LED
            if not self.compact:
                t_font = painter.font()
                t_font.setPixelSize(max(7, r - 3))
                t_font.setBold(True)
                painter.setFont(t_font)
                painter.setPen(QPen(QColor(30, 20, 0, 200), 1))
                painter.drawText(QRect(cx - r, cy - r, r * 2, r * 2),
                                 Qt.AlignCenter, "T")

        else:  # PAR LED (defaut)
            painter.drawEllipse(QPoint(cx, cy), r, r)

        # ── Croix mute ──────────────────────────────────────────
        if proj.muted:
            painter.setPen(QPen(QColor("#ff4444"), 2))
            painter.drawLine(cx - 5, cy - 5, cx + 5, cy + 5)
            painter.drawLine(cx + 5, cy - 5, cx - 5, cy + 5)

    def _draw_hover_card(self, painter, cx, cy, proj):
        """Tooltip flottant avec infos de la fixture survolee"""
        gd = {}
        if hasattr(self.pdf, 'main_window') and hasattr(self.pdf.main_window, 'GROUP_DISPLAY'):
            gd = self.pdf.main_window.GROUP_DISPLAY
        ftype = getattr(proj, 'fixture_type', 'PAR LED')
        # Barre/matrice : on survole un PIXEL, mais l'adresse à montrer est
        # celle de l'appareil, comme dans le patch (CH 53), pas celle du pixel
        # sous la souris (CH 75) - remontée Discord du 20/11/2026.
        addr = proj.start_address
        _mid = getattr(proj, 'matrix_id', None)
        if _mid is not None:
            addr = min(getattr(p, 'start_address', addr) for p in self.pdf.projectors
                       if getattr(p, 'matrix_id', None) == _mid)
        lines = [
            (proj.name or proj.group).split(" · ")[0] if _mid is not None else (proj.name or proj.group),
            f"{ftype}  ·  {gd.get(proj.group, proj.group)}",
            tr("pdf3_021", a=getattr(proj,'universe',0)+1, start_address=addr, level=proj.level) + ("  (mute)" if proj.muted else ""),
        ]
        card_w, line_h = 178, 15
        card_h = len(lines) * line_h + 14
        # Positionner à droite de la fixture; basculer à gauche si ça déborde
        if cx + 26 + card_w < self.width() - 4:
            cx_card = cx + 26
        else:
            cx_card = max(4, cx - card_w - 10)
        cy_card = max(6, cy - card_h - 10)

        path = QPainterPath()
        path.addRoundedRect(QRectF(cx_card, cy_card, card_w, card_h), 7, 7)
        painter.fillPath(path, QColor("#1b1b26"))
        painter.setPen(QPen(QColor("#2e2e44"), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)

        painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
        painter.setPen(QColor("#e8e8e8"))
        painter.drawText(
            QRect(cx_card + 10, cy_card + 6, card_w - 20, line_h),
            Qt.AlignLeft, lines[0]
        )
        painter.setFont(QFont("Segoe UI", 8))
        for j, line in enumerate(lines[1:], 1):
            painter.setPen(QColor("#777777"))
            painter.drawText(
                QRect(cx_card + 10, cy_card + 6 + j * line_h, card_w - 20, line_h),
                Qt.AlignLeft, line
            )

    def _matrix_keys_for(self, matrix_id):
        """Toutes les clés (group, local_idx) des membres d'une matrice."""
        keys = []
        g_cnt = {}
        for p in self.pdf.projectors:
            g = p.group
            li = g_cnt.get(g, 0)
            g_cnt[g] = li + 1
            if getattr(p, 'matrix_id', None) == matrix_id:
                keys.append((g, li))
        return keys

    def _selection_rank_map(self):
        """{(groupe, index_local): rang 0-based} à afficher, {} si désactivé."""
        if not getattr(self, 'show_selection_order', False):
            return {}
        if not getattr(self.pdf, 'selected_lamps', None):
            return {}
        fn = getattr(self.pdf, 'selection_rank_map', None)
        if not callable(fn):
            return {}
        try:
            return fn()
        except Exception:
            return {}

    def _flip_label_dy(self, proj):
        """Décalage vers le bas sous une lyre retournée (socle en bas).

        Accrochée, l'icône s'arrête à ~0,54 × lr sous le centre (bas de la
        tête) ; retournée, le socle descend à lr : sans décalage le nom
        touchait l'icône.
        """
        if getattr(proj, 'fixture_type', '') != 'Moving Head' or mount_is_hung(proj):
            return 0
        lr = int((9 if self.compact else 13) * 1.4)
        return lr - int(lr * 0.54) + 1

    def _draw_selection_badge(self, painter, cx, cy, rank):
        """Pastille numérotée SOUS la fixture : sa place dans la sélection.

        Le rang affiché part de 1 (l'utilisateur compte 1, 2, 3…), alors que le
        rang stocké part de 0 comme dans les moteurs d'effet.
        """
        r     = 9 if self.compact else 13
        txt   = str(rank + 1)
        rad   = 7.0 if len(txt) < 2 else 9.0
        bx, by = float(cx), float(cy + r + rad + 1)
        # Fixture posée en bas du plan : basculer la pastille au-dessus plutôt
        # que de la laisser se faire rogner par le bord (ou la barre de statut).
        _bas = self.height() - (22 if getattr(self, 'show_statusbar', True) else 0)
        if by + rad > _bas:
            by = float(cy - r - rad - 1)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 212, 255, 235))
        painter.drawEllipse(QPointF(bx, by), rad, rad)
        painter.setPen(QColor("#04141a"))
        painter.setFont(QFont("Segoe UI", 7, QFont.Bold))
        painter.drawText(QRectF(bx - rad, by - rad, rad * 2, rad * 2),
                         Qt.AlignCenter, txt)

    def _draw_stack_badge(self, painter, cx, cy, n):
        """Pastille « N appareils ici », en HAUT À DROITE de l'icône.

        Pas en bas : c'est la place de la pastille de rang de sélection, et les
        deux peuvent s'afficher en même temps. Elle est aussi le bouton qui
        ouvre la liste des membres (cf. `_stack_badge_at`) - d'où le retour du
        rectangle cliquable, mémorisé par le paintEvent.
        """
        r    = 9 if self.compact else 13
        txt  = str(n)
        rad  = 7.0 if len(txt) < 2 else 9.0
        bx   = float(cx) + r * 0.78
        by   = float(cy) - r * 0.78
        # Rester dans le canvas : sur une fixture collée en haut ou à droite du
        # plan, la pastille sortait du widget et devenait incliquable.
        bx = max(rad + 1, min(self.width()  - rad - 1, bx))
        by = max(rad + 1, min(self.height() - rad - 1, by))
        # Blanc cerné de noir, et surtout PAS une couleur : la pastille se pose
        # sur une fixture allumée, dont la teinte est arbitraire. En ambre elle
        # devenait invisible sur un projecteur en ambre - le cas le plus banal
        # d'un plan de feu. Le liseré sombre la détache aussi d'une fixture
        # blanche. Le cyan est réservé au rang de sélection, en bas de l'icône :
        # deux pastilles peuvent coexister, elles doivent rester distinctes.
        painter.setPen(QPen(QColor("#04141a"), 1.6))
        painter.setBrush(QColor(246, 246, 250, 248))
        painter.drawEllipse(QPointF(bx, by), rad, rad)
        painter.setPen(QColor("#04141a"))
        painter.setFont(QFont("Segoe UI", 7, QFont.Bold))
        painter.drawText(QRectF(bx - rad, by - rad, rad * 2, rad * 2),
                         Qt.AlignCenter, txt)
        # Zone cliquable un peu plus large que le dessin : la pastille est
        # petite et c'est le seul accès aux appareils du dessous.
        _m = 3
        return QRect(int(bx - rad - _m), int(by - rad - _m),
                     int((rad + _m) * 2), int((rad + _m) * 2))

    def _stack_badge_at(self, pos):
        """[indices] de la pile dont la pastille est sous `pos`, ou None."""
        for rect, membres in self._stack_badges:
            if rect.contains(pos):
                return membres
        return None

    def _show_stack_menu(self, global_pos, membres, edit=False):
        if isinstance(membres, _MatrixPile):
            self._build_matrix_stack_menu(
                membres, edit_pos=global_pos if edit else None).exec(global_pos)
            return
        self._build_stack_menu(membres, edit_pos=global_pos if edit else None).exec(global_pos)

    def _build_stack_menu(self, membres, edit_pos=None):
        """Liste déroulante des appareils d'une pile.

        Le plan de feu est vu de dessus : les membres d'un totem sont l'un sur
        l'autre et un seul est atteignable à la souris. C'est ce menu qui donne
        accès aux autres - sans lui, empiler reviendrait à rendre des
        projecteurs impossibles à sélectionner.

        Deux usages, selon le bouton qui l'ouvre :
        - clic gauche (`edit_pos=None`) : choisir un appareil le SÉLECTIONNE ;
        - clic droit (`edit_pos` = position d'ouverture) : choisir un appareil
          le sélectionne PUIS ouvre son menu de réglages. Sans ça, le clic droit
          sur un totem tombait droit sur le gros menu de l'appareil qui porte le
          dessin - les autres n'étaient réglables qu'en passant d'abord par la
          pastille, et rien ne le disait.

        Construit à part de son affichage : c'est ce qui permet d'en vérifier
        le contenu sans ouvrir une boucle d'événements modale.
        """
        menu = QMenu(self)
        menu.setStyleSheet(_MENU_STYLE)

        _titre = menu.addAction(tr("pdf_stack_title", n=len(membres)))
        _titre.setEnabled(False)
        menu.addSeparator()

        _tout = menu.addAction(tr("pdf_stack_all_edit" if edit_pos is not None
                                  else "pdf_stack_all", n=len(membres)))
        _tout.triggered.connect(
            lambda _=False: self._pick_stack(membres, edit_pos))
        menu.addSeparator()

        for j in membres:
            p = self.pdf.projectors[j]
            h = getattr(p, 'fixture_height', None)
            nom = getattr(p, 'name', '') or getattr(p, 'group', '') or f'#{j + 1}'
            # Hauteur ET adresse : c'est ce qui permet de reconnaître lequel est
            # lequel quand quatre appareils portent le même nom.
            det = f"{h:.2f} m" if h is not None else tr("pdf_stack_no_height")
            act = menu.addAction(f"{nom}   ·   {det}   ·   CH {p.start_address}")
            act.triggered.connect(
                lambda _=False, k=j: self._pick_stack([k], edit_pos))

        # Défaire une pile. Le glisser suffit - on choisit un appareil dans la
        # liste, puis on le tire à l'écart - mais rien ne l'annonce, et c'est la
        # première question qui vient une fois le totem composé. L'entrée
        # explicite évite d'avoir à connaître le geste.
        if self._editable:
            menu.addSeparator()
            # Construit avec `menu` pour parent, et non via `addMenu(titre)` :
            # le sous-menu créé par la seconde forme n'est retenu par personne
            # côté Python et se fait ramasser avant l'affichage - l'entrée
            # apparaissait vide.
            sous = QMenu(tr("pdf_stack_unstack"), menu)
            sous.setStyleSheet(_MENU_STYLE)
            menu.addMenu(sous)
            for j in membres:
                p = self.pdf.projectors[j]
                nom = getattr(p, 'name', '') or getattr(p, 'group', '') or f'#{j + 1}'
                sous.addAction(nom).triggered.connect(
                    lambda _=False, k=j: self._unstack(k))

        return menu

    def _unstack(self, idx):
        """Sort un appareil de sa pile et le pose juste à côté.

        À côté, et pas n'importe où : ce qu'on veut voir, c'est qu'il n'est plus
        sur le totem - pas le chercher à l'autre bout du plan. L'écart demandé
        vaut à peu près une largeur d'appareil sur le plateau.
        """
        _ph = getattr(self.pdf, '_push_history_cb', None)
        if callable(_ph):
            _ph()                       # Ctrl+Z doit pouvoir annuler la sortie
        p = self.pdf.projectors[idx]
        px = p.canvas_x if p.canvas_x is not None else 0.5
        py = p.canvas_y if p.canvas_y is not None else 0.5
        p.canvas_x, p.canvas_y = _find_free_canvas_pos(
            self.pdf.projectors, px, py, min_dist=0.035)
        self._select_stack([idx])
        mw = getattr(self.pdf, 'main_window', None)
        if mw and hasattr(mw, 'save_dmx_patch_config'):
            mw.save_dmx_patch_config()
        _rc = getattr(self.pdf, '_refresh_cb', None)
        if callable(_rc):
            _rc()

    def _select_stack(self, membres):
        """Remplace la sélection par ces appareils."""
        keys = [self._local_idx(j) for j in membres]
        self.pdf.selected_lamps = set(keys)
        self.pdf.selected_lamps_ordered = list(keys)
        self.update()
        self._notify_cpb()

    def _pick_stack(self, membres, edit_pos=None):
        """Choix d'un appareil (ou du totem entier) dans la liste d'une pile.

        Sélection seule au clic gauche ; au clic droit, on enchaîne sur le menu
        de réglages, qui vise la sélection qu'on vient de poser.
        """
        self._select_stack(membres)
        if edit_pos is None:
            return
        # Différé : on est dans le `triggered` du menu de la pile, encore en
        # train de se fermer. Ouvrir un second menu modal dans cette pile
        # d'événements le fait apparaître sous celui qui disparaît - même
        # raison que la bascule « canaux bruts » du menu de fixture.
        _idx = self._stack_rep(membres) if len(membres) > 1 else membres[0]
        QTimer.singleShot(
            0, lambda: self.pdf._show_fixture_context_menu(edit_pos, _idx))

    def _matrix_stacks(self, members):
        """[[matrix_id, …]] des barres/matrices SUPERPOSÉES sur le plan.

        Deux barres accrochées l'une au-dessus de l'autre (même X/Z, hauteurs
        différentes - le long d'une tour) tombent au même endroit en vue de
        dessus : la seconde recouvrait la première, qu'on allumait sans la
        voir (remontée de Nico, 04/11/26). Elles se traitent alors comme une
        pile de PAR : un seul bloc dessiné, une pastille « N » qui ouvre la
        liste. Ordre : la plus haute d'abord (ordre du totem).
        """
        boxes = []
        for mid, idxs in members.items():
            pts = [self._get_canvas_pos(i) for i in idxs
                   if getattr(self.pdf.projectors[i], 'matrix_role', None) != 'master']
            if not pts:
                continue
            xs = [q[0] for q in pts]
            ys = [q[1] for q in pts]
            h = max((float(getattr(self.pdf.projectors[i], 'fixture_height', None) or 0.0)
                     for i in idxs), default=0.0)
            boxes.append((mid, min(xs), min(ys), max(xs), max(ys), h))
        out, used, pad = [], set(), 4
        for a in range(len(boxes)):
            if boxes[a][0] in used:
                continue
            grp = [boxes[a]]
            for bc in boxes[a + 1:]:
                if bc[0] in used:
                    continue
                if any(bc[1] - pad <= g[3] and g[1] - pad <= bc[3]
                       and bc[2] - pad <= g[4] and g[2] - pad <= bc[4] for g in grp):
                    grp.append(bc)
            if len(grp) < 2:
                continue
            used.update(g[0] for g in grp)
            grp.sort(key=lambda g: -g[5])
            out.append([g[0] for g in grp])
        return out

    def _build_matrix_stack_menu(self, pile, edit_pos=None):
        """Liste d'une pile de BARRES : comme celle des PAR, mais chaque entrée
        sélectionne une barre entière."""
        menu = QMenu(self)
        menu.setStyleSheet(_MENU_STYLE)
        _titre = menu.addAction(tr("pdf_stack_title", n=len(pile)))
        _titre.setEnabled(False)
        menu.addSeparator()
        members = {}
        for i, p in enumerate(self.pdf.projectors):
            mid = getattr(p, 'matrix_id', None)
            if mid in pile:
                members.setdefault(mid, []).append(i)
        _all = [i for mid in pile for i in members.get(mid, [])]
        menu.addAction(tr("pdf_stack_all_edit" if edit_pos is not None
                          else "pdf_stack_all", n=len(pile))).triggered.connect(
            lambda _=False: self._pick_stack(_all, edit_pos))
        menu.addSeparator()
        for mid in pile:
            idxs = members.get(mid, [])
            if not idxs:
                continue
            p0 = self.pdf.projectors[idxs[0]]
            nom = (getattr(p0, 'name', '') or 'Barre').split(" · ")[0]
            hs = [getattr(self.pdf.projectors[i], 'fixture_height', None) for i in idxs]
            h = next((v for v in hs if v is not None), None)
            det = f"{h:.2f} m" if h is not None else tr("pdf_stack_no_height")
            addr = min(getattr(self.pdf.projectors[i], 'start_address', 1) for i in idxs)
            menu.addAction(f"{nom}   ·   {det}   ·   CH {addr}").triggered.connect(
                lambda _=False, k=list(idxs): self._pick_stack(k, edit_pos))
        return menu

    def _draw_matrix_block(self, painter, indices, sel_rank=None, offset=None):
        """Dessine une matrice/barre comme un bloc cohérent (cadre + nom + cellules)."""
        pixels = []   # (proj, px, py, key)
        master = None
        g_cnt = {}
        # local_idx par groupe (même ordre que _local_idx)
        _li_of = {}
        for j, p in enumerate(self.pdf.projectors):
            g = p.group
            li = g_cnt.get(g, 0)
            g_cnt[g] = li + 1
            _li_of[j] = (g, li)
        base_name = None
        for i in indices:
            proj = self.pdf.projectors[i]
            px, py = self._get_canvas_pos(i)
            key = _li_of[i]
            if base_name is None:
                base_name = (proj.name or "Matrice").split(" · ")[0]
            if getattr(proj, 'matrix_role', None) == 'master':
                master = (proj, px, py, key)
            else:
                pixels.append((proj, px, py, key))
        if not pixels:
            return

        # Barre (une seule rangée) : LED RÉGULIÈREMENT espacées entre le 1er et
        # le dernier pixel, dans l'ordre du câblage. Les positions stockées sont
        # arrondies au pixel d'écran (≈ 3 cm) à chaque passage par le plan 2D :
        # sur une barre de 25 pixels elles tremblaient de ±3 cm en travers et
        # de 8 à 16 cm le long - la barre se dessinait en zigzag, en carrés
        # décalés, au lieu d'un ruban droit (remontée de Nico, 04/11/26).
        _rows = {getattr(pr, 'pixel_row', None) for pr, *_ in pixels}
        _cols = {getattr(pr, 'pixel_col', None) for pr, *_ in pixels}
        if len(pixels) > 2 and (len(_rows) == 1 or len(_cols) == 1) \
                and None not in _rows and None not in _cols:
            pixels.sort(key=lambda t: getattr(t[0], 'pixel_index', 0) or 0)
            (_, ax, ay, _), (_, bx_, by_, _) = pixels[0], pixels[-1]
            _n = len(pixels) - 1
            pixels = [(pr, ax + (bx_ - ax) * k / _n, ay + (by_ - ay) * k / _n, key)
                      for k, (pr, _x, _y, key) in enumerate(pixels)]

        _ox, _oy = offset or (0.0, 0.0)
        if _ox or _oy:
            pixels = [(pr, x + _ox, y + _oy, key) for pr, x, y, key in pixels]
        xs = [p[1] for p in pixels]
        ys = [p[2] for p in pixels]

        # Demi-taille d'une cellule déduite de l'écart réel entre pixels : le
        # bloc reste dense quel que soit le nombre de pixels, et les cellules
        # ne se chevauchent jamais. Plafonné pour rester comparable aux autres
        # fixtures (r = 9 compact / 13 normal).
        _hs_max = 5 if self.compact else 7
        _gaps = []
        for _a in range(len(pixels)):
            for _b in range(_a + 1, len(pixels)):
                _d = max(abs(xs[_a] - xs[_b]), abs(ys[_a] - ys[_b]))
                if _d > 0:
                    _gaps.append(_d)
        # Plancher à 3 (cellule 6 px) : en dessous les pixels sont illisibles.
        # Un léger chevauchement est préférable - une vraie barre LED est un
        # ruban continu, pas des points espacés.
        hs = max(3, min(_hs_max, int(min(_gaps) / 2))) if _gaps else _hs_max
        hsx = hsy = hs
        # Barre (une seule rangée) : ruban continu. Chaque cellule prend tout
        # le pas le long de la barre, et une épaisseur FIXE en travers - avec
        # des cellules carrées, une barre de 32 pixels faisait 6 px d'épaisseur.
        # Tolérance de 3 px : les positions arrondies au pixel d'écran laissent
        # une barre « droite » de travers d'un ou deux pixels.
        _flat_y = len(pixels) > 1 and max(ys) - min(ys) < 3
        _flat_x = len(pixels) > 1 and max(xs) - min(xs) < 3
        if _flat_y or _flat_x:
            _along = sorted(set(xs if _flat_y else ys))
            _steps = [b - a for a, b in zip(_along, _along[1:]) if b - a > 0]
            _half = max(1.0, min(_hs_max, min(_steps) / 2.0)) if _steps else _hs_max
            _thick = 6 if self.compact else 9
            hsx, hsy = (_half, _thick) if _flat_y else (_thick, _half)
        pad = 4
        x0, x1 = min(xs) - hsx - pad, max(xs) + hsx + pad
        y0, y1 = min(ys) - hsy - pad, max(ys) + hsy + pad

        # Garder le bloc DANS le cadre de scène. Le centre d'un pixel peut être
        # posé jusqu'au bord du plan (0..1), donc hors du rectangle de scène
        # qui a une marge : une barre au nez de scène dépassait du cadre
        # (remontée de Nico, 04/11/26). On décale le DESSIN seulement, les
        # positions stockées (et la 3D) ne bougent pas.
        _sr = getattr(self, '_stage_rect', None)
        if not hasattr(self, '_matrix_draw_shift'):
            self._matrix_draw_shift = {}
        self._matrix_draw_shift[getattr(pixels[0][0], 'matrix_id', None)] = (_ox, _oy)
        if _sr is not None:
            def _shift(lo, hi, a, b):
                if hi - lo >= b - a:
                    return (a + b) / 2.0 - (lo + hi) / 2.0
                if lo < a:
                    return a - lo
                if hi > b:
                    return b - hi
                return 0.0
            _dx = _shift(x0, x1, _sr.left() + 2, _sr.right() - 2)
            _dy = _shift(y0, y1, _sr.top() + 2, _sr.bottom() - 2)
            # Retenu pour le clic (_matrix_hit) : on attrape la barre là où
            # elle est DESSINÉE.
            if not hasattr(self, '_matrix_draw_shift'):
                self._matrix_draw_shift = {}
            self._matrix_draw_shift[getattr(pixels[0][0], 'matrix_id', None)] = (_dx + _ox, _dy + _oy)
            if _dx or _dy:
                pixels = [(pr, x + _dx, y + _dy, key) for pr, x, y, key in pixels]
                xs = [x + _dx for x in xs]
                ys = [y + _dy for y in ys]
                x0, x1, y0, y1 = x0 + _dx, x1 + _dx, y0 + _dy, y1 + _dy

        any_sel = any(k in self.pdf.selected_lamps for *_, k in pixels)
        border = QColor("#00d4ff") if any_sel else QColor("#9b6bd6")

        # Couleur de chaque pixel par le MÊME chemin que les autres fixtures :
        # _get_fill_color gère les overrides HTP (moteur de show), le strobe et
        # le mute. Lire proj.color en direct affichait n'importe quoi en
        # restitution, où le niveau ne vient pas de proj.level.
        _htp = self.pdf._htp_overrides
        _solo = getattr(self.pdf, '_kill_display', None)
        fills = []
        lit = []
        for proj, px, py, key in pixels:
            fills.append(self._get_fill_color(proj))
            _e = _htp.get(id(proj)) if _htp else None
            lit.append(not proj.muted
                       and (_solo is None or proj.group in _solo)
                       and (proj.level > 0 or (_e is not None and _e[0] > 0)))

        # Halo quand au moins un pixel est allumé (comme _draw_fixture)
        _on = [c for c, l in zip(fills, lit) if l]
        if _on:
            _ar = sum(c.red()   for c in _on) // len(_on)
            _ag = sum(c.green() for c in _on) // len(_on)
            _ab = sum(c.blue()  for c in _on) // len(_on)
            gcx, gcy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            grad_r = max(x1 - x0, y1 - y0) / 2.0 + (9 if self.compact else 14)
            grad = QRadialGradient(gcx, gcy, grad_r)
            _a = int(110 * len(_on) / len(fills))
            grad.setColorAt(0.0, QColor(_ar, _ag, _ab, _a))
            grad.setColorAt(0.5, QColor(_ar, _ag, _ab, _a // 3))
            grad.setColorAt(1.0, QColor(_ar, _ag, _ab, 0))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawEllipse(QPointF(gcx, gcy), grad_r, grad_r)

        # Cadre + fond léger
        frame = QPainterPath()
        frame.addRoundedRect(QRectF(x0, y0, x1 - x0, y1 - y0), 6, 6)
        painter.fillPath(frame, QColor(155, 107, 214, 22))
        painter.setPen(QPen(border, 1.4))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(frame)

        # Cellules pixel
        for (proj, px, py, key), fill in zip(pixels, fills):
            cell = QRectF(px - hsx, py - hsy, hsx * 2, hsy * 2)
            painter.fillRect(cell, fill)
            sel = key in self.pdf.selected_lamps
            # Cellules très fines (barre de 32 px) : liseré plus léger, sinon
            # le contour mangeait la couleur.
            _thin = min(hsx, hsy) < 2.5
            painter.setPen(QPen(QColor("#00d4ff") if sel else QColor("#3a3a4a"),
                                1.4 if sel else (0.4 if _thin else 0.8)))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(cell)

        # Rang de sélection du bloc = celui de son premier pixel sélectionné.
        # Numéroter chaque pixel noierait la barre sous les chiffres.
        if sel_rank:
            _ranks = [sel_rank[k] for *_, k in pixels if k in sel_rank]
            if _ranks:
                self._draw_selection_badge(painter, int((x0 + x1) / 2), int(y1) - 9,
                                           min(_ranks))

        # Nom + adresse SOUS le bloc, comme les fixtures classiques
        if not self.compact and base_name:
            _cx = int((x0 + x1) / 2)
            painter.setFont(QFont("Segoe UI", 8))
            painter.setPen(QColor("#00d4ff") if any_sel else QColor("#888888"))
            painter.drawText(QRect(_cx - 38, int(y1) + 3, 76, 14),
                             Qt.AlignCenter, base_name[:11])

            # Adresse de l'appareil entier = celle de son premier canal, sur
            # TOUS les membres. `master` ne garde que le dernier rencontré : sur
            # une barre à canaux globaux de tête ET de fin, c'était le « Master
            # 2 » de fin, et le plan affichait l'adresse du 1er pixel (55) au
            # lieu de celle de la barre (53) que montre le patch (20/11/2026).
            _all = [self.pdf.projectors[i] for i in indices]
            _base_addr = min(getattr(p, 'start_address', 1) for p in _all)
            _uni = getattr(_all[0], 'universe', 0) + 1
            painter.setFont(QFont("Segoe UI", 7))
            painter.setPen(QColor("#5f5f5f"))
            painter.drawText(QRect(_cx - 26, int(y1) + 15, 52, 12),
                             Qt.AlignCenter, f"U{_uni} CH {_base_addr}")

        # Le master (canaux globaux Dim/Strobe) n'est PAS dessiné : il fait
        # partie de l'appareil, que le bloc représente déjà. Le montrer en point
        # séparé donnait un repère orphelin à côté de la barre.
        return (x0, y0, x1, y1)

    def paintEvent(self, event):
        """Garde-fou autour du dessin du plan.

        Le corps est dans `_paint` pour que le `QPainter` soit cree ET ferme
        ICI, quoi qu'il arrive. Une exception qui remonte d'un `paintEvent`
        PySide6 est simplement imprimee, mais la traceback retient la frame,
        donc le `QPainter` local reste VIVANT et actif sur le backing store du
        widget : le repaint suivant peint par-dessus un painter jamais ferme et
        le processus finit en segfault. C'est exactement ce qui est arrive en
        3.1.89 (`canvas_x` absent des fixtures par defaut, cf.
        `Projector.__init__`) : quatre AttributeError, puis mort de l'appli.
        Avec le `finally`, le meme bug ne coute plus qu'un plan non dessine et
        une trace dans la console.
        """
        painter = QPainter(self)
        try:
            self._paint(painter, event)
        except Exception as e:
            # Une trace par erreur DISTINCTE : le plan se redessine des dizaines
            # de fois par seconde, la meme panne noierait la console (et le
            # fichier de log) en quelques secondes.
            import traceback
            sig = f"{type(e).__name__}: {e}"
            if sig != getattr(self, '_paint_err_sig', None):
                self._paint_err_sig = sig
                print("[PlanDeFeu] Erreur de dessin du plan :")
                traceback.print_exc()
        finally:
            if painter.isActive():
                painter.end()

    def _paint(self, painter, event):
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)

        W, H = self.width(), self.height()
        SB_H = 22 if getattr(self, 'show_statusbar', True) else 0

        # ── Fond general ─────────────────────────────────────────
        painter.fillRect(self.rect(), QColor("#0a0a0a"))

        # ── Zone scene ───────────────────────────────────────────
        # Le déplacement borne le CENTRE d'une fixture (0,05–0,95 en x, cf.
        # mouseMoveEvent), mais l'icône a un rayon : posée à l'extrémité, elle
        # débordait du rectangle de scène - d'autant plus que la fenêtre est
        # petite, la marge étant en % et le rayon en pixels. Une rangée alignée
        # d'un bord à l'autre sortait donc du cadre. On élargit le TRACÉ jusqu'à
        # englober les icônes extrêmes ; aucune position n'est touchée, et sur
        # une grande fenêtre la marge de 4 % reste la plus serrée des deux.
        _R_ICON = 13
        mx  = max(0, min(int(W * 0.04), int(W * 0.05) - _R_ICON))
        my  = max(0, min(int(H * 0.05), int(H * 0.05) - _R_ICON))
        sw  = W - 2 * mx
        sh  = H - 2 * my - SB_H
        sx, sy = mx, my

        # Le cadre de scène fait partie du plan : il suit le zoom et le
        # déplacement comme les fixtures (calculé ci-dessus à zoom 1).
        if self._zoom != 1.0 or not self._pan.isNull():
            _z = self._zoom
            sx = int(sx * _z + self._pan.x())
            sy = int(sy * _z + self._pan.y())
            sw = int(sw * _z)
            sh = int(sh * _z)

        # Mémorisé pour les barres/matrices, gardées DANS le cadre
        self._stage_rect = QRectF(sx, sy, sw, sh)
        stage_path = QPainterPath()
        stage_path.addRoundedRect(QRectF(sx, sy, sw, sh), 14, 14)
        painter.fillPath(stage_path, QColor("#0d0d0d"))

        # Degrade zone CONTRE (haut, bleu subtil)
        g_top = QLinearGradient(float(sx), float(sy), float(sx), float(sy + sh * 0.30))
        g_top.setColorAt(0.0, QColor(30, 60, 150, 20))
        g_top.setColorAt(1.0, QColor(0,   0,   0,  0))
        painter.fillPath(stage_path, QBrush(g_top))

        # Degrade zone FACE (bas, orange subtil)
        g_bot = QLinearGradient(float(sx), float(sy + sh * 0.70), float(sx), float(sy + sh))
        g_bot.setColorAt(0.0, QColor(0,   0,  0,  0))
        g_bot.setColorAt(1.0, QColor(160, 80, 20, 20))
        painter.fillPath(stage_path, QBrush(g_bot))

        # Grille tres discrete
        painter.setPen(QPen(QColor(255, 255, 255, 7), 1))
        for col in range(1, 4):
            x = sx + col * sw // 4
            painter.drawLine(x, sy + 10, x, sy + sh - 10)
        for row in range(1, 4):
            y = sy + row * sh // 4
            painter.drawLine(sx + 10, y, sx + sw - 10, y)

        # Labels de zone
        painter.setFont(QFont("Segoe UI", 7))
        painter.setPen(QColor("#242424"))
        painter.drawText(QRect(sx, sy + 5,       sw, 14), Qt.AlignHCenter, tr("pdf_canvas_contre_haut"))
        painter.drawText(QRect(sx, sy + sh - 18, sw, 14), Qt.AlignHCenter, tr("pdf_canvas_face_bas"))

        # Bordure scene
        painter.setPen(QPen(QColor("#1c1c1c"), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(stage_path)

        # ── Fixtures ─────────────────────────────────────────────
        font_name = QFont("Segoe UI", 8)
        font_ch   = QFont("Segoe UI", 7)

        # Rang de sélection (1, 2, 3…) - vide si la numérotation est désactivée.
        _sel_rank = self._selection_rank_map()

        # Étiquettes déjà posées (nom + adresse). Une étiquette qui tomberait sur
        # une précédente n'est pas dessinée : empilées, elles ne formaient qu'une
        # bouillie illisible. En zoomant, les fixtures s'écartent et les
        # étiquettes réapparaissent une à une - au lieu de disparaître en bloc.
        _label_rects = []
        _label_todo  = []   # (cx, cy, proj, group, is_selected, is_hover)

        # Piles : N appareils sur un point. On en dessine UN - les autres sont
        # rigoureusement dessous, les empiler ne ferait qu'épaissir le trait -
        # et une pastille annonce le compte. `_stack_skip` retient les membres
        # qui ne portent pas le dessin.
        _stacks = self._stacks()
        _stack_of = {}          # index -> [membres de sa pile]
        _stack_skip = set()
        for _membres in _stacks.values():
            _rep = self._stack_rep(_membres)
            for _j in _membres:
                _stack_of[_j] = _membres
                if _j != _rep:
                    _stack_skip.add(_j)
        self._stack_badges = []

        _matrix_members = {}   # matrix_id -> [indices]
        for i, proj in enumerate(self.pdf.projectors):
            # Les matrices/barres à pixels sont dessinées en bloc (voir plus bas)
            _mid = getattr(proj, 'matrix_id', None)
            if _mid is not None:
                _matrix_members.setdefault(_mid, []).append(i)
                continue
            if i in _stack_skip:
                continue

            cx, cy = self._get_canvas_pos(i)
            group, local_idx = self._local_idx(i)
            key = (group, local_idx)
            is_selected = key in self.pdf.selected_lamps
            is_hover    = (i == self._hover_index)

            # Une pile compte comme sélectionnée dès qu'un de ses membres l'est :
            # l'icône représente tout le totem, la montrer éteinte alors qu'on
            # vient d'en choisir un appareil ferait croire à un clic manqué.
            _membres = _stack_of.get(i)
            if _membres and not is_selected:
                is_selected = any(self._local_idx(j) in self.pdf.selected_lamps
                                  for j in _membres)

            self._draw_fixture(painter, cx, cy, proj, is_selected, is_hover)

            if _membres:
                self._stack_badges.append(
                    (self._draw_stack_badge(painter, cx, cy, len(_membres)), _membres))

            if is_selected and key in _sel_rank:
                self._draw_selection_badge(painter, cx, cy + self._flip_label_dy(proj)
                                           + self._bar_label_dy(proj),
                                           _sel_rank[key])

            if not self.compact:
                # Dessinées après la boucle, par priorité (voir plus bas)
                _label_todo.append((cx, cy, proj, group, is_selected, is_hover))

        # ── Étiquettes (nom + adresse), les prioritaires d'abord ──
        # Sélection et survol passent devant : ce sont les fixtures qu'on est en
        # train de manipuler, ce sont elles qu'on a besoin d'identifier.
        for cx, cy, proj, group, is_selected, _ in sorted(
                _label_todo, key=lambda t: not (t[4] or t[5])):
            # Lyre retournée (posée au sol) : socle en bas, l'icône descend
            # plus bas - on décale l'étiquette d'autant.
            cy = cy + self._flip_label_dy(proj) + self._bar_label_dy(proj)
            _lbl_rect = QRect(cx - 38, cy + 16, 76, 24)
            if any(_lbl_rect.intersects(r) for r in _label_rects):
                continue              # place déjà prise : on n'empile pas
            _label_rects.append(_lbl_rect)

            # Nom (en cyan si selectionne)
            painter.setFont(font_name)
            painter.setPen(QColor("#00d4ff" if is_selected else "#888888"))
            painter.drawText(QRect(cx - 38, cy + 16, 76, 14), Qt.AlignCenter,
                             (proj.name[:11] if proj.name else group[:11]))

            # Adresse DMX discrete (assez claire pour rester lisible)
            painter.setFont(font_ch)
            painter.setPen(QColor("#5f5f5f"))
            painter.drawText(QRect(cx - 26, cy + 28, 52, 12), Qt.AlignCenter,
                             f"U{getattr(proj,'universe',0)+1} CH {proj.start_address}")

        # ── Matrices / barres à pixels (rendu en bloc) ───────────
        # Piles de barres : un seul bloc dessiné - celui qui est SÉLECTIONNÉ,
        # sinon celui qui est ALLUMÉ, sinon le plus haut. Avant, la barre du
        # dessous restait cachée même allumée (on ne voyait que son halo).
        _mx_shown = {}            # mid dessiné -> pile
        self._matrix_hidden = set()
        _sel = self.pdf.selected_lamps
        _li = {}
        _gc = {}
        for _j, _p in enumerate(self.pdf.projectors):
            _l = _gc.get(_p.group, 0)
            _gc[_p.group] = _l + 1
            _li[_j] = (_p.group, _l)

        def _mx_score(m):
            ix = _matrix_members[m]
            if any(_li[i] in _sel for i in ix):
                return 0
            if any(getattr(self.pdf.projectors[i], 'level', 0) > 0
                   and not getattr(self.pdf.projectors[i], 'muted', False)
                   for i in ix):
                return 1
            return 2
        self._matrix_pile_of = {}
        for _pile in self._matrix_stacks(_matrix_members):
            for _m in _pile:
                self._matrix_pile_of[_m] = _pile
            _shown = min(_pile, key=lambda m: (_mx_score(m), _pile.index(m)))
            _mx_shown[_shown] = _pile
            self._matrix_hidden.update(m for m in _pile if m != _shown)
        for _mid, _idxs in _matrix_members.items():
            if _mid in self._matrix_hidden:
                continue
            _bb = self._draw_matrix_block(painter, _idxs, _sel_rank)
            if _bb and _mid in _mx_shown:
                _x0, _y0, _x1, _y1 = _bb
                _r = 9 if self.compact else 13
                # La pastille se pose sur le coin haut-droit du cadre
                self._stack_badges.append((
                    self._draw_stack_badge(painter, int(_x1 - _r * 0.78),
                                           int(_y0 + _r * 0.78), len(_mx_shown[_mid])),
                    _MatrixPile(_mx_shown[_mid])))

        # ── Locate pulse (anneaux sonar) ─────────────────────────
        if self._locate_key:
            for i in range(len(self.pdf.projectors)):
                g, li = self._local_idx(i)
                if (g, li) == self._locate_key:
                    cx, cy = self._get_canvas_pos(i)
                    t = self._locate_anim_t
                    for phase in (0.0, 0.33, 0.66):
                        ring_t = (t + phase) % 1.0
                        r = 12.0 + 40.0 * ring_t
                        alpha = int(230 * (1.0 - ring_t))
                        w = max(0.5, 2.5 * (1.0 - ring_t))
                        painter.setPen(QPen(QColor(0, 212, 255, alpha), w))
                        painter.setBrush(Qt.NoBrush)
                        painter.drawEllipse(QPointF(cx, cy), r, r)
                    break

        # ── Rubber band ───────────────────────────────────────────
        if self._rubber_rect and not self._rubber_rect.isNull():
            painter.setPen(QPen(QColor("#00d4ff"), 1, Qt.DashLine))
            painter.setBrush(QColor(0, 212, 255, 18))
            painter.drawRect(self._rubber_rect)

        # ── Smart Guides ──────────────────────────────────────────
        if self._guides:
            self._draw_guides(painter, W, H)

        # ── Cible d'empilement ────────────────────────────────────
        # Le geste « déposer un appareil sur un autre pour empiler » n'a rien
        # qui l'annonce : sans ce cercle, il faut le connaître pour l'utiliser.
        # Pointillé = visé (la cible ne reculera plus), plein = lâchez, ça
        # empile.
        if self._stack_hint is not None and self._drag_index is not None:
            _hx, _hy = self._get_canvas_pos(self._stack_hint)
            _hr = (9 if self.compact else 13) + 7
            _verrou = self._stack_snap is not None
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor("#ffb020") if _verrou else QColor(255, 255, 255, 150),
                                2.4 if _verrou else 1.4,
                                Qt.SolidLine if _verrou else Qt.DashLine))
            painter.drawEllipse(QPointF(_hx, _hy), _hr, _hr)

        # ── Tooltip survol (masque pendant drag) ─────────────────
        if self._hover_index is not None and self._drag_index is None:
            hx, hy = self._get_canvas_pos(self._hover_index)
            self._draw_hover_card(painter, hx, hy, self.pdf.projectors[self._hover_index])

        # ── Badge de zoom (coin haut droit) ──────────────────────
        # Dessiné hors du repère du plan : c'est une indication d'interface.
        # Présent même sans barre de statut (vue principale) - sinon, rien ne
        # dirait qu'on ne voit qu'une partie du plan.
        if self._zoom != 1.0:
            _lbl = f"×{self._zoom:.1f}".replace(".0", "")
            painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
            _fm = painter.fontMetrics()
            _bw = _fm.horizontalAdvance(_lbl) + 16
            _bh = 18
            _bx, _by = W - _bw - 8, 8
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 190))
            painter.drawRoundedRect(QRect(_bx, _by, _bw, _bh), 9, 9)
            painter.setPen(QPen(QColor(0, 212, 255, 90), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRect(_bx, _by, _bw, _bh), 9, 9)
            painter.setPen(QColor(0, 212, 255, 230))
            painter.drawText(QRect(_bx, _by, _bw, _bh), Qt.AlignCenter, _lbl)

        # ── Barre de statut (bas du canvas) ──────────────────────
        if getattr(self, 'show_statusbar', True):
            n_fix = len(self.pdf.projectors)
            n_sel = len(self.pdf.selected_lamps)
            painter.fillRect(QRect(0, H - SB_H, W, SB_H), QColor("#080808"))
            painter.setPen(QPen(QColor("#1a1a1a"), 1))
            painter.drawLine(0, H - SB_H, W, H - SB_H)

            info_left = f"  {n_fix} fixture{'s' if n_fix != 1 else ''}"
            if n_sel:
                sel_word = tr("pdf_status_selected_pl") if n_sel > 1 else tr("pdf_status_selected")
                info_left += f"  /  {n_sel} {sel_word}{'s' if n_sel != 1 else ''}"
            if self._zoom != 1.0:
                # Zoom actif : l'aide « comment en sortir » prime sur le rappel
                # des raccourcis d'édition, sinon on reste coincé dans la vue.
                info_right = tr("pdf_zoom_tooltip") + "   "
            elif self._editable:
                info_right = tr("pdf_status_hint_edit")
            else:
                info_right = tr("pdf_status_hint_view")

            painter.setFont(QFont("Segoe UI", 8))
            painter.setPen(QColor("#3a3a3a"))
            painter.drawText(QRect(0, H - SB_H, W,   SB_H), Qt.AlignVCenter | Qt.AlignLeft,  info_left)
            painter.setPen(QColor("#1e1e1e"))
            painter.drawText(QRect(0, H - SB_H, W-4, SB_H), Qt.AlignVCenter | Qt.AlignRight, info_right)

    # ── Interactions souris ─────────────────────────────────────────

    def mousePressEvent(self, event):
        # Déplacement de la vue : AVANT le garde read_only - regarder un plan
        # zoomé n'est pas l'éditer, ça doit marcher aussi dans REC Lumière.
        if self._zoom != 1.0 and (event.button() == Qt.MiddleButton
                                  or (event.button() == Qt.LeftButton
                                      and event.modifiers() & Qt.AltModifier)):
            self._pan_start = (event.pos(), QPointF(self._pan))
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        if self._read_only:
            return
        pos = event.pos()

        # ── Mode ciblage ─────────────────────────────────────────────
        if self._target_mode and event.button() == Qt.LeftButton:
            self._apply_target(pos)
            return

        # Pastille d'une pile : c'est le bouton qui donne accès aux appareils
        # du dessous. Testée AVANT les fixtures - elle déborde de l'icône, et
        # sans cette priorité le clic retomberait sur celle du dessus, seule
        # atteignable, ce qui est précisément le problème qu'elle résout.
        if event.button() in (Qt.LeftButton, Qt.RightButton) and not self._target_mode:
            _pile = self._stack_badge_at(pos)
            if _pile:
                # Clic droit sur la pastille : même liste, mais elle débouche
                # sur les réglages de l'appareil choisi - le clic droit doit
                # rester le chemin des réglages, pile ou pas.
                self._show_stack_menu(
                    event.globalPos(), _pile,
                    edit=(event.button() == Qt.RightButton and not self._select_only))
                return

        idx = self._fixture_at(pos)

        if event.button() == Qt.LeftButton:
            # Clic sur le faisceau d'une Moving Head → drag pan/tilt (en attente de mouvement)
            # Désactivé en mode édition (Patch DMX) : on veut seulement déplacer les fixtures.
            beam_idx = (self._beam_at(pos)
                        if (BEAM_MOUSE_AIM and not self._editable
                            and not self._select_only) else None)
            if beam_idx is not None and idx is None:
                proj = self.pdf.projectors[beam_idx]
                self._pending_beam = {
                    'beam_idx': beam_idx,
                    'pos':      pos,
                    'proj':     proj,
                    'targets':  self._build_mh_targets(beam_idx),
                }
                if self._pt_floater is not None:
                    self._pt_floater.hide_floater()
                self._rubber_origin = pos
                self._rubber_rect   = QRect(pos, QSize())
                self.update()
                return

            if idx is not None:
                group, local_idx = self._local_idx(idx)
                key = (group, local_idx)
                _mid = getattr(self.pdf.projectors[idx], 'matrix_id', None)
                _mods = event.modifiers()
                # Unité de sélection = ce que l'icône représente : la barre
                # entière, et s'il y a une PILE (barres ou PAR superposés au
                # même endroit) toute la pile. Avant, impossible de prendre ses
                # 4 barres d'un coup : celles du dessous restaient hors de
                # portée du clic (remontée de Nico, 04/11/26). Pour un seul
                # élément d'une pile : la pastille ; un pixel seul : Ctrl+Maj.
                if _mid is not None:
                    _pile_m = (getattr(self, '_matrix_pile_of', {}) or {}).get(_mid, [_mid])
                    _bars = [self._matrix_keys_for(m) for m in _pile_m]
                    _unit = [k for ks in _bars for k in ks]
                else:
                    _bars = None
                    _st = self._stack_members(idx)
                    _unit = [self._local_idx(j) for j in _st] if _st else [key]
                if (_mods & Qt.ControlModifier) and not (_mods & Qt.ShiftModifier):
                    # Ctrl+clic : ajoute ou retire l'unité entière
                    if all(k in self.pdf.selected_lamps for k in _unit):
                        for k in _unit:
                            self.pdf.selected_lamps.discard(k)
                            try: self.pdf.selected_lamps_ordered.remove(k)
                            except ValueError: pass
                    else:
                        for k in _unit:
                            if k not in self.pdf.selected_lamps:
                                self.pdf.selected_lamps.add(k)
                                self.pdf.selected_lamps_ordered.append(k)
                elif _mods & Qt.ControlModifier:
                    # Ctrl+Maj+clic : bascule le seul élément cliqué (un pixel
                    # d'une barre, l'appareil du dessus d'une pile)
                    if key in self.pdf.selected_lamps:
                        self.pdf.selected_lamps.discard(key)
                        try: self.pdf.selected_lamps_ordered.remove(key)
                        except ValueError: pass
                    else:
                        self.pdf.selected_lamps.add(key)
                        self.pdf.selected_lamps_ordered.append(key)
                elif _bars is not None:
                    # Clic simple sur une barre (ou une pile de barres) : toute
                    # la pile. On garde la sélection si une barre de la pile y
                    # est déjà ENTIÈRE - choisie par la pastille, ou lot qu'on
                    # s'apprête à glisser. Un pixel seul ne compte pas.
                    if not any(all(k in self.pdf.selected_lamps for k in ks) for ks in _bars):
                        self.pdf.selected_lamps = set(_unit)
                        self.pdf.selected_lamps_ordered = list(_unit)
                elif len(_unit) > 1:
                    # Clic sur une pile → tout le totem, comme une matrice :
                    # l'icône représente l'ensemble, et déplacer le pied doit
                    # emmener ce qui est dessus. Pour n'en viser qu'un, on passe
                    # par la pastille - après quoi la sélection ne contient plus
                    # que lui et le glisser suivant l'extrait de la pile.
                    if not any(k in self.pdf.selected_lamps for k in _unit):
                        self.pdf.selected_lamps = set(_unit)
                        self.pdf.selected_lamps_ordered = list(_unit)
                elif key not in self.pdf.selected_lamps:
                    self.pdf.selected_lamps = {key}
                    self.pdf.selected_lamps_ordered = [key]
                if self._editable:
                    # Sauvegarder l'état avant un déplacement → permet le Ctrl+Z
                    _ph = getattr(self.pdf, '_push_history_cb', None)
                    if callable(_ph):
                        _ph()
                    cx, cy = self._get_canvas_pos(idx)
                    self._drag_index  = idx
                    self._drag_offset = pos - QPoint(cx, cy)
                    g_cnt = {}
                    self._drag_starts = {}
                    for j, p in enumerate(self.pdf.projectors):
                        li = g_cnt.get(p.group, 0)
                        if (p.group, li) in self.pdf.selected_lamps:
                            self._drag_starts[j] = self._get_norm_pos(j)
                        g_cnt[p.group] = li + 1
                    # Le meneur du déplacement doit faire partie de ce qu'on
                    # déplace : tout le calcul de delta part de SA position de
                    # départ. Sur une pile, la fixture cliquée est celle qui
                    # porte le dessin, et elle n'est pas forcément celle qu'on a
                    # choisie dans la liste - sans ce recalage, extraire un
                    # appareil d'un totem déplaçait celui du dessus à sa place.
                    if self._drag_starts and self._drag_index not in self._drag_starts:
                        self._drag_index = next(iter(self._drag_starts))
                elif (BEAM_MOUSE_AIM
                        and getattr(self.pdf.projectors[idx], 'fixture_type', '') in ('Moving Head', 'Laser')
                        and not self._select_only):
                    # Clic sur le corps d'une Moving Head → drag pan/tilt (haut/bas=tilt, gauche/droite=pan)
                    if self._pt_floater is not None:
                        self._pt_floater.hide_floater()
                    self._pending_beam = {
                        'beam_idx': idx,
                        'pos':      pos,
                        'proj':     self.pdf.projectors[idx],
                        'targets':  self._build_mh_targets(idx),
                    }
                self.update()
                self._notify_cpb()
            else:
                if not (event.modifiers() & Qt.ControlModifier):
                    self.pdf.selected_lamps.clear()
                    self.pdf.selected_lamps_ordered.clear()
                # Cacher le floater si on clique dans le vide
                if self._pt_floater is not None:
                    self._pt_floater.hide_floater()
                self._rubber_origin = pos
                self._rubber_rect   = QRect(pos, QSize())
                self.update()
                self._notify_cpb()

        elif event.button() == Qt.RightButton and not self._select_only:
            if idx is not None:
                group, local_idx = self._local_idx(idx)
                key = (group, local_idx)
                # Totem : passer par la liste avant les réglages. Sur un point
                # empilé, `idx` est l'appareil qui PORTE le dessin - ouvrir son
                # menu directement rendait les autres inatteignables au clic
                # droit. Sauf si la sélection déborde de la pile (rectangle de
                # sélection sur plusieurs projecteurs) : là le clic droit vise
                # ce lot, et l'interposer le réduirait au seul totem.
                _membres = self._stack_members(idx)
                if _membres:
                    _keys_pile = {self._local_idx(j) for j in _membres}
                    if not (set(self.pdf.selected_lamps) - _keys_pile):
                        self._show_stack_menu(event.globalPos(), _membres, edit=True)
                        return
                if key not in self.pdf.selected_lamps:
                    _mid = getattr(self.pdf.projectors[idx], 'matrix_id', None)
                    _keys = self._matrix_keys_for(_mid) if _mid is not None else [key]
                    self.pdf.selected_lamps = set(_keys)
                    self.pdf.selected_lamps_ordered = list(_keys)
                    self.update()
                    self._notify_cpb()
                self.pdf._show_fixture_context_menu(event.globalPos(), idx)
            else:
                self.pdf._show_canvas_context_menu(event.globalPos(), event.pos())

    def mouseDoubleClickEvent(self, event):
        if self._read_only or self._select_only:
            return
        if event.button() == Qt.LeftButton:
            idx = self._fixture_at(event.pos())
            if idx is not None:
                group, local_idx = self._local_idx(idx)
                key = (group, local_idx)
                if key not in self.pdf.selected_lamps:
                    self.pdf.selected_lamps = {key}
                    self.update()
                    self._notify_cpb()
                # Double-clic : menu contextuel de la fixture pour TOUS les types,
                # y compris les Moving Head (même comportement qu'un projecteur).
                # Sur un totem, il ouvre la liste - même raison qu'au clic droit.
                _membres = self._stack_members(idx)
                if _membres:
                    self._show_stack_menu(event.globalPos(), _membres, edit=True)
                    return
                self.pdf._show_fixture_context_menu(event.globalPos(), idx)

    def _resolve_overlaps(self, canvas_w, canvas_h, dragged_set):
        """Pousse les fixtures non-draguées qui chevauchent une fixture draguée."""
        r = 9 if self.compact else 13
        # Distance min centre à centre, en pixels du plan (zoom 1). Divisée par
        # le zoom : les icônes gardent leur taille écran, donc à ×4 deux fixtures
        # distantes de 8 px de plan sont déjà séparées de 32 px à l'écran. Sans
        # ça, zoomer pour resserrer des projos ne servait à rien - l'anti-overlap
        # les repoussait au même écart qu'à ×1.
        min_sep = (r * 2 + 6) / max(self._zoom, 1e-6)
        SB_H = 22
        x_min, x_max = 0.05, 0.95
        y_min = 0.06
        y_max = 1.0 - 0.05 - SB_H / max(canvas_h, 1)

        # Membres d'une pile (totem) : leur position est celle du PIED, pas la
        # leur. Les pousser un par un disloquerait le totem - exactement la
        # raison pour laquelle les membres de matrice sont déjà épargnés
        # ci-dessous. Sans cette exception, extraire un appareil d'une pile
        # faisait exploser les autres au premier pixel de glissement, la pile
        # étant encore sous le curseur.
        _en_pile = {j for membres in self._stacks().values() for j in membres}

        for i, pi in enumerate(self.pdf.projectors):
            if i in dragged_set:
                continue
            if i in _en_pile:
                continue
            if i == self._stack_hint:
                # Appareil visé pour un empilement : il doit rester en place.
                # C'est lui qu'on cherche à atteindre - le repousser rendait le
                # geste impossible, la cible s'éloignant toujours plus vite que
                # le curseur n'approchait.
                continue
            if getattr(pi, 'matrix_id', None) is not None:
                # Membre de barre/matrice : sa position est celle du bloc. Le
                # pousser individuellement (min_sep = 32 px alors que 2 pixels
                # sont espacés de ~7 px) disloquerait l'appareil.
                continue
            if pi.canvas_x is None or pi.canvas_y is None:
                continue  # Fixture auto-positionnée, ne pas forcer sa position
            xi = pi.canvas_x * canvas_w
            yi = pi.canvas_y * canvas_h

            for j in dragged_set:
                pj = self.pdf.projectors[j]
                xj = (pj.canvas_x or 0.5) * canvas_w
                yj = (pj.canvas_y or 0.5) * canvas_h

                dx, dy = xi - xj, yi - yj
                dist = math.sqrt(dx * dx + dy * dy)

                if dist < min_sep:
                    if dist > 0.5:
                        scale = min_sep / dist
                        xi = xj + dx * scale
                        yi = yj + dy * scale
                    else:
                        xi = xj + min_sep   # chevauchement exact : décaler à droite
                    pi.canvas_x = max(x_min, min(x_max, xi / canvas_w))
                    pi.canvas_y = max(y_min, min(y_max, yi / canvas_h))
                    xi = pi.canvas_x * canvas_w
                    yi = pi.canvas_y * canvas_h

    def _bar_label_dy(self, proj):
        """Décalage vers le bas de l'étiquette d'une barre LED PIVOTÉE.
        L'étiquette est posée pour une barre horizontale (16 px sous le
        centre) : une barre verticale descendait jusque dans le nom."""
        if getattr(proj, 'fixture_type', '') != 'Barre LED':
            return 0
        a = math.radians(_bar_angle_2d(proj))
        if not a:
            return 0
        r = 9 if self.compact else 13
        hw, hh = int(r * 2.4), max(4, int(r * 0.46))
        hh_rot = hw * abs(math.sin(a)) + hh * abs(math.cos(a))
        return int(max(0.0, hh_rot - hh) + 0.5)

    def _fixture_bbox_px(self, i):
        """Retourne (cx, cy, hw, hh) en pixels pour la fixture i (demi-largeur / demi-hauteur)."""
        cx, cy = self._get_canvas_pos(i)
        r = 9 if self.compact else 13
        ftype = getattr(self.pdf.projectors[i], 'fixture_type', 'PAR LED')
        if ftype == "Barre LED":
            # Même gabarit que le dessin (_draw_fixture) : une réglette ~1 m
            # est bien plus longue qu'un PAR, l'ancienne vignette faisait 32 px.
            hw = int(r * 2.4)
            hh = max(4, int(r * 0.46))
            # Barre pivotée : boîte englobante de la barre tournée.
            _a = math.radians(_bar_angle_2d(self.pdf.projectors[i]))
            if _a:
                _c, _s = abs(math.cos(_a)), abs(math.sin(_a))
                hw, hh = int(hw * _c + hh * _s + 0.5), int(hw * _s + hh * _c + 0.5)
        elif ftype in ("Machine a fumee", "Machine a brouillard"):
            hw = int(r * 0.92)
            hh = max(3, int(r * 0.46))
        elif ftype in ("Machine a etincelles", "Lance-flamme"):
            hw = max(4, int(r * 0.78))
            hh = max(3, int(r * 0.52))
        elif ftype == "Stroboscope":
            hw = int(r * 1.18)
            hh = max(3, int(r * 0.62))
        else:
            hw = hh = r
        return cx, cy, hw, hh

    def _compute_snap_guides(self, raw_x, raw_y, canvas_w, canvas_h, dragged_set):
        """
        Calcule le snap et les guides visuels en O(n).
        Retourne (snapped_norm_x, snapped_norm_y, guides_list).

        Tout le calcul se fait en pixels ÉCRAN (comme _fixture_bbox_px), donc
        les seuils sont des seuils visuels : à ×4, snapper à 8 px écran revient
        à 2 px de plan - c'est exactement la précision qu'on vient chercher.
        `canvas_w`/`canvas_h` ne servent plus qu'aux appelants historiques.
        """
        SNAP_PX   = 8   # Seuil de snap en pixels
        ALIGN_THR = 8   # Tolérance d'alignement pour afficher la distance

        px, py = self._norm_to_px(raw_x, raw_y)

        # Bbox de la fixture principale draguée
        drag_idx        = next(iter(dragged_set))
        _, _, dhw, dhh  = self._fixture_bbox_px(drag_idx)

        best_x, best_dx = px, SNAP_PX + 1
        best_y, best_dy = py, SNAP_PX + 1
        guides          = []

        # Snap au centre du canvas
        cx_mid, cy_mid = self._norm_to_px(0.5, 0.5)
        dx = abs(px - cx_mid)
        if dx < SNAP_PX and dx < best_dx:
            best_x, best_dx = cx_mid, dx
        dy = abs(py - cy_mid)
        if dy < SNAP_PX and dy < best_dy:
            best_y, best_dy = cy_mid, dy

        # Listes de fixtures alignées (candidats mesure de distance)
        aligned_h = []   # alignées horizontalement (même Y ± ALIGN_THR)
        aligned_v = []   # alignées verticalement   (même X ± ALIGN_THR)

        # ── Boucle unique O(n) ────────────────────────────────────────
        for i in range(len(self.pdf.projectors)):
            if i in dragged_set:
                continue
            ocx, ocy, ohw, ohh = self._fixture_bbox_px(i)

            # Snap X (axe vertical - aligner les centres X)
            dx = abs(px - ocx)
            if dx < SNAP_PX and dx < best_dx:
                best_x, best_dx = ocx, dx

            # Snap Y (axe horizontal - aligner les centres Y)
            dy = abs(py - ocy)
            if dy < SNAP_PX and dy < best_dy:
                best_y, best_dy = ocy, dy

            # Candidats mesure bord-à-bord
            if abs(py - ocy) <= ALIGN_THR:
                aligned_h.append((ocx, ocy, ohw, ohh))
            if abs(px - ocx) <= ALIGN_THR:
                aligned_v.append((ocx, ocy, ohw, ohh))

        snapped_x, snapped_y = self._px_to_norm(best_x, best_y)

        # Guides d'alignement (lignes cyan pointillées)
        if best_dx <= SNAP_PX:
            guides.append({'type': 'v', 'x': snapped_x})
        if best_dy <= SNAP_PX:
            guides.append({'type': 'h', 'y': snapped_y})

        spx = best_x   # position snappée en pixels
        spy = best_y

        # ── Mesures de distance horizontales (bord droit drag ↔ bord gauche other) ──
        for (ocx, ocy, ohw, ohh) in aligned_h:
            if spx <= ocx:
                e_drag  = spx + dhw   # bord droit de la fixture draguée
                e_other = ocx - ohw   # bord gauche de l'autre fixture
            else:
                e_drag  = spx - dhw   # bord gauche drag
                e_other = ocx + ohw   # bord droit other
            gap = int(e_other - e_drag) if spx <= ocx else int(e_drag - e_other)
            if gap < 0:
                continue              # chevauchement : pas d'affichage
            guides.append({
                'type': 'dist_h',
                'x1':   self._px_to_norm(min(e_drag, e_other), 0)[0],
                'x2':   self._px_to_norm(max(e_drag, e_other), 0)[0],
                'y':    self._px_to_norm(0, spy)[1],
                # Mesure ramenée à l'échelle du plan : la cote affichée doit être
                # la même quel que soit le zoom, sinon elle ne mesure rien.
                'gap':  int(gap / self._zoom),
            })

        # ── Mesures de distance verticales (bord bas drag ↔ bord haut other) ──
        for (ocx, ocy, ohw, ohh) in aligned_v:
            if spy <= ocy:
                e_drag  = spy + dhh   # bord bas drag
                e_other = ocy - ohh   # bord haut other
            else:
                e_drag  = spy - dhh   # bord haut drag
                e_other = ocy + ohh   # bord bas other
            gap = int(e_other - e_drag) if spy <= ocy else int(e_drag - e_other)
            if gap < 0:
                continue
            guides.append({
                'type': 'dist_v',
                'y1':   self._px_to_norm(0, min(e_drag, e_other))[1],
                'y2':   self._px_to_norm(0, max(e_drag, e_other))[1],
                'x':    self._px_to_norm(spx, 0)[0],
                'gap':  int(gap / self._zoom),
            })

        return snapped_x, snapped_y, guides

    def _draw_guides(self, painter, canvas_w, canvas_h):
        """Dessine les Smart Guides : lignes d'alignement cyan + mesures de distance."""
        pen_align = QPen(QColor(0, 212, 255, 160), 1, Qt.DashLine)
        pen_align.setDashPattern([6, 4])
        pen_dist  = QPen(QColor(0, 212, 255, 210), 1)
        font_dist = QFont("Segoe UI", 8)
        font_dist.setBold(True)

        for g in self._guides:
            gtype = g.get('type')

            if gtype == 'v':
                gx = int(self._norm_to_px(g['x'], 0)[0])
                painter.setPen(pen_align)
                painter.drawLine(gx, 0, gx, canvas_h)

            elif gtype == 'h':
                gy = int(self._norm_to_px(0, g['y'])[1])
                painter.setPen(pen_align)
                painter.drawLine(0, gy, canvas_w, gy)

            elif gtype == 'dist_h':
                x1_px = int(self._norm_to_px(g['x1'], 0)[0])
                x2_px = int(self._norm_to_px(g['x2'], 0)[0])
                y_px  = int(self._norm_to_px(0, g['y'])[1])
                gap   = g['gap']
                mid_x = (x1_px + x2_px) // 2

                painter.setPen(pen_dist)
                painter.drawLine(x1_px, y_px, x2_px, y_px)
                painter.drawLine(x1_px, y_px - 5, x1_px, y_px + 5)
                painter.drawLine(x2_px, y_px - 5, x2_px, y_px + 5)

                label = f"{gap} px"
                painter.setFont(font_dist)
                fm = painter.fontMetrics()
                lw = fm.horizontalAdvance(label) + 10
                lh = 16
                lx = mid_x - lw // 2
                ly = y_px - lh - 5
                if ly < 2:
                    ly = y_px + 7
                painter.fillRect(QRect(lx, ly, lw, lh), QColor(0, 0, 0, 200))
                painter.setPen(QPen(QColor(0, 212, 255, 70), 1))
                painter.drawRect(QRect(lx, ly, lw, lh))
                painter.setPen(QColor(0, 212, 255, 255))
                painter.drawText(QRect(lx, ly, lw, lh), Qt.AlignCenter, label)

            elif gtype == 'dist_v':
                y1_px = int(self._norm_to_px(0, g['y1'])[1])
                y2_px = int(self._norm_to_px(0, g['y2'])[1])
                x_px  = int(self._norm_to_px(g['x'], 0)[0])
                gap   = g['gap']
                mid_y = (y1_px + y2_px) // 2

                painter.setPen(pen_dist)
                painter.drawLine(x_px, y1_px, x_px, y2_px)
                painter.drawLine(x_px - 5, y1_px, x_px + 5, y1_px)
                painter.drawLine(x_px - 5, y2_px, x_px + 5, y2_px)

                label = f"{gap} px"
                painter.setFont(font_dist)
                fm = painter.fontMetrics()
                lw = fm.horizontalAdvance(label) + 10
                lh = 16
                lx = x_px + 8
                ly = mid_y - lh // 2
                if lx + lw > canvas_w - 4:
                    lx = x_px - lw - 8
                painter.fillRect(QRect(lx, ly, lw, lh), QColor(0, 0, 0, 200))
                painter.setPen(QPen(QColor(0, 212, 255, 70), 1))
                painter.drawRect(QRect(lx, ly, lw, lh))
                painter.setPen(QColor(0, 212, 255, 255))
                painter.drawText(QRect(lx, ly, lw, lh), Qt.AlignCenter, label)

        # ── Croix de visée (mode ciblage) ────────────────────────────
        if self._target_mode and self._target_cursor_pos is not None:
            tx, ty = self._target_cursor_pos.x(), self._target_cursor_pos.y()
            R = 14
            painter.setPen(QPen(QColor("#00ff66"), 1, Qt.SolidLine))
            painter.drawLine(tx - R, ty, tx + R, ty)
            painter.drawLine(tx, ty - R, tx, ty + R)
            painter.setPen(QPen(QColor("#00ff66"), 1.5))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPoint(tx, ty), R // 2, R // 2)

    def mouseMoveEvent(self, event):
        # Déplacement de la vue en cours (voir mousePressEvent)
        if self._pan_start is not None:
            _p0, _pan0 = self._pan_start
            _d = event.pos() - _p0
            self._pan = QPointF(_pan0.x() + _d.x(), _pan0.y() + _d.y())
            self._clamp_pan()
            self.update()
            return

        if self._read_only:
            return
        pos = event.pos()

        # ── Mode ciblage ─────────────────────────────────────────────
        if self._target_mode:
            self._target_cursor_pos = pos
            self.setCursor(Qt.CrossCursor)
            if event.buttons() & Qt.LeftButton:
                self._apply_target(pos)
            else:
                self.update()
            return

        # ── Beam en attente : commit si > 5 px de mouvement ──────
        if self._pending_beam is not None and (event.buttons() & Qt.LeftButton):
            if (pos - self._pending_beam['pos']).manhattanLength() > 5:
                pb = self._pending_beam
                self._pending_beam      = None
                self._rubber_origin     = None
                self._rubber_rect       = None
                proj    = pb['proj']
                targets = pb['targets']
                self._beam_drag_idx     = pb['beam_idx']
                self._beam_drag_start   = pb['pos']
                self._beam_drag_pt0     = (getattr(proj, 'pan', 32768), getattr(proj, 'tilt', 32768))
                self._beam_drag_targets = [(p, getattr(p, 'pan', 32768), getattr(p, 'tilt', 32768)) for p in targets]
                # Jeu de lyres en miroir figé à l'appui : la souris est tenue,
                # inutile de le recalculer à chaque mouvement.
                self._beam_drag_mirror = (
                    self.pdf.sym_mirror_ids(targets)
                    if getattr(self.pdf, 'sym_mode', False) else set())
                for p in targets:
                    if p.level == 0:
                        p.level = 100
                        p.color = QColor(p.base_color.red(), p.base_color.green(), p.base_color.blue())
                self.setCursor(Qt.CrossCursor)
                # tomber dans le handler beam ci-dessous au prochain move

        # ── Drag faisceau Pan/Tilt ────────────────────────────────
        if self._beam_drag_idx is not None and (event.buttons() & Qt.LeftButton):
            # 250 px de déplacement = plage complète (0-65535)
            # Droite → pan augmente | Haut → tilt augmente
            # Multiplié par le zoom : zoomer sert à travailler fin, la visée doit
            # devenir aussi précise que le reste (250 px écran à ×4 = 1/4 de plage).
            _PX = 250.0 * self._zoom
            ddx = pos.x() - self._beam_drag_start.x()
            ddy = pos.y() - self._beam_drag_start.y()
            mir = getattr(self, '_beam_drag_mirror', None) or set()
            _mw_drag = getattr(self.pdf, 'main_window', None)
            for (p, pan0, tilt0) in self._beam_drag_targets:
                dpan = -ddx / _PX * 65535
                if id(p) in mir:
                    dpan = -dpan
                _grab_move((p,))
                # Recale aussi le centre de l'effet en cours : sinon la visée
                # posée à la souris sautait à l'ancienne position dès l'arrêt
                # de l'effet (qui restaure depuis ce centre).
                _dtilt = -int(ddy / _PX * 65535)
                if not mount_is_hung(p):
                    _dtilt = -_dtilt     # lyre posée : le faisceau suit la souris
                apply_pan_tilt(_mw_drag, p,
                               pan0 + int(dpan),
                               tilt0 + _dtilt)
            if hasattr(self.pdf, '_flush_dmx'):
                self.pdf._flush_dmx()
            self.update()
            return

        if self._editable and self._drag_index is not None and (event.buttons() & Qt.LeftButton):
            w, h = max(self.width(), 1), max(self.height(), 1)
            SB_H = 22
            # Bounds = stage rectangle (4% / 5% margins, status bar at bottom)
            mx_f = 0.04; my_f = 0.05
            x_min = mx_f + 0.01; x_max = 1.0 - mx_f - 0.01
            y_min = my_f + 0.01; y_max = 1.0 - my_f - (SB_H / h) - 0.01

            new_raw = pos - self._drag_offset
            _nx, _ny = self._px_to_norm(new_raw.x(), new_raw.y())
            new_x   = max(x_min, min(x_max, _nx))
            new_y   = max(y_min, min(y_max, _ny))

            if event.modifiers() & Qt.ShiftModifier:
                snap  = 1.0 / 16.0
                new_x = round(new_x / snap) * snap
                new_y = round(new_y / snap) * snap
                self._guides = []
            else:
                # Smart Guides : snap aux axes des autres fixtures
                dragged = set(self._drag_starts.keys()) or {self._drag_index}
                snapped_x, snapped_y, self._guides = self._compute_snap_guides(
                    new_x, new_y, w, h, dragged)
                new_x = max(x_min, min(x_max, snapped_x))
                new_y = max(y_min, min(y_max, snapped_y))

            orig = self._drag_starts.get(self._drag_index, (None, None))
            if orig[0] is not None:
                dx, dy = new_x - orig[0], new_y - orig[1]
                # Clamper le DÉPLACEMENT, pas chaque fixture : sinon les membres
                # qui touchent un bord se figent pendant que les autres avancent
                # et la sélection se déforme (une barre LED s'écrase).
                _oxs = [o[0] for o in self._drag_starts.values()]
                _oys = [o[1] for o in self._drag_starts.values()]
                dx = max(x_min - min(_oxs), min(x_max - max(_oxs), dx))
                dy = max(y_min - min(_oys), min(y_max - max(_oys), dy))
                for j, (ox, oy) in self._drag_starts.items():
                    p = self.pdf.projectors[j]
                    p.canvas_x = ox + dx
                    p.canvas_y = oy + dy
            else:
                proj = self.pdf.projectors[self._drag_index]
                proj.canvas_x = new_x
                proj.canvas_y = new_y

            # Aimantation sur un appareil déjà posé → on EMPILE (totem). C'est
            # le seul geste qui crée une pile, et il doit passer avant
            # l'anti-chevauchement : celui-ci écarterait justement les deux
            # appareils qu'on cherche à réunir. On ne l'arme que pour un
            # déplacement d'UN seul appareil - traîner une sélection entière
            # sur une fixture voudrait empiler tout le rig sur un point.
            self._stack_snap = None
            self._stack_hint = None
            if len(self._drag_starts) <= 1:
                _px, _py = self._norm_to_px(*self._get_norm_pos(self._drag_index))
                # Deux rayons : la VISÉE fige la cible et l'annonce, puis
                # l'AIMANTATION recopie sa position. Avec un seul rayon, la
                # cible reculait avant qu'on l'atteigne (cf. `_STACK_HINT_PX`).
                self._stack_hint = self._stack_snap_target(
                    self._drag_index, _px, _py, self._STACK_HINT_PX)
                if self._stack_hint is not None:
                    _cible = self._stack_snap_target(self._drag_index, _px, _py)
                    if _cible is not None:
                        self._stack_snap = _cible
                        _tx, _ty = self._get_norm_pos(_cible)
                        _p = self.pdf.projectors[self._drag_index]
                        _p.canvas_x, _p.canvas_y = _tx, _ty
                        self._guides = []

            # Anti-overlap : pousser les fixtures non-draguées qui chevauchent.
            # Désactivé quand des Smart Guides snappent : l'anti-overlap fighterait
            # la fixture cible de l'alignement en la poussant au loin à chaque frame.
            if not self._guides and self._stack_snap is None:
                self._resolve_overlaps(w, h, set(self._drag_starts.keys()) or {self._drag_index})
            self.update()

        elif self._rubber_origin is not None and (event.buttons() & Qt.LeftButton):
            self._rubber_rect = QRect(self._rubber_origin, pos).normalized()
            self.update()

        else:
            new_hover = self._fixture_at(pos)
            if new_hover != self._hover_index:
                self._hover_index = new_hover
                self.update()
            # Pastille d'une pile : c'est un bouton, il doit s'annoncer comme
            # tel - sinon rien ne laisse deviner qu'on peut cliquer le chiffre
            # pour atteindre les appareils du dessous.
            _pile = self._stack_badge_at(pos)
            if _pile:
                self.setCursor(Qt.PointingHandCursor)
                self.setToolTip(tr("pdf_stack_tip", n=len(_pile)))
                return
            if self.toolTip():
                self.setToolTip("")
            # Curseur contextuel (priorité : faisceau > fixture)
            on_beam = self._beam_at(pos) is not None and new_hover is None
            if on_beam:
                self.setCursor(Qt.CrossCursor)
            elif new_hover is not None and self._editable:
                self.setCursor(Qt.SizeAllCursor)
            elif new_hover is not None:
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setCursor(Qt.ArrowCursor)

    def mouseReleaseEvent(self, event):
        if self._pan_start is not None:
            self._pan_start = None
            self.setCursor(Qt.ArrowCursor)
            return
        if self._read_only:
            return
        if event.button() == Qt.LeftButton:
            # Annuler le beam en attente (l'utilisateur n'a pas draggé assez)
            if self._pending_beam is not None:
                self._pending_beam = None
            if self._beam_drag_idx is not None:
                self._beam_drag_idx     = None
                self._beam_drag_start   = None
                self._beam_drag_pt0     = None
                self._beam_drag_targets = []
                self._beam_drag_mirror  = set()
                self.setCursor(Qt.ArrowCursor)
                self.update()
                return
            if self._drag_index is not None:
                self._drag_index  = None
                self._drag_starts = {}
                self._guides      = []   # Effacer les smart guides au release
                self._stack_snap  = None
                self._stack_hint  = None
                if self.pdf.main_window and hasattr(self.pdf.main_window, 'save_dmx_patch_config'):
                    self.pdf.main_window.save_dmx_patch_config()
            elif self._rubber_rect and self._rubber_origin is not None:
                # Barre/matrice : un pixel touché par le rectangle prend la
                # barre entière, à sa position DESSINÉE (cf. _matrix_draw_shift).
                _shifts = getattr(self, '_matrix_draw_shift', {}) or {}
                _mids = []
                for i in range(len(self.pdf.projectors)):
                    cx, cy = self._get_canvas_pos(i)
                    _mid = getattr(self.pdf.projectors[i], 'matrix_id', None)
                    if _mid is not None:
                        _dx, _dy = _shifts.get(_mid, (0.0, 0.0))
                        if self._rubber_rect.contains(QPoint(int(cx + _dx), int(cy + _dy))) \
                                and _mid not in _mids:
                            _mids.append(_mid)
                        continue
                    if self._rubber_rect.contains(QPoint(cx, cy)):
                        group, local_idx = self._local_idx(i)
                        key = (group, local_idx)
                        self.pdf.selected_lamps.add(key)
                        if key not in self.pdf.selected_lamps_ordered:
                            self.pdf.selected_lamps_ordered.append(key)
                for _mid in _mids:
                    for key in self._matrix_keys_for(_mid):
                        self.pdf.selected_lamps.add(key)
                        if key not in self.pdf.selected_lamps_ordered:
                            self.pdf.selected_lamps_ordered.append(key)
                self._rubber_rect   = None
                self._rubber_origin = None
                self.update()
                self._notify_cpb()

    def _notify_cpb(self):
        mw = getattr(self.pdf, 'main_window', None)
        cpb = getattr(mw, 'color_picker_block', None) if mw else None
        if cpb and hasattr(cpb, 'update_selection_state'):
            cpb.update_selection_state()

    def leaveEvent(self, event):
        if self._hover_index is not None:
            self._hover_index = None
            self.update()

    # ── Clavier ─────────────────────────────────────────────────────

    def keyPressEvent(self, event):
        # Sortie de zoom : avant le garde read_only, comme le déplacement de vue.
        if event.key() in (Qt.Key_0, Qt.Key_Escape) and self._zoom != 1.0:
            self.reset_view()
            if event.key() == Qt.Key_0:
                return          # Échap continue vers la désélection
        if self._read_only:
            # Laisser REMONTER : un `return` nu consommait la touche et le
            # Ctrl+Z de la fenêtre principale n'arrivait jamais dès qu'on avait
            # cliqué sur le plan (le canvas prend le focus au clic).
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key_A and (event.modifiers() & Qt.ControlModifier):
            for i in range(len(self.pdf.projectors)):
                group, local_idx = self._local_idx(i)
                self.pdf.selected_lamps.add((group, local_idx))
            self.update()
            self._notify_cpb()
        elif event.key() == Qt.Key_Escape:
            self.pdf.selected_lamps.clear()
            self.update()
            self._notify_cpb()
        elif (event.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up)
              and not self._editable and not event.modifiers()
              and self.pdf.selected_lamps
              and hasattr(self.pdf, 'step_selection')):
            # Plan de feu principal (les flèches n'y déplacent rien) :
            # ← / → = projecteur précédent / suivant du groupe, ↑ = tous.
            self.pdf.step_selection({Qt.Key_Left: -1, Qt.Key_Right: +1,
                                     Qt.Key_Up: 0}[event.key()])
        elif event.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            if not self._editable or not self.pdf.selected_lamps:
                super().keyPressEvent(event)
                return
            step_px = 10 if (event.modifiers() & Qt.ShiftModifier) else 1
            # Le pas reste 1 pixel ÉCRAN : zoomé à ×4, une flèche avance donc de
            # 1/4 de pixel de plan - le réglage fin suit le zoom.
            cw = max(self.width(),  1) * self._zoom
            ch = max(self.height(), 1) * self._zoom
            dx = dy = 0.0
            if event.key() == Qt.Key_Left:  dx = -step_px / cw
            if event.key() == Qt.Key_Right: dx =  step_px / cw
            if event.key() == Qt.Key_Up:    dy = -step_px / ch
            if event.key() == Qt.Key_Down:  dy =  step_px / ch
            x_min, x_max = 0.03, 0.97
            y_min, y_max = 0.04, 0.96
            # Convertir selected_lamps en indices globaux
            g_cnt = {}
            for i, p in enumerate(self.pdf.projectors):
                li = g_cnt.get(p.group, 0)
                g_cnt[p.group] = li + 1
                if (p.group, li) in self.pdf.selected_lamps:
                    if p.canvas_x is None:
                        p.canvas_x, p.canvas_y = 0.5, 0.5
                    p.canvas_x = max(x_min, min(x_max, p.canvas_x + dx))
                    p.canvas_y = max(y_min, min(y_max, p.canvas_y + dy))
            self.update()
            if self.pdf.main_window and hasattr(self.pdf.main_window, 'save_dmx_patch_config'):
                self.pdf.main_window.save_dmx_patch_config()
        else:
            super().keyPressEvent(event)


# ── PlanDeFeu ─────────────────────────────────────────────────────────────────

class _MatrixPile(list):
    """Pile de BARRES (liste de matrix_id) portée par une pastille : la
    distingue d'une pile de fixtures (liste d'indices)."""


class PlanDeFeu(QFrame):
    """Visualisation du plan de feu - canvas 2D libre"""

    def __init__(self, projectors, main_window=None, show_toolbar=True, interactive=None,
                 select_only=False):
        super().__init__()
        self.setFocusPolicy(Qt.ClickFocus)
        self.projectors = projectors
        self.main_window = main_window
        self.selected_lamps = set()           # set of (group, local_idx)
        self.selected_lamps_ordered = []      # même contenu, en ordre de sélection
        self.sym_mode = False                 # symétrie Pan active
        self.strobe_affiche = False
        self._htp_overrides = None    # dict {id(proj): (level, QColor)} ou None
        # Solo FLASH KILL : groupes EPARGNES (set) pendant la coupure, None hors
        # solo. Purement de l'AFFICHAGE - la coupure reelle est une porte par
        # frame juste avant l'envoi DMX, elle ne touche pas au modele, donc rien
        # ne pouvait le montrer a l'ecran.
        self._kill_display = None
        self._canvas_editable = False  # Vue principale : lecture seule (edition dans Patch DMX)
        self._effects = {}            # id(proj) -> _EffectState  (pan/tilt)
        self._led_effects = {}        # id(proj) -> {"type","phase","speed","saved_level","saved_color"}
        self._qe_speed = 50           # vitesse des effets rapides (0-100, 50 = vitesse naturelle)
        self._qe_amplitude = 50       # amplitude des effets rapides (0-100, 50 = amplitude naturelle)
        self._qe_phase = 0            # déphasage entre fixtures (0 = synchrone, 100 = vague complète)
        self._custom_groups = {}      # nom → frozenset of (group, local_idx)
        self._undo_stack = []         # pile d'undo du plan 2D (Ctrl+Z) - voir push_undo
        self._load_custom_groups()

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # ── Barre d'outils ──────────────────────────────────────────
        if show_toolbar:
            toolbar = QHBoxLayout()
            toolbar.setContentsMargins(0, 0, 0, 0)
            toolbar.setSpacing(2)      # s'ajoute aux addSpacing ci-dessous
            self._toolbar = toolbar    # cf. toolbar_full_width()

            _PARAM_SS = (
                "QPushButton { background: #1e1e1e; color: #aaa; border: 1px solid #3a3a3a; "
                "border-radius: 4px; font-size: 13px; } "
                "QPushButton:hover { background: #2a2a2a; color: #fff; border-color: #0077bb; }"
            )
            if main_window is not None and hasattr(main_window, 'show_dmx_patch_config'):
                patch_btn = QPushButton("⚙")
                patch_btn.setFixedSize(26, 26)
                patch_btn.setToolTip(tr("pdf2_patch_title"))
                patch_btn.setStyleSheet(_PARAM_SS)
                patch_btn.clicked.connect(main_window.show_dmx_patch_config)
                toolbar.addWidget(patch_btn)
                toolbar.addSpacing(2)

            _TARGET_SS = (
                "QPushButton { background:#1e1e1e; color:#aaa; border:1px solid #3a3a3a;"
                " border-radius:4px; font-size:13px; }"
                "QPushButton:hover { background:#2a2a2a; color:#fff; border-color:#00aa44; }"
                "QPushButton:checked { background:#0a2a14; color:#00ff66;"
                " border:1px solid #00aa44; }"
            )
            self.btn_target = QPushButton("🎯")
            self.btn_target.setCheckable(True)
            self.btn_target.setFixedSize(26, 26)
            self.btn_target.setToolTip(
                tr("pdf_aim_mode")
            )
            self.btn_target.setStyleSheet(_TARGET_SS)
            self.btn_target.toggled.connect(self._on_target_toggled)
            toolbar.addWidget(self.btn_target)
            toolbar.addSpacing(2)

            # Pixel map : dégradé spatial sur la sélection. Comme 🎯, il
            # n'apparaît que lorsqu'il a de quoi agir (≥ 2 projecteurs couleur
            # sélectionnés) - cf. `refresh_pixmap_btn`.
            _PXM_SS = (
                "QPushButton { background:#1e1e1e; color:#aaa; border:1px solid #3a3a3a;"
                " border-radius:4px; font-size:13px; }"
                "QPushButton:hover { background:#2a2a2a; color:#fff; border-color:#00d4ff; }"
                "QPushButton:checked { background:#002a3a; color:#00d4ff;"
                " border:1px solid #00d4ff; }"
            )
            self.btn_pixmap = QPushButton("🎨")
            self.btn_pixmap.setCheckable(True)
            self.btn_pixmap.setFixedSize(26, 26)
            self.btn_pixmap.setToolTip(tr("pxm_menu_tip"))
            self.btn_pixmap.setStyleSheet(_PXM_SS)
            self.btn_pixmap.setVisible(False)
            # Checkable pour l'allumer quand un dégradé tourne sur la
            # sélection, mais un clic ne fait qu'OUVRIR le panneau : l'état
            # affiché est recalculé à chaque tick.
            self.btn_pixmap.clicked.connect(lambda _=False: self.open_pixel_map())
            toolbar.addWidget(self.btn_pixmap)
            toolbar.addSpacing(4)

            toolbar.addStretch()

            _BTN_SS = (
                "QPushButton {{ background: #1e1e1e; color: {fg}; border: 1px solid {bd}; "
                "border-radius: 4px; font-size: 9px; font-weight: bold; }} "
                "QPushButton:hover {{ background: #2a2a2a; color: {fgh}; border-color: {bdh}; }} "
                "QPushButton:pressed {{ background: #333; }}"
            )

            _SYM_OFF = _BTN_SS.format(fg="#555", bd="#2a2a2a", fgh="#888", bdh="#444")
            _SYM_ON  = (
                "QPushButton { background:#0d1f0d; color:#00cc66; border:1px solid #00cc66;"
                " border-radius:4px; font-size:9px; font-weight:bold; }"
                "QPushButton:hover { color:#00ff88; border-color:#00ff88; }"
                "QPushButton:checked { background:#0d1f0d; color:#00cc66; border:1px solid #00cc66; }"
            )
            self.btn_sym = QPushButton(tr("pdf_sym"))
            self.btn_sym.setCheckable(True)
            self.btn_sym.setFixedSize(46, 26)
            self.btn_sym.setToolTip(
                tr("pdf_sym_hint")
            )
            self.btn_sym.setStyleSheet(_SYM_OFF)
            self.btn_sym.setVisible(False)
            def _on_sym_toggled(checked):
                self.sym_mode = checked
                self.btn_sym.setStyleSheet(_SYM_ON if checked else _SYM_OFF)
            self.btn_sym.toggled.connect(_on_sym_toggled)
            toolbar.addWidget(self.btn_sym)
            toolbar.addSpacing(2)

            selec_btn = QPushButton("SELEC")
            selec_btn.setFixedSize(46, 26)
            selec_btn.setToolTip(tr("pdf_tooltip_selec"))
            selec_btn.setStyleSheet(
                _BTN_SS.format(fg="#aaa", bd="#3a3a3a", fgh="#fff", bdh="#0077bb")
            )
            selec_btn.clicked.connect(self._show_select_menu)
            toolbar.addWidget(selec_btn)
            toolbar.addSpacing(2)

            clr_btn = QPushButton("CLEAR")
            clr_btn.setFixedSize(46, 26)
            clr_btn.setToolTip(tr("pdf_tooltip_clear"))
            clr_btn.setStyleSheet(
                _BTN_SS.format(fg="#888", bd="#3a3a3a", fgh="#fff", bdh="#555")
            )
            clr_btn.clicked.connect(self._clear_plan_de_feu)
            toolbar.addWidget(clr_btn)
            toolbar.addSpacing(2)

            self.btn_3d = QPushButton("3D")
            self.btn_3d.setCheckable(True)
            self.btn_3d.setFixedSize(30, 26)
            self.btn_3d.setToolTip(tr("pdf2_show_3d"))
            self.btn_3d.setStyleSheet(
                _BTN_SS.format(fg="#aaa", bd="#3a3a3a", fgh="#fff", bdh="#0077bb")
            )
            self.btn_3d.clicked.connect(self._toggle_3d_window)
            toolbar.addWidget(self.btn_3d)
            # Bouton 3D visible dans la barre d'outils du plan de feu. Il reste
            # aussi le porteur d'état pour Affichage ▸ Fenêtre externe ▸ Plan 3D
            # (setChecked), et le menu suit son signal.
            self.btn_3d.setVisible(True)
            toolbar.addSpacing(2)

            # Toujours "DMX" : vert = sortie ON, rouge = sortie OFF. Placé tout à droite.
            self.dmx_toggle_btn = QPushButton("DMX")
            self.dmx_toggle_btn.setCheckable(True)
            self.dmx_toggle_btn.setChecked(True)
            self.dmx_toggle_btn.setFixedSize(40, 26)
            self.dmx_toggle_btn.setToolTip(tr("pdf_tooltip_dmx_toggle"))
            self.dmx_toggle_btn.setStyleSheet(
                _BTN_SS.format(fg="#00cc66", bd="#00cc66", fgh="#00ff88", bdh="#00ff88")
            )
            self.dmx_toggle_btn.clicked.connect(self._on_dmx_toggle_clicked)
            toolbar.addWidget(self.dmx_toggle_btn)

            root.addLayout(toolbar)
        else:
            # Stubs pour éviter les AttributeError (sans parent = pas de fenêtre top-level).
            # Taille nulle : ces boutons n'ont ni texte ni style, et du code
            # ailleurs les rend visibles selon l'état (_sync_sym_visibility
            # rallume btn_sym dès 2 lyres sélectionnées). Sans toolbar, ça
            # posait un rectangle gris nu de 100x30 dans le coin du plan.
            # Les cacher ne suffit donc pas - il faut qu'ils ne puissent rien
            # dessiner même affichés.
            for _nom in ("dmx_toggle_btn", "btn_3d", "btn_target", "btn_sym",
                         "btn_pixmap"):
                _b = QPushButton(self)
                _b.setFixedSize(0, 0)
                _b.setVisible(False)
                setattr(self, _nom, _b)

        # ── Canvas ─────────────────────────────────────────────────
        self.canvas = FixtureCanvas(self)
        self.canvas.compact = True
        self.canvas.show_statusbar = False  # barre "n fixtures / vue uniquement" masquée (gain de place)
        # Interactivité découplée de la toolbar : par défaut suit show_toolbar
        # (comportement historique), mais REC Lumière demande explicitement un
        # plan interactif SANS toolbar (interactive=True) pour envoyer des états.
        # `select_only` : plan interactif mais UNIQUEMENT pour sélectionner
        # (clic + lasso) - pas de drag pan/tilt de lyre, pas de menus couleur.
        # Utilisé par l'éditeur d'effet (cible « Sélection ») pour ne surtout pas
        # modifier l'état réel des projecteurs pendant l'édition.
        _interactive = True if select_only else (
            show_toolbar if interactive is None else interactive)
        self.canvas._read_only   = not _interactive
        self.canvas._select_only = select_only
        # Plan « sélecteur » (éditeur d'effet) : afficher le rang de sélection.
        # Ailleurs (vue principale) ce serait du bruit - la sélection y sert à
        # poser une couleur, pas à ordonner un chenillard.
        self.canvas.show_selection_order = select_only
        root.addWidget(self.canvas)

        self._dirty = True  # Redessiner seulement si les données ont changé

        # Timer de refresh - 50 ms quand strobe actif, 100 ms sinon
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._timer_tick)
        self.timer.start(50)

        self.refresh_target_btn()

    def toolbar_full_width(self) -> int:
        """Largeur qu'il faut quand TOUS les boutons sont là, 🎯 🎨 SYM compris.

        Ces trois-là n'apparaissent qu'avec une sélection : la barre débordait
        alors de la colonne et le bouton DMX, tout à droite, était coupé avec le
        bord du plan (26/12/2026). La fenêtre principale en fait la largeur
        minimale de la colonne, pour qu'elle ne saute pas à chaque sélection.
        """
        tb = getattr(self, '_toolbar', None)
        if tb is None:
            return 0
        total = 0
        for i in range(tb.count()):
            it = tb.itemAt(i)
            w = it.widget()
            total += w.minimumWidth() if w is not None else it.minimumSize().width()
        m = self.layout().contentsMargins()
        return total + tb.spacing() * (tb.count() - 1) + m.left() + m.right()

    # ── Undo du plan 2D (Ctrl+Z) ─────────────────────────────────────────────
    #
    # Le Ctrl+Z du dialogue Patch DMX porte sur le PATCH (adresses, position des
    # icônes sur le plan) et ne touche ni à l'intensité, ni à la couleur, ni au
    # pan/tilt. Ce qu'on applique depuis le clic droit du plan 2D n'était donc
    # rattrapable par rien : c'est ce que cette pile ajoute.

    _UNDO_MAX = 40

    # Tout ce que le menu contextuel du plan 2D peut modifier sur un projecteur.
    # Liste établie en relevant les affectations `p.<attr> = …` de _show_context_menu.
    # ⚠ Toute nouvelle commande ajoutée à ce menu doit inscrire son attribut ici,
    # sinon le Ctrl+Z ne la restaurera pas - c'est le seul point à tenir à jour.
    _UNDO_ATTRS = (
        "level", "pan", "tilt", "color_wheel", "strobe_speed", "shutter",
        "gobo", "gobo_rotation", "prism", "prism_rotation", "zoom", "effects",
        "focus", "gobo2", "speed", "mode_value",
        "amber_boost", "orange_boost", "white_boost", "uv",
        "_manual_color", "_manual_move", "_manual_beam", "_special_master",
    )
    _UNDO_COLOR_ATTRS = ("color", "base_color")   # QColor : à recopier
    _UNDO_DEEP_ATTRS  = ("channel_extras",)       # dict : à copier en profondeur

    def _snapshot_state(self):
        """État complet de tous les projecteurs.

        Quand un effet tourne, l'état d'origine vit dans `effect_saved_colors`
        du main window et pas dans le projecteur - on capture les deux, sinon
        annuler pendant un effet ne rendrait rien de visible.
        """
        esc = getattr(self.main_window, 'effect_saved_colors', {}) if self.main_window else {}
        snap = {}
        for p in self.projectors:
            st = {a: getattr(p, a) for a in self._UNDO_ATTRS if hasattr(p, a)}
            for a in self._UNDO_COLOR_ATTRS:
                if hasattr(p, a):
                    st[a] = QColor(getattr(p, a))
            for a in self._UNDO_DEEP_ATTRS:
                if hasattr(p, a):
                    st[a] = copy.deepcopy(getattr(p, a))
            st["__esc__"] = esc.get(id(p))
            snap[id(p)] = st
        return snap

    def push_undo(self):
        """À appeler AVANT toute modification depuis le plan 2D."""
        snap = self._snapshot_state()
        if not snap:
            return
        if self._undo_stack and self._undo_stack[-1] == snap:
            return                      # rien n'a bougé depuis le dernier point
        self._undo_stack.append(snap)
        if len(self._undo_stack) > self._UNDO_MAX:
            del self._undo_stack[:-self._UNDO_MAX]

    def undo(self):
        """Restaure l'état d'avant la dernière modification. True si effectif."""
        if not self._undo_stack:
            return False
        snap = self._undo_stack.pop()
        esc = getattr(self.main_window, 'effect_saved_colors', {}) if self.main_window else {}
        by_id = {id(p): p for p in self.projectors}
        for pid, st in snap.items():
            p = by_id.get(pid)
            if p is None:
                continue                # fixture supprimée entre-temps
            for a, v in st.items():
                if a == "__esc__":
                    continue
                setattr(p, a, QColor(v) if isinstance(v, QColor) else v)
            # Reprendre la main, sinon les mémoires réécrivent tout au tick suivant
            p._manual_move = True
            if st.get("__esc__") is not None:
                esc[pid] = st["__esc__"]
            else:
                esc.pop(pid, None)
        if self.main_window and getattr(self.main_window, 'dmx', None):
            self.main_window.dmx.update_from_projectors(self.projectors)
        self.canvas.update()
        return True

    _AIM_TYPES = ('Moving Head', 'Lyre', 'Laser')

    def selected_projectors(self):
        """Projecteurs sélectionnés, dans l'ordre du plan (un seul passage)."""
        g_cnt, out = {}, []
        sel = self.selected_lamps
        for p in self.projectors:
            g = p.group
            li = g_cnt.get(g, 0)
            g_cnt[g] = li + 1
            if (g, li) in sel:
                out.append(p)
        return out

    def refresh_target_btn(self, selected=None):
        """🎯 n'apparaît que si la sélection contient au moins une lyre.

        Il reste affiché tant que le ciblage est armé : c'est lui qui permet
        de le désarmer, même si la sélection a bougé entre-temps.
        """
        if selected is None:
            selected = self.selected_projectors()
        has_mh = any(getattr(p, 'fixture_type', '') in self._AIM_TYPES
                     for p in selected)
        show = has_mh or self.btn_target.isChecked()
        # isHidden() et pas isVisible() : ce dernier est faux dès qu'un parent
        # est masqué, on réafficherait le bouton en boucle.
        if self.btn_target.isHidden() == show:
            self.btn_target.setVisible(show)

    def _pixel_map_selection(self, selected=None):
        """Sélection étendue pour un dégradé : une barre/matrice touchée compte
        pour TOUS ses pixels (un dégradé sur un pixel n'a pas de sens)."""
        if selected is None:
            selected = self.selected_projectors()
        out, seen = [], set()
        for p in selected:
            grp = [p]
            mid = getattr(p, 'matrix_id', None)
            if mid is not None:
                grp = [q for q in self.projectors
                       if getattr(q, 'matrix_id', None) == mid]
            for q in grp:
                if id(q) not in seen:
                    seen.add(id(q))
                    out.append(q)
        return out

    def refresh_pixmap_btn(self, selected=None):
        """🎨 visible dès 2 projecteurs couleur sélectionnés ; allumé si un
        dégradé tourne sur la sélection."""
        projs = self.gradient_targets(self._pixel_map_selection(selected))
        show = len(projs) >= 2
        if self.btn_pixmap.isHidden() == show:
            self.btn_pixmap.setVisible(show)
        on = show and any((self._led_effects.get(id(p)) or {}).get("type") == "gradient"
                          for p in projs)
        if self.btn_pixmap.isChecked() != on:
            self.btn_pixmap.blockSignals(True)
            self.btn_pixmap.setChecked(on)
            self.btn_pixmap.blockSignals(False)

    def open_pixel_map(self, projectors=None):
        """Ouvre le panneau Pixel map sur la sélection (ou sur `projectors`)."""
        projs = self._pixel_map_selection(projectors)
        if len(self.gradient_targets(projs)) < 2:
            self.refresh_pixmap_btn()
            return None
        old = getattr(self, '_pixel_map_dlg', None)
        if old is not None:
            try:
                old.close()
            except RuntimeError:
                pass
        dlg = _pixel_map_panel.PixelMapDialog(self, projs, parent=self.window())
        self._pixel_map_dlg = dlg
        dlg.show()
        dlg.adjustSize()
        self._place_pixel_map(dlg)
        self.refresh_pixmap_btn()
        return dlg

    def _place_pixel_map(self, dlg):
        """Ouvre le panneau AU-DESSUS du séquenceur : le plan 2D reste visible
        à côté, c'est lui qui montre le rendu en direct. Sans séquenceur
        affiché, sous le bouton 🎨. Toujours ramené dans l'écran."""
        seq = getattr(self.main_window, 'seq', None) if self.main_window else None
        geo = None
        try:
            if seq is not None and seq.isVisible() and seq.width() > 50:
                tl = seq.mapToGlobal(QPoint(0, 0))
                geo = QRect(tl, seq.size())
        except RuntimeError:
            geo = None
        if geo is not None:
            x = geo.center().x() - dlg.width() // 2
            y = geo.top() + max(0, (geo.height() - dlg.height()) // 2)
        elif not self.btn_pixmap.isHidden() and self.btn_pixmap.width() > 0:
            p = self.btn_pixmap.mapToGlobal(
                self.btn_pixmap.rect().bottomLeft() + QPoint(-4, 4))
            x, y = p.x(), p.y()
        else:
            return
        scr = QApplication.screenAt(QPoint(x + dlg.width() // 2, y + 20))             if 'QApplication' in globals() else None
        if scr is None:
            from PySide6.QtGui import QGuiApplication
            scr = QGuiApplication.screenAt(QPoint(x, y)) or QGuiApplication.primaryScreen()
        if scr is not None:
            a = scr.availableGeometry()
            if hasattr(dlg, 'fit_height'):
                dlg.fit_height(a.height())
                if geo is not None:
                    y = geo.top() + max(0, (geo.height() - dlg.height()) // 2)
            x = max(a.left(), min(x, a.right() - dlg.width()))
            y = max(a.top(), min(y, a.bottom() - dlg.height()))
        dlg.move(x, y)

    _GROUP_LETTERS = {
        "face":     "A",
        "lat":      "B",
        "contre":   "C",
        "douche1":  "D",
        "douche2":  "E",
        "douche3":  "F",
        "groupe_g": "G",
        "groupe_h": "H",
    }

    def _log(self, text, level="info"):
        if self.main_window and hasattr(self.main_window, '_log_message'):
            self.main_window._log_message(text, level)

    def _on_target_toggled(self, active):
        if not active:
            self.canvas.set_target_mode(False)
            self._log("Ciblage désactivé", "info")
            return

        # Le bouton n'apparaît qu'avec une lyre sélectionnée : on vise donc
        # CES lyres-là, sans repasser par le choix des groupes.
        _sel_mh = [p for p in self.selected_projectors()
                   if getattr(p, 'fixture_type', '') in ('Moving Head', 'Laser')]
        if _sel_mh:
            self._activate_target_for_projectors(_sel_mh)
            return

        mh_groups = {}
        for proj in self.projectors:
            if getattr(proj, 'fixture_type', '') in ('Moving Head', 'Laser'):
                mh_groups.setdefault(proj.group, []).append(proj)

        if not mh_groups:
            self.btn_target.blockSignals(True)
            self.btn_target.setChecked(False)
            self.btn_target.blockSignals(False)
            return

        if len(mh_groups) == 1:
            self._activate_target_for_groups(mh_groups, list(mh_groups.keys()))
        else:
            self._show_target_group_menu(mh_groups)

    def _show_target_group_menu(self, mh_groups):
        dlg = QDialog(self, Qt.Popup | Qt.FramelessWindowHint)
        dlg.setStyleSheet(
            "QDialog { background:#111; border:1px solid #2a2a2a; border-radius:8px; }"
        )
        vl = QVBoxLayout(dlg)
        vl.setContentsMargins(10, 8, 10, 8)
        vl.setSpacing(6)

        lbl = QLabel(tr("pdf2_target_groups"))
        lbl.setStyleSheet(
            "color:#555; font-size:9px; font-weight:bold; letter-spacing:2px; background:transparent;"
        )
        vl.addWidget(lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(3)

        btns = {}

        _GRP_ON  = ("QPushButton{background:#00aaff;color:#fff;border:1px solid #0088cc;"
                    "border-radius:3px;font-size:10px;font-weight:bold;}")
        _GRP_OFF = ("QPushButton{background:#2a2a2a;color:#777;border:1px solid #3a3a3a;"
                    "border-radius:3px;font-size:10px;}")

        def _update_target():
            selected = [g for g, b in btns.items() if b.isChecked()]
            if not selected:
                self.canvas.set_target_mode(False)
                self.btn_target.blockSignals(True)
                self.btn_target.setChecked(False)
                self.btn_target.blockSignals(False)
                dlg.close()
            else:
                self._activate_target_for_groups(mh_groups, selected)

        for group in mh_groups:
            letter = self._GROUP_LETTERS.get(group, group[0].upper())
            btn = QPushButton(letter)
            btn.setFixedSize(36, 22)
            btn.setCheckable(True)
            btn.setChecked(True)
            btn.setStyleSheet(_GRP_ON)
            btn.toggled.connect(lambda checked, b=btn:
                b.setStyleSheet(_GRP_ON if checked else _GRP_OFF))
            btn.toggled.connect(lambda _: _update_target())
            btn_row.addWidget(btn)
            btns[group] = btn

        vl.addLayout(btn_row)

        dlg.adjustSize()
        dlg.move(self.btn_target.mapToGlobal(
            self.btn_target.rect().bottomLeft() + QPoint(-4, 4)
        ))

        # Activer le mode ciblage avec tous les groupes (sans allumer les lumières)
        self._activate_target_for_groups(mh_groups, mh_groups)
        dlg.show()

    def _activate_target_for_projectors(self, projs):
        """Ciblage limité à ces lyres : la sélection ne garde qu'elles."""
        ids = {id(p) for p in projs}
        self.selected_lamps.clear()
        g_cnt = {}
        for proj in self.projectors:
            li = g_cnt.get(proj.group, 0)
            g_cnt[proj.group] = li + 1
            if id(proj) in ids:
                self.selected_lamps.add((proj.group, li))
        n = len(projs)
        self._log(f"Ciblage activé - {n} lyre{'s' if n > 1 else ''}", "info")
        self.canvas.set_target_mode(True)
        self.canvas.update()

    def _activate_target_for_groups(self, mh_groups, selected_groups):
        self.selected_lamps.clear()
        g_cnt = {}
        for i, proj in enumerate(self.projectors):
            li = g_cnt.get(proj.group, 0)
            g_cnt[proj.group] = li + 1
            if proj.group in selected_groups and getattr(proj, 'fixture_type', '') in ('Moving Head', 'Laser'):
                self.selected_lamps.add((proj.group, li))

        letters = [self._GROUP_LETTERS.get(g, g[0].upper()) for g in selected_groups]
        self._log(f"Ciblage activé - groupe{'s' if len(letters) > 1 else ''} {', '.join(letters)}", "info")

        self.canvas.set_target_mode(True)
        self.canvas.update()

    def _timer_tick(self):
        has_strobe = (self.strobe_affiche      # pad STROBE de la colonne SUPER
                      or any(displayed_strobe_speed(p) > 0 for p in self.projectors))
        # Effet rapide en cours : 25 positions/s au lieu de 10. À 10 Hz une lyre
        # reçoit un escalier de consignes, freine/réaccélère à chaque marche et
        # ne suit plus dès qu'on monte la vitesse.
        interval = 40 if (has_strobe or self._effects or self._led_effects) else 100
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        self._dirty = True
        self.refresh()
        self._tick_effects()
        self._refresh_sym_btn()
        _sel = self.selected_projectors()
        self.refresh_target_btn(_sel)
        self.refresh_pixmap_btn(_sel)

    def _refresh_sym_btn(self):
        """Affiche/cache btn_sym selon le nombre de lyres sélectionnées."""
        # Un seul passage : l'ancienne version rappelait _local_idx_for (qui
        # reparcourt tous les projecteurs) pour chaque projecteur ET pour
        # chaque lampe sélectionnée - du O(n³) rejoué 10 fois par seconde.
        g_cnt, n_lyres = {}, 0
        for p in self.projectors:
            g  = p.group
            li = g_cnt.get(g, 0)
            g_cnt[g] = li + 1
            if ((g, li) in self.selected_lamps
                    and getattr(p, 'fixture_type', '') in ('Moving Head', 'Laser')):
                n_lyres += 1
        show = n_lyres >= 2
        if self.btn_sym.isVisible() != show:
            self.btn_sym.setVisible(show)
        # SYM ne retombe à zéro que quand il devient indisponible (< 2 lyres).
        #
        # Il y avait ici un second cas « le bouton vient d'apparaître → SYM
        # off », détecté via isVisible(). Piège : isVisible() est faux dès
        # qu'un PARENT est caché (page masquée, splitter replié, fenêtre
        # minimisée), sans que la sélection ait bougé. Au retour, SYM était
        # donc désarmé en silence - et tant que le plan restait masqué, ce
        # branchement le remettait à zéro 10 fois par seconde. Le cas était
        # de toute façon redondant : si le bouton était caché c'est qu'il y
        # avait moins de 2 lyres, et la garde ci-dessous a déjà désarmé SYM.
        if not show and self.sym_mode:
            self.sym_mode = False
            self.btn_sym.blockSignals(True)
            self.btn_sym.setChecked(False)
            self.btn_sym.blockSignals(False)

    def _local_idx_for(self, global_idx):
        """Retourne (group, local_idx) pour un index global."""
        g_cnt = {}
        for i, p in enumerate(self.projectors):
            g = p.group; li = g_cnt.get(g, 0); g_cnt[g] = li + 1
            if i == global_idx:
                return (g, li)
        return None

    # ── API externe (identique a l'ancienne version) ────────────────

    @property
    def lamps(self):
        """Liste de (group, local_idx, None) pour compatibilite"""
        result = []
        group_counters = {}
        for proj in self.projectors:
            g = proj.group
            li = group_counters.get(g, 0)
            group_counters[g] = li + 1
            result.append((g, li, None))
        return result

    def refresh(self):
        if self._dirty:
            self.canvas.update()
            self._dirty = False

    def mark_dirty(self):
        """Signale qu'un repaint est nécessaire au prochain tick."""
        self._dirty = True

    def _tick_effects(self):
        """Applique les effets automatiques Pan/Tilt + LED à 10 fps."""
        if not self._effects and not self._led_effects:
            self._fx_last_tick = None
            return

        # Temps réel écoulé depuis le tick précédent, borné : un gel de l'UI ne
        # doit pas faire sauter l'effet d'un demi-tour.
        _now = _time.monotonic()
        _last = getattr(self, '_fx_last_tick', None)
        dt = _EffectState.DT if _last is None else min(0.25, max(0.0, _now - _last))
        self._fx_last_tick = _now
        # Fader 9 (vitesse des effets) : il règle aussi les effets rapides,
        # ×1 à sa position par défaut (cf. core.quick_fx_fader_mult).
        try:
            from core import quick_fx_fader_mult
            dt *= quick_fx_fader_mult(getattr(self.main_window, 'effect_speed', 80)
                                      if self.main_window else 80)
        except Exception:
            pass

        # Effets Pan/Tilt (Moving Head)
        dead = []
        for proj_id, state in self._effects.items():
            proj = next((p for p in self.projectors if id(p) == proj_id), None)
            if proj is None:
                dead.append(proj_id)
                continue
            pan, tilt = state.tick(dt)
            proj.pan  = pan
            proj.tilt = tilt
        for proj_id in dead:
            del self._effects[proj_id]

        # Effets LED (breath / flash / color_pulse)
        dead_led = []
        for proj_id, eff in self._led_effects.items():
            proj = next((p for p in self.projectors if id(p) == proj_id), None)
            if proj is None:
                dead_led.append(proj_id)
                continue
            eff["phase"] += 2 * _math_eff.pi * eff["speed"] * dt
            _ph = eff["phase"] + eff.get("phase_offset", 0.0)   # déphasage par fixture
            if eff["type"] == "color_pulse":
                factor = (_math_eff.sin(_ph) + 1) / 2
                lvl = max(5, int(eff["saved_level"] * (0.1 + 0.9 * factor)))
                bc = eff["pulse_color"]
                proj.base_color = bc
            elif eff["type"] == "breath":
                factor = (_math_eff.sin(_ph) + 1) / 2
                lvl = max(5, int(eff["saved_level"] * (0.15 + 0.85 * factor)))
                bc = eff["saved_color"]
            elif eff["type"] == "rainbow":
                hue = int(_ph * 57.296) % 360
                bc = QColor.fromHsv(hue, 255, 255)
                lvl = eff["saved_level"]
                proj.base_color = bc
            elif eff["type"] == "strobe":
                if _math_eff.sin(_ph) >= 0:
                    lvl = eff["saved_level"]
                    bc = QColor(255, 255, 255)
                else:
                    lvl = 0
                    bc = QColor(0, 0, 0)
                proj.base_color = bc
            elif eff["type"] == "rouge_blanc":
                factor = (_math_eff.sin(_ph) + 1) / 2
                gb = int(factor * 255)
                bc = QColor(255, gb, gb)
                lvl = eff["saved_level"]
                proj.base_color = bc
            elif eff["type"] == "gradient":
                # Pixel map : couleur lue sur le dégradé à la POSITION de la
                # fixture sur le plan, décalée du défilement (en tours).
                bc = QColor(*_pixel_map.output_for(
                    eff["grad_spec"], eff.get("grad_s", 0.0),
                    eff["phase"] / (2 * _math_eff.pi),
                    _pixel_map.is_wheel_fixture(proj)))
                lvl = eff["saved_level"]
                _noir_roue = False
                _prof = getattr(proj, 'dmx_profile', None) or []
                if 'ColorWheel' in _prof and not ('R' in _prof and 'G' in _prof
                                                  and 'B' in _prof):
                    # Roue = TEINTE seulement ; la luminosité du dégradé (noir,
                    # rouge sombre…) passe par le DIM. Sans ça une image noire
                    # laissait la lyre allumée sur son dernier slot, dim à fond.
                    _mx = max(bc.red(), bc.green(), bc.blue())
                    lvl = int(round(eff["saved_level"] * _mx / 255.0))
                    if _mx > 0:
                        _k = 255.0 / _mx
                        bc = QColor(min(255, int(bc.red() * _k)),
                                    min(255, int(bc.green() * _k)),
                                    min(255, int(bc.blue() * _k)))
                    else:
                        # Noir : la roue ne tourne pas, seul le dim ferme.
                        _noir_roue = True
                        bc = QColor(proj.base_color) if proj.base_color else bc
                proj.base_color = bc
                # Lyre à ROUE de couleurs : sa teinte vient de `color_wheel`,
                # pas du RVB (qu'elle n'a pas). Sans ça la roue restait sur
                # son slot d'avant - le blanc - et la lyre s'allumait BLANCHE
                # en 3D comme en vrai. Même métrique que la couche « Dégradé »
                # du moteur (`MainWindow._update_color_wheel`).
                _mw = self.main_window
                if (not _noir_roue and _mw is not None
                        and hasattr(_mw, '_update_color_wheel')):
                    _mw._update_color_wheel(proj, bc)
            else:  # "flash"
                factor = max(0.0, _math_eff.sin(_ph))
                lvl = int(eff["saved_level"] * factor)
                bc = eff["saved_color"]
            proj.level = lvl
            br = lvl / 100.0
            proj.color = QColor(
                int(bc.red()   * br),
                int(bc.green() * br),
                int(bc.blue()  * br),
            )
        for proj_id in dead_led:
            del self._led_effects[proj_id]

        if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
            self.main_window.dmx.update_from_projectors(self.projectors)
        self.canvas.update()

    def start_effect(self, projectors, effect, speed, amplitude):
        """Démarre un effet Pan/Tilt sur une liste de projecteurs."""
        for proj in projectors:
            self._effects[id(proj)] = _EffectState(
                effect, speed, amplitude,
                center_pan=getattr(proj, 'pan', 32768),
                center_tilt=getattr(proj, 'tilt', 32768)
            )

    def stop_effect(self, projectors):
        """Stoppe l'effet Pan/Tilt sur une liste de projecteurs."""
        for proj in projectors:
            self._effects.pop(id(proj), None)

    def start_led_effect(self, projectors, effect_type, speed, color=None):
        """Démarre un effet LED (breath/flash/color_pulse) sur une liste de projecteurs."""
        for proj in projectors:
            base_col = getattr(proj, 'base_color', None) or getattr(proj, 'color', QColor(255, 255, 255))
            saved_lvl = max(10, proj.level) if proj.level > 0 else 80
            self._led_effects[id(proj)] = {
                "type":         effect_type,
                "phase":        0.0,
                "phase_offset": 0.0,    # déphasage par fixture (slider DÉPHASAGE)
                "speed":        speed,
                "base_speed":   speed,  # vitesse "naturelle" - référence du slider VITESSE
                # Niveau de RÉFÉRENCE de l'effet : forcé > 0, sinon un projecteur
                # éteint resterait éteint et l'effet serait invisible.
                "saved_level":  saved_lvl,
                "saved_color": QColor(base_col),
                # État à RESTAURER au stop - distinct du précédent, qui est une
                # amplitude de travail et pas l'état d'origine.
                "restore_level": proj.level,
                "restore_color": QColor(base_col),
                "pulse_color": QColor(color) if color is not None else QColor(base_col),
                # Position de roue d'origine : le dégradé fait tourner la roue
                # des lyres sans RVB, « Arrêter » doit la rendre.
                "restore_wheel": int(getattr(proj, 'color_wheel', 0) or 0),
            }

    def snapshot_led_state(self, projectors):
        """État (niveau, couleur de base) avant allumage, pour un retour fidèle."""
        snap = {}
        for p in projectors:
            bc = getattr(p, 'base_color', None) or getattr(p, 'color', None) \
                or QColor(255, 255, 255)
            snap[id(p)] = (p.level, QColor(bc))
        return snap

    def set_restore_state(self, projectors, snapshot):
        """
        Fixe l'état de retour d'un effet déjà démarré.

        Les boutons d'effet allument le projecteur AVANT de lancer l'effet :
        sans ça l'état mémorisé serait celui d'après allumage, et « stop »
        laisserait la fixture allumée en blanc au lieu de la rendre à son
        état d'origine.
        """
        for p in projectors:
            eff = self._led_effects.get(id(p))
            if eff and id(p) in snapshot:
                lvl, col = snapshot[id(p)]
                eff["restore_level"] = lvl
                eff["restore_color"] = QColor(col)

    def stop_led_effect(self, projectors):
        """Stoppe l'effet LED et rend la fixture à son état d'avant l'effet."""
        for proj in projectors:
            eff = self._led_effects.pop(id(proj), None)
            if not eff:
                continue
            # restore_* = l'état réel d'avant ; saved_* n'est qu'une amplitude
            lvl = eff.get("restore_level", eff["saved_level"])
            bc = eff.get("restore_color") or eff["saved_color"]
            proj.level = lvl
            # base_color DOIT être rendue : les effets l'écrasent (arc-en-ciel,
            # strobe, pulse). Sans ça la fixture garde la couleur de l'effet et
            # le prochain changement de niveau repart d'une base fausse.
            proj.base_color = QColor(bc)
            if "restore_wheel" in eff and hasattr(proj, 'color_wheel'):
                proj.color_wheel = eff["restore_wheel"]
            br = max(0, lvl) / 100.0
            proj.color = QColor(
                int(bc.red()   * br),
                int(bc.green() * br),
                int(bc.blue()  * br),
            )

    @staticmethod
    def _qe_value_to_mult(value):
        """Slider 0-100 → multiplicateur de vitesse (0 ≈ 0.1×, 50 = 1.0×, 100 = 2.0×)."""
        return max(0.1, value / 50.0)

    def set_quick_effect_speed(self, projectors, value):
        """Règle en direct la vitesse des effets rapides actifs sur ces projecteurs.
        La valeur (0-100) est mémorisée et appliquée aussi aux prochains effets lancés."""
        self._qe_speed = max(0, min(100, int(value)))
        mult = self._qe_value_to_mult(self._qe_speed)
        for proj in projectors:
            st = self._effects.get(id(proj))
            if st:
                st.speed = st.base_speed * mult
            led = self._led_effects.get(id(proj))
            if led:
                led["speed"] = led["base_speed"] * mult

    def set_quick_effect_amplitude(self, projectors, value):
        """Règle en direct l'amplitude (course du mouvement) des effets lyres actifs.
        Sans effet sur les effets LED (pas de notion d'amplitude)."""
        self._qe_amplitude = max(0, min(100, int(value)))
        mult = self._qe_value_to_mult(self._qe_amplitude)   # 50 = 1.0×
        for proj in projectors:
            st = self._effects.get(id(proj))
            if st:
                st.amplitude = st.base_amplitude * mult

    def set_quick_effect_phase(self, projectors, value):
        """Décale la phase de chaque fixture (effet de vague). 0 = synchrone,
        100 = un cycle complet réparti sur l'ensemble des fixtures."""
        self._qe_phase = max(0, min(100, int(value)))
        spread = (self._qe_phase / 100.0) * 2 * _math_eff.pi
        n = max(1, len(projectors))
        for i, proj in enumerate(projectors):
            off = (i / n) * spread
            st = self._effects.get(id(proj))
            if st:
                st.phase_offset = off
            led = self._led_effects.get(id(proj))
            if led:
                led["phase_offset"] = off

    def matrix_pixel_chains(self, projectors):
        """
        Pour chaque barre/matrice touchée, ses pixels ordonnés le long du ruban.

        L'ordre (ligne puis colonne) est ce qui donne son sens à un chenillard :
        c'est lui qui définit « de la gauche vers la droite ».
        """
        mids = {getattr(p, 'matrix_id', None) for p in projectors}
        mids.discard(None)
        chains = []
        for mid in mids:
            px = [p for p in self.projectors
                  if getattr(p, 'matrix_id', None) == mid
                  and getattr(p, 'matrix_role', None) == 'pixel']
            px.sort(key=lambda p: (getattr(p, 'pixel_row', 0) or 0,
                                   getattr(p, 'pixel_col', 0) or 0))
            if px:
                chains.append(px)
        return chains

    # Directions de propagation d'un effet. Une barre 1D n'est PAS limitée à
    # l'horizontale : « radial » y devient un motif miroir (1&8, 2&7, 3&6…).
    PIXEL_DIRECTIONS = ("h", "v", "diag", "radial", "radial_in",
                        "odd_even", "chain")

    @staticmethod
    def _pixel_phase_scalar(row, col, rows, cols, direction):
        """
        Position normalisée (0..1) d'un pixel selon la direction de propagation.

        C'est tout le moteur spatial : convertir (ligne, colonne) en un scalaire
        que le déphasage transforme en balayage. Les motifs ne diffèrent que par
        cette formule.

        Sur une barre (rows == 1) :
        - « radial »    part du centre vers les extrémités ;
        - « radial_in » part des extrémités vers le centre - c'est le motif
          1&8, puis 2&7, puis 3&6, les paires symétriques allumées ensemble.
        """
        _c = (cols - 1) or 1
        _r = (rows - 1) or 1
        if direction == "v":
            return row / _r
        if direction == "diag":
            return (row / _r + col / _c) / 2.0
        if direction in ("radial", "radial_in"):
            # Écarts au centre, ramenés dans [-1, 1] sur chaque axe présent
            dy = (row - (rows - 1) / 2.0) / (_r / 2.0) if rows > 1 else 0.0
            dx = (col - (cols - 1) / 2.0) / (_c / 2.0) if cols > 1 else 0.0
            # Normaliser par la diagonale des axes RÉELLEMENT présents, sinon
            # une barre plafonnerait à 0.707 et n'atteindrait jamais ses bords.
            norm = _math_eff.hypot(1.0 if cols > 1 else 0.0,
                                   1.0 if rows > 1 else 0.0) or 1.0
            d = min(1.0, _math_eff.hypot(dx, dy) / norm)
            return (1.0 - d) if direction == "radial_in" else d
        return col / _c        # "h" et repli

    def start_pixel_effect(self, pixels, effect_type, speed=1.0, cycles=1.0,
                           direction="h"):
        """
        Effet réparti sur une barre/matrice.

        C'est le même effet LED que sur un projecteur classique, appliqué à
        chaque pixel avec un déphasage fonction de sa POSITION : le moteur
        existant suffit, un chenillard n'est qu'une onde décalée pixel à pixel.

        `cycles`    = nombre de motifs visibles simultanément.
        `direction` = h (gauche→droite), v (haut→bas), diag, radial (centre→bords),
                      chain (ordre de câblage).
        """
        self.start_led_effect(pixels, effect_type, speed)
        n = max(1, len(pixels))
        rows = max((getattr(p, 'matrix_rows', 1) or 1) for p in pixels)
        cols = max((getattr(p, 'matrix_cols', 1) or 1) for p in pixels)
        for i, p in enumerate(pixels):
            led = self._led_effects.get(id(p))
            if not led:
                continue
            if direction == "chain" or rows <= 1:
                # Barre 1D : la position dans la chaîne EST la position spatiale
                scalar = (i / n) if direction == "chain" else \
                    self._pixel_phase_scalar(0, getattr(p, 'pixel_col', i) or i,
                                             1, max(cols, n), "h")
            else:
                scalar = self._pixel_phase_scalar(
                    getattr(p, 'pixel_row', 0) or 0,
                    getattr(p, 'pixel_col', 0) or 0,
                    rows, cols, direction)
            # Négatif : le motif progresse dans le sens de la direction
            led["phase_offset"] = -scalar * 2 * _math_eff.pi * cycles

    # ── Pixel map (dégradé spatial) ─────────────────────────────────────────
    @staticmethod
    def gradient_targets(projectors):
        """Fixtures pilotables par un dégradé : les pixels plutôt que les
        masters de barre/matrice, sans machines à fumée."""
        out = []
        for p in projectors:
            if getattr(p, 'matrix_role', None) == 'master':
                continue
            if fixture_is_fx_machine(p):
                continue
            out.append(p)
        return out

    def _gradient_scalars(self, projectors, spec):
        return _pixel_map.spec_positions(
            [(getattr(p, 'canvas_x', None), getattr(p, 'canvas_y', None))
             for p in projectors], spec)

    def start_gradient_effect(self, projectors, spec):
        """Lance un dégradé sur ces fixtures. Chacune lit sa couleur à sa
        position sur le plan : c'est le « pixel map »."""
        projs = self.gradient_targets(projectors)
        if not projs:
            return []
        snap = self.snapshot_led_state(projs)
        # Roue d'origine des fixtures déjà sous effet (sinon on mémoriserait
        # le slot posé par le dégradé comme position de retour).
        _old_wheels = {id(p): self._led_effects[id(p)].get("restore_wheel")
                       for p in projs if self._led_effects.get(id(p))}
        # Une fixture déjà sous effet garde son VRAI état d'origine : relancer
        # le dégradé ne doit pas mémoriser les couleurs du dégradé comme état
        # de retour, sinon « Arrêter » les laisserait figées.
        for p in projs:
            old = self._led_effects.get(id(p))
            if old:
                snap[id(p)] = (old.get("restore_level", p.level),
                               QColor(old.get("restore_color") or old["saved_color"]))
        for p in projs:
            # Prise en main de la couleur : sans ce drapeau une mémoire levée
            # réimposerait sa couleur en HTP à chaque image.
            p._manual_color = True
            if hasattr(p, 'release_color_overrides'):
                p.release_color_overrides()
            if p.level < 5:
                p.level = 100
        self.start_led_effect(projs, "gradient", float(spec.speed))
        self.set_restore_state(projs, snap)
        for p in projs:
            w = _old_wheels.get(id(p))
            if w is not None:
                self._led_effects[id(p)]["restore_wheel"] = w
        for p, s in zip(projs, self._gradient_scalars(projs, spec)):
            eff = self._led_effects.get(id(p))
            if eff:
                eff["grad_spec"] = spec
                eff["grad_s"] = s
                eff["effect_key"] = "pixel_map"
        self._tick_effects()
        return projs

    def update_gradient_effect(self, projectors, spec):
        """Applique de nouveaux réglages SANS remettre la phase à zéro : le
        dégradé ne saute pas pendant qu'on tourne un curseur."""
        projs = [p for p in self.gradient_targets(projectors)
                 if (self._led_effects.get(id(p)) or {}).get("type") == "gradient"]
        if not projs:
            return self.start_gradient_effect(projectors, spec)
        # Phase commune : celle de la première fixture, recopiée partout pour
        # rester synchrones même si certaines ont été relancées entre-temps.
        ph = self._led_effects[id(projs[0])]["phase"]
        for p, s in zip(projs, self._gradient_scalars(projs, spec)):
            eff = self._led_effects[id(p)]
            eff["grad_spec"] = spec
            eff["grad_s"] = s
            eff["speed"] = eff["base_speed"] = float(spec.speed)
            eff["phase"] = ph
        self._tick_effects()
        return projs

    def stop_gradient_effect(self, projectors):
        projs = [p for p in self.gradient_targets(projectors)
                 if (self._led_effects.get(id(p)) or {}).get("type") == "gradient"]
        self.stop_led_effect(projs)
        if self.main_window and getattr(self.main_window, 'dmx', None):
            self.main_window.dmx.update_from_projectors(self.projectors)
        self.canvas.update()

    def set_htp_overrides(self, overrides):
        if overrides != self._htp_overrides:
            self._htp_overrides = overrides
            self._dirty = True

    def set_kill_display(self, gardes):
        """Solo FLASH KILL : afficher eteint tout ce qui est HORS `gardes`.

        `gardes` = set des groupes epargnes, ou None hors solo.

        Le KILL ne modifie AUCUN etat du show (c'est une porte appliquee et
        defaite le temps d'une frame, juste avant l'envoi DMX) : le modele reste
        allume, et le repaint etant differe il ne verrait de toute facon jamais
        la coupure. D'ou ce drapeau d'affichage, seul moyen de montrer a l'ecran
        ce qui part vraiment sur les lampes.
        """
        if gardes != getattr(self, '_kill_display', None):
            self._kill_display = gardes
            self._dirty = True

    def set_dmx_blocked(self):
        self.dmx_toggle_btn.setChecked(False)
        self.dmx_toggle_btn.setStyleSheet(
            "QPushButton { background: #1e1e1e; color: #cc3333; border: 1px solid #cc3333; "
            "border-radius: 4px; font-size: 10px; font-weight: bold; } "
            "QPushButton:hover { background: #2a2a2a; color: #ff4444; border-color: #ff4444; } "
            "QPushButton:pressed { background: #333; }"
        )

    def set_dmx_unblocked(self):
        """Réactive le toggle DMX après une reconnexion de licence."""
        self.dmx_toggle_btn.setChecked(True)
        self.dmx_toggle_btn.setStyleSheet(
            "QPushButton { background: #1e1e1e; color: #00cc66; border: 1px solid #00cc66; "
            "border-radius: 4px; font-size: 10px; font-weight: bold; } "
            "QPushButton:hover { background: #2a2a2a; color: #00ff88; border-color: #00ff88; } "
            "QPushButton:pressed { background: #333; }"
        )

    def is_dmx_enabled(self):
        return self.dmx_toggle_btn.isChecked()

    def _flush_dmx(self):
        """Envoie immédiatement l'état des projecteurs en DMX."""
        if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
            self.main_window.dmx.update_from_projectors(self.projectors)
        mw = self.main_window
        if mw and hasattr(mw, '_plan3d') and mw._plan3d.isVisible():
            mw._plan3d.refresh(self.projectors)

    # ── DMX toggle ──────────────────────────────────────────────────

    def _on_dmx_toggle_clicked(self, _checked=False):
        """Clic sur le bouton DMX. Couper demande confirmation.

        Seul CE chemin demande : couper le DMX à la main en pleine prestation
        éteint toute la salle, et le bouton est petit, collé à ses voisins, dans
        une barre qu'on manipule à tâtons dans le noir. Les autres chemins
        passent par `_toggle_dmx_output` et ne demandent rien - une coupure
        déclenchée depuis la tablette ou le Stream Deck est déjà un geste
        délibéré, et personne n'est devant l'écran pour répondre.

        ⚠️ Le bouton est `checkable` : son état a DÉJÀ basculé quand ce slot
        s'exécute. Refuser veut donc dire le remettre comme il était.
        """
        if not self.dmx_toggle_btn.isChecked():        # on vient de passer OFF
            rep = QMessageBox.question(
                self, tr("pdf_dmx_off_title"), tr("pdf_dmx_off_msg"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if rep != QMessageBox.Yes:
                # `setChecked` n'émet pas `clicked` (réservé au geste utilisateur) :
                # pas de récursion à craindre ici.
                self.dmx_toggle_btn.setChecked(True)
                return
        self._toggle_dmx_output()

    def _toggle_dmx_output(self):
        if self.main_window and hasattr(self.main_window, '_license'):
            if not self.main_window._license.dmx_allowed:
                self.dmx_toggle_btn.setChecked(False)
                from PySide6.QtWidgets import QMessageBox as _QMB
                state = self.main_window._license.state
                from license_manager import LicenseState
                if state == LicenseState.TRIAL_EXPIRED:
                    msg = tr("pdf_dmx_trial_expired_msg")
                elif state == LicenseState.LICENSE_EXPIRED:
                    msg = tr("pdf_dmx_lic_expired_msg")
                else:
                    msg = tr("pdf_dmx_not_activated_msg")
                _QMB.warning(self.main_window, tr("pdf_artnet_output_title"), msg)
                return
        on = self.dmx_toggle_btn.isChecked()
        if on:
            self.dmx_toggle_btn.setStyleSheet(
                "QPushButton { background: #1e1e1e; color: #00cc66; border: 1px solid #00cc66; "
                "border-radius: 4px; font-size: 10px; font-weight: bold; } "
                "QPushButton:hover { background: #2a2a2a; color: #00ff88; border-color: #00ff88; } "
                "QPushButton:pressed { background: #333; }"
            )
        else:
            self.dmx_toggle_btn.setStyleSheet(
                "QPushButton { background: #1e1e1e; color: #cc3333; border: 1px solid #cc3333; "
                "border-radius: 4px; font-size: 10px; font-weight: bold; } "
                "QPushButton:hover { background: #2a2a2a; color: #ff4444; border-color: #ff4444; } "
                "QPushButton:pressed { background: #333; }"
            )

    def _toggle_3d_window(self):
        if self.main_window and hasattr(self.main_window, 'toggle_3d_window'):
            self.main_window.toggle_3d_window()

    # ── Selection helpers ────────────────────────────────────────────

    def selection_ordered(self):
        """Sélection courante DANS L'ORDRE de sélection : [(groupe, index_local)…].

        `selected_lamps` est un set : il perd l'ordre des clics, alors que c'est
        justement lui qui donne son sens à un chenillard (cible « Sélection » d'un
        effet). On rejoue donc `selected_lamps_ordered`, filtré par le set pour
        écarter les entrées périmées, puis on ajoute les lampes entrées par un
        autre chemin (Ctrl+A, presets de groupe…) dans l'ordre du plan.

        La liste ordonnée est réécrite au passage : elle reste ainsi le reflet
        exact du set, quel que soit le chemin de sélection utilisé.
        """
        sel = self.selected_lamps
        ordered = []
        vus = set()
        for k in getattr(self, 'selected_lamps_ordered', []):
            if k in sel and k not in vus:
                ordered.append(k)
                vus.add(k)
        for k in projector_selection_keys(self.projectors):
            if k in sel and k not in vus:
                ordered.append(k)
                vus.add(k)
        self.selected_lamps_ordered = ordered
        return list(ordered)

    def selection_rank_map(self):
        """{(groupe, index_local): rang 0-based} de la sélection ordonnée."""
        return {k: i for i, k in enumerate(self.selection_ordered())}

    # ── Préc. / Tous / Suiv. : parcourir un groupe projecteur par projecteur ──

    def _step_pool_courant(self):
        """(pool, pos) du parcours en cours.

        `pool` = la sélection de départ, dans l'ordre de sélection ; `pos` =
        rang du projecteur visé, ou None quand on est sur « Tous ». Le parcours
        n'est gardé que si la sélection est encore celle qu'il a posée : dès
        qu'on sélectionne autre chose (clic, SELEC, Ctrl+A…), la nouvelle
        sélection devient le pool.
        """
        sel  = set(self.selected_lamps)
        pool = list(getattr(self, '_step_pool', None) or [])
        pos  = getattr(self, '_step_pos', None)
        valide = bool(pool) and (
            (pos is None and sel == set(pool))
            or (pos is not None and 0 <= pos < len(pool) and sel == {pool[pos]}))
        if not valide:
            pool, pos = self.selection_ordered(), None
            self._step_pool, self._step_pos = pool, pos
        return pool, pos

    def step_selection(self, direction):
        """+1 = suivant, -1 = précédent, 0 = tous. Boucle du dernier au 1er.

        Ne touche à AUCUN réglage : le projecteur quitté garde ce qu'on lui a
        fait, comme sur une console. Renvoie l'index global du projecteur qui
        « porte » la nouvelle sélection (pour rouvrir le menu dessus), ou None
        s'il n'y a rien à parcourir.
        """
        pool, pos = self._step_pool_courant()
        if len(pool) < 2:
            return None
        if direction == 0:
            pos = None
            nouvelle = list(pool)
        else:
            if pos is None:
                pos = 0 if direction > 0 else len(pool) - 1
            else:
                pos = (pos + direction) % len(pool)
            nouvelle = [pool[pos]]
        self._step_pos = pos
        self.selected_lamps.clear()
        self.selected_lamps.update(nouvelle)
        self.selected_lamps_ordered = list(nouvelle)
        self.refresh()
        self.canvas._notify_cpb()
        keys = projector_selection_keys(self.projectors)
        try:
            return keys.index(nouvelle[0])
        except ValueError:
            return None

    # ── Symétrie Pan (bouton ⇄ SYM) ──────────────────────────────────

    def _sym_norm_x(self, proj):
        """Abscisse normalisée d'un projecteur - délègue à la fonction module."""
        return sym_norm_x(proj, self.projectors)

    def sym_mirror_ids(self, projs):
        """Lyres à passer en Pan miroir - délègue à la fonction module."""
        return sym_mirror_ids(projs, self.projectors)

    def _deselect_all(self):
        self.selected_lamps.clear()
        self.selected_lamps_ordered.clear()
        self.refresh()

    def _select_all(self):
        self.selected_lamps.clear()
        self.selected_lamps_ordered.clear()
        for group, local_idx, _ in self.lamps:
            self.selected_lamps.add((group, local_idx))
        self.refresh()

    def _clear_all_projectors(self):
        self._effects.clear()
        self._led_effects.clear()
        for proj in self.projectors:
            proj._manual_color = False   # CLEAR rend la main aux mémoires
            proj._manual_move  = False
            proj._manual_beam  = False
            proj.level = 0
            proj.base_color = QColor(0, 0, 0)
            proj.color = QColor(0, 0, 0)
            # Canaux spéciaux
            proj.uv           = 0
            proj.white_boost  = 0
            proj.amber_boost  = 0
            proj.orange_boost = 0
            # Moving head
            proj.pan, proj.tilt = rest_pantilt(proj)   # repos selon l'accroche
            proj.gobo         = 0
            proj.gobo_rotation = 0
            proj.zoom         = 0
            proj.shutter      = 255
            proj.color_wheel  = 0
            proj.prism        = 0
            proj.prism_rotation = 0
            proj.effects      = 0
            proj.focus = proj.gobo2 = proj.speed = proj.mode_value = 0
            proj.preset1 = proj.preset2 = proj.preset3 = proj.preset4 = 0
            proj.strobe_speed = 0
            # Vider les contrôles bruts (curseurs avancés) : sinon un canal
            # « Mode »/« Effects »/Reset posé à la main reste actif (channel_extras
            # est prioritaire dans le moteur DMX) → le canal ne revient pas au défaut.
            proj.channel_extras = {}
        self.selected_lamps.clear()
        self.refresh()

    def _clear_plan_de_feu(self):
        """Éteint tous les projecteurs depuis le plan de feu et envoie le DMX."""
        self._clear_all_projectors()
        if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
            self.main_window.dmx.update_from_projectors(self.projectors)
        if self.main_window and hasattr(self.main_window, '_log_message'):
            self.main_window._log_message("Plan de feu - CLEAR tous projecteurs", "info")

    def _select_group(self, selection):
        self.selected_lamps.clear()
        if selection == "pairs_lat_contre":
            for group, idx, _ in self.lamps:
                if group == "contre" and idx in (1, 4):
                    self.selected_lamps.add((group, idx))
                elif group == "lat":
                    self.selected_lamps.add((group, idx))
        elif selection == "impairs_lat_contre":
            for group, idx, _ in self.lamps:
                if group == "contre" and idx in (0, 2, 3, 5):
                    self.selected_lamps.add((group, idx))
        elif selection == "all_lat_contre":
            for group, idx, _ in self.lamps:
                if group in ("contre", "lat"):
                    self.selected_lamps.add((group, idx))
        else:
            for group, idx, _ in self.lamps:
                if group == selection:
                    self.selected_lamps.add((group, idx))
        self.refresh()

    # Mapping groupe interne → lettre affichée
    _GROUP_LABEL = {
        "face":     "Groupe A",
        "lat":      "Groupe B",
        "contre":   "Groupe C",
        "douche1":  "Groupe D",
        "douche2":  "Groupe E",
        "douche3":  "Groupe F",
        "groupe_g": "Groupe G",
        "groupe_h": "Groupe H",
        "public":   "Public",
        "lyre":     "Lyres",
        "barre":    "Barres",
        "strobe":   "Strobos",
        "fumee":    "Fumée",
    }

    def _show_select_menu(self):
        """Affiche le menu de sélection des projecteurs."""
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background: #1e1e1e; color: #ccc; border: 1px solid #3a3a3a; } "
            "QMenu::item { padding: 6px 20px; } "
            "QMenu::item:selected { background: #0077bb; color: #fff; } "
            "QMenu::separator { background: #3a3a3a; height: 1px; margin: 3px 8px; }"
        )

        menu.addAction(tr("pdf_select_all"),    self._select_all)
        menu.addAction(tr("pdf_deselect_all"),  self._deselect_all)
        menu.addSeparator()

        # Trouver le bouton SELEC pour positionner le menu
        sender = self.sender()
        if sender:
            pos = sender.mapToGlobal(sender.rect().bottomLeft())
        else:
            pos = self.mapToGlobal(self.rect().topRight())

        # Choisir un groupe ici sert à le RÉGLER : on enchaîne sur le menu de
        # réglages (celui du clic droit), qui vise toute la sélection.
        def _selec_puis_regler(selectionner):
            selectionner()
            self._open_selection_settings(pos)

        # Groupes présents dans les projecteurs, dans l'ordre du mapping
        present_groups = {p.group for p in self.projectors}
        for internal, label in self._GROUP_LABEL.items():
            if internal in present_groups:
                menu.addAction(tr_name(label), lambda g=internal: _selec_puis_regler(
                    lambda: self._select_group(g)))

        # Groupes non répertoriés dans le mapping
        unlisted = present_groups - set(self._GROUP_LABEL)
        for g in sorted(unlisted):
            menu.addAction(g.capitalize(), lambda grp=g: _selec_puis_regler(
                lambda: self._select_group(grp)))

        # Groupes de sélection rapide personnalisés - 1 clic direct
        if self._custom_groups:
            menu.addSeparator()
            for gname, members in self._custom_groups.items():
                act = menu.addAction(f"★  {gname}  ({len(members)})")
                act.triggered.connect(lambda checked, m=members: _selec_puis_regler(
                    lambda: self._select_custom_group(m)))

        menu.addSeparator()
        menu.addAction(tr("pdf_add_group_from_sel"), self._open_add_group_dialog)
        if self._custom_groups:
            menu.addAction(tr("pdf_manage_groups"), self._open_group_manager)

        menu.exec(pos)

    def _open_selection_settings(self, global_pos):
        """Ouvre le menu de réglages sur la sélection courante.

        Différé d'un tour de boucle : on est appelé depuis une action du menu
        SELEC, qui n'a pas encore fini de se refermer - ouvrir un second menu
        modal pendant ce temps le ferait disparaître aussitôt.
        """
        self.canvas._notify_cpb()
        if not self.selected_lamps:
            return
        # Appareil « porteur » du menu : le premier sélectionné dans l'ordre du
        # plan. Les réglages s'appliquent ensuite à toute la sélection
        # (_get_target_projectors).
        keys = projector_selection_keys(self.projectors)
        idx = next((i for i, k in enumerate(keys) if k in self.selected_lamps), None)
        if idx is None:
            return
        QTimer.singleShot(0, lambda: self._show_fixture_context_menu(global_pos, idx))

    def _open_add_group_dialog(self):
        """Sauvegarde la sélection courante comme groupe de sélection rapide."""
        from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QMessageBox

        if not self.selected_lamps:
            QMessageBox.information(self, tr("pdf_no_selection_title"), tr("pdf_no_selection_msg"))
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(tr("pdf_new_group_title"))
        dlg.setFixedSize(340, 145)
        dlg.setStyleSheet("QDialog { background: #1a1a1a; color: #ddd; }")

        vl = QVBoxLayout(dlg)
        vl.setContentsMargins(20, 16, 20, 16)
        vl.setSpacing(12)

        count = len(self.selected_lamps)
        s = "s" if count > 1 else ""
        sp = "s" if count > 1 else ""
        lbl = QLabel(tr("pdf_new_group_lbl", count=count, s=s, sp=sp))
        lbl.setStyleSheet("font-size: 12px; color: #aaa;")
        vl.addWidget(lbl)

        inp = QLineEdit()
        inp.setPlaceholderText(tr("pdf_group_example"))
        inp.setStyleSheet(
            "QLineEdit { background: #111; color: #fff; border: 1px solid #444; "
            "border-radius: 4px; padding: 5px 8px; font-size: 13px; }"
            "QLineEdit:focus { border-color: #0077bb; }"
        )
        vl.addWidget(inp)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_cancel = QPushButton(tr("pdf_btn_cancel"))
        btn_ok = QPushButton(tr("pdf_btn_create"))
        for b, fg, bg in [(btn_cancel, "#888", "#1e1e1e"), (btn_ok, "#fff", "#007a45")]:
            b.setFixedHeight(28)
            b.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid #3a3a3a; "
                f"border-radius: 4px; font-size: 12px; font-weight: bold; }} "
                f"QPushButton:hover {{ background: {'#2a2a2a' if bg == '#1e1e1e' else '#009950'}; }}"
            )
        btn_cancel.clicked.connect(dlg.reject)
        btn_ok.clicked.connect(dlg.accept)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        vl.addLayout(btn_row)

        inp.setFocus()
        inp.returnPressed.connect(dlg.accept)

        if dlg.exec() != QDialog.Accepted:
            return

        group_name = inp.text().strip()
        if not group_name:
            return

        # Sauvegarder la selection courante comme groupe rapide
        self._custom_groups[group_name] = frozenset(self.selected_lamps)
        self._save_custom_groups()

    def _select_custom_group(self, members):
        """Restaure la sélection d'un groupe personnalisé."""
        self.selected_lamps.clear()
        self.selected_lamps.update(members)
        self.refresh()

    @staticmethod
    def _groups_file_path():
        import pathlib
        return pathlib.Path.home() / ".mystrow_selection_groups.json"

    def _save_custom_groups(self):
        """Persiste les groupes personnalisés sur disque."""
        try:
            data = {}
            for name, members in self._custom_groups.items():
                data[name] = [[str(g), int(i)] for g, i in members]
            path = self._groups_file_path()
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[PlanDeFeu] Groupes sauvegardés ({len(data)}) → {path}")
        except Exception:
            import traceback
            print(f"[PlanDeFeu] Erreur sauvegarde groupes:")
            traceback.print_exc()

    def _load_custom_groups(self):
        """Charge les groupes personnalisés depuis le disque."""
        try:
            import pathlib
            path = self._groups_file_path()
            if not path.exists():
                print(f"[PlanDeFeu] Pas de fichier groupes: {path}")
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            for name, members in data.items():
                self._custom_groups[name] = frozenset((str(g), int(i)) for g, i in members)
            print(f"[PlanDeFeu] Groupes chargés ({len(data)}) ← {path}")
        except Exception:
            import traceback
            print(f"[PlanDeFeu] Erreur chargement groupes:")
            traceback.print_exc()

    def _delete_custom_group(self, name):
        """Supprime un groupe de sélection rapide personnalisé."""
        self._custom_groups.pop(name, None)
        self._save_custom_groups()

    def _open_group_manager(self):
        """Dialog de gestion des groupes personnalisés : réordonner, renommer, supprimer."""
        from PySide6.QtWidgets import (
            QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
            QListWidget, QListWidgetItem, QLineEdit, QMessageBox,
        )
        from PySide6.QtCore import Qt

        dlg = QDialog(self)
        dlg.setWindowTitle(tr("pdf_manage_groups_title"))
        dlg.setMinimumSize(380, 420)
        dlg.setStyleSheet(
            "QDialog { background: #1a1a1a; color: #ddd; }"
            "QListWidget { background: #111; color: #ddd; border: 1px solid #333;"
            " border-radius: 4px; font-size: 13px; outline: none; }"
            "QListWidget::item { padding: 8px 12px; border-radius: 3px; }"
            "QListWidget::item:selected { background: #0077bb; color: #fff; }"
            "QListWidget::item:hover:!selected { background: #222; }"
            "QPushButton { background: #2a2a2a; color: #ccc; border: 1px solid #3a3a3a;"
            " border-radius: 4px; font-size: 12px; padding: 4px 12px; }"
            "QPushButton:hover { background: #333; color: #fff; }"
            "QPushButton:disabled { color: #444; border-color: #222; }"
            "QLineEdit { background: #111; color: #fff; border: 1px solid #444;"
            " border-radius: 4px; padding: 4px 8px; font-size: 13px; }"
            "QLineEdit:focus { border-color: #0077bb; }"
        )

        vl = QVBoxLayout(dlg)
        vl.setContentsMargins(16, 14, 16, 14)
        vl.setSpacing(10)

        title = QLabel(tr("pdf_groups_saved_title"))
        title.setStyleSheet("font-size: 13px; font-weight: bold; color: #fff;")
        vl.addWidget(title)

        sub = QLabel(tr("pdf_groups_reorder_hint"))
        sub.setStyleSheet("font-size: 10px; color: #666;")
        sub.setWordWrap(True)
        vl.addWidget(sub)

        lw = QListWidget()
        lw.setDragDropMode(QListWidget.InternalMove)
        lw.setSelectionMode(QListWidget.SingleSelection)
        for gname, members in self._custom_groups.items():
            s = "s" if len(members) > 1 else ""
            item = QListWidgetItem(tr("pdf_group_item_text", name=gname, n=len(members), s=s))
            item.setData(Qt.UserRole, gname)
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            lw.addItem(item)
        vl.addWidget(lw, 1)

        # ── Barre de renommage ─────────────────────────────────────────────────
        rename_row = QHBoxLayout()
        rename_edit = QLineEdit()
        rename_edit.setPlaceholderText(tr("pdf_rename_new_ph"))
        rename_edit.setFixedHeight(30)
        btn_rename = QPushButton(tr("pdf_btn_rename"))
        btn_rename.setFixedHeight(30)
        btn_rename.setEnabled(False)
        rename_row.addWidget(rename_edit, 1)
        rename_row.addWidget(btn_rename)
        vl.addLayout(rename_row)

        # ── Boutons ───────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_up  = QPushButton("▲")
        btn_dn  = QPushButton("▼")
        btn_del = QPushButton(tr("pdf_btn_delete_group"))
        btn_del.setStyleSheet(
            "QPushButton { background: #2a0000; color: #cc4444; border: 1px solid #3a1111;"
            " border-radius: 4px; font-size: 12px; padding: 4px 12px; }"
            "QPushButton:hover { background: #440000; color: #ff6666; }"
            "QPushButton:disabled { color: #444; border-color: #222; }"
        )
        for b in (btn_up, btn_dn, btn_del):
            b.setFixedHeight(30)
            b.setEnabled(False)
        btn_row.addWidget(btn_up)
        btn_row.addWidget(btn_dn)
        btn_row.addStretch()
        btn_row.addWidget(btn_del)
        vl.addLayout(btn_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("border: none; border-top: 1px solid #2a2a2a;")
        vl.addWidget(sep)

        close_row = QHBoxLayout()
        btn_close = QPushButton(tr("pdf_btn_close"))
        btn_close.setFixedHeight(32)
        btn_close.clicked.connect(dlg.accept)
        close_row.addStretch()
        close_row.addWidget(btn_close)
        vl.addLayout(close_row)

        # ── Logique ────────────────────────────────────────────────────────────
        def _on_selection():
            has = lw.currentRow() >= 0
            btn_up.setEnabled(has and lw.currentRow() > 0)
            btn_dn.setEnabled(has and lw.currentRow() < lw.count() - 1)
            btn_del.setEnabled(has)
            btn_rename.setEnabled(has)
            if has:
                name = lw.currentItem().data(Qt.UserRole)
                rename_edit.setText(name)

        def _move(delta):
            row = lw.currentRow()
            if row < 0:
                return
            new_row = row + delta
            if new_row < 0 or new_row >= lw.count():
                return
            item = lw.takeItem(row)
            lw.insertItem(new_row, item)
            lw.setCurrentRow(new_row)
            _apply_order()

        def _apply_order():
            new_groups = {}
            for i in range(lw.count()):
                name = lw.item(i).data(Qt.UserRole)
                if name in self._custom_groups:
                    new_groups[name] = self._custom_groups[name]
            self._custom_groups.clear()
            self._custom_groups.update(new_groups)
            self._save_custom_groups()

        def _do_rename():
            row = lw.currentRow()
            if row < 0:
                return
            old_name = lw.item(row).data(Qt.UserRole)
            new_name = rename_edit.text().strip()
            if not new_name or new_name == old_name:
                return
            if new_name in self._custom_groups:
                QMessageBox.warning(dlg, tr("pdf_existing_name_title"),
                                    tr("pdf_existing_name_msg", name=new_name))
                return
            members = self._custom_groups.pop(old_name)
            # Reconstruire le dict en conservant l'ordre
            new_groups = {}
            for i in range(lw.count()):
                n = lw.item(i).data(Qt.UserRole)
                new_groups[new_name if n == old_name else n] = (
                    members if n == old_name else self._custom_groups.get(n)
                )
            self._custom_groups.clear()
            self._custom_groups.update(new_groups)
            self._save_custom_groups()
            item = lw.item(row)
            item.setData(Qt.UserRole, new_name)
            s = "s" if len(members) > 1 else ""
            item.setText(tr("pdf_group_item_text", name=new_name, n=len(members), s=s))

        def _do_delete():
            row = lw.currentRow()
            if row < 0:
                return
            name = lw.item(row).data(Qt.UserRole)
            rep = QMessageBox.question(
                dlg, tr("pdf_delete_group_title"),
                tr("pdf_delete_group_msg", name=name),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if rep != QMessageBox.Yes:
                return
            self._custom_groups.pop(name, None)
            self._save_custom_groups()
            lw.takeItem(row)
            _on_selection()

        lw.currentRowChanged.connect(lambda _: _on_selection())
        lw.model().rowsMoved.connect(lambda *_: _apply_order())
        btn_up.clicked.connect(lambda: _move(-1))
        btn_dn.clicked.connect(lambda: _move(1))
        btn_del.clicked.connect(_do_delete)
        btn_rename.clicked.connect(_do_rename)
        rename_edit.returnPressed.connect(_do_rename)

        dlg.exec()

    # ── Couleur / dimmer ─────────────────────────────────────────────

    def _get_target_projectors(self, group, idx):
        full = self.selection_ordered()
        targets = []
        for g, i in full:
            projs = [p for p in self.projectors if p.group == g]
            if i < len(projs):
                targets.append((projs[i], g, i))
        if not targets:
            projs = [p for p in self.projectors if p.group == group]
            if idx < len(projs):
                targets.append((projs[idx], group, idx))
        return targets

    def _apply_color_to_targets(self, targets, color, close_menu=None):
        for proj, g, i in targets:
            # Prise en main manuelle : les mémoires ne doivent plus écraser la
            # couleur de cette fixture (sinon send_dmx_update la réapplique en
            # HTP 40 fois par seconde). Libérée par CLEAR.
            proj._manual_color = True
            # Choisir une couleur reprend la main sur les canaux couleur : un
            # R/G/B/W réglé au curseur brut primerait sinon sur elle, et la
            # fixture resterait sur la teinte des curseurs.
            proj.release_color_overrides()
            proj.base_color = color
            if proj.level == 0:
                proj.level = 100
            brightness = proj.level / 100.0
            proj.color = QColor(
                int(color.red() * brightness),
                int(color.green() * brightness),
                int(color.blue() * brightness)
            )
            # Effet rapide en cours (chenillard, respiration, scintillement…) :
            # il suit la couleur choisie. Il tournait sur la couleur figée à son
            # lancement - blanc le plus souvent - et le clic sur une pastille
            # ne changeait rien (remontée de Nico, 04/11/26). Couleur de retour
            # au stop = celle-ci aussi : c'est la dernière que l'on a choisie.
            # Arc-en-ciel / dégradé / strobe : la couleur, c'est l'effet.
            _eff = self._led_effects.get(id(proj))
            if _eff and _eff.get("type") in ("flash", "breath", "color_pulse"):
                _eff["saved_color"] = QColor(color)
                _eff["pulse_color"] = QColor(color)
                _eff["restore_color"] = QColor(color)
        if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
            self.main_window.dmx.update_from_projectors(self.projectors)
        self.canvas.update()
        if close_menu:
            close_menu.close()

    def _set_dimmer_for_targets(self, targets, level):
        for proj, g, i in targets:
            self.set_projector_dimmer(proj, level)

    def set_projector_dimmer(self, proj, level):
        proj.level = level
        if level > 0:
            brightness = level / 100.0
            proj.color = QColor(
                int(proj.base_color.red() * brightness),
                int(proj.base_color.green() * brightness),
                int(proj.base_color.blue() * brightness)
            )
        else:
            proj.color = QColor(0, 0, 0)
        # Si un effet est actif, mettre à jour le niveau de base dans l'état sauvegardé.
        # Cela déplace le centre d'oscillation ET garantit que le bon niveau est restauré
        # à la fin de l'effet.
        mw = self.main_window
        esc = getattr(mw, 'effect_saved_colors', {}) if mw else {}
        if id(proj) in esc:
            sv = esc[id(proj)]
            esc[id(proj)] = (sv[0], proj.color, level) + sv[3:]
        if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
            self.main_window.dmx.update_from_projectors(self.projectors)
        self.refresh()

    def change_projector_color_only(self, group, idx, color):
        projs = [p for p in self.projectors if p.group == group]
        if idx < len(projs):
            p = projs[idx]
            p.base_color = color
            if p.level > 0:
                brightness = p.level / 100.0
                p.color = QColor(
                    int(color.red() * brightness),
                    int(color.green() * brightness),
                    int(color.blue() * brightness)
                )
            else:
                p.color = QColor(0, 0, 0)

    def change_projector_color(self, group, idx, color, pad_row):
        self.change_projector_color_only(group, idx, color)

    # ── Menus contextuels ────────────────────────────────────────────

    def _pos_outside(self, menu):
        """Retourne une position globale qui place le menu en dehors du plan de feu.
        Priorité : droite → gauche → bas → haut du widget."""
        from PySide6.QtGui import QGuiApplication
        widget_tl   = self.mapToGlobal(QPoint(0, 0))
        screen      = QGuiApplication.screenAt(widget_tl) or QGuiApplication.primaryScreen()
        screen_rect = screen.availableGeometry()
        menu_sz     = menu.sizeHint()
        widget_rect = QRect(widget_tl, self.size())

        # Essai à droite
        x = widget_rect.right() + 4
        y = widget_tl.y() + 20
        if x + menu_sz.width() <= screen_rect.right():
            return QPoint(x, max(screen_rect.top(), min(y, screen_rect.bottom() - menu_sz.height())))

        # Essai à gauche
        x = widget_rect.left() - menu_sz.width() - 4
        if x >= screen_rect.left():
            return QPoint(x, max(screen_rect.top(), min(y, screen_rect.bottom() - menu_sz.height())))

        # Essai en bas
        x = widget_tl.x() + 20
        y = widget_rect.bottom() + 4
        if y + menu_sz.height() <= screen_rect.bottom():
            return QPoint(max(screen_rect.left(), min(x, screen_rect.right() - menu_sz.width())), y)

        # Fallback : en haut
        return QPoint(
            max(screen_rect.left(), min(x, screen_rect.right() - menu_sz.width())),
            max(screen_rect.top(), widget_rect.top() - menu_sz.height() - 4)
        )

    def _menu_pos(self, menu, global_pos):
        """Position d'ouverture d'un menu contextuel.
        - Mode normal (fenêtre principale) : à côté du plan (_pos_outside), pour ne
          pas le recouvrir.
        - Mode « au curseur » (_menu_at_cursor, activé dans REC Lumière où le plan
          est embarqué) : pile là où on a cliqué, borné à l'écran."""
        if not getattr(self, '_menu_at_cursor', False) or global_pos is None:
            return self._pos_outside(menu)
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
        sr = screen.availableGeometry()
        sz = menu.sizeHint()
        x = max(sr.left(), min(global_pos.x(), sr.right()  - sz.width()))
        y = max(sr.top(),  min(global_pos.y(), sr.bottom() - sz.height()))
        return QPoint(x, y)

    def _build_raw_channel_panel(self, menu, targets, _wa, _flush):
        """Vue « Curseurs » : un curseur par canal DMX, suivant la sortie réelle.

        Tous les curseurs suivent la sortie en direct ; ce qui change d'un canal
        à l'autre, c'est OÙ part la valeur quand on les bouge (voir `_voie`) :
          • LIÉ    - le canal a un équivalent dans Projector (Dim, Pan, Gobo,
                     R/G/B…). Le curseur écrit la propriété : le panneau normal
                     montre la même chose, et réciproquement. Rien à « rendre »,
                     ↺ reste éteint.
          • FORCÉ  - canal sans équivalent (CTO, Lime, Unused…). Le bouger pose
                     une valeur brute qui prime sur le moteur ; la ligne prend
                     son liseré coloré et ↺ rend le canal au moteur.

        La lecture se fait sur la trame RÉELLEMENT émise (`dmx.dmx_data`) et
        non sur l'état du projecteur : c'est la seule façon de voir ce que la
        fixture reçoit vraiment, effets et mémoires compris.

        Mise en page : les lignes vivent dans une QScrollArea de hauteur bornée,
        et NON en QWidgetAction une par ligne. Une barre à 165 canaux dépassait
        sinon l'écran, et le défilement propre à QMenu (flèches en haut/bas)
        est inutilisable pour viser un curseur.
        """
        from PySide6.QtGui import QFontMetrics

        proj    = targets[0][0]
        profile = list(getattr(proj, 'dmx_profile', None) or [])
        labels  = list(getattr(proj, 'channel_labels', []) or [])
        if not profile:
            info = QLabel(tr("pdf2_raw_no_profile"))
            info.setStyleSheet("color:#666;font-size:11px;padding:10px;")
            _wa(info)
            return

        base_addr = int(getattr(proj, 'start_address', 1) or 1)
        universe  = int(getattr(proj, 'universe', 0) or 0)
        dmx       = getattr(self.main_window, 'dmx', None) if self.main_window else None

        # ── Où va la valeur d'un curseur ? Trois voies, décidées ici ──────
        #
        #   MODÈLE  - le canal a un équivalent dans Projector (Dim, Pan, Gobo,
        #             R/G/B…). On écrit la PROPRIÉTÉ : le pad Pan et les
        #             curseurs du panneau normal montrent alors la même chose,
        #             dans les deux sens. Aucun forçage, donc rien à rendre.
        #   TYPE    - pas d'équivalent (CTO, Lime, roue additive…), mais le type
        #             n'apparaît qu'une fois : on écrit `channel_extras[type]`,
        #             exactement là où lisent les « canaux avancés » du panneau
        #             normal. Les deux vues restent d'accord là aussi.
        #   NUMÉRO  - le type apparaît PLUSIEURS fois (Unused en tête) : une clé
        #             par type piloterait tous ces canaux d'un coup, ce qui
        #             ruinerait la promesse « un curseur = un canal ». On force
        #             alors par numéro, seule clé prioritaire sur tout le reste.
        #
        # ⚠️ R/G/B/W d'une fixture à LED blanche ne sont PAS dans le modèle,
        # malgré les propriétés qui portent leur nom. Le moteur y extrait le
        # blanc commun (W = min(R,G,B)) et le SOUSTRAIT des trois autres :
        # écrire « R = 200 » dans `base_color` ressortait donc ailleurs - le
        # rouge restait à 0, le vert et le bleu baissaient et le blanc montait
        # (remonté sur un PAR R/G/B/Blanc/Ambre/UV, 17/08/2026). Le blanc a le
        # défaut symétrique : sa propriété est un BOOST qui s'AJOUTE au blanc
        # extrait, jamais la valeur du canal.
        #
        # Et ce n'est pas rattrapable par un meilleur calcul : l'extraction
        # impose min(R,G,B) = 0 en sortie, donc aucune couleur de base ne peut
        # demander « du rouge à 200 avec du vert à 255 ». Ces quatre canaux-là
        # sont hors modèle au même titre qu'un CTO ou un Lime, et se reprennent
        # à la main - le liseré et le ↺ disent que le moteur ne les calcule plus.
        _extraction_blanc = "W" in profile and {"R", "G", "B"} <= set(profile)

        def _voie(ctype):
            if profile.count(ctype) > 1:
                return 'num'
            if _extraction_blanc and ctype in ("R", "G", "B", "W"):
                return 'type'
            return 'modele' if ctype in _CANAUX_MODELE else 'type'

        def _force_de(p, num, ctype, par_type):
            ex = getattr(p, 'channel_extras', {}) or {}
            if par_type and ctype in ex:
                return ex[ctype]
            v = ex.get(num)
            return ex.get(str(num)) if v is None else v

        def _ecrire(num, ctype, val, t=targets):
            """Voie MODÈLE : la valeur passe par la propriété du projecteur."""
            for p, _g, _i in t:
                ex = dict(getattr(p, 'channel_extras', {}) or {})
                # Un forçage résiduel sur ce canal masquerait ce qu'on écrit :
                # `channel_extras` gagne toujours contre le modèle.
                for cle in (num, str(num), ctype):
                    ex.pop(cle, None)
                p.channel_extras = ex
                _ecrire_canal_modele(p, ctype, val)
            _flush()

        def _forcer(num, ctype, val, par_type, t=targets):
            """Voies TYPE / NUMÉRO. `val=None` rend le canal au moteur."""
            for p, _g, _i in t:
                ex = dict(getattr(p, 'channel_extras', {}) or {})
                ex.pop(num, None)
                ex.pop(str(num), None)          # jamais deux clés pour un canal
                if par_type:
                    ex.pop(ctype, None)
                if val is not None:
                    ex[ctype if par_type else num] = int(val)
                p.channel_extras = ex
            _flush()

        _MONO    = "font-family:'Consolas','DejaVu Sans Mono',monospace;"
        _H_LIGNE = 32      # assez haut pour viser le curseur sans loucher
        _LARG_NOM = 186    # « Strobe / shutter rapide » ou « Pan Fine » en entier
        _LARG    = 560

        # Le nom du canal est ce qu'on LIT dans cette vue : police posée sur le
        # widget (et non en feuille de style) pour que la mesure d'élision porte
        # sur la vraie police - sinon Qt tronque sans les « … », au ras du mot.
        _POLICE_NOM = QFont()
        _POLICE_NOM.setPixelSize(13)
        _POLICE_NOM.setWeight(QFont.Weight.DemiBold)
        _METRIQUE_NOM = QFontMetrics(_POLICE_NOM)

        def _pct(v):
            return f"{round(v / 255 * 100)} %"

        def _style_ligne(force, pair, teinte):
            """Fond de ligne. Le liseré gauche coloré est le repère de balayage :
            sur 165 lignes, c'est lui qui montre d'un coup d'oeil ce qui est
            forcé, bien avant qu'on lise une valeur."""
            if force:
                fond, liseré, survol = _rgba_hex(teinte, 0.10), teinte, _rgba_hex(teinte, 0.17)
            else:
                fond, liseré, survol = ("#212121" if pair else "transparent"), "transparent", "#2b2b2b"
            return (f"QWidget#chrow{{background:{fond};border-left:2px solid {liseré};"
                    "border-top-right-radius:4px;border-bottom-right-radius:4px;}"
                    f"QWidget#chrow:hover{{background:{survol};}}")

        _style_curseur = _feuille_curseur

        # ── Bandeau de titre : nom de la fixture + légende + « tout auto » ─
        # Le titre du menu, tout en haut, est commun aux deux vues et se perd
        # au-dessus d'une liste de 165 lignes. Ce bandeau-ci est le titre DE LA
        # VUE : il redit sur quoi on travaille (nom + adresse) et se voit.
        bandeau = QWidget(); bandeau.setObjectName("rawband")
        bandeau.setStyleSheet(
            "QWidget#rawband{background:#151b1f;border:1px solid #1f3540;"
            "border-left:3px solid #00d4ff;border-radius:5px;}")
        bh = QHBoxLayout(bandeau)
        bh.setContentsMargins(11, 6, 10, 6); bh.setSpacing(8)

        textes = QVBoxLayout(); textes.setContentsMargins(0, 0, 0, 0); textes.setSpacing(1)
        nom_fix = (getattr(proj, 'name', '') or
                   f"{targets[0][1].capitalize()} {targets[0][2] + 1}")
        if len(targets) > 1:
            nom_fix = tr("pdf_n_fixtures_selected", n=len(targets))
        titre = QLabel(f"🎚  {tr('pdf2_raw_title')}   ·   {nom_fix}")
        titre.setStyleSheet("color:#00d4ff;font-size:13px;font-weight:bold;"
                            "letter-spacing:1px;background:transparent;")
        # L'adresse est calculée, pas traduite : c'est le repère qu'on cherche
        # en vue brute (« mon canal 7, c'est le 107 sur le pupitre »).
        plage = f"CH {base_addr}–{base_addr + len(profile) - 1}"
        sous = QLabel(f"{tr('pdf2_raw_header', n=len(profile))}   ·   {plage}"
                      + (f" · U{universe}" if universe else ""))
        sous.setStyleSheet("color:#6d7c84;font-size:10px;background:transparent;")
        textes.addWidget(titre); textes.addWidget(sous)
        bh.addLayout(textes, 1)

        # Pas de compteur « N forcé » ni de « tout auto » ici : sur une fixture
        # à LED blanche, R/G/B/W SONT repris à la main en permanence (voir
        # `_extraction_blanc`), et annoncer « 4 forcés » à l'ouverture donnait
        # l'impression d'un état anormal à réparer alors que c'est le
        # fonctionnement normal de ces canaux. Le ↺ de chaque ligne reste le
        # moyen de rendre un canal au moteur.
        _wa(bandeau)

        # ── Les lignes de canaux ─────────────────────────────────────────
        box = QWidget(); bv = QVBoxLayout(box)
        bv.setContentsMargins(0, 0, 0, 0); bv.setSpacing(1)

        lignes = []   # dicts : sli, dl, pl, rb, reset

        for num, ctype in enumerate(profile, start=1):
            teinte   = _TEINTE_CANAL.get(ctype, _TEINTE_DEFAUT)
            voie     = _voie(ctype)
            par_type = (voie == 'type')
            force    = (None if voie == 'modele'
                        else _force_de(proj, num, ctype, par_type))
            vue      = (dmx.get_channel(base_addr + num - 1, universe)
                        if dmx else 0)
            cur      = int(force if force is not None else vue)
            pair     = (num % 2 == 0)

            row = QWidget(); row.setObjectName("chrow"); row.setFixedHeight(_H_LIGNE)
            rh = QHBoxLayout(row)
            rh.setContentsMargins(8, 0, 10, 0); rh.setSpacing(9)

            no = QLabel(f"{num:>3}")
            no.setFixedWidth(28)
            no.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

            # Nom lisible du canal : celui du fichier constructeur si on l'a,
            # sinon le type mis en toutes lettres (« PanFine » → « Pan Fine »).
            nom = labels[num - 1] if num - 1 < len(labels) else ""
            nom = nom or _nom_lisible(ctype)
            nl = QLabel(); nl.setFixedWidth(_LARG_NOM)
            nl.setFont(_POLICE_NOM)
            nl.setText(_METRIQUE_NOM.elidedText(nom, Qt.ElideRight, _LARG_NOM - 4))
            nl.setToolTip(f"CH {num} - {ctype}" + (f"\n{nom}" if nom else "")
                          + "\n" + tr("pdf2_raw_linked" if voie == 'modele'
                                      else "pdf2_raw_forcable"))

            sli = _CurseurCanal(Qt.Horizontal)
            sli.setRange(0, 255); sli.setValue(cur)
            sli.setMinimumWidth(180); sli.setFixedHeight(24)
            sli.setFocusPolicy(Qt.NoFocus)
            sli.setCursor(Qt.PointingHandCursor)

            dl = QLabel(f"{cur:>3}")
            dl.setFixedWidth(33)
            dl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

            pl = QLabel(_pct(cur))
            pl.setFixedWidth(38)
            pl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

            # Plus de bouton ↺ par ligne : un canal repris se rend au moteur en
            # reprenant la main dessus (choisir une couleur libère R/G/B/W -
            # `Projector.release_color_overrides`) ou par le Clear du menu. Mais
            # l'état « cette ligne est reprise » reste nécessaire au suivi live,
            # qui doit laisser tranquille un curseur que l'utilisateur mène : il
            # est porté par ce dict, que `_appliquer` tient à jour.
            etat = {'force': force is not None}

            def _appliquer(actif, _row=row, _no=no, _nl=nl, _sli=sli,
                           _dl=dl, _pl=pl, _e=etat, _t=teinte, _p=pair):
                """Habille TOUTE la ligne d'un seul appel : un seul endroit décide
                à quoi ressemble « auto » et à quoi ressemble « forcé »."""
                _e['force'] = actif
                _row.setStyleSheet(_style_ligne(actif, _p, _t))
                _sli.setStyleSheet(_style_curseur(actif, _t))
                _no.setStyleSheet(_MONO + "background:transparent;font-size:11px;"
                                  f"color:{'#9aa2a8' if actif else '#5b6165'};")
                # Pas de `font-size` ici : la police du nom est posée sur le
                # widget (voir `_POLICE_NOM`), et une taille en feuille de style
                # la remplacerait - l'élision serait alors calculée à côté.
                _nl.setStyleSheet("background:transparent;border:none;"
                                  f"color:{'#ffffff' if actif else '#b6bec4'};")
                _dl.setStyleSheet(_MONO + "background:transparent;font-size:14px;"
                                  f"font-weight:bold;color:{_t if actif else '#8d949a'};")
                _pl.setStyleSheet("background:transparent;font-size:11px;"
                                  f"color:{'#7f878d' if actif else '#5b6165'};")

            _appliquer(force is not None)

            def _on_change(v, _n=num, _c=ctype, _v=voie, _pt=par_type,
                           _dl=dl, _pl=pl, _e=etat, _app=_appliquer):
                if _v == 'modele':
                    _ecrire(_n, _c, v)      # pas de forçage : la ligne reste « liée »
                else:
                    _forcer(_n, _c, v, _pt)
                    if not _e['force']:       # 1er contact : le canal passe en forcé
                        _app(True)
                _dl.setText(f"{v:>3}")
                _pl.setText(_pct(v))

            sli.valueChanged.connect(_on_change)

            for w in (no, nl, sli, dl, pl):
                rh.addWidget(w)
            bv.addWidget(row)
            lignes.append({'num': num, 'ctype': ctype, 'par_type': par_type,
                           'sli': sli, 'dl': dl, 'pl': pl,
                           'etat': etat, 'appliquer': _appliquer})

        bv.addStretch()

        # Hauteur bornée : au-delà, on fait défiler la liste plutôt que de
        # pousser le menu hors de l'écran (une barre pixel monte à 165 canaux).
        ecran  = QApplication.primaryScreen()
        haut_max = int((ecran.availableGeometry().height() if ecran else 900) * 0.55)
        contenu  = len(profile) * (_H_LIGNE + 1) + 4

        scroll = QScrollArea()
        scroll.setWidget(box)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedWidth(_LARG)
        scroll.setFixedHeight(min(contenu, haut_max))
        scroll.verticalScrollBar().setSingleStep(_H_LIGNE)
        scroll.viewport().setStyleSheet("background:transparent;")
        scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
            "QScrollBar:vertical{background:transparent;width:9px;margin:2px 1px;}"
            "QScrollBar::handle:vertical{background:#3a3a3a;border-radius:4px;min-height:30px;}"
            "QScrollBar::handle:vertical:hover{background:#00d4ff;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
            "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}")
        _wa(scroll)

        # ── Suivi en direct ───────────────────────────────────────────────
        # Les canaux laissés au moteur affichent ce qui SORT, rafraîchi 10×/s.
        # On ne touche jamais un canal forcé : sa valeur vient de l'utilisateur,
        # la réécrire ferait sauter le curseur sous ses doigts. Et `blockSignals`
        # est indispensable - sans lui, la mise à jour d'affichage déclencherait
        # `valueChanged`, donc une écriture, et le canal bougerait tout seul.
        #
        # Coût : une lecture de liste par ligne et par tick, et seulement tant
        # que le menu est ouvert - la trame est lue d'un bloc plutôt que canal
        # par canal, et les lignes inchangées ne touchent à aucun widget. Rien
        # ici ne tourne pendant le spectacle, et le timer meurt avec le menu.
        def _rafraichir():
            if dmx is None:
                return
            try:
                trame = dmx.dmx_data[max(0, min(3, universe))]
            except (AttributeError, IndexError):
                return
            for l in lignes:
                sli = l['sli']
                if l['etat']['force']:
                    # Reprise à la main : on n'écrase pas, SAUF si le forçage a
                    # disparu du modèle entre-temps - un pad couleur, la palette
                    # ou le Clear rendent ces canaux au moteur (voir
                    # `Projector.release_color_overrides`). Sans ce test, la
                    # ligne restait figée sur son ancienne valeur et le menu
                    # affichait le contraire de ce qui sort.
                    if _force_de(proj, l['num'], l['ctype'], l['par_type']) is not None:
                        continue
                    l['appliquer'](False)
                if sli.isSliderDown():      # doigt sur le curseur : on se tait
                    continue
                # Idem juste après un geste : entre deux crans de molette, la
                # sortie recalculée (arrondi 0-100 % du Dim, extraction du
                # blanc…) reprendrait la main et le réglage semblerait sauter.
                if _time.time() - getattr(sli, '_touche_a', 0) < 0.4:
                    continue
                adr = base_addr + l['num'] - 2      # -1 canal, -1 index 0
                v = trame[adr] if 0 <= adr < len(trame) else 0
                if v != sli.value():
                    sli.blockSignals(True)
                    sli.setValue(v)
                    sli.blockSignals(False)
                    l['dl'].setText(f"{v:>3}")
                    l['pl'].setText(_pct(v))

        suivi = QTimer(menu)
        suivi.timeout.connect(_rafraichir)
        suivi.start(100)
        menu.destroyed.connect(suivi.stop)

    def _show_fixture_context_menu(self, global_pos, fixture_idx):
        proj = self.projectors[fixture_idx]
        group, local_idx = self.canvas._local_idx(fixture_idx)
        targets = self._get_target_projectors(group, local_idx)
        if not targets:
            return

        # Point d'annulation : l'état complet (intensité, couleur, pan/tilt, roue)
        # est capturé à l'OUVERTURE du menu. Un Ctrl+Z ramène donc à ce qu'on
        # avait avant d'ouvrir ce menu, quelle que soit la suite de réglages
        # faits dedans. Accrocher chaque curseur individuellement remplirait la
        # pile à chaque pixel de glisser.
        self.push_undo()

        menu = _PersistentMenu(self)
        menu.setStyleSheet(_MENU_STYLE)

        _SS  = "color:#888; font-size:11px; font-weight:bold; border:none; background:transparent;"
        # Mêmes curseurs que la vue « Curseurs » : même feuille de style
        # (`_feuille_curseur`) et même classe (`_CurseurCanal`, qui saute à la
        # valeur cliquée et se règle à la molette). Les deux vues du menu se
        # manipulent donc pareil - viser 40 % se faisait ici en dix clics de
        # page, là en un seul.
        _SLI = _feuille_curseur(True, _TEINTE_DEFAUT)

        # ── Laser : panneau orienté laser ────────────────────────────────
        # Un laser est piloté comme une lyre par le moteur, mais il ne se
        # RÈGLE pas comme une lyre : pas de dimmer, un canal qui l'allume ET
        # choisit son mode, des dessins au lieu de gobos, et ses animations
        # (rotations, bascules, taille) sont le cœur du réglage - elles
        # dormaient repliées dans « Canaux avancés ». Seulement quand TOUTE la
        # sélection est laser : une sélection mixte garde le menu commun.
        _all_laser = all(getattr(p, 'fixture_type', '') == 'Laser'
                         for p, _g, _i in targets)
        _laser_prof = list(getattr(proj, 'dmx_profile', None) or [])
        _laser_labels = list(getattr(proj, 'channel_labels', None) or [])
        if len(_laser_labels) != len(_laser_prof):
            _laser_labels = []
        # Canal d'allumage = `Preset1` à blocs nommés (convention des lasers
        # intégrés : Éteint / DMX / Auto / Son). Sans blocs, pas de rangée :
        # des boutons inventés enverraient des valeurs de macro au hasard.
        _laser_pow_slots = (
            sorted((getattr(proj, 'preset_slots', None) or {}).get('Preset1', []),
                   key=lambda s: int(s.get('dmx', 0)))
            if _all_laser and 'Preset1' in _laser_prof else [])
        _laser_dmx_val = next((int(s.get('dmx', 0)) for s in _laser_pow_slots
                               if str(s.get('name', '')).strip().upper() == 'DMX'),
                              None)
        _laser_ui = {"refresh": None}

        def _laser_label(ct, defaut):
            """Nom constructeur du canal `ct`, sans ses précisions."""
            if _laser_labels and ct in _laser_prof:
                nom = short_channel_label(_laser_labels[_laser_prof.index(ct)])
                if nom:
                    return nom
            return defaut

        def _laser_wake(t):
            """Passe en DMX un laser encore ÉTEINT dès qu'on règle quelque chose.

            Tant que le canal de mode est sur « Éteint », l'appareil ignore
            tous ses autres canaux : choisir un motif ou une couleur ne
            faisait RIEN, et c'est la première chose qu'on essaie. Un mode
            Auto ou Son choisi exprès, lui, n'est pas écrasé.
            """
            if _laser_dmx_val is None:
                return
            change = False
            for p, _g, _i in t:
                if int(getattr(p, 'preset1', 0) or 0) < _laser_dmx_val:
                    p.preset1 = _laser_dmx_val
                    if p.level == 0:
                        p.level = 100      # affichage 2D/3D : le laser émet
                    change = True
            if change and _laser_ui["refresh"]:
                _laser_ui["refresh"]()

        # ── Grille commune des lignes « étiquette + curseur + valeur » ────
        # Quatre sections construisaient chacune la sienne : Dim et Strobe avec
        # une étiquette LIBRE (qui récupérait tout l'espace en trop et poussait
        # son curseur au milieu du menu), les canaux spéciaux avec 52 px
        # d'étiquette et un curseur figé à 140, les réglages d'effet avec 74 px
        # et un curseur extensible, les canaux avancés avec une largeur calculée
        # sur la longueur des noms. D'où quatre départs de curseur différents
        # dans le même menu (capture utilisateur du 17/08/2026).
        #
        # Une seule grille ici : étiquette de largeur FIXE, curseur qui prend
        # toute la place restante, valeur de largeur fixe collée à droite. Les
        # trois colonnes tombent alors au même x d'une ligne à l'autre, quelle
        # que soit la section - et quelle que soit la largeur du menu.
        _LARG_ETIQ    = 96     # « DÉPHASAGE », « Effects », « Gobo 2 »…
        _LARG_VAL     = 48     # « +100% », « Off », « 255 »
        _MIN_CURSEUR  = 180    # comme la vue « Curseurs »
        _HAUT_CURSEUR = 24     # idem : la poignée de 20 px doit tenir en entier

        # Lignes dont la valeur vient du PROJECTEUR (et non d'un réglage de
        # l'app comme la vitesse des effets rapides) : le Clear les remet à zéro
        # sans fermer le menu, il faut donc pouvoir les rafraîchir.
        _lignes_projo = []

        def _grille(layout, lbl, sli, val, avant=(), formate=None):
            """Pose la grille commune sur une ligne, et y range les 3 colonnes.

            Le curseur reçoit TOUT l'étirement (`addWidget(sli, 1)`) : sans ça
            l'espace en trop part dans l'étiquette ou dans la valeur, et le
            curseur se retrouve décalé d'une ligne à l'autre.

            `avant` glisse des boutons propres à la ligne entre l'étiquette et
            le curseur (le ON/OFF du prisme) : ils décalent le DÉBUT de ce
            curseur-là, mais sa fin et sa valeur restent dans les colonnes.
            """
            layout.setContentsMargins(12, 4, 12, 4); layout.setSpacing(10)
            lbl.setFixedWidth(_LARG_ETIQ)
            sli.setMinimumWidth(_MIN_CURSEUR)
            sli.setMaximumWidth(16777215)      # défait un setFixedWidth hérité
            # Réglages de la vue « Curseurs », sans lesquels le curseur ne LUI
            # ressemble pas malgré la même feuille de style : la poignée fait
            # 20 px de haut avec une marge négative, et le layout du menu ne
            # donnait que 15 px à la barre - elle sortait rognée et aplatie.
            sli.setFixedHeight(_HAUT_CURSEUR)
            sli.setFocusPolicy(Qt.NoFocus)     # pas de rectangle de focus dans un menu
            sli.setCursor(Qt.PointingHandCursor)
            val.setFixedWidth(_LARG_VAL)
            val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            layout.addWidget(lbl)
            for w in avant:
                layout.addWidget(w)
            layout.addWidget(sli, 1); layout.addWidget(val)
            if formate is not None:
                _lignes_projo.append((sli, val, formate))

        def _remettre_lignes_a_zero():
            """Remet les lignes du projecteur à 0 après un Clear.

            Signaux bloqués : les rejouer réécrirait la valeur dans le
            projecteur - inoffensif en soi (tout vient d'être mis à zéro), mais
            `_flush` y repose `_manual_beam`, et le Clear vient justement de le
            libérer pour rendre la fixture aux mémoires.
            """
            for sli, val, formate in _lignes_projo:
                sli.blockSignals(True)
                sli.setValue(0)
                sli.blockSignals(False)
                val.setText(formate(0))

        def _slot_actif(v, valeurs):
            """Valeur du bloc réellement atteint, ou None si on est en deçà.

            Une position de roue - et un programme d'appareil - occupe une
            PLAGE, pas un point : à DMX 150 entre un bloc à 137 et un bloc à
            200, la fixture exécute bien celui de 137. C'est la règle de
            `core.cw_slot_at` (« le dernier bloc franchi »), et le surlignage
            doit la suivre, sinon le menu prétend qu'aucun programme ne tourne
            alors que l'appareil en exécute un.

            Le seuil de tolérance qu'utilisaient le gobo (±16) et la roue (±8)
            n'avait pas ce sens : il n'allumait rien au milieu d'une plage, et
            pouvait allumer un bloc qu'on n'avait pas encore atteint.

            En DEÇÀ du plus petit bloc, on ne rend rien : allumer le premier
            reviendrait à annoncer un programme qui ne tourne pas.
            """
            franchis = [d for d in valeurs if d <= v]
            return max(franchis) if franchis else None

        def _mk_slider_row(label_text, cur_val, max_val, on_change, label_w=None,
                           tip=None):
            """
            Ligne « label + slider + valeur » du menu contextuel.

            Constructeur unique pour TOUTES les sections (Pan/Tilt, roue, prisme,
            canaux avancés…) : sans ça chaque section refaisait sa ligne avec ses
            propres dimensions et couleurs, et le menu partait en patchwork.

            `label_w` n'est plus honoré : la largeur d'étiquette est celle de la
            grille commune, sinon la ligne ne s'alignerait plus sur les autres.
            """
            row_w = QWidget(); row_h = QHBoxLayout(row_w)
            lbl = QLabel(label_text); lbl.setStyleSheet(_SS)
            # Noms constructeurs (laser : « Rotation dans le plan ») : sur deux
            # lignes plutôt que rognés dans la colonne d'étiquette.
            lbl.setWordWrap(len(label_text) > 14)
            if tip:
                lbl.setToolTip(tip)
            sli = _CurseurCanal(Qt.Horizontal)
            sli.setRange(0, max_val); sli.setValue(cur_val)
            sli.setStyleSheet(_SLI)
            val_lbl = QLabel(str(cur_val))
            val_lbl.setStyleSheet("color:#ddd;font-size:12px;font-weight:bold;")
            sli.valueChanged.connect(lambda v: val_lbl.setText(str(v)))
            sli.valueChanged.connect(on_change)
            _grille(row_h, lbl, sli, val_lbl, formate=str)
            return row_w

        def _flush(t=targets, grab=True, wake=True):
            # Toucher un réglage de ce panneau (gobo, rotation, zoom, focus,
            # prisme, canaux bruts…) = prise en main de la fixture. Sans ce
            # drapeau, `_recompute_memory_mix` réimpose les canaux spéciaux de
            # la mémoire active au MOINDRE mouvement de fader : on règle un
            # gobo, on touche un fader, le gobo saute. Même mécanisme que
            # `_manual_color` pour la couleur - libéré par CLEAR et par toute
            # action mémoire volontaire (`_release_manual_grabs`).
            if grab:
                for p, g, i in t:
                    p._manual_beam = True
                # Un réglage = une prise en main : un laser éteint passe en DMX.
                # `wake=False` pour la rangée d'allumage elle-même, sinon
                # cliquer « Éteint » le rallumerait aussitôt.
                if wake and _all_laser:
                    _laser_wake(t)
            if self.main_window and hasattr(self.main_window, 'dmx') and self.main_window.dmx:
                self.main_window.dmx.update_from_projectors(self.projectors)
            self.canvas.update()

        def _wa(widget):
            wa = QWidgetAction(menu)
            wa.setDefaultWidget(widget)
            menu.addAction(wa)
            # Rendue pour les sections repliables : masquer une ligne, c'est
            # masquer son ACTION (`setVisible`), pas son widget - QMenu pose
            # sinon un rectangle vide à la place.
            return wa

        def _clear_targets(t=targets):
            black = QColor(0, 0, 0)
            projs_to_clear = [p for p, g, i in t]
            self.stop_effect(projs_to_clear)
            self.stop_led_effect(projs_to_clear)
            for p, g, i in t:
                p._manual_color  = False   # CLEAR rend la main aux mémoires
                p._manual_move   = False
                p._manual_beam   = False
                p.level          = 0
                p.base_color     = black
                p.color          = black
                p.uv             = 0
                p.white_boost    = 0
                p.amber_boost    = 0
                p.orange_boost   = 0
                p.strobe_speed   = 0
                p.pan, p.tilt    = rest_pantilt(p)   # repos selon l'accroche
                p.gobo           = 0
                p.zoom           = 0
                p.shutter        = 255
                p.color_wheel    = 0
                p.prism          = 0
                p.effects        = 0
                p.focus = p.gobo2 = p.speed = p.mode_value = 0
                p.preset1 = p.preset2 = p.preset3 = p.preset4 = 0
                p.channel_extras = {}
            _flush(grab=False)   # CLEAR libère la fixture, il ne la prend pas en main
            # Le menu reste ouvert : ses curseurs afficheraient sinon les
            # valeurs d'avant, sur une fixture qui vient d'être éteinte.
            _remettre_lignes_a_zero()

        # ── Titre + Clear en haut à droite ──────────────────────────────
        if len(targets) == 1:
            p0, g0, i0 = targets[0]
            info_text = f"{p0.name or (g0.capitalize() + ' ' + str(i0+1))}  (CH {p0.start_address})"
            if getattr(p0, 'fixture_type', '') == 'Gradateur':
                info_text += "  ·  TRAD"
        else:
            info_text = tr("pdf_n_fixtures_selected", n=len(targets))

        n_sel = len(targets)
        title_w = QWidget(); title_h = QHBoxLayout(title_w)
        title_h.setContentsMargins(6, 2, 6, 2); title_h.setSpacing(4)
        lbl = QLabel(info_text)
        lbl.setStyleSheet("color:#00d4ff; font-weight:bold; font-size:12px; padding:4px 8px;")
        title_h.addWidget(lbl, 1)
        clear_top_btn = QPushButton("⬛  Clear" + (f"  ({n_sel})" if n_sel > 1 else ""))
        clear_top_btn.setStyleSheet(
            "QPushButton{background:#1a1a1a;color:#666;border:1px solid #333;border-radius:4px;"
            "font-size:11px;padding:2px 8px;min-height:24px;}"
            "QPushButton:hover{background:#2a1a1a;color:#f44;border-color:#622;}"
        )
        # Le menu RESTE ouvert : on éteint souvent pour repartir d'une fixture
        # propre et continuer à régler dans la foulée, et rouvrir le menu à
        # chaque fois faisait perdre la sélection et la vue en cours.
        # `lambda` obligatoire : `clicked(bool)` passerait son état coché en
        # premier argument, qui atterrirait dans le `t=targets` de la closure.
        clear_top_btn.clicked.connect(lambda: _clear_targets())
        title_h.addWidget(clear_top_btn)

        # ── Bascule CURSEURS ──────────────────────────────────────────────
        # Deux vues du même projecteur : la vue métier (couleur, gobo, pan…) et
        # la vue brute, un curseur par canal DMX. Le choix est retenu sur le
        # plan de feu, pas sur la fixture : on travaille rarement en brut sur un
        # seul appareil, et rebasculer à chaque clic droit serait pénible.
        _raw_on = bool(getattr(self, '_raw_mode', False))
        raw_btn = QPushButton(tr("pdf3_028"))
        raw_btn.setCheckable(True)
        raw_btn.setChecked(_raw_on)
        raw_btn.setToolTip(tr("pdf2_raw_toggle_hint"))
        raw_btn.setStyleSheet(
            "QPushButton{background:#1a1a1a;color:#666;border:1px solid #333;border-radius:4px;"
            "font-size:11px;padding:2px 8px;min-height:24px;}"
            "QPushButton:hover{background:#0d1f2a;color:#00d4ff;border-color:#00566a;}"
            "QPushButton:checked{background:#0d2a33;color:#00d4ff;border-color:#00d4ff;}"
        )

        def _toggle_raw():
            # Rouvrir le menu au même endroit : la bascule doit donner
            # l'impression d'un onglet, pas d'une fenêtre qui disparaît.
            self._raw_mode = not bool(getattr(self, '_raw_mode', False))
            menu.close()
            QTimer.singleShot(0, lambda: self._show_fixture_context_menu(
                global_pos, fixture_idx))

        raw_btn.clicked.connect(_toggle_raw)
        title_h.addWidget(raw_btn)

        close_menu_btn = QPushButton("✕")
        close_menu_btn.setStyleSheet(
            "QPushButton{background:transparent;color:#444;border:none;font-size:13px;"
            "min-width:22px;min-height:24px;padding:0;}"
            "QPushButton:hover{color:#aaa;}"
        )
        close_menu_btn.clicked.connect(menu.close)
        title_h.addWidget(close_menu_btn)
        _wa(title_w)

        # ── ◀ Préc. · Tous · Suiv. ▶ ───────────────────────────────────────
        # Régler un groupe projecteur par projecteur sans le perdre : chaque pas
        # rouvre le menu sur le projecteur visé (même mécanique que la bascule
        # Curseurs), « Tous » rend le groupe entier. Clavier : ← → et ↑.
        _pool, _pos = self._step_pool_courant()
        if len(_pool) > 1:
            def _pas(direction):
                nouvel_idx = self.step_selection(direction)
                if nouvel_idx is None:
                    return
                menu.close()
                QTimer.singleShot(0, lambda: self._show_fixture_context_menu(
                    global_pos, nouvel_idx))

            _STEP_SS = (
                "QPushButton{background:#1a1a1a;color:#aaa;border:1px solid #333;border-radius:4px;"
                "font-size:11px;font-weight:bold;padding:2px 10px;min-height:24px;}"
                "QPushButton:hover{background:#0d1f2a;color:#00d4ff;border-color:#00566a;}"
                "QPushButton:checked{background:#0d2a33;color:#00d4ff;border-color:#00d4ff;}"
            )
            step_w = QWidget(); step_h = QHBoxLayout(step_w)
            step_h.setContentsMargins(10, 0, 10, 2); step_h.setSpacing(6)
            b_prev = QPushButton(tr("pdf_step_prev"))
            b_all  = QPushButton(tr("pdf_step_all", n=len(_pool)))
            b_next = QPushButton(tr("pdf_step_next"))
            b_all.setCheckable(True)
            b_all.setChecked(_pos is None)
            for b in (b_prev, b_all, b_next):
                b.setStyleSheet(_STEP_SS)
                b.setFocusPolicy(Qt.NoFocus)
            b_prev.setToolTip(tr("pdf_step_tip"))
            b_next.setToolTip(tr("pdf_step_tip"))
            b_all.setToolTip(tr("pdf_step_tip"))
            b_prev.clicked.connect(lambda: _pas(-1))
            b_all.clicked.connect(lambda: _pas(0) if _pos is not None else b_all.setChecked(True))
            b_next.clicked.connect(lambda: _pas(+1))
            pos_lbl = QLabel(f"{_pos + 1} / {len(_pool)}" if _pos is not None else "")
            pos_lbl.setStyleSheet("color:#00d4ff;font-size:11px;font-weight:bold;"
                                  "border:none;background:transparent;")
            step_h.addWidget(b_prev)
            step_h.addWidget(b_all, 1)
            step_h.addWidget(b_next)
            step_h.addWidget(pos_lbl)
            _wa(step_w)
            menu._step_cb = _pas

        menu.addSeparator()

        # Vue brute : elle REMPLACE le panneau métier, elle ne s'y ajoute pas.
        # Empiler les deux donnerait un menu de plusieurs écrans de haut sur une
        # barre de 165 canaux.
        if _raw_on:
            self._build_raw_channel_panel(menu, targets, _wa, _flush)
            menu.exec(self._menu_pos(menu, global_pos))
            return

        # ── Laser : rangée d'allumage (EN PREMIER) ───────────────────────
        if _laser_pow_slots:
            _pw_w = QWidget(); _pw_v = QVBoxLayout(_pw_w)
            _pw_v.setContentsMargins(12, 4, 12, 4); _pw_v.setSpacing(5)
            _pw_t = QLabel(tr("pdf_laser_power"))
            _pw_t.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                "border:none;background:transparent;")
            _pw_v.addWidget(_pw_t)
            _pw_row = QHBoxLayout(); _pw_row.setSpacing(5)
            _pw_v.addLayout(_pw_row)
            _pw_off = int(_laser_pow_slots[0].get('dmx', 0))
            _pw_btns = []

            def _pw_style(dv, actif):
                if not actif:
                    return ("QPushButton{background:#1a1a1a;color:#888;border:1px solid #2e2e2e;"
                            "border-radius:6px;font-size:12px;font-weight:bold;min-height:30px;}"
                            "QPushButton:hover{color:#fff;border-color:#555;}")
                if dv == _pw_off:
                    bg, fg = "#3a3a3a", "#ffffff"         # éteint : neutre
                elif dv == _laser_dmx_val:
                    bg, fg = "#00cc66", "#000000"         # piloté par MyStrow
                else:
                    bg, fg = "#ff9900", "#000000"         # autonome : attention
                return (f"QPushButton{{background:{bg};color:{fg};border:none;"
                        "border-radius:6px;font-size:12px;font-weight:bold;min-height:30px;}")

            def _pw_refresh():
                v = int(getattr(targets[0][0], 'preset1', 0) or 0)
                act = _slot_actif(v, [int(s.get('dmx', 0)) for s in _laser_pow_slots])
                for b, dv in _pw_btns:
                    b.setStyleSheet(_pw_style(dv, dv == act))

            def _pw_set(dv, t=targets):
                for p, _g, _i in t:
                    p.preset1 = dv
                    if dv == _pw_off:
                        p.level = 0            # affichage : le laser n'émet plus
                    elif p.level == 0:
                        p.level = 100
                _flush(wake=False)
                _pw_refresh()

            for _s in _laser_pow_slots:
                _dv = int(_s.get('dmx', 0))
                _b = QPushButton(str(_s.get('name', '') or _dv))
                _b.setCursor(Qt.PointingHandCursor)
                _b.setFocusPolicy(Qt.NoFocus)
                _b.setToolTip(f"{_s.get('name', '')} - DMX {_dv}")
                _b.clicked.connect(lambda _=False, v=_dv: _pw_set(v))
                _pw_row.addWidget(_b, 1)
                _pw_btns.append((_b, _dv))
            _pw_refresh()
            _laser_ui["refresh"] = _pw_refresh
            if _laser_dmx_val is not None:
                _pw_t.setToolTip(tr("pdf_laser_power_tip"))
            _wa(_pw_w)
            menu.addSeparator()

        # Pas de dimmer ni de strobe sur un laser qui n'a pas ces canaux : le
        # curseur ne pilotait rien, et on cherchait pourquoi. Le noir passe par
        # « Éteint ». Le curseur est construit quand même (d'autres sections
        # le poussent), il n'est simplement pas affiché.
        _laser_no_dim = _all_laser and not ({'Dim', 'Dim2', 'R', 'G', 'B', 'W'}
                                            & set(_laser_prof))
        _laser_no_strobe = _all_laser and not ({'Strobe', 'Shutter'}
                                               & set(_laser_prof))

        # ── Dimmer (EN PREMIER) ──────────────────────────────────────────
        # Si un effet est actif, afficher le niveau de base sauvegardé (pas la valeur
        # oscillée qui change 25x/s), comme on le fait pour le PanTiltPad.
        _dim_esc = getattr(self.main_window, 'effect_saved_colors', {}) if self.main_window else {}
        _dim_sv  = _dim_esc.get(id(targets[0][0]))
        _dim_init = _dim_sv[2] if (_dim_sv and len(_dim_sv) > 2) else targets[0][0].level

        dim_w = QWidget(); dim_h = QHBoxLayout(dim_w)
        dim_lbl = QLabel(tr("pdf_dim_label")); dim_lbl.setStyleSheet(_SS)
        dim_sli = _CurseurCanal(Qt.Horizontal)
        dim_sli.setRange(0, 100); dim_sli.setValue(_dim_init)
        dim_sli.setStyleSheet(_SLI)
        dim_val = QLabel(f"{_dim_init}%")
        dim_val.setStyleSheet("color:#ddd; font-size:12px; font-weight:bold;")
        dim_sli.valueChanged.connect(lambda v, t=targets: self._set_dimmer_for_targets(t, v))
        dim_sli.valueChanged.connect(lambda v: dim_val.setText(f"{v}%"))
        _grille(dim_h, dim_lbl, dim_sli, dim_val, formate=lambda v: f"{v}%")
        if not _laser_no_dim:
            _wa(dim_w)

        # ── Strobe (tout sauf les machines à effet) ──────────────────────
        # Un curseur de strobe sur un lance-flamme ou une machine à étincelles
        # n'a aucun sens : ces appareils n'ont pas de shutter, et le curseur
        # écrirait sur un canal qui ne l'attend pas.
        if not fixture_is_fx_machine(proj) and not _laser_no_strobe:
            menu.addSeparator()
            strobe_w = QWidget(); strobe_h = QHBoxLayout(strobe_w)

            strobe_lbl = QLabel(tr("pdf_strobe_label")); strobe_lbl.setStyleSheet(_SS)
            current_spd = getattr(targets[0][0], 'strobe_speed', 0)

            strobe_sli = _CurseurCanal(Qt.Horizontal)
            strobe_sli.setRange(0, 100)
            strobe_sli.setValue(current_spd)
            strobe_sli.setStyleSheet(_SLI)

            strobe_val = QLabel(f"{current_spd}%" if current_spd > 0 else tr("pdf_strobe_off"))
            strobe_val.setStyleSheet("color:#ddd; font-size:12px; font-weight:bold;")

            def _on_strobe_speed(v, t=targets):
                for p, g, i in t:
                    p.strobe_speed = v
                strobe_val.setText(f"{v}%" if v > 0 else tr("pdf_strobe_off"))
                _flush()

            strobe_sli.valueChanged.connect(_on_strobe_speed)

            _grille(strobe_h, strobe_lbl, strobe_sli, strobe_val,
                    formate=lambda v: f"{v}%" if v > 0 else tr("pdf_strobe_off"))
            _wa(strobe_w)

        # ── Canaux spéciaux : UV / Blanc / Ambre / Orange ────────────────────
        _proj_profile = getattr(proj, 'dmx_profile', None) or []
        # Lyre RGB : a des canaux R, G, B dans son profil (mélange couleur, pas roue)
        _has_rgb_mh = (
            proj.fixture_type in ("Moving Head", "Laser") and
            'R' in _proj_profile and 'G' in _proj_profile and 'B' in _proj_profile
        )

        # Canaux de COULEUR à état dédié : ils restent ici, au milieu des
        # réglages de couleur auxquels ils appartiennent.
        _EXTRA_CHANNELS = [
            ("UV",      "UV",           "#8844ff", "uv",           0,   255),
            ("W",       tr("pdf3_030"),        "#ffffff", "white_boost",  0,   255),
            ("Ambre",   "Ambre",        "#ff9900", "amber_boost",  0,   255),
            ("Orange",  "Orange",       "#ff6600", "orange_boost", 0,   255),
            ("Effects", "Effects",      "#cc44ff", "effects",      0,   255),
        ]
        # Ces quatre-la sortaient 0 en dur et n'existaient qu'en curseur brut.
        # Ils ont maintenant un etat propre, donc un curseur dedie - et ils
        # sont retires de la liste des canaux avances (_HANDLED_IN_MENU) pour
        # ne pas se retrouver avec DEUX curseurs qui ecrivent le meme canal.
        #
        # Mais ce sont des canaux TECHNIQUES, pas des canaux de couleur : les
        # laisser ici les séparait du reste des canaux techniques par tout le
        # bloc Moving Head (pad, roue, gobo, prisme, couleurs). Sur une Maverick
        # Force S Spot, Focus/Gobo 2/Vitesse/Mode se retrouvaient en haut et
        # Zoom/Iris/Frost/CTO tout en bas - deux endroits pour la même famille
        # de réglages. Ils sont donc rendus AVEC les « Canaux avancés », en tête
        # de section : même emplacement, mais toujours leur état dédié (et non
        # `channel_extras`, qui court-circuiterait le modèle).
        _ADV_DEDICATED = [
            ("Focus",   "Focus",        "#776622", "focus",        0,   255),
            ("Gobo2",   "Gobo 2",       "#888888", "gobo2",        0,   255),
            ("Speed",   tr("pdf3_034"),      "#4488aa", "speed",        0,   255),
            ("Mode",    "Mode",         "#aa4444", "mode_value",   0,   255),
        ]

        def _build_special_row(ch_key, ch_label, ch_color, attr_name,
                               vmin, vmax, pourcent=True):
            """Ligne d'un canal à état dédié (UV, Ambre, Focus, Mode…).

            `pourcent=False` affiche la valeur DMX brute : les lignes rendues
            dans « Canaux avancés » voisinent avec des canaux bruts en 0-255, et
            un « 38 % » au milieu d'eux ne se compare à rien - un Mode ou un
            Gobo 2 se règle sur une valeur de macro, pas sur un pourcentage.
            """
            cur_val = getattr(targets[0][0], attr_name, 0)

            # Même curseur que partout ailleurs, teinté par la couleur du canal
            # (violet UV, blanc, ambre…) : c'est la teinte qui distingue ces
            # lignes, pas une autre forme de barre.
            _sli_extra = _feuille_curseur(True, ch_color)

            ch_w = QWidget(); ch_h = QHBoxLayout(ch_w)

            ch_lbl = QLabel(ch_label)
            ch_lbl.setStyleSheet(f"color:{ch_color};font-size:11px;font-weight:bold;border:none;"
                                  "background:transparent;")

            ch_sli = _CurseurCanal(Qt.Horizontal)
            ch_sli.setRange(vmin, vmax); ch_sli.setValue(cur_val)
            ch_sli.setStyleSheet(_sli_extra)

            # « + » pour les seuls boosts (blanc, ambre, orange) : c'est un
            # renfort ajouté à la couleur. UV, Effects, Focus… sont des valeurs
            # directes, le « + » n'y voulait rien dire.
            _is_boost = attr_name.endswith("_boost")

            def _fmt(v, _pc=pourcent, _b=_is_boost):
                if not _pc:
                    return str(int(v))
                pct = int(v / 255 * 100)
                return f"+{pct}%" if _b and v > 0 else f"{pct}%"

            ch_val_lbl = QLabel(_fmt(cur_val))
            ch_val_lbl.setStyleSheet("color:#ddd;font-size:12px;font-weight:bold;")

            def _cb(v, t=targets, aname=attr_name, lbl_ref=ch_val_lbl, f=_fmt):
                for p, g, i in t:
                    setattr(p, aname, v)
                    _apply_special_master(p)
                lbl_ref.setText(f(v))
                _flush()

            ch_sli.valueChanged.connect(_cb)
            _grille(ch_h, ch_lbl, ch_sli, ch_val_lbl, formate=_fmt)
            return ch_w

        def _apply_special_master(p):
            """Ouvre (ou referme) le master Dim pour les canaux dédiés.

            La LED dédiée passe DERRIÈRE le dimmer de la fixture : curseur UV
            à fond sur un projecteur à 0 %, rien ne sort. Avant, on trichait
            en peignant le violet dans `p.color` - ce qui allumait aussi les
            LED ROUGE et BLEUE (le moteur DMX reconstitue le RVB depuis
            `p.color`) : l'« UV » sortait en violet RVB. On n'ouvre donc plus
            que le master, RVB à zéro, et la teinte violette n'existe plus
            qu'à l'AFFICHAGE (`core.special_tint_color`).
            """
            on = any(int(getattr(p, a, 0) or 0) > 0
                     for a in ('uv', 'amber_boost', 'white_boost', 'orange_boost'))
            if on and p.level == 0:
                p._special_master = True
                p.level      = 100
                p.base_color = QColor(0, 0, 0)
                p.color      = QColor(0, 0, 0)
            elif not on and getattr(p, '_special_master', False):
                p._special_master = False
                # Ne refermer que si rien d'autre n'a été posé entre-temps
                # (une couleur choisie depuis a repris la main sur le niveau).
                if not (p.base_color.red() or p.base_color.green() or p.base_color.blue()):
                    p.level = 0
                    p.color = QColor(0, 0, 0)

        _extra_shown = False
        for _sp in _EXTRA_CHANNELS:
            if _sp[0] not in _proj_profile:
                continue
            if not _extra_shown:
                menu.addSeparator()
                _sec_lbl = QLabel(tr("pdf2_special_ch"))
                _sec_lbl.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                       "padding:2px 10px;border:none;background:transparent;")
                _wa(_sec_lbl)
                _extra_shown = True
            _wa(_build_special_row(*_sp))
        # Les curseurs ci-dessus adressent un TYPE de canal. Le pilotage
        # canal par canal, lui, vit dans la vue « Curseurs » (bascule en
        # haut du menu) : un curseur par canal DMX, qui suit la sortie en
        # direct. Ne pas remettre ici un second jeu de curseurs bruts -
        # deux chemins pour le même réglage finissent par diverger.

        def _build_laser_stepper(sli, cur, open_editor):
            """Rangée « ◀ Motif 12 / 51 ▶ » qui pousse le curseur du motif."""
            n = laser_pattern_count(_laser_labels, _laser_prof)
            w = QWidget(); h = QHBoxLayout(w)
            h.setContentsMargins(12, 0, 12, 6); h.setSpacing(6)
            _ss = ("QPushButton{background:#1e1e1e;color:#ddd;border:1px solid #333;"
                   "border-radius:6px;font-size:13px;font-weight:bold;"
                   "min-width:38px;min-height:28px;}"
                   "QPushButton:hover{border-color:#00d4ff;color:#00d4ff;}")
            b_prev = QPushButton("◀"); b_next = QPushButton("▶")
            for b in (b_prev, b_next):
                b.setStyleSheet(_ss); b.setFocusPolicy(Qt.NoFocus)
                b.setCursor(Qt.PointingHandCursor)
            lbl = QLabel()
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet("color:#ffffff;font-size:13px;font-weight:bold;"
                              "border:none;background:transparent;")

            def _texte(v):
                lbl.setText(tr("pdf_laser_motif_n", n=laser_pattern_index(v, n) + 1, total=n)
                            if n else f"DMX {v}")

            def _pas(d):
                v = sli.value()
                if n:
                    sli.setValue(laser_pattern_dmx(laser_pattern_index(v, n) + d, n))
                else:
                    sli.setValue(max(0, min(255, v + d * 8)))

            b_prev.clicked.connect(lambda: _pas(-1))
            b_next.clicked.connect(lambda: _pas(+1))
            sli.valueChanged.connect(_texte)
            _texte(cur)
            if not n:
                lbl.setToolTip(tr("pdf_laser_motif_count_tip"))
            h.addWidget(b_prev); h.addWidget(lbl, 1); h.addWidget(b_next)
            b_ed = QPushButton(tr("pdf2_edit"))
            b_ed.setFixedHeight(22)
            b_ed.setToolTip(tr("pdf2_edit_gobo"))
            b_ed.setStyleSheet(
                "QPushButton{background:#1e1e1e;color:#888;border:1px solid #333;"
                "border-radius:4px;font-size:11px;padding:0 6px;}"
                "QPushButton:hover{border-color:#ff9900;color:#ff9900;background:#2a1e00;}")
            b_ed.clicked.connect(open_editor)
            h.addWidget(b_ed)
            return w

        # ── Moving Head : PanTilt + Presets + Roue Couleur + Gobo + Prisme ──
        # Aussi les appareils À MOTEUR qui ne sont pas des lyres (barre LED à
        # Tilt motorisé, ex. Eurolite LED Bar-8 Swing) : sans ça, aucun pad au
        # clic → impossible de les faire bouger (retour utilisateur 23/11/2026).
        # Roue, gobo et prisme restent masqués : ils dépendent du profil.
        if proj.fixture_type in ("Moving Head", "Laser") or fixture_motor_only(proj):
            menu.addSeparator()

            # Conteneur horizontal : pad à gauche, presets à droite
            mh_w = QWidget(); mh_h = QHBoxLayout(mh_w)
            mh_h.setContentsMargins(6, 4, 6, 4); mh_h.setSpacing(6)

            # Si un effet est actif, initialiser le pad sur le CENTRE enregistré
            # (pas sur p.pan qui oscille), et stocker les centres initiaux par fixture.
            _mw = self.main_window
            _esc = getattr(_mw, 'effect_saved_colors', {}) if _mw else {}
            p0 = targets[0][0]
            _sv0 = _esc.get(id(p0))
            if _sv0 and len(_sv0) > 4:
                _pad_init_pan, _pad_init_tilt = _sv0[3], _sv0[4]
            else:
                _pad_init_pan  = getattr(p0, 'pan',  32768)
                _pad_init_tilt = getattr(p0, 'tilt', 32768)

            # Centre initial de chaque target pour le calcul du delta
            _init_centers = {}
            for _p, _g, _i in targets:
                _sv = _esc.get(id(_p))
                if _sv and len(_sv) > 4:
                    _init_centers[id(_p)] = (_sv[3], _sv[4])
                else:
                    _init_centers[id(_p)] = (getattr(_p, 'pan', 32768), getattr(_p, 'tilt', 32768))

            pt_pad = PanTiltPad(pan=_pad_init_pan, tilt=_pad_init_tilt)

            def _on_pantilt(pan, tilt, t=targets,
                            init_pan=_pad_init_pan, init_tilt=_pad_init_tilt,
                            init_c=_init_centers):
                _grab_move(p for p, _g, _i in t)
                d_pan  = pan  - init_pan
                d_tilt = tilt - init_tilt
                esc = getattr(_mw, 'effect_saved_colors', {}) if _mw else {}
                sym     = getattr(self, 'sym_mode', False)
                mir_ids = self.sym_mirror_ids([p for p, _g, _i in t]) if sym else set()
                for p, g, i in t:
                    mirror = id(p) in mir_ids
                    if id(p) in esc:
                        # Effet en cours : relatif au centre capturé, et la lyre
                        # suit tout de suite (voir apply_pan_tilt).
                        ic = init_c.get(id(p), (32768, 32768))
                        apply_pan_tilt(_mw, p,
                                       ic[0] + (-d_pan if mirror else d_pan),
                                       ic[1] + d_tilt)
                    elif sym:
                        # Relatif : chaque lyre garde sa visée et s'écarte en
                        # miroir à partir de là (même modèle que la branche
                        # effet ci-dessus et que le drag de faisceau).
                        p.pan, p.tilt = sym_apply(
                            p, init_c.get(id(p), (32768, 32768)),
                            d_pan, d_tilt, mirror)
                    else:
                        # SYM éteint : le pad reste absolu, toutes vont au même endroit.
                        p.pan  = pan
                        p.tilt = tilt
                _flush()
            pt_pad.changed.connect(_on_pantilt)
            mh_h.addWidget(pt_pad)

            preset_bar = PresetBar(
                get_current_pan_tilt=lambda: (pt_pad._pan, pt_pad._tilt),
                get_targets=lambda: targets,
                get_all_lyres=lambda: [
                    (p, p.group, 0) for p in self.projectors
                    if getattr(p, 'fixture_type', '') in ('Moving Head', 'Laser')
                    or fixture_motor_only(p)
                ],
            )
            def _on_preset(preset, pad=pt_pad, t=targets):
                _grab_move(p for p, _g, _i in t)
                per_proj = preset.get("per_proj", {})
                pan_g, tilt_g = preset["pan"], preset["tilt"]
                pad.set_values(pan_g, tilt_g)
                for p, g, i in t:
                    key = str(p.start_address)
                    new_pan  = per_proj[key]["pan"]  if key in per_proj else pan_g
                    new_tilt = per_proj[key]["tilt"] if key in per_proj else tilt_g
                    apply_pan_tilt(_mw, p, new_pan, new_tilt)
                _flush()
            preset_bar.preset_selected.connect(_on_preset)
            mh_h.addWidget(preset_bar)
            _wa(mh_w)

            # Timer qui rafraîchit le pad en live pendant un effet (50 ms)
            _pad_live = QTimer(menu)
            def _refresh_pad(pad=pt_pad, t=targets):
                eff = self._effects.get(id(t[0][0]))
                if eff:
                    pad.blockSignals(True)
                    pad.set_values(t[0][0].pan, t[0][0].tilt)
                    pad.blockSignals(False)
                    pad.update()
            _pad_live.timeout.connect(_refresh_pad)
            _pad_live.setInterval(50)
            _pad_live.start()
            menu.aboutToHide.connect(_pad_live.stop)

            proj_profile = getattr(targets[0][0], 'dmx_profile', None)
            has_profile = isinstance(proj_profile, list)

            _SS_BTN_ON  = ("QPushButton{background:#00d4ff;color:#000;border:none;"
                           "border-radius:4px;font-size:12px;font-weight:bold;padding:0 4px;}")
            _SS_BTN_OFF = ("QPushButton{background:#1e1e1e;color:#aaa;border:1px solid #333;"
                           "border-radius:4px;font-size:12px;padding:0 4px;}"
                           "QPushButton:hover{background:#2a2a2a;color:#fff;border-color:#555;}")

            # Même constructeur que les autres sections du menu
            _slider_row = _mk_slider_row

            # ── Roue de couleur (uniquement si pas de canaux RGB) ───────
            if (not has_profile or 'ColorWheel' in proj_profile) and not _has_rgb_mh:
                menu.addSeparator()
                cur_cw = getattr(targets[0][0], 'color_wheel', 0)

                def _on_cw(v, t=targets):
                    for p, g, i in t:
                        p.color_wheel = v
                        # Trouver la couleur du slot le plus proche et mettre à jour le simulateur
                        closest = cw_slot_at(getattr(p, 'color_wheel_slots', None), v)
                        qc = QColor(closest["color"])
                        if p.level == 0:
                            p.level = 100
                        brightness = p.level / 100.0
                        p.base_color = qc
                        p.color = QColor(
                            int(qc.red() * brightness),
                            int(qc.green() * brightness),
                            int(qc.blue() * brightness),
                        )
                    _flush()

                _cw_row = _slider_row(
                    _laser_label("ColorWheel", tr("pdf3_037")) if _all_laser else tr("pdf3_037"),
                    cur_cw, 255, _on_cw)
                _cw_sli = _cw_row.findChild(QSlider)
                _wa(_cw_row)

                # Préférences OFL si disponibles, sinon génériques
                _ofl_cw = getattr(proj, 'color_wheel_slots', []) or _CW_DEFAULT_SLOTS
                _CW_PRESETS = [
                    (s['dmx'], s['color'], s.get('name', '')) for s in _ofl_cw
                ]

                cw_presets_w = QWidget(); cw_ph = QVBoxLayout(cw_presets_w)
                cw_ph.setContentsMargins(10, 0, 10, 4); cw_ph.setSpacing(2)

                # Ligne boutons de couleur + bouton Éditer
                cw_top_row = QWidget(); cw_tr = QHBoxLayout(cw_top_row)
                cw_tr.setContentsMargins(0, 0, 0, 0); cw_tr.setSpacing(3)

                cw_btns_row = QWidget(); cw_br = QHBoxLayout(cw_btns_row)
                cw_br.setContentsMargins(0, 0, 0, 0); cw_br.setSpacing(3)

                def _luminance(hex_c):
                    """Retourne True si la couleur est claire (texte noir)."""
                    c = hex_c.lstrip("#")
                    if len(c) != 6:
                        return True
                    r, g, b = int(c[0:2],16), int(c[2:4],16), int(c[4:6],16)
                    return (0.299*r + 0.587*g + 0.114*b) > 128

                # Stocker (bouton, dmx_val, hex_color) pour pouvoir re-styler après clic
                _cw_btn_refs = []

                def _restyle_cw_btns(selected_dmx):
                    # Règle de `core.cw_slot_at` - le dernier slot FRANCHI - et
                    # non « le plus proche à ±8 ». C'est la même fonction qui
                    # décide de la couleur affichée en 2D et en 3D : diverger
                    # ici, c'est allumer un bouton pendant que le plan montre la
                    # couleur du slot voisin. Au milieu d'une plage, l'ancien
                    # seuil n'allumait d'ailleurs rien du tout.
                    _slot = _cw_slot_at(getattr(proj, 'color_wheel_slots', None),
                                        selected_dmx)
                    _sel = int(_slot.get('dmx', 0))
                    for _b, _dv, _hc in _cw_btn_refs:
                        _tc = "#000" if _luminance(_hc) else "#fff"
                        _active = (_dv == _sel)
                        _border = "#00d4ff" if _active else "#555"
                        _bw = "3px" if _active else "2px"
                        _b.setStyleSheet(
                            f"QPushButton{{background:{_hc};border:{_bw} solid {_border};"
                            f"border-radius:11px;color:{_tc};font-size:8px;}}"
                            f"QPushButton:hover{{border-color:#00d4ff;}}"
                        )

                _cw_act = int(_cw_slot_at(getattr(proj, 'color_wheel_slots', None),
                                          cur_cw).get('dmx', 0))
                for dmx_v, hex_c, tip in _CW_PRESETS:
                    cb = QPushButton()
                    cb.setFixedSize(22, 22)
                    cb.setToolTip(tr("pdf_f_tip_dmx", tip=tip, dmx_v=dmx_v))
                    tc = "#000" if _luminance(hex_c) else "#fff"
                    active = (dmx_v == _cw_act)
                    border = "#00d4ff" if active else "#555"
                    bw = "3px" if active else "2px"
                    cb.setStyleSheet(
                        f"QPushButton{{background:{hex_c};border:{bw} solid {border};"
                        f"border-radius:11px;color:{tc};font-size:8px;}}"
                        f"QPushButton:hover{{border-color:#00d4ff;}}"
                    )
                    _cw_btn_refs.append((cb, dmx_v, hex_c))
                    # Le bouton POSE le curseur, il n'écrit plus la lyre
                    # lui-même : `_on_cw` fait déjà exactement ce travail (même
                    # couleur, via `cw_slot_at`), et le dupliquer ici laissait le
                    # curseur figé pendant que la roue tournait - deux écritures
                    # pour un seul canal, dont une invisible dans le menu.
                    def _on_cw_preset(chk, v=dmx_v, s=_cw_sli, t=targets):
                        if s is not None:
                            s.setValue(v)
                        else:
                            _on_cw(v, t)
                    cb.clicked.connect(_on_cw_preset)
                    cw_br.addWidget(cb)
                cw_br.addStretch()
                cw_tr.addWidget(cw_btns_row, 1)

                # Surlignage branché sur le CURSEUR : tirer le curseur allume la
                # pastille de la couleur réellement atteinte, celle-là même que
                # le plan de feu affiche.
                if _cw_sli is not None:
                    _cw_sli.valueChanged.connect(_restyle_cw_btns)

                # Bouton éditeur de roue
                _edit_cw_btn = QPushButton(tr("pdf2_edit"))
                _edit_cw_btn.setFixedHeight(22)
                _edit_cw_btn.setToolTip(tr("pdf2_edit_cw"))
                _edit_cw_btn.setStyleSheet(
                    "QPushButton{background:#1e1e1e;color:#888;border:1px solid #333;"
                    "border-radius:4px;font-size:11px;padding:0 6px;}"
                    "QPushButton:hover{border-color:#00d4ff;color:#00d4ff;background:#1a2a3a;}"
                )

                def _open_cw_editor(chk=False, _p=proj, _t=targets):
                    from color_wheel_editor import ColorWheelEditorDialog
                    menu.close()
                    all_proj = self.projectors if hasattr(self, 'projectors') else []
                    mw = self.main_window if hasattr(self, 'main_window') else None
                    dlg = ColorWheelEditorDialog(_p, all_proj, mw, self)
                    if dlg.exec():
                        self.refresh() if hasattr(self, 'refresh') else None

                def _open_cw_calib(chk=False, _p=proj):
                    from color_wheel_editor import ColorWheelCalibWizard
                    menu.close()
                    all_proj = self.projectors if hasattr(self, 'projectors') else []
                    mw = self.main_window if hasattr(self, 'main_window') else None
                    dlg = ColorWheelCalibWizard(_p, all_proj, mw, self)
                    if dlg.exec():
                        self.refresh() if hasattr(self, 'refresh') else None

                _calib_cw_btn = QPushButton(tr("pdf_calibrate"))
                _calib_cw_btn.setFixedHeight(22)
                _calib_cw_btn.setToolTip(tr("pdf2_calib_cw"))
                _calib_cw_btn.setStyleSheet(
                    "QPushButton{background:#1e1e1e;color:#888;border:1px solid #333;"
                    "border-radius:4px;font-size:11px;padding:0 6px;}"
                    "QPushButton:hover{border-color:#00cc66;color:#00cc66;background:#1a2a1a;}"
                )
                _calib_cw_btn.clicked.connect(_open_cw_calib)
                cw_tr.addWidget(_calib_cw_btn)

                _edit_cw_btn.clicked.connect(_open_cw_editor)
                cw_tr.addWidget(_edit_cw_btn)

                cw_ph.addWidget(cw_top_row)
                _wa(cw_presets_w)

            # ── Gobo ────────────────────────────────────────────────────
            if not has_profile or 'Gobo1' in proj_profile:
                menu.addSeparator()
                cur_gobo = getattr(targets[0][0], 'gobo', 0)

                def _on_gobo(v, t=targets):
                    for p, g, i in t:
                        p.gobo = v
                    _flush()

                # Le curseur est gardé : ce sont les boutons qui le poussent, et
                # non l'inverse. Cliquer un gobo laissait sinon le curseur là où
                # il était - la lyre changeait de gobo, le menu montrait encore
                # l'ancien.
                _gobo_row = _slider_row(
                    _laser_label("Gobo1", tr("pdf_laser_motif")) if _all_laser else "Gobo",
                    cur_gobo, 255, _on_gobo)
                _gobo_sli = _gobo_row.findChild(QSlider)
                _wa(_gobo_row)

                # Boutons presets gobo - OFL si disponible, sinon génériques
                _ofl_gobo = getattr(proj, 'gobo_wheel_slots', [])
                if _ofl_gobo:
                    _GOBO_SLOTS = [
                        (s['dmx'], s['name'][:6], s['name']) for s in _ofl_gobo
                    ]
                else:
                    # Roue non décrite : on propose la table symbolique, celle
                    # que les plans 2D et 3D savent dessiner. Le pictogramme du
                    # bouton évoque donc le motif qui va réellement apparaître.
                    _GOBO_SLOTS = [
                        (gobo_slot_dmx(i), GOBO_SLOT_ICONS[i],
                         tr_name(GOBO_SLOT_NAMES[i]))
                        for i in range(GOBO_SLOT_COUNT)
                    ]
                gobo_w = QWidget(); gobo_g = QGridLayout(gobo_w)
                gobo_g.setContentsMargins(10, 0, 10, 6)
                gobo_g.setHorizontalSpacing(3); gobo_g.setVerticalSpacing(3)

                # Un bouton POSE le curseur ; le curseur écrit la lyre, met à
                # jour sa valeur affichée et rallume le bon bouton. Un seul
                # chemin - et tirer le curseur allume désormais le gobo atteint.
                def _set_gobo_btn(val, s=_gobo_sli, t=targets):
                    if s is not None:
                        s.setValue(val)
                    else:
                        _on_gobo(val, t)

                def _sync_gobo(v, gw=gobo_w):
                    _act = _slot_actif(v, [d for d, _i, _t in _GOBO_SLOTS])
                    for b in gw.findChildren(QPushButton):
                        bv = b.property("gobo_val")
                        if bv is not None:
                            b.setStyleSheet(_SS_BTN_ON if bv == _act else _SS_BTN_OFF)

                # ⚠️ Disposition en GRILLE, plus en ligne : seize boutons de
                # 30 px côte à côte font 500 px et débordaient du menu
                # contextuel. Une vraie roue importée peut en compter autant,
                # donc la grille sert les deux cas.
                _GOBO_COLS = 8
                _gobo_act = _slot_actif(cur_gobo, [d for d, _i, _t in _GOBO_SLOTS])
                for _gi, (dmx_val, icon, tip) in enumerate(_GOBO_SLOTS):
                    btn = QPushButton(icon)
                    btn.setFixedSize(30, 28); btn.setToolTip(tr("pdf_f_tip_dmx2", tip=tip, dmx_val=dmx_val))
                    btn.setProperty("gobo_val", dmx_val)
                    btn.setStyleSheet(_SS_BTN_ON if dmx_val == _gobo_act else _SS_BTN_OFF)
                    btn.clicked.connect(lambda chk, v=dmx_val: _set_gobo_btn(v))
                    gobo_g.addWidget(btn, _gi // _GOBO_COLS, _gi % _GOBO_COLS)
                gobo_g.setColumnStretch(_GOBO_COLS, 1)

                # Le surlignage suit le CURSEUR, pas le clic : tirer le curseur
                # allume le gobo réellement atteint.
                if _gobo_sli is not None:
                    _gobo_sli.valueChanged.connect(_sync_gobo)

                # Bouton éditeur de gobo
                _edit_gobo_btn = QPushButton(tr("pdf2_edit"))
                _edit_gobo_btn.setFixedHeight(22)
                _edit_gobo_btn.setToolTip(tr("pdf2_edit_gobo"))
                _edit_gobo_btn.setStyleSheet(
                    "QPushButton{background:#1e1e1e;color:#888;border:1px solid #333;"
                    "border-radius:4px;font-size:11px;padding:0 6px;}"
                    "QPushButton:hover{border-color:#ff9900;color:#ff9900;background:#2a1e00;}"
                )
                def _open_gobo_editor(chk=False, _p=proj, _t=targets):
                    from color_wheel_editor import GoboWheelEditorDialog
                    menu.close()
                    dlg = GoboWheelEditorDialog(
                        _p, self.projectors,
                        main_window=self.main_window, parent=self
                    )
                    if dlg.exec():
                        # Rafraîchir les presets dans le menu (rouvrir)
                        self.refresh() if hasattr(self, 'refresh') else None
                _edit_gobo_btn.clicked.connect(_open_gobo_editor)
                # Sur sa propre rangée, sous la grille : il suivait les boutons
                # en fin de ligne, ce qui n'a plus de sens maintenant que les
                # slots occupent plusieurs rangées.
                gobo_g.addWidget(_edit_gobo_btn,
                                 gobo_g.rowCount(), 0, 1, _GOBO_COLS + 1)

                if _all_laser and not _ofl_gobo and _gobo_sli is not None:
                    # Laser : pas de roue de gobos, des DESSINS. La grille de
                    # pictogrammes de lyre ne voulait rien dire ici - place à
                    # « ◀ Motif 12 / 51 ▶ », qui se joue au clic en live.
                    _wa(_build_laser_stepper(_gobo_sli, cur_gobo, _open_gobo_editor))
                else:
                    _wa(gobo_w)

            # ── Rotation Gobo ────────────────────────────────────────────
            if has_profile and 'Gobo1Rot' in proj_profile:
                cur_gobo_rot = getattr(targets[0][0], 'gobo_rotation', 0)

                def _on_gobo_rot(v, t=targets):
                    for p, g, i in t:
                        p.gobo_rotation = v
                    _flush()

                if _all_laser:
                    _wa(_slider_row(_laser_label("Gobo1Rot", tr("pdf3_038")),
                                    cur_gobo_rot, 255, _on_gobo_rot,
                                    tip=(_laser_labels[_laser_prof.index("Gobo1Rot")]
                                         if _laser_labels else None)))
                else:
                    _wa(_slider_row(tr("pdf3_038"), cur_gobo_rot, 255, _on_gobo_rot))

            # ── Prisme ──────────────────────────────────────────────────
            if has_profile and 'Prism' in proj_profile:
                menu.addSeparator()
                cur_prism = getattr(targets[0][0], 'prism', 0)

                # Slider rotation prisme (0 = off, 1-255 = vitesse/position)
                def _on_prism(v, t=targets):
                    for p, g, i in t:
                        p.prism = v
                    _flush()

                prism_row_w = QWidget(); prism_row_h = QHBoxLayout(prism_row_w)
                prism_lbl = QLabel(tr("pdf_prism")); prism_lbl.setStyleSheet(_SS)

                prism_off_btn = QPushButton("OFF")
                prism_off_btn.setFixedSize(42, 26)
                prism_on_btn  = QPushButton("ON")
                prism_on_btn.setFixedSize(42, 26)

                prism_sli = _CurseurCanal(Qt.Horizontal)
                prism_sli.setRange(0, 255); prism_sli.setValue(cur_prism)
                prism_sli.setStyleSheet(_SLI)

                prism_val_lbl = QLabel(str(cur_prism))
                prism_val_lbl.setStyleSheet("color:#ddd;font-size:12px;font-weight:bold;")

                def _prism_update(v):
                    prism_sli.setValue(v)
                    prism_val_lbl.setText(str(v))
                    _on_prism(v)
                    is_on = v > 0
                    prism_off_btn.setStyleSheet(_SS_BTN_ON if not is_on else _SS_BTN_OFF)
                    prism_on_btn.setStyleSheet(_SS_BTN_ON if is_on else _SS_BTN_OFF)

                prism_off_btn.clicked.connect(lambda: _prism_update(0))
                prism_on_btn.clicked.connect(lambda: _prism_update(PRISM_ON_DMX))
                prism_sli.valueChanged.connect(lambda v: (prism_val_lbl.setText(str(v)), _on_prism(v),
                    prism_off_btn.setStyleSheet(_SS_BTN_ON if v == 0 else _SS_BTN_OFF),
                    prism_on_btn.setStyleSheet(_SS_BTN_ON if v > 0 else _SS_BTN_OFF)))

                prism_off_btn.setStyleSheet(_SS_BTN_ON if cur_prism == 0 else _SS_BTN_OFF)
                prism_on_btn.setStyleSheet(_SS_BTN_ON if cur_prism > 0 else _SS_BTN_OFF)

                def _prism_formate(v, _off=prism_off_btn, _on=prism_on_btn):
                    # Le prisme a deux boutons d'état à remettre d'aplomb : les
                    # laisser sur « ON » après un Clear ferait mentir la ligne.
                    _off.setStyleSheet(_SS_BTN_ON if v == 0 else _SS_BTN_OFF)
                    _on.setStyleSheet(_SS_BTN_ON if v > 0 else _SS_BTN_OFF)
                    return str(v)

                _grille(prism_row_h, prism_lbl, prism_sli, prism_val_lbl,
                        avant=(prism_off_btn, prism_on_btn), formate=_prism_formate)
                _wa(prism_row_w)

            # ── Rotation Prisme ──────────────────────────────────────────
            if has_profile and 'PrismRot' in proj_profile:
                cur_prism_rot = getattr(targets[0][0], 'prism_rotation', 0)

                def _on_prism_rot(v, t=targets):
                    for p, g, i in t:
                        p.prism_rotation = v
                    _flush()

                _wa(_slider_row(tr("pdf3_039"), cur_prism_rot, 255, _on_prism_rot))

        # ── Couleurs ─────────────────────────────────────────────────────
        # Masquer pour : fumée/gradateurs, et Moving Head à roue de couleur SANS RGB
        # (lyre RGB → sélecteur couleur LED ; lyre roue → section ColorWheel ci-dessus)
        _has_cw_in_profile = 'ColorWheel' in (_proj_profile or [])
        _is_cw_mh = (proj.fixture_type in ("Moving Head", "Laser") and _has_cw_in_profile and not _has_rgb_mh)
        NO_COLOR_TYPES = FX_MACHINE_TYPES | {"Gradateur"}
        if proj.fixture_type not in NO_COLOR_TYPES and not _is_cw_mh:
            menu.addSeparator()
            _col_sec = QLabel(tr("pdf_color"))
            _col_sec.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                   "padding:2px 10px;border:none;background:transparent;")
            _wa(_col_sec)
            colors_w = QWidget(); colors_g = QGridLayout(colors_w)
            colors_g.setContentsMargins(8, 4, 8, 4); colors_g.setSpacing(5)
            for ci, (label, color) in enumerate(PRESET_COLORS):
                row, col = divmod(ci, 4)
                btn = QPushButton(); btn.setFixedSize(28, 28)
                bc = "#555" if color.lightness() < 50 else color.darker(130).name()
                btn.setStyleSheet(
                    f"QPushButton{{background:{color.name()};border:2px solid {bc};"
                    f"border-radius:14px;}}QPushButton:hover{{border:2px solid #00d4ff;}}"
                )
                btn.setToolTip(tr_name(label)); btn.setCursor(Qt.PointingHandCursor)
                def _on_color_btn(checked, c=color, t=targets):
                    self._apply_color_to_targets(t, c)
                    v = t[0][0].level
                    dim_sli.setValue(v)
                    dim_val.setText(f"{v}%")
                btn.clicked.connect(_on_color_btn)
                colors_g.addWidget(btn, row, col)
            _wa(colors_w)


        # ── Presets (programmes internes de l'appareil) ───────────────────
        #
        # ⚠️ Rendue ICI, à l'indentation 8, et NON dans le bloc
        # `if proj.fixture_type in ("Moving Head", "Laser"):` qui porte la roue, le gobo et
        # le prisme. C'est tout l'objet de la section : les canaux de programme
        # sont majoritairement sur des PAR LED, des barres et des machines à
        # effets. Les mettre avec les réglages de lyre les aurait rendus
        # invisibles précisément aux appareils qui en ont besoin - c'est déjà ce
        # qui arrive aux presets de roue de couleurs, inatteignables sur un PAR.
        _preset_types = [t for t in PRESET_TYPES if t in (_proj_profile or [])
                         # Laser : déjà rendu en rangée d'allumage, en tête.
                         and not (t == 'Preset1' and _laser_pow_slots)]
        if _preset_types:
            # Styles redéfinis ici : les `_SS_BTN_*` de la section roue/gobo sont
            # affectés DANS le bloc Moving Head. Python les laisserait visibles
            # ensuite, mais seulement si ce bloc s'est exécuté - sur un PAR LED
            # ils n'existent pas, et la section plantait en NameError.
            _SS_PST_ON  = ("QPushButton{background:#00cc99;color:#000;border:none;"
                           "border-radius:4px;font-size:12px;font-weight:bold;padding:0 4px;}")
            _SS_PST_OFF = ("QPushButton{background:#1e1e1e;color:#aaa;border:1px solid #333;"
                           "border-radius:4px;font-size:12px;padding:0 4px;}"
                           "QPushButton:hover{background:#2a2a2a;color:#fff;border-color:#555;}")
            menu.addSeparator()
            _pst_sec = QLabel(tr("pst_section"))
            _pst_sec.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                   "padding:2px 10px;border:none;background:transparent;")
            _wa(_pst_sec)

            _pst_labels = list(getattr(proj, 'channel_labels', None) or [])
            _pst_valid  = len(_pst_labels) == len(_proj_profile or [])

            for _pt in _preset_types:
                _attr = f"preset{_pt[-1]}"
                # Étiquette : le nom constructeur quand il est fiable, sinon
                # « Preset N ». Sur un appareil à plusieurs canaux de programme,
                # « Preset 2 » tout seul ne dit pas lequel on règle.
                _nom = ""
                if _pst_valid:
                    _nom = (_pst_labels[_proj_profile.index(_pt)] or "").strip()
                _lbl_txt = _nom[:18] if _nom else _nom_lisible(_pt)

                _cur = getattr(targets[0][0], _attr, 0)

                def _on_pst(v, t=targets, a=_attr):
                    for p, g, i in t:
                        setattr(p, a, v)
                    _flush()

                # Le curseur est gardé sous la main : c'est LUI que les boutons
                # de blocs vont pousser, et non le projecteur en direct. Cliquer
                # « Programme 1 » laissait sinon le curseur là où il était - la
                # valeur partait bien en DMX, mais le menu affichait autre chose
                # que ce que la fixture recevait.
                _pst_row = _mk_slider_row(_lbl_txt, _cur, 255, _on_pst)
                _pst_sli = _pst_row.findChild(QSlider)
                _wa(_pst_row)

                # Blocs nommés. Rien tant que l'utilisateur n'a rien calibré :
                # une rangée de boutons inventés enverrait des valeurs de macro
                # au hasard, donc déclencherait des programmes non voulus.
                _slots = list((getattr(proj, 'preset_slots', None) or {}).get(_pt, []))

                # Blocs en GRILLE (8 par ligne) et non plus sur une seule ligne :
                # une lyre à 83 motifs (Phocea PRO Wash 19x40W) élargissait le
                # menu au-delà de l'écran. Au-delà de 4 lignes, la grille défile.
                _PST_COLS, _PST_ROWS_VIS = 8, 4
                _pst_w = QWidget(); _pst_h = QHBoxLayout(_pst_w)
                _pst_h.setContentsMargins(10, 0, 10, 6); _pst_h.setSpacing(3)
                _pst_grid_w = QWidget(); _pst_grid = QGridLayout(_pst_grid_w)
                _pst_grid.setContentsMargins(0, 0, 0, 0); _pst_grid.setSpacing(3)
                _pst_grid_w.setStyleSheet("background:transparent;")

                # Un bloc POSE le curseur ; le curseur écrit le projecteur,
                # rafraîchit sa valeur affichée et rallume le bon bouton. Un
                # seul chemin, donc rien qui puisse se désynchroniser - et le
                # repli direct si la ligne n'a pas pu être construite.
                def _set_pst(val, s=_pst_sli, t=targets, a=_attr):
                    if s is not None:
                        s.setValue(val)
                    else:
                        _on_pst(val, t, a)

                # Branché sur le CURSEUR et non sur le clic : tirer le curseur
                # jusqu'à la valeur d'un bloc allume ce bloc, exactement comme
                # le test en direct de l'éditeur. C'est ce qui rend la
                # calibration lisible - on voit quel programme on a atteint.
                def _sync_pst(v, w=_pst_w, vals=[int(s.get('dmx', 0)) for s in _slots]):
                    # Même règle que la roue et le gobo : un programme occupe une
                    # PLAGE. À DMX 150 entre un bloc à 137 et un à 200, c'est
                    # bien celui de 137 qui tourne dans l'appareil.
                    _act = _slot_actif(v, vals)
                    for b in w.findChildren(QPushButton):
                        bv = b.property("pst_val")
                        if bv is not None:
                            b.setStyleSheet(_SS_PST_ON if bv == _act else _SS_PST_OFF)

                if _pst_sli is not None:
                    _pst_sli.valueChanged.connect(_sync_pst)

                _pst_act = _slot_actif(_cur, [int(s.get('dmx', 0)) for s in _slots])
                for _s in _slots:
                    _dv  = int(_s.get('dmx', 0))
                    _nm  = (_s.get('name', '') or '?')
                    _btn = QPushButton(_nm[:8])
                    _btn.setFixedHeight(22)
                    _btn.setToolTip(f"{_nm} - DMX {_dv}")
                    _btn.setProperty("pst_val", _dv)
                    _btn.setStyleSheet(_SS_PST_ON if _dv == _pst_act else _SS_PST_OFF)
                    _btn.clicked.connect(lambda chk, v=_dv, f=_set_pst: f(v))
                    _pst_grid.addWidget(_btn, *divmod(_pst_grid.count(), _PST_COLS))
                _pst_nrows = -(-len(_slots) // _PST_COLS)
                if _pst_nrows > _PST_ROWS_VIS:
                    _pst_scroll = QScrollArea()
                    _pst_scroll.setWidget(_pst_grid_w)
                    _pst_scroll.setWidgetResizable(True)
                    _pst_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
                    _pst_scroll.setFixedHeight(_PST_ROWS_VIS * 25 - 3)
                    _pst_scroll.setStyleSheet(
                        "QScrollArea{background:transparent;border:none;}")
                    _pst_h.addWidget(_pst_scroll, 1)
                elif _slots:
                    _pst_h.addWidget(_pst_grid_w, 1)
                else:
                    _pst_h.addStretch()

                _edit_pst = QPushButton(tr("pdf2_edit"))
                _edit_pst.setFixedHeight(22)
                _edit_pst.setToolTip(tr("pst_edit_tip"))
                _edit_pst.setStyleSheet(
                    "QPushButton{background:#1e1e1e;color:#888;border:1px solid #333;"
                    "border-radius:4px;font-size:11px;padding:0 6px;}"
                    "QPushButton:hover{border-color:#00cc99;color:#00cc99;background:#1a2a24;}"
                )

                def _open_pst_editor(chk=False, _p=proj, _t=_pt):
                    from preset_editor import PresetEditorDialog
                    menu.close()
                    dlg = PresetEditorDialog(
                        _p, _t, self.projectors if hasattr(self, 'projectors') else [],
                        main_window=self.main_window if hasattr(self, 'main_window') else None,
                        parent=self,
                    )
                    dlg.exec()
                    # Rafraîchir dans tous les cas : le curseur de test a écrit
                    # en direct, et Annuler a rendu la valeur d'origine.
                    if hasattr(self, 'refresh'):
                        self.refresh()

                _edit_pst.clicked.connect(_open_pst_editor)
                _pst_h.addWidget(_edit_pst, 0, Qt.AlignTop)
                _wa(_pst_w)

        # ── Canaux avancés (Reset, Mode, Speed, Focus…) ──────────────────
        _HANDLED_IN_MENU = {
            "R", "G", "B", "W", "Ambre", "Orange", "UV",
            "Dim", "Dim2", "Strobe",
            "Pan", "PanFine", "Tilt", "TiltFine",
            "Gobo1", "Gobo1Rot", "ColorWheel", "Shutter", "Prism", "PrismRot",
            "Focus", "Gobo2", "Speed", "Mode",
            # Les canaux de preset ont leur propre section, juste au-dessus.
            # Sans cette exclusion ils auraient DEUX curseurs qui écrivent le
            # même canal - l'un ici, l'autre dans « Canaux avancés ».
            *PRESET_TYPES,
        }
        # Une ligne par CANAL, et non plus par type.
        #
        # Le dédoublonnage par type cachait tout ce qu'aucun type ne nomme : sur
        # un UKing ZQ02622, 17 canaux tombent sur « Unused » à l'import (le
        # fichier ne dit que LASERROTATEZ, LASERPATTERNSIZE…) et ne donnaient
        # qu'UN curseur pour les 17. Même chose pour les 9 « Generic » d'une
        # MX 19-rs. C'est le « fourre-tout » : les canaux existaient, portaient
        # même leur nom constructeur, mais restaient hors d'atteinte ici.
        #
        # La clé d'écriture suit la même règle que la vue « Curseurs » :
        #   type unique dans le profil  → clé = le TYPE (forme historique, et
        #       ce que contiennent déjà les mémoires enregistrées) ;
        #   type répété                 → clé = le NUMÉRO de canal, seule clé
        #       qui désigne UN canal - une clé de type les piloterait tous
        #       ensemble, ce qui remettrait les 17 canaux du laser en commun.
        _prof_counts = Counter(_proj_profile or [])
        _labels_adv = getattr(targets[0][0], 'channel_labels', None) or []
        _adv_channels = []
        for _n, _ct in enumerate(_proj_profile or [], start=1):
            if _ct in _HANDLED_IN_MENU:
                continue
            _nom = _labels_adv[_n - 1] if _n - 1 < len(_labels_adv) else ""
            if _all_laser and _nom:
                # Laser : la précision entre parenthèses part en infobulle.
                _nom = short_channel_label(_nom) or _nom
            if _prof_counts[_ct] > 1:
                # Numéro affiché : sans lui, neuf lignes « Generic » seraient
                # indiscernables - et le nom constructeur manque parfois.
                _adv_channels.append((_n, f"{_n:02d} · {_nom or _ct}"))
            else:
                _adv_channels.append((_ct, _nom or _ct))

        # Les canaux techniques à état dédié (Focus, Gobo 2, Vitesse, Mode)
        # ouvrent la section : même famille de réglages, donc même endroit -
        # ils restent pilotés par leur attribut, pas par `channel_extras`.
        _adv_dedicated = [_d for _d in _ADV_DEDICATED if _d[0] in _proj_profile]

        if _adv_channels or _adv_dedicated:
            menu.addSeparator()

            _cur_extras = getattr(targets[0][0], 'channel_extras', {}) or {}

            def _val_adv(cle, ex=_cur_extras):
                """Valeur courante, les deux formes de clé - un aller-retour par
                le JSON d'un show transforme les clés entières en chaînes."""
                v = ex.get(cle)
                if v is None and isinstance(cle, int):
                    v = ex.get(str(cle))
                return int(v or 0)

            # ── Section repliable ────────────────────────────────────────
            # Sur une lyre à 21 canaux ces lignes font à elles seules la moitié
            # du menu, et on n'y touche qu'au patch : la section est donc
            # REPLIÉE par défaut. Le choix est retenu sur `self._adv_expanded`
            # (même mécanique que le mode « Curseurs ») et vaut donc d'un
            # projecteur à l'autre : on l'ouvre une fois, elle reste ouverte.
            #
            # Sauf UN cas : si un canal avancé porte déjà une valeur, la section
            # s'ouvre d'office tant que l'utilisateur ne l'a pas repliée
            # lui-même. Replier par défaut ne doit jamais escamoter un réglage
            # actif - un Zoom coincé à 200 qu'on ne voit plus est exactement le
            # genre de panne qu'on passe une soirée à chercher.
            _adv_total  = len(_adv_dedicated) + len(_adv_channels)
            _adv_actifs = (
                sum(1 for _d in _adv_dedicated
                    if int(getattr(targets[0][0], _d[3], 0) or 0) > 0)
                + sum(1 for _cle, _txt in _adv_channels if _val_adv(_cle) > 0)
            )
            _choix = getattr(self, '_adv_expanded', None)
            # Laser : ces canaux SONT le réglage (rotations, bascules, taille) -
            # la section s'appelle « Animation » et s'ouvre toujours.
            _etat_adv = {"ouvert": True if _all_laser else
                         (_adv_actifs > 0 if _choix is None else _choix)}

            _adv_sec = QPushButton()
            _adv_sec.setFlat(True)
            _adv_sec.setCursor(Qt.PointingHandCursor)
            _adv_sec.setFocusPolicy(Qt.NoFocus)
            _tip = tr("pdf2_adv_fold_tip")
            if _adv_actifs:
                _tip += " - " + tr("pdf2_adv_active", n=_adv_actifs)
            _adv_sec.setToolTip(_tip)
            # Un titre de section reste un titre : même graisse et même taille
            # que les autres, juste assez éclairci pour se voir cliquable.
            _adv_sec.setStyleSheet(
                "QPushButton{color:#666;font-size:9px;font-weight:bold;text-align:left;"
                "padding:3px 10px;border:none;background:transparent;}"
                "QPushButton:hover{color:#00d4ff;}"
            )

            def _texte_entete(ouvert):
                fleche = "▾" if ouvert else "▸"
                _titre = tr('pdf_laser_anim') if _all_laser else tr('pdf2_advanced_ch')
                txt = f"{fleche}  {_titre}  ·  {_adv_total}"
                # Pastille du nombre de canaux réglés : le seul moyen de savoir,
                # section repliée, qu'il y a quelque chose dedans.
                return txt + (f"   ● {_adv_actifs}" if _adv_actifs else "")

            _wa(_adv_sec)

            # Les lignes sont construites dans TOUS les cas et seulement
            # masquées : les bâtir à la volée au dépliage obligerait à insérer
            # des actions au milieu d'un menu déjà affiché.
            _adv_rows = []

            for _d in _adv_dedicated:
                # Valeur DMX brute : ces lignes voisinent maintenant avec des
                # canaux bruts en 0-255.
                _adv_rows.append(_wa(_build_special_row(*_d, pourcent=False)))

            def _appliquer_pli(memoriser=True):
                ouvert = _etat_adv["ouvert"]
                for _a in _adv_rows:
                    _a.setVisible(ouvert)
                _adv_sec.setText(_texte_entete(ouvert))
                if memoriser and not _all_laser:
                    self._adv_expanded = ouvert
                if menu.isVisible():
                    # Le menu a changé de hauteur : le redimensionner ET le
                    # repositionner par le même chemin qu'à l'ouverture, sinon
                    # une section dépliée en bas d'écran sort de l'écran.
                    menu.resize(menu.sizeHint())
                    menu.move(self._menu_pos(menu, global_pos))

            def _basculer_pli(_=False):
                _etat_adv["ouvert"] = not _etat_adv["ouvert"]
                _appliquer_pli()

            _adv_sec.clicked.connect(_basculer_pli)

            def _make_adv_cb(cle):
                def _cb(v, t=targets):
                    for p, _g, _i in t:
                        if not hasattr(p, 'channel_extras'):
                            p.channel_extras = {}
                        if v == 0:
                            # Les deux formes, sinon un forçage venu d'un show
                            # rechargé survivrait au retour à zéro.
                            p.channel_extras.pop(cle, None)
                            if isinstance(cle, int):
                                p.channel_extras.pop(str(cle), None)
                        else:
                            p.channel_extras[cle] = v
                    _flush()
                return _cb

            # Plus de largeur calculée sur la longueur des noms : ces lignes
            # suivent la grille commune du menu (`_grille`), comme les autres.
            def _tip_adv(cle):
                """Nom constructeur COMPLET (avec ses plages) en infobulle."""
                if not _labels_adv:
                    return None
                n = cle if isinstance(cle, int) else (
                    (_proj_profile or []).index(cle) + 1
                    if cle in (_proj_profile or []) else 0)
                return _labels_adv[n - 1] if 0 < n <= len(_labels_adv) else None

            for _cle, _txt in _adv_channels:
                _adv_rows.append(_wa(_mk_slider_row(
                    _txt, _val_adv(_cle), 255, _make_adv_cb(_cle),
                    tip=_tip_adv(_cle) if _all_laser else None)))

            # État initial : pas un choix de l'utilisateur, on ne le mémorise pas.
            _appliquer_pli(memoriser=False)

        # ── Bas de menu ──────────────────────────────────────────────────
        menu.addSeparator()

        # ── Effets rapides (tout en bas) ─────────────────────────────────
        _is_mh    = proj.fixture_type in ("Moving Head", "Laser")
        # Machine à effet (fumée, brume, étincelles, flamme) : aucun effet
        # rapide. Un chenillard sur un lance-flamme n'est pas un effet.
        _is_smoke = fixture_is_fx_machine(proj)
        # Types de tous les projecteurs sélectionnés
        _all_types = {p.fixture_type for p, _g, _i in targets}
        _has_mh    = bool(_all_types & {"Moving Head", "Laser"})
        _has_led   = bool(_all_types - {"Moving Head", "Laser"} - FX_MACHINE_TYPES)
        _mixed     = _has_mh and _has_led  # sélection hétérogène → pas d'effets rapides
        # Sélection 100 % barre/matrice : seuls les effets pixel ont du sens.
        # Les effets LED classiques piloteraient les 8 pixels à l'identique
        # (une barre qui strobe en bloc), et le curseur DÉPHASAGE écraserait le
        # décalage pixel à pixel qui fait justement le chenillard.
        _only_matrix = bool(targets) and all(
            getattr(p, 'matrix_id', None) is not None for p, _g, _i in targets)
        # Effets rapides masqués si désactivés (REC Lumière : une mémoire est un
        # instantané statique, un effet dynamique n'y a pas sa place).
        if getattr(self, '_allow_quick_effects', True) and not _is_smoke and not _mixed:
            menu.addSeparator()
            if not _only_matrix:
                eff_sec = QLabel(tr("pdf_qe_section"))
                eff_sec.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                      "padding:2px 10px;border:none;background:transparent;")
                _wa(eff_sec)

            qe_w = QWidget(); qe_h = QHBoxLayout(qe_w)
            qe_h.setContentsMargins(8, 2, 8, 6); qe_h.setSpacing(5)

            _QE_ON  = ("QPushButton{background:#005577;color:#00d4ff;border:1px solid #00d4ff;"
                       "border-radius:4px;font-size:17px;min-width:42px;min-height:32px;font-weight:bold;}")
            _QE_OFF = ("QPushButton{background:#1e1e1e;color:#444;border:1px solid #282828;"
                       "border-radius:4px;font-size:17px;min-width:42px;min-height:32px;}"
                       "QPushButton:hover{color:#aaa;border-color:#555;}")
            _QE_STP = ("QPushButton{background:#2a1010;color:#f44;border:1px solid #622;"
                       "border-radius:4px;font-size:12px;min-width:32px;min-height:32px;}"
                       "QPushButton:hover{background:#3a1a1a;}")

            _qe_btns = {}

            if _only_matrix:
                pass          # rangée générique vide : place aux effets pixel
            elif _is_mh:
                # ── Moving Head : cercle, figure8, pan, tilt ──────────────
                _active_qe = None
                _ae = self._effects.get(id(targets[0][0]))
                if _ae:
                    _active_qe = _ae.effect

                def _qe_start_mh(key):
                    projs = [p for p, _g, _i in targets]
                    # Retour à la position initiale si un effet était déjà en cours
                    for p in projs:
                        state = self._effects.get(id(p))
                        if state:
                            p.pan  = state.center_pan
                            p.tilt = state.center_tilt
                    turned_on = False
                    for p in projs:
                        if p.level < 5:
                            p.level = 100
                            p.shutter = 255
                            bc = getattr(p, 'base_color', None)
                            if not bc or bc.lightness() < 10:
                                p.base_color = QColor(255, 255, 255)
                                p.color = QColor(255, 255, 255)
                            turned_on = True
                    # Une mémoire levée réécrivait le pan/tilt à chaque
                    # recalcul et à chaque fondu : deux écrivains, la lyre
                    # tiraillée entre la mémoire et l'effet. Libéré par CLEAR.
                    _grab_move(projs)
                    self.start_effect(projs, key, 0.5, 10000)
                    self.set_quick_effect_speed(projs, self._qe_speed)
                    self.set_quick_effect_amplitude(projs, self._qe_amplitude)
                    self.set_quick_effect_phase(projs, self._qe_phase)
                    if turned_on:
                        dim_sli.setValue(100)  # Met à jour le slider + envoie DMX via son signal
                    _flush()
                    for _k, _b in _qe_btns.items():
                        _b.setStyleSheet(_QE_ON if _k == key else _QE_OFF)

                def _qe_stop_mh():
                    projs = [p for p, _g, _i in targets]
                    for p in projs:
                        state = self._effects.get(id(p))
                        if state:
                            p.pan  = state.center_pan
                            p.tilt = state.center_tilt
                    self.stop_effect(projs)
                    _flush()
                    for _b in _qe_btns.values():
                        _b.setStyleSheet(_QE_OFF)

                for _icon, _key, _tip in [("⭕","cercle",     tr("pdf_qe_cercle")),
                                           ("∞", "figure8",   tr("pdf_qe_figure8")),
                                           ("↔", "balayage_h",tr("pdf_qe_pan")),
                                           ("↕", "balayage_v",tr("pdf_qe_tilt"))]:
                    _qb = QPushButton(_icon); _qb.setToolTip(_tip)
                    _qb.setStyleSheet(_QE_ON if _key == _active_qe else _QE_OFF)
                    _qb.clicked.connect(lambda chk=False, k=_key: _qe_start_mh(k))
                    _qe_btns[_key] = _qb; qe_h.addWidget(_qb)

                _stop_btn = QPushButton("■"); _stop_btn.setToolTip(tr("pdf_qe_stop"))
                _stop_btn.setStyleSheet(_QE_STP)
                _stop_btn.clicked.connect(_qe_stop_mh)
                qe_h.addWidget(_stop_btn)

            else:
                # ── LED : Rainbow / Strobe / Rouge→Blanc + stop ──────────
                _active_qe = None
                _lae = self._led_effects.get(id(targets[0][0]))
                if _lae:
                    _active_qe = _lae.get("effect_key")

                _LED_FX_SPEEDS = {"rainbow": 0.3, "strobe": 5.0, "rouge_blanc": 0.5}

                def _qe_start_led(key):
                    projs = [p for p, _g, _i in targets]
                    # État d'origine capturé avant l'allumage forcé (cf. stop)
                    _snap_led = self.snapshot_led_state(projs)
                    turned_on = False
                    for p in projs:
                        if p.level < 5:
                            p.level = 80
                            turned_on = True
                    self.start_led_effect(projs, key, _LED_FX_SPEEDS.get(key, 0.5))
                    self.set_restore_state(projs, _snap_led)
                    self.set_quick_effect_speed(projs, self._qe_speed)
                    self.set_quick_effect_phase(projs, self._qe_phase)
                    for _eff in [self._led_effects.get(id(p)) for p in projs]:
                        if _eff:
                            _eff["effect_key"] = key
                    if turned_on:
                        dim_sli.setValue(80)
                    _flush()
                    for _k, _b in _qe_btns.items():
                        _b.setStyleSheet(_QE_ON if _k == key else _QE_OFF)

                def _qe_stop_led():
                    projs = [p for p, _g, _i in targets]
                    self.stop_led_effect(projs)
                    _flush()
                    for _b in _qe_btns.values():
                        _b.setStyleSheet(_QE_OFF)

                for _icon, _key, _tip in [
                    ("🌈", "rainbow",    tr("pdf3_042")),
                    ("⚡", "strobe",     "Strobe"),
                    ("🔴", "rouge_blanc",tr("pdf3_045")),
                ]:
                    _qb = QPushButton(_icon)
                    _qb.setToolTip(_tip)
                    _qb.setStyleSheet(_QE_ON if _key == _active_qe else _QE_OFF)
                    _qb.clicked.connect(lambda chk=False, k=_key: _qe_start_led(k))
                    _qe_btns[_key] = _qb
                    qe_h.addWidget(_qb)

                _stop_btn = QPushButton("■"); _stop_btn.setToolTip(tr("pdf_qe_stop"))
                _stop_btn.setStyleSheet(_QE_STP)
                _stop_btn.clicked.connect(_qe_stop_led)
                qe_h.addWidget(_stop_btn)

            qe_h.addStretch()
            if not _only_matrix:
                _wa(qe_w)

            # ── Effets pixel (barres / matrices uniquement) ──────────────
            # Un chenillard n'est qu'un effet LED décalé pixel par pixel : on
            # réutilise le moteur existant, seul le déphasage change.
            _chains = self.matrix_pixel_chains([p for p, _g, _i in targets])
            if _chains:
                _px_sec = QLabel(tr("pdf_bar_matrix_fx"))
                _px_sec.setStyleSheet("color:#444;font-size:9px;font-weight:bold;"
                                      "padding:2px 10px;border:none;background:transparent;")
                _wa(_px_sec)

                _px_w = QWidget(); _px_h = QHBoxLayout(_px_w)
                _px_h.setContentsMargins(8, 2, 8, 6); _px_h.setSpacing(5)
                _px_btns = {}
                _n_px = sum(len(c) for c in _chains)

                # (icône, type moteur, vitesse, cycles visibles, infobulle)
                _PX_FX = [
                    ("🏃", "flash",   1.2, 1.0, tr("pdf3_048")),
                    ("🌊", "breath",  0.8, 1.0, tr("pdf3_051")),
                    ("🌈", "rainbow", 0.4, 1.0, tr("pdf3_054")),
                    ("✨", "flash",   2.0, 3.0, tr("pdf3_057")),
                ]

                # Direction de propagation, mémorisée entre deux ouvertures
                if not hasattr(self, '_px_direction'):
                    self._px_direction = "h"
                _px_last = {"fx": None}

                def _px_start(key, fx_type, spd, cyc):
                    _px_last["fx"] = (key, fx_type, spd, cyc)
                    for _chain in _chains:
                        # Capturer AVANT d'allumer : c'est cet état que « stop »
                        # doit rendre, pas le blanc à 80 % qu'on force ici.
                        _snap = self.snapshot_led_state(_chain)
                        for _p in _chain:
                            if _p.level < 5:
                                _p.level = 80
                            _bc = getattr(_p, 'base_color', None)
                            if not _bc or _bc.lightness() < 10:
                                _p.base_color = QColor(255, 255, 255)
                        self.start_pixel_effect(_chain, fx_type, spd, cyc,
                                                self._px_direction)
                        self.set_restore_state(_chain, _snap)
                        for _p in _chain:
                            _e = self._led_effects.get(id(_p))
                            if _e:
                                _e["effect_key"] = key
                    _flush()
                    for _k, _b in _px_btns.items():
                        _b.setStyleSheet(_QE_ON if _k == key else _QE_OFF)

                def _px_stop():
                    for _chain in _chains:
                        self.stop_led_effect(_chain)
                    _flush()
                    for _b in _px_btns.values():
                        _b.setStyleSheet(_QE_OFF)

                _px_active = None
                _first_px = _chains[0][0]
                _fpe = self._led_effects.get(id(_first_px))
                if _fpe:
                    _px_active = _fpe.get("effect_key")

                for _icon, _ftype, _spd, _cyc, _tip in _PX_FX:
                    _key = f"px_{_icon}"
                    _b = QPushButton(_icon)
                    _b.setToolTip(tr("pdf_f_tip_px", _tip=_tip, _n_px=_n_px))
                    _b.setStyleSheet(_QE_ON if _key == _px_active else _QE_OFF)
                    _b.clicked.connect(
                        lambda chk=False, k=_key, t=_ftype, s=_spd, c=_cyc:
                        _px_start(k, t, s, c))
                    _px_btns[_key] = _b
                    _px_h.addWidget(_b)

                _px_stop_btn = QPushButton("■")
                _px_stop_btn.setToolTip(tr("pdf2_stop_pixel_fx"))
                _px_stop_btn.setStyleSheet(_QE_STP)
                _px_stop_btn.clicked.connect(_px_stop)
                _px_h.addWidget(_px_stop_btn)
                _px_h.addStretch()
                _wa(_px_w)

                # ── Direction de propagation (matrices 2D seulement) ─────
                # Sur une barre 1D il n'y a qu'un axe : le choix n'aurait
                # aucun effet visible, on ne montre donc rien.
                _is_2d = any(
                    (getattr(_c[0], 'matrix_rows', 1) or 1) > 1 for _c in _chains)
                if _is_2d:
                    _dir_w = QWidget(); _dir_h = QHBoxLayout(_dir_w)
                    _dir_h.setContentsMargins(8, 0, 8, 6); _dir_h.setSpacing(5)
                    _dir_lbl = QLabel(tr("pdf_direction"))
                    _dir_lbl.setFixedWidth(74)
                    _dir_lbl.setStyleSheet(
                        "color:#666;font-size:9px;font-weight:bold;letter-spacing:1px;"
                        "border:none;background:transparent;")
                    _dir_h.addWidget(_dir_lbl)

                    _DIR_SS_ON = ("QPushButton{background:#005577;color:#00d4ff;"
                                  "border:1px solid #00d4ff;border-radius:4px;"
                                  "font-size:13px;min-width:32px;min-height:24px;}")
                    _DIR_SS_OFF = ("QPushButton{background:#1e1e1e;color:#444;"
                                   "border:1px solid #282828;border-radius:4px;"
                                   "font-size:13px;min-width:32px;min-height:24px;}"
                                   "QPushButton:hover{color:#aaa;border-color:#555;}")
                    _dir_btns = {}

                    def _px_set_dir(d):
                        self._px_direction = d
                        for _k, _b in _dir_btns.items():
                            _b.setStyleSheet(_DIR_SS_ON if _k == d else _DIR_SS_OFF)
                        # Rejouer l'effet en cours avec la nouvelle direction
                        if _px_last["fx"]:
                            _px_start(*_px_last["fx"])

                    for _dic, _dk, _dtip in [
                        ("→", "h",      tr("pdf3_060")),
                        ("↓", "v",      tr("pdf3_063")),
                        ("↘", "diag",   tr("pdf3_066")),
                        ("⊙", "radial", tr("pdf3_069")),
                    ]:
                        _db = QPushButton(_dic)
                        _db.setToolTip(_dtip)
                        _db.setStyleSheet(_DIR_SS_ON if _dk == self._px_direction
                                          else _DIR_SS_OFF)
                        _db.clicked.connect(
                            lambda chk=False, d=_dk: _px_set_dir(d))
                        _dir_btns[_dk] = _db
                        _dir_h.addWidget(_db)
                    _dir_h.addStretch()
                    _wa(_dir_w)

            # ── Réglages live des effets rapides (vitesse / amplitude / déphasage) ──
            _qe_projs = [p for p, _g, _i in targets]

            def _add_qe_slider(label, init_value, tooltip, setter):
                w = QWidget(); h = QHBoxLayout(w)
                lbl = QLabel(label)
                lbl.setStyleSheet("color:#666;font-size:9px;font-weight:bold;"
                                  "letter-spacing:1px;border:none;background:transparent;")
                sli = _CurseurCanal(Qt.Horizontal)
                sli.setRange(0, 100); sli.setValue(init_value)
                sli.setToolTip(tooltip)
                sli.setStyleSheet(_SLI)
                val = QLabel(str(init_value))
                val.setStyleSheet("color:#ddd;font-size:11px;font-weight:bold;"
                                  "border:none;background:transparent;")
                def _on_change(v, _l=val, _set=setter):
                    _l.setText(str(v))
                    _set(_qe_projs, v)
                    _flush()
                sli.valueChanged.connect(_on_change)
                _grille(h, lbl, sli, val)
                _wa(w)

            _add_qe_slider(tr("pdf3_070"), self._qe_speed,
                           tr("pdf3_071"),
                           self.set_quick_effect_speed)
            if _is_mh:
                _add_qe_slider(tr("pdf3_072"), self._qe_amplitude,
                               tr("pdf3_073"),
                               self.set_quick_effect_amplitude)
            # Pas de DÉPHASAGE sur une barre : il réécrirait le décalage
            # pixel à pixel posé par start_pixel_effect, et le motif
            # s'effondrerait d'un coup en clignotement synchrone.
            if not _only_matrix:
                _add_qe_slider(tr("pdf3_074"), self._qe_phase,
                               tr("pdf3_075"),
                               self.set_quick_effect_phase)

        menu.exec(self._menu_pos(menu, global_pos))

    def _show_canvas_context_menu(self, global_pos, local_pos=None):
        menu = QMenu(self)
        menu.setStyleSheet(_MENU_STYLE)

        # Sortie de zoom : la vue principale n'a pas de barre de statut, ce menu
        # est le seul endroit qui rende le retour au plan entier découvrable.
        if getattr(self.canvas, '_zoom', 1.0) != 1.0:
            menu.addAction(tr("pdf_zoom_reset"), self.canvas.reset_view)
            menu.addSeparator()

        act_add = menu.addAction(tr("pdf_add_fixture"))
        def _goto_patch():
            mw = self.main_window
            if mw and hasattr(mw, 'show_dmx_patch_config'):
                mw.show_dmx_patch_config()
        act_add.triggered.connect(_goto_patch)
        menu.addSeparator()

        act_sel_all = menu.addAction(tr("pdf_select_all_na"))
        act_sel_all.triggered.connect(self._select_all)

        act_desel = menu.addAction(tr("pdf_deselect_all_na"))
        act_desel.triggered.connect(self._deselect_all)
        menu.addSeparator()

        act_clear = menu.addAction(tr("pdf_clear_all"))
        act_clear.triggered.connect(self._clear_all_projectors)
        menu.addSeparator()

        # Selectionner par groupe (noms depuis GROUP_DISPLAY si disponible)
        gd = {}
        if self.main_window and hasattr(self.main_window, 'GROUP_DISPLAY'):
            gd = self.main_window.GROUP_DISPLAY
        groups_present = []
        for p in self.projectors:
            if p.group not in groups_present:
                groups_present.append(p.group)
        if groups_present:
            sel_menu = menu.addMenu(tr("pdf_select"))
            for g in groups_present:
                label = gd.get(g, g)
                act = sel_menu.addAction(label)
                act.triggered.connect(lambda checked, grp=g: self._select_group(grp))

            # Groupes personnalisés créés via le bouton SELEC
            if self._custom_groups:
                sel_menu.addSeparator()
                for gname, members in self._custom_groups.items():
                    act = sel_menu.addAction(f"★  {gname}  ({len(members)})")
                    act.triggered.connect(lambda checked, m=members: self._select_custom_group(m))

        menu.exec(self._menu_pos(menu, global_pos))

    # ── Ajout / edition / suppression ────────────────────────────────

    def _open_new_plan_wizard(self):
        """Ouvre le wizard de creation d'un nouveau plan de feu"""
        dlg = NewPlanWizard(self)
        if dlg.exec() != QDialog.Accepted:
            return
        fixtures = dlg.get_result()
        if not fixtures:
            QMessageBox.warning(self, tr("pdf_empty_plan"), tr("pdf_empty_plan_msg"))
            return

        # Reconstruction des projectors in-place (preserve la reference main_window.projectors)
        from projector import Projector
        self.projectors.clear()
        self.selected_lamps.clear()
        for fd in fixtures:
            p = Projector(fd['group'], name=fd['name'], fixture_type=fd['fixture_type'])
            p.universe = fd.get('universe', 0)
            p.start_address = fd['start_address']
            p.canvas_x = None  # Position par defaut (calculee par le canvas)
            p.canvas_y = None
            if fd['fixture_type'] in FX_MACHINE_TYPES:
                p.fan_speed = 0
            self.projectors.append(p)

        if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
            self.main_window._rebuild_dmx_patch()
        self.refresh()

    def _open_add_fixture_dialog(self, local_pos=None):
        from projector import Projector
        dlg = AddFixtureDialog(self.projectors, self)
        if dlg.exec() == QDialog.Accepted:
            data = dlg.get_fixture_data()
            if data:
                p = Projector(data['group'], name=data['name'], fixture_type=data['fixture_type'])
                p.universe = data.get('universe', 0)
                p.start_address = data['start_address']
                if local_pos is not None:
                    cw = max(self.canvas.width(), 1)
                    ch = max(self.canvas.height(), 1)
                    px = max(0.05, min(0.95, local_pos.x() / cw))
                    py = max(0.06, min(0.94, local_pos.y() / ch))
                else:
                    px, py = 0.5, 0.5
                p.canvas_x, p.canvas_y = _find_free_canvas_pos(self.projectors, px, py)
                profile = data.get('profile')
                if isinstance(profile, list) and profile:
                    p.dmx_profile = profile
                self.projectors.append(p)
                if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
                    self.main_window._rebuild_dmx_patch()
                self.refresh()

    def _edit_fixture(self, fixture_idx):
        if fixture_idx >= len(self.projectors):
            return
        if self.main_window and hasattr(self.main_window, 'show_dmx_patch_config'):
            self.main_window.show_dmx_patch_config(select_idx=fixture_idx)
            return
        # Fallback sans main_window
        proj = self.projectors[fixture_idx]
        dlg = EditFixtureDialog(proj, self.projectors, self)
        if dlg.exec() == QDialog.Accepted:
            data = dlg.get_fixture_data()
            if data:
                proj.name = data['name']
                proj.fixture_type = data['fixture_type']
                proj.group = data['group']
                proj.universe = data.get('universe', 0)
                proj.start_address = data['start_address']
                if data.get('profile'):
                    proj.dmx_profile = data['profile']
                if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
                    self.main_window._rebuild_dmx_patch()
                self.refresh()

    def _delete_fixture(self, fixture_idx):
        if fixture_idx >= len(self.projectors):
            return
        proj = self.projectors[fixture_idx]
        # Barre/matrice : supprimer l'appareil entier, pas le pixel cliqué,
        # sinon il reste des pixels orphelins impossibles à retrouver.
        _mid = getattr(proj, 'matrix_id', None)
        if _mid is not None:
            _idxs = [i for i, p in enumerate(self.projectors)
                     if getattr(p, 'matrix_id', None) == _mid]
            name = (proj.name or proj.group).split(" · ")[0]
        else:
            _idxs = [fixture_idx]
            name = proj.name or f"{proj.group}"
        reply = QMessageBox.question(
            self, tr("pdf_del_fixture"),
            tr("pdf_f_delete_q", name=name),
            QMessageBox.Yes | QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            for i in sorted(_idxs, reverse=True):
                self.projectors.pop(i)
            self.selected_lamps.clear()
            if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
                self.main_window._rebuild_dmx_patch()
            self.refresh()

    def _delete_selected_fixtures(self):
        selected = list(self.selected_lamps)
        if not selected:
            return

        # Construire les indices a supprimer
        to_remove = set()
        group_counters = {}
        for i, proj in enumerate(self.projectors):
            g = proj.group
            li = group_counters.get(g, 0)
            group_counters[g] = li + 1
            if (g, li) in self.selected_lamps:
                to_remove.add(i)

        # Une barre/matrice = UN appareil, pas N pixels : on la supprime en
        # entier (même si un seul pixel est sélectionné) et on la compte pour 1.
        _mids = {getattr(self.projectors[i], 'matrix_id', None) for i in to_remove}
        _mids.discard(None)
        if _mids:
            for i, proj in enumerate(self.projectors):
                if getattr(proj, 'matrix_id', None) in _mids:
                    to_remove.add(i)
        n_devices = len(_mids) + sum(
            1 for i in to_remove
            if getattr(self.projectors[i], 'matrix_id', None) is None
        )

        if n_devices > 1:
            reply = QMessageBox.question(
                self, tr("pdf_del_fixtures"),
                tr("pdf_f_delete_devices", n_devices=n_devices),
                QMessageBox.Yes | QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                return

        for i in sorted(to_remove, reverse=True):
            self.projectors.pop(i)

        self.selected_lamps.clear()
        if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
            self.main_window._rebuild_dmx_patch()
        self.refresh()

    # ── Raccourcis clavier (re-expose depuis le QFrame) ──────────────

    def keyPressEvent(self, event):
        import time as _time
        now = _time.time()
        if event.key() == Qt.Key_Escape:
            if not hasattr(self, '_esc_times'):
                self._esc_times = []
            self._esc_times.append(now)
            self._esc_times = [t for t in self._esc_times if now - t < 1.5]
            if len(self._esc_times) >= 3:
                self._esc_times.clear()
                self._clear_all_projectors()
            else:
                self._deselect_all()
        elif event.key() == Qt.Key_A and (event.modifiers() & Qt.ControlModifier):
            self._select_all()
        elif event.key() == Qt.Key_1:
            self._select_group("pairs_lat_contre")
        elif event.key() == Qt.Key_2:
            self._select_group("impairs_lat_contre")
        elif event.key() == Qt.Key_3:
            self._select_group("all_lat_contre")
        elif event.key() == Qt.Key_F:
            self._select_group("face")
        elif event.key() == Qt.Key_4:
            self._select_group("douche1")
        elif event.key() == Qt.Key_5:
            self._select_group("douche2")
        elif event.key() == Qt.Key_6:
            self._select_group("douche3")
        else:
            super().keyPressEvent(event)


# ── Dialogs Ajouter / Modifier ────────────────────────────────────────────────

class _FixtureFormWidget(QWidget):
    """Formulaire commun pour ajouter/modifier une fixture"""

    def __init__(self, projectors, preset=None, parent=None):
        super().__init__(parent)
        self._projectors = projectors

        layout = QFormLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.name_edit = QLineEdit(preset.get('name', '') if preset else '')
        self.name_edit.setPlaceholderText(tr("pdf_name_example"))
        layout.addRow(tr("pdf3_076"), self.name_edit)

        self.type_combo = ComboSansMolette()
        for t in ["PAR LED", "Moving Head", "Laser", "Barre LED", "Stroboscope",
                  "Machine a fumee", "Machine a brouillard",
                  "Machine a etincelles", "Lance-flamme", "Gradateur"]:
            self.type_combo.addItem(tr_name(t), t)
        if preset:
            idx = self.type_combo.findData(preset.get('fixture_type', 'PAR LED'))
            if idx >= 0:
                self.type_combo.setCurrentIndex(idx)
        layout.addRow(tr("pdf3_077"), self.type_combo)

        self.uni_combo = ComboSansMolette()
        for i, lbl in enumerate(["U1", "U2", "U3", "U4"]):
            self.uni_combo.addItem(lbl, i)
        auto_uni, auto_addr = self._next_patch()
        self.uni_combo.setCurrentIndex(preset.get('universe', auto_uni) if preset else auto_uni)
        layout.addRow(tr("pdf3_078"), self.uni_combo)

        self.addr_spin = QSpinBox()
        self.addr_spin.setRange(1, 512)
        self.addr_spin.setValue(preset.get('start_address', auto_addr) if preset else auto_addr)
        layout.addRow(tr("pdf3_079"), self.addr_spin)

        self.group_combo = ComboSansMolette()
        _GROUPS = [
            ("face",     "A"),
            ("lat",      "B"),
            ("contre",   "C"),
            ("douche1",  "D"),
            ("douche2",  "E"),
            ("douche3",  "F"),
            ("groupe_g", "G"),
            ("groupe_h", "H"),
        ]
        for key, label in _GROUPS:
            self.group_combo.addItem(label, key)
        # Toujours groupe A par défaut pour tout nouveau projecteur
        default_group = 'face'
        sel = 0
        for i in range(self.group_combo.count()):
            if self.group_combo.itemData(i) == default_group:
                sel = i
                break
        self.group_combo.setCurrentIndex(sel)
        layout.addRow(tr("pdf3_080"), self.group_combo)

        self.profile_combo = ComboSansMolette()
        self._populate_profiles(self.type_combo.currentData())
        if preset and 'profile' in preset:
            idx = self.profile_combo.findData(preset['profile'])
            if idx >= 0:
                self.profile_combo.setCurrentIndex(idx)
        layout.addRow(tr("pdf3_081"), self.profile_combo)

        self.type_combo.currentIndexChanged.connect(
            lambda _i: self._on_type_changed(self.type_combo.currentData()))

    def _next_patch(self):
        """Retourne (universe, addr) pour la prochaine fixture en autopatch intelligent."""
        if not self._projectors:
            return 0, 1
        _CH = {"PAR LED": 5, "Moving Head": 8, "Laser": 8, "Barre LED": 5, "Stroboscope": 2,
                   "Machine a fumee": 2, "Machine a brouillard": 2,
                   "Machine a etincelles": 1, "Lance-flamme": 1, "Gradateur": 1}
        max_uni = max(getattr(p, 'universe', 0) for p in self._projectors)
        projs_on_uni = [p for p in self._projectors if getattr(p, 'universe', 0) == max_uni]
        next_addr = max(p.start_address + _CH.get(getattr(p, 'fixture_type', 'PAR LED'), 5)
                        for p in projs_on_uni)
        if next_addr > 512:
            if max_uni < 3:
                return max_uni + 1, 1
            return max_uni, 512
        return max_uni, next_addr

    # Alias retro-compat (utilisé nulle part mais au cas où)
    def _next_address(self):
        _, addr = self._next_patch()
        return addr

    def _populate_profiles(self, fixture_type):
        from artnet_dmx import DMX_PROFILES, profile_display_text
        self.profile_combo.clear()
        TYPE_PROFILES = {
            "PAR LED":        ["DIM", "RGB", "RGBD", "RGBDS", "RGBSD", "DRGB", "DRGBS",
                               "RGBW", "RGBWD", "RGBWDS", "RGBWZ", "RGBWA", "RGBWAD", "RGBWOUV"],
            "Moving Head":    ["MOVING_5CH", "MOVING_8CH", "MOVING_RGB", "MOVING_RGBW"],
            "Laser":          ["LASER_8CH", "LASER_5CH"],
            "Barre LED":      ["LED_BAR_RGB", "RGB", "RGBD", "RGBDS"],
            "Stroboscope":    ["STROBE_2CH"],
            "Machine a fumee": ["2CH_FUMEE", "1CH_FUMEE"],
            "Machine a brouillard":  ["2CH_BROUILLARD", "1CH_BROUILLARD"],
            "Machine a etincelles":  ["1CH_ETINCELLE", "2CH_ETINCELLE", "3CH_ETINCELLE"],
            "Lance-flamme":          ["1CH_FLAMME", "2CH_FLAMME", "3CH_FLAMME"],
            "Gradateur":      ["DIM"],
        }
        allowed = TYPE_PROFILES.get(fixture_type, list(DMX_PROFILES.keys()))
        for key in allowed:
            if key in DMX_PROFILES:
                label = f"{key}  ({profile_display_text(DMX_PROFILES[key])})"
                self.profile_combo.addItem(label, key)

    def _on_type_changed(self, ftype):
        current_data = self.profile_combo.currentData()
        self._populate_profiles(ftype)
        # Restaurer la valeur si disponible
        idx = self.profile_combo.findData(current_data)
        if idx >= 0:
            self.profile_combo.setCurrentIndex(idx)

    def get_data(self):
        from artnet_dmx import DMX_PROFILES
        profile_key = self.profile_combo.currentData() or 'RGBDS'
        profile = list(DMX_PROFILES.get(profile_key, DMX_PROFILES['RGBDS']))
        return {
            'name': self.name_edit.text().strip(),
            'fixture_type': self.type_combo.currentData(),
            'universe': self.uni_combo.currentData(),
            'start_address': self.addr_spin.value(),
            'group': self.group_combo.currentData() or self.group_combo.currentText(),
            'profile': profile,
        }


class AddFixtureDialog(QDialog):
    """Dialog pour ajouter une fixture (2 onglets: bibliotheque + formulaire)"""

    def __init__(self, projectors, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("pdf2_add_fixture"))
        self.setMinimumSize(500, 380)
        self._projectors = projectors
        self._result_data = None

        self.setStyleSheet("""
            QDialog { background: #1a1a1a; color: white; }
            QTabWidget::pane { border: 1px solid #333; }
            QTabBar::tab { background: #2a2a2a; color: #aaa; padding: 6px 14px; }
            QTabBar::tab:selected { background: #333; color: white; }
            QListWidget { background: #222; border: 1px solid #333; color: white; }
            QListWidget::item:selected { background: #00d4ff; color: black; }
            QLineEdit, QComboBox, QSpinBox {
                background: #2a2a2a; color: white; border: 1px solid #444;
                border-radius: 3px; padding: 3px;
            }
            QLabel { color: #ccc; }
        """)

        root = QVBoxLayout(self)
        tabs = QTabWidget()

        # ── Onglet Bibliotheque ─────────────────────────────────────
        lib_w = QWidget()
        lib_layout = QVBoxLayout(lib_w)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(4)

        self.cat_list = QListWidget()
        self.cat_list.setMaximumWidth(150)
        for cat in FIXTURE_LIBRARY:
            self.cat_list.addItem(cat)
        splitter.addWidget(self.cat_list)

        self.preset_list = QListWidget()
        splitter.addWidget(self.preset_list)
        splitter.setSizes([140, 320])

        lib_layout.addWidget(splitter)

        self.cat_list.currentTextChanged.connect(self._on_category_changed)
        self.preset_list.itemDoubleClicked.connect(self._accept_library)
        self.cat_list.setCurrentRow(0)

        tabs.addTab(lib_w, tr("pdf_library"))

        # ── Onglet Formulaire rapide ────────────────────────────────
        self._form = _FixtureFormWidget(projectors, parent=self)
        tabs.addTab(self._form, tr("pdf_quick_form"))

        root.addWidget(tabs)
        self._tabs = tabs

        # Boutons
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _on_category_changed(self, cat):
        self.preset_list.clear()
        for preset in FIXTURE_LIBRARY.get(cat, []):
            item = QListWidgetItem(preset['name'])
            item.setData(Qt.UserRole, preset)
            self.preset_list.addItem(item)

    def _accept_library(self, item):
        self._result_data = item.data(Qt.UserRole)
        self.accept()

    def _on_accept(self):
        if self._tabs.currentIndex() == 0:
            # Bibliotheque
            item = self.preset_list.currentItem()
            if item:
                self._result_data = item.data(Qt.UserRole)
                _CH = {"PAR LED": 5, "Moving Head": 8, "Laser": 8, "Barre LED": 5, "Stroboscope": 2,
                   "Machine a fumee": 2, "Machine a brouillard": 2,
                   "Machine a etincelles": 1, "Lance-flamme": 1, "Gradateur": 1}
                if self._projectors:
                    next_addr = max(
                        p.start_address + _CH.get(getattr(p, 'fixture_type', 'PAR LED'), 5)
                        for p in self._projectors
                    )
                else:
                    next_addr = 1
                self._result_data = dict(self._result_data)
                self._result_data['start_address'] = next_addr
                self.accept()
            else:
                QMessageBox.warning(self, tr("pdf_no_preset"), tr("pdf_pick_preset"))
        else:
            self._result_data = self._form.get_data()
            self.accept()

    def get_fixture_data(self):
        return self._result_data


class EditFixtureDialog(QDialog):
    """Dialog pour modifier une fixture existante"""

    def __init__(self, proj, projectors, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("pdf2_edit_fixture"))
        self.setMinimumSize(420, 300)
        self._result_data = None

        self.setStyleSheet("""
            QDialog { background: #1a1a1a; color: white; }
            QLineEdit, QComboBox, QSpinBox {
                background: #2a2a2a; color: white; border: 1px solid #444;
                border-radius: 3px; padding: 3px;
            }
            QLabel { color: #ccc; }
        """)

        # Retrouver la clé du profil DMX à partir de la liste stockée sur le projecteur
        profile_key = None
        stored_profile = getattr(proj, 'dmx_profile', None)
        if isinstance(stored_profile, list) and stored_profile:
            try:
                from artnet_dmx import DMX_PROFILES
                for k, v in DMX_PROFILES.items():
                    if list(v) == stored_profile:
                        profile_key = k
                        break
            except Exception:
                pass

        preset = {
            'name': proj.name,
            'fixture_type': getattr(proj, 'fixture_type', 'PAR LED'),
            'start_address': proj.start_address,
            'group': proj.group,
            'profile': profile_key,
        }
        root = QVBoxLayout(self)
        self._form = _FixtureFormWidget(projectors, preset=preset, parent=self)
        root.addWidget(self._form)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _on_accept(self):
        self._result_data = self._form.get_data()
        self.accept()

    def get_fixture_data(self):
        return self._result_data


# ── Wizard "Nouveau plan de feu" ──────────────────────────────────────────────

class _CounterWidget(QWidget):
    """Grand compteur +/- utilisé dans le wizard"""
    valueChanged = Signal(int)

    def __init__(self, value=0, min_val=0, max_val=20, parent=None):
        super().__init__(parent)
        self._value = value
        self._min = min_val
        self._max = max_val

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(20)

        self.btn_minus = QPushButton("−")
        self.btn_minus.setFixedSize(60, 60)
        self.btn_minus.setStyleSheet("""
            QPushButton {
                background: #2a2a2a; color: white; border: 2px solid #444;
                border-radius: 30px; font-size: 30px; font-weight: bold;
            }
            QPushButton:hover  { background: #3a3a3a; border-color: #888; }
            QPushButton:pressed{ background: #444; }
            QPushButton:disabled{ color: #333; border-color: #2a2a2a; }
        """)
        row.addWidget(self.btn_minus)

        self.lbl = QLabel(str(value))
        self.lbl.setAlignment(Qt.AlignCenter)
        self.lbl.setFixedWidth(90)
        self.lbl.setStyleSheet("color: white; font-size: 54px; font-weight: bold;")
        row.addWidget(self.lbl)

        self.btn_plus = QPushButton("+")
        self.btn_plus.setFixedSize(60, 60)
        self.btn_plus.setStyleSheet("""
            QPushButton {
                background: #00d4ff; color: black; border: none;
                border-radius: 30px; font-size: 30px; font-weight: bold;
            }
            QPushButton:hover  { background: #33ddff; }
            QPushButton:pressed{ background: #00aacc; }
            QPushButton:disabled{ background: #1a4455; color: #1a1a1a; }
        """)
        row.addWidget(self.btn_plus)

        self.btn_minus.clicked.connect(self._dec)
        self.btn_plus.clicked.connect(self._inc)
        self._refresh_buttons()

    def _dec(self):
        if self._value > self._min:
            self._value -= 1
            self.lbl.setText(str(self._value))
            self.valueChanged.emit(self._value)
            self._refresh_buttons()

    def _inc(self):
        if self._value < self._max:
            self._value += 1
            self.lbl.setText(str(self._value))
            self.valueChanged.emit(self._value)
            self._refresh_buttons()

    def _refresh_buttons(self):
        self.btn_minus.setEnabled(self._value > self._min)
        self.btn_plus.setEnabled(self._value < self._max)

    def value(self):
        return self._value

    def set_value(self, v):
        self._value = max(self._min, min(self._max, v))
        self.lbl.setText(str(self._value))
        self._refresh_buttons()


class _FixturePreviewBar(QWidget):
    """Rangée de petits cercles représentant les fixtures"""

    def __init__(self, count=0, color="#00d4ff", parent=None):
        super().__init__(parent)
        self._count = count
        self._color = QColor(color)
        self.setFixedHeight(36)
        self.setMinimumWidth(200)

    def set_count(self, n):
        self._count = n
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#0d0d0d"))

        n = self._count
        if n == 0:
            painter.setPen(QColor("#444"))
            painter.setFont(QFont("Segoe UI", 10))
            painter.drawText(self.rect(), Qt.AlignCenter, tr("pdf3_082"))
            painter.end()
            return

        r = 12
        gap = 6
        total_w = n * r * 2 + (n - 1) * gap
        # Si trop large, réduire r
        if total_w > self.width() - 20:
            r = max(4, (self.width() - 20 - (n - 1) * gap) // (2 * n))
            total_w = n * r * 2 + (n - 1) * gap
        cx0 = (self.width() - total_w) // 2 + r
        cy = self.height() // 2

        painter.setBrush(QBrush(self._color))
        painter.setPen(QPen(self._color.lighter(140), 1))
        for i in range(n):
            cx = cx0 + i * (r * 2 + gap)
            painter.drawEllipse(QPoint(cx, cy), r, r)
        painter.end()


class NewPlanWizard(QDialog):
    """Assistant étape par étape pour créer un nouveau plan de feu"""

    _STEPS = [
        dict(
            group="face",   label=tr("pdf3_084"),
            subtitle=tr("pdf3_085"),
            ftype="PAR LED", profile="RGBDS", prefix=tr("pdf3_088"),
            color="#ffaa33", default=4, max=20,
        ),
        dict(
            group="face",   label=tr("pdf3_091"),
            subtitle=tr("pdf3_092"),
            ftype="PAR LED", profile="RGBDS", prefix=tr("pdf3_095"),
            color="#4488ff", default=6, max=20,
        ),
        dict(
            group="face",   label=tr("pdf3_098"),
            subtitle=tr("pdf3_099"),
            ftype="PAR LED", profile="RGBDS", prefix=tr("pdf3_102"),
            color="#88aaff", default=2, max=10,
        ),
        dict(
            group="face",   label=tr("pdf3_105"),
            subtitle=tr("pdf3_106"),
            ftype="PAR LED", profile="RGBDS", prefix=tr("pdf3_109"),
            color="#44ee88", default=3, max=20,
        ),
        dict(
            group="face",   label=tr("pdf3_112"),
            subtitle=tr("pdf3_113"),
            ftype="Moving Head", profile="MOVING_8CH", prefix=tr("pdf3_116"),
            color="#ee44ff", default=0, max=10,
        ),
        dict(
            group="face",   label=tr("pdf3_119"),
            subtitle=tr("pdf3_120"),
            ftype="Machine a fumee", profile="2CH_FUMEE", prefix=tr("pdf3_123"),
            color="#aaaaaa", default=0, max=4,
        ),
        dict(
            group="face",   label=tr("pdf3_126"),
            subtitle=tr("pdf3_127"),
            ftype="Machine a brouillard", profile="2CH_BROUILLARD", prefix=tr("pdf3_130"),
            color="#c8d8e8", default=0, max=4,
        ),
        dict(
            group="face",   label=tr("pdf3_133"),
            subtitle=tr("pdf3_134"),
            ftype="Machine a etincelles", profile="1CH_ETINCELLE", prefix=tr("pdf3_137"),
            color="#ffcc33", default=0, max=8,
        ),
        dict(
            group="face",   label=tr("pdf3_140"),
            subtitle=tr("pdf3_141"),
            ftype="Lance-flamme", profile="1CH_FLAMME", prefix=tr("pdf3_144"),
            color="#ff5511", default=0, max=8,
        ),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("pdf_new_plan"))
        self.setModal(True)
        self.setMinimumSize(560, 500)
        self.setStyleSheet("""
            QDialog { background: #141414; color: white; }
        """)

        self._counts = [s['default'] for s in self._STEPS]
        self._step = 0
        self._step_custom_fixtures = [None] * len(self._STEPS)  # fixture choisie par l'user
        self.fixture_selector_cb = None  # injecté par main_window

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── En-tête ────────────────────────────────────────────────
        self._header = QWidget()
        self._header.setFixedHeight(72)
        self._header.setStyleSheet("background: #0d0d0d; border-bottom: 1px solid #2a2a2a;")
        hh = QHBoxLayout(self._header)
        hh.setContentsMargins(28, 0, 28, 0)

        self._title_lbl = QLabel()
        self._title_lbl.setFont(QFont("Segoe UI", 15, QFont.Bold))
        self._title_lbl.setStyleSheet("color: white;")
        hh.addWidget(self._title_lbl)
        hh.addStretch()

        self._dots_lbl = QLabel()
        self._dots_lbl.setStyleSheet("color: #555; font-size: 18px; letter-spacing: 6px;")
        hh.addWidget(self._dots_lbl)

        root.addWidget(self._header)

        # ── Pages ─────────────────────────────────────────────────
        self._stack = QStackedWidget()
        self._step_pages = []
        for i, step in enumerate(self._STEPS):
            page = self._build_step_page(i, step)
            self._stack.addWidget(page)
            self._step_pages.append(page)

        self._summary_page = self._build_summary_page()
        self._stack.addWidget(self._summary_page)

        root.addWidget(self._stack)

        # ── Pied de page ───────────────────────────────────────────
        footer = QWidget()
        footer.setFixedHeight(68)
        footer.setStyleSheet("background: #0d0d0d; border-top: 1px solid #2a2a2a;")
        fh = QHBoxLayout(footer)
        fh.setContentsMargins(28, 0, 28, 0)
        fh.setSpacing(10)

        cancel_btn = QPushButton(tr("pdf_cancel"))
        cancel_btn.setFixedHeight(38)
        cancel_btn.setStyleSheet(
            "background:#222; color:#888; border:1px solid #444; border-radius:4px; padding:0 16px;"
        )
        cancel_btn.clicked.connect(self.reject)
        fh.addWidget(cancel_btn)
        fh.addStretch()

        self._back_btn = QPushButton(tr("pdf_back"))
        self._back_btn.setFixedHeight(38)
        self._back_btn.setStyleSheet(
            "background:#2a2a2a; color:white; border:1px solid #444; border-radius:4px; padding:0 16px;"
        )
        self._back_btn.clicked.connect(self._go_prev)
        fh.addWidget(self._back_btn)

        self._next_btn = QPushButton(tr("pdf_next"))
        self._next_btn.setFixedHeight(38)
        self._next_btn.setStyleSheet(
            "background:#00d4ff; color:black; font-weight:bold; border:none; border-radius:4px; padding:0 20px;"
        )
        self._next_btn.clicked.connect(self._go_next)
        fh.addWidget(self._next_btn)

        root.addWidget(footer)
        self._refresh_ui()

    # ── Construction des pages ─────────────────────────────────────

    def _build_step_page(self, idx, step):
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(50, 36, 50, 24)
        vl.setSpacing(0)

        subtitle = QLabel(step['subtitle'])
        subtitle.setStyleSheet("color: #888; font-size: 13px;")
        subtitle.setAlignment(Qt.AlignCenter)
        vl.addWidget(subtitle)
        vl.addSpacing(28)

        # Sélecteur de fixture
        fx_row = QHBoxLayout()
        fx_row.setSpacing(8)
        fx_lbl = QLabel(tr("pdf_f_default", a0=step['ftype']))
        fx_lbl.setStyleSheet(
            "color:#555; font-size:11px; background:#1a1a1a;"
            " border:1px solid #2a2a2a; border-radius:4px; padding:4px 10px;"
        )
        btn_pick = QPushButton(tr("pdf_choose_fixture"))
        btn_pick.setFixedHeight(30)
        btn_pick.setStyleSheet(
            "QPushButton { background:#1e1e1e; color:#aaa; border:1px solid #333;"
            " border-radius:4px; padding:0 12px; font-size:11px; }"
            "QPushButton:hover { border-color:#00d4ff55; color:#fff; background:#1e2530; }"
        )
        btn_pick.clicked.connect(lambda checked=False, i=idx: self._pick_fixture(i))
        fx_row.addWidget(fx_lbl, 1)
        fx_row.addWidget(btn_pick)
        vl.addLayout(fx_row)
        vl.addSpacing(20)

        counter = _CounterWidget(value=self._counts[idx], max_val=step['max'])
        counter.valueChanged.connect(lambda v, i=idx: self._on_count(i, v))
        vl.addWidget(counter, 0, Qt.AlignCenter)
        vl.addSpacing(28)

        preview = _FixturePreviewBar(count=self._counts[idx], color=step['color'])
        vl.addWidget(preview)
        vl.addSpacing(10)

        info_lbl = QLabel()
        info_lbl.setStyleSheet("color: #555; font-size: 11px;")
        info_lbl.setAlignment(Qt.AlignCenter)
        vl.addWidget(info_lbl)
        vl.addStretch()

        page._counter = counter
        page._preview = preview
        page._info = info_lbl
        page._fx_lbl = fx_lbl
        page._idx = idx
        self._refresh_step_page(page)
        return page

    def _pick_fixture(self, idx):
        if not self.fixture_selector_cb:
            return
        result = self.fixture_selector_cb()
        if not result:
            return
        fx = result[0]  # (preset, qty, custom_name)
        self._step_custom_fixtures[idx] = fx
        page = self._step_pages[idx]
        name = fx.get('name', '?')
        mfr  = fx.get('manufacturer', '')
        n_ch = len(fx.get('profile', []))
        page._fx_lbl.setText(f"{mfr}  {name}  ·  {n_ch}ch")
        page._fx_lbl.setStyleSheet(
            "color:#00d4ff; font-size:11px; background:#0d1a20;"
            " border:1px solid #00d4ff44; border-radius:4px; padding:4px 10px;"
        )
        self._refresh_step_page(page)

    def _refresh_step_page(self, page):
        from artnet_dmx import DMX_PROFILES
        idx = page._idx
        step = self._STEPS[idx]
        count = self._counts[idx]
        custom_fx = self._step_custom_fixtures[idx]
        if custom_fx:
            ch_per = len(custom_fx.get('profile', []))
        else:
            ch_per = len(DMX_PROFILES.get(step['profile'], ['?'] * 5))
        page._preview.set_count(count)
        if count == 0:
            page._info.setText(tr("pdf_group_will_be_empty"))
        else:
            s = 's' if count > 1 else ''
            page._info.setText(
                tr("pdf_f_fixture_channels", count=count, s=s, ch_per=ch_per, a0=count * ch_per)
            )

    def _build_summary_page(self):
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(50, 28, 50, 24)
        vl.setSpacing(0)

        sub = QLabel(tr("pdf2_plan_ready"))
        sub.setStyleSheet("color: #888; font-size: 12px;")
        sub.setAlignment(Qt.AlignCenter)
        vl.addWidget(sub)
        vl.addSpacing(20)

        self._summary_inner = QWidget()
        vl.addWidget(self._summary_inner)
        vl.addStretch()
        return page

    def _refresh_summary(self):
        from artnet_dmx import DMX_PROFILES

        # Nettoyer l'ancien layout
        old = self._summary_inner.layout()
        if old:
            while old.count():
                item = old.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            import sip
            try:
                sip.delete(old)
            except Exception:
                pass

        grid = QGridLayout(self._summary_inner)
        grid.setSpacing(10)
        grid.setColumnStretch(2, 1)

        addr = 1
        total_fx = 0
        total_ch = 0
        row = 0

        for i, step in enumerate(self._STEPS):
            count = self._counts[i]
            profile = DMX_PROFILES.get(step['profile'], ['?'] * 5)
            ch = len(profile) * count

            # Ligne de séparateur légère entre groupes
            if row > 0:
                sep = QFrame()
                sep.setFrameShape(QFrame.HLine)
                sep.setStyleSheet("background: #222; margin: 0;")
                sep.setFixedHeight(1)
                grid.addWidget(sep, row, 0, 1, 4)
                row += 1

            # Indicateur couleur
            dot = QLabel("●")
            alpha = "ff" if count > 0 else "33"
            dot.setStyleSheet(f"color: {step['color']}; font-size: 18px;")
            dot.setAlignment(Qt.AlignCenter)
            dot.setFixedWidth(28)
            grid.addWidget(dot, row, 0)

            # Nom du groupe
            name = QLabel(step['label'])
            name.setStyleSheet(
                f"color: {'white' if count > 0 else '#444'}; font-size: 13px; font-weight: bold;"
            )
            grid.addWidget(name, row, 1)

            # Compte
            count_lbl = QLabel(f"{count} fixture{'s' if count != 1 else ''}" if count > 0 else "-")
            count_lbl.setStyleSheet("color: #888; font-size: 12px;")
            count_lbl.setAlignment(Qt.AlignCenter)
            grid.addWidget(count_lbl, row, 2)

            # Plage d'adresses
            if count > 0:
                addr_text = f"CH {addr} – {addr + ch - 1}"
                addr_lbl = QLabel(addr_text)
                addr_lbl.setStyleSheet("color: #00d4ff; font-size: 12px;")
                addr_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                grid.addWidget(addr_lbl, row, 3)
                addr += ch
                total_fx += count
                total_ch += ch

            row += 1

        # Total
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.HLine)
        sep2.setStyleSheet("background: #333;")
        sep2.setFixedHeight(1)
        grid.addWidget(sep2, row, 0, 1, 4)
        row += 1

        if total_fx == 0:
            warn = QLabel(tr("pdf2_no_fixture"))
            warn.setStyleSheet("color: #ff8800; font-size: 12px;")
            warn.setAlignment(Qt.AlignCenter)
            grid.addWidget(warn, row, 0, 1, 4)
        else:
            total_lbl = QLabel(
                tr("pdf_f_total", total_fx=total_fx, a0='s' if total_fx > 1 else '', total_ch=total_ch)
            )
            total_lbl.setStyleSheet("color: #666; font-size: 11px;")
            total_lbl.setAlignment(Qt.AlignCenter)
            grid.addWidget(total_lbl, row, 0, 1, 4)

    # ── Navigation ─────────────────────────────────────────────────

    def _on_count(self, idx, value):
        self._counts[idx] = value
        self._refresh_step_page(self._step_pages[idx])

    def _go_prev(self):
        if self._step > 0:
            self._step -= 1
            self._refresh_ui()

    def _go_next(self):
        n = len(self._STEPS)
        if self._step < n:
            self._step += 1
            if self._step == n:
                self._refresh_summary()
            self._refresh_ui()
        else:
            self.accept()

    def _refresh_ui(self):
        n = len(self._STEPS)
        is_summary = (self._step == n)

        # Dots progress
        dots = "".join("●" if i < self._step else "○" for i in range(n))
        self._dots_lbl.setText(dots)

        if is_summary:
            self._stack.setCurrentWidget(self._summary_page)
            self._title_lbl.setText(tr("pdf2_summary"))
            self._next_btn.setText(tr("pdf_configure"))
            self._next_btn.setStyleSheet(
                "background:#22cc55; color:white; font-weight:bold;"
                " border:none; border-radius:4px; padding:0 20px;"
            )
        else:
            self._stack.setCurrentIndex(self._step)
            self._title_lbl.setText(self._STEPS[self._step]['label'])
            self._next_btn.setText(tr("pdf_next"))
            self._next_btn.setStyleSheet(
                "background:#00d4ff; color:black; font-weight:bold;"
                " border:none; border-radius:4px; padding:0 20px;"
            )

        self._back_btn.setEnabled(self._step > 0)

    # ── Résultat ───────────────────────────────────────────────────

    def get_result(self):
        """Retourne la liste de dicts {name, group, fixture_type, start_address, profile}"""
        from artnet_dmx import DMX_PROFILES
        fixtures = []
        addr = 1
        for i, step in enumerate(self._STEPS):
            count = self._counts[i]
            custom_fx = self._step_custom_fixtures[i]
            if custom_fx:
                profile   = list(custom_fx.get('profile', ['R', 'G', 'B', 'Dim', 'Strobe']))
                ftype     = custom_fx.get('fixture_type', step['ftype'])
                prefix    = custom_fx.get('name', step['prefix'])
            else:
                profile = list(DMX_PROFILES.get(step['profile'], ['R', 'G', 'B', 'Dim', 'Strobe']))
                ftype   = step['ftype']
                prefix  = step['prefix']
            ch = len(profile)
            for j in range(count):
                name = f"{prefix} {j + 1}" if count > 1 else prefix
                fixtures.append({
                    'name': name,
                    'group': step['group'],
                    'fixture_type': ftype,
                    'start_address': addr,
                    'profile': profile,
                })
                addr += ch
        return fixtures


# ── _PatchCanvasProxy ────────────────────────────────────────────────────────
# Interface minimale requise par FixtureCanvas pour le dialog Patch DMX

class _PatchCanvasProxy:
    """Proxy léger permettant d'utiliser FixtureCanvas dans le dialog Patch DMX.
    Implémente l'interface attendue par FixtureCanvas (projectors, selected_lamps,
    _htp_overrides, _show_fixture_context_menu, _show_canvas_context_menu).
    """

    def __init__(self, projectors, main_window):
        self.projectors = projectors
        self.main_window = main_window
        self.selected_lamps = set()
        self.selected_lamps_ordered = []
        self._htp_overrides = None
        self._kill_display = None
        self.canvas_widget = None           # Référence au FixtureCanvas (pour calcul de position)
        # Callbacks injectés par le dialog
        self._add_cb               = None
        self._wizard_cb            = None
        self._align_row_cb         = None   # Aligner sur la même ligne (même Y)
        self._distribute_cb        = None   # Centrer + distribuer également
        self._select_fixture_cb    = None   # Basculer sur l'onglet Fixtures + sélectionner la carte
        self._refresh_cb           = None   # Rafraîchir l'onglet Fixtures après modif externe

    # ── Menus contextuels ───────────────────────────────────────────

    def _show_fixture_context_menu(self, global_pos, idx):
        if idx >= len(self.projectors):
            return
        proj = self.projectors[idx]
        menu = QMenu()
        menu.setStyleSheet(_MENU_STYLE)

        info = menu.addAction(f"{proj.name or proj.group}  ·  CH {proj.start_address}")
        info.setEnabled(False)
        menu.addSeparator()
        menu.addAction(tr("pdf_edit"), lambda: self._edit_fixture(idx))
        if getattr(proj, 'matrix_id', None) is not None:
            menu.addAction(tr("pdf_rotate_matrix"),
                           lambda: self._rotate_matrix(idx))
        elif getattr(proj, 'fixture_type', '') == 'Barre LED':
            # Barre simple : pivote son RY (body_rotation), donc la 3D aussi.
            # Seulement dans le plan du patch, et par 90° (choix utilisateur
            # 23/11/2026 : pas de 45°, rien dans le clic droit du plan principal).
            menu.addAction(tr("pdf_rotate_bar_90"), lambda: self._rotate_bars(idx, 90))
        if getattr(proj, 'fixture_type', '') == 'Moving Head':
            menu.addAction(tr("pdf_flip_lyre_to_hung" if not mount_is_hung(proj)
                              else "pdf_flip_lyre_to_floor"),
                           lambda: self._flip_lyres(idx))
        menu.addSeparator()

        grp_menu = menu.addMenu(tr("pdf_assign_group"))
        for _letter in ["A", "B", "C", "D", "E", "F", "G", "H"]:
            grp_menu.addAction(_letter).triggered.connect(
                lambda checked, l=_letter: self._assign_group_to_selected(l)
            )

        menu.addSeparator()
        n = len(self.selected_lamps)
        menu.addAction(tr("pdf3_146", n=n) if n > 1 else tr("mwy_191"),
                       self._delete_selected_fixtures)

        menu.exec(global_pos)

    def _flip_lyres(self, idx):
        """Retourne la lyre (accrochée ⇄ posée au sol), et toute la sélection
        si elle en fait partie. Même réglage que le RX du plan 3D (0 / 180) :
        le dessin 2D, la 3D et le repos (`core.rest_pantilt`) suivent.
        """
        g_cnt, sel = {}, []
        for i, p in enumerate(self.projectors):
            li = g_cnt.get(p.group, 0)
            if (p.group, li) in self.selected_lamps:
                sel.append(i)
            g_cnt[p.group] = li + 1
        cibles = sel if idx in sel else [idx]
        floor = mount_is_hung(self.projectors[idx])   # on bascule vers l'autre
        for i in cibles:
            p = self.projectors[i]
            if getattr(p, 'fixture_type', '') == 'Moving Head':
                p.rot3d_x = 180.0 if floor else 0.0
        if self.main_window and hasattr(self.main_window, 'save_dmx_patch_config'):
            self.main_window.save_dmx_patch_config()
        if self.canvas_widget:
            self.canvas_widget.update()
        if self._refresh_cb:
            self._refresh_cb()

    def _rotate_bars(self, idx, step):
        """Pivote une barre LED simple de `step` degrés (sens inverse des
        aiguilles d'une montre à l'écran), et toute la sélection si elle en
        fait partie. Même réglage que la colonne RY du plan 3D."""
        g_cnt, sel = {}, []
        for i, p in enumerate(self.projectors):
            li = g_cnt.get(p.group, 0)
            if (p.group, li) in self.selected_lamps:
                sel.append(i)
            g_cnt[p.group] = li + 1
        cibles = sel if idx in sel else [idx]
        rotate_simple_bars([self.projectors[i] for i in cibles], step)
        if self.main_window and hasattr(self.main_window, 'save_dmx_patch_config'):
            self.main_window.save_dmx_patch_config()
        if self.canvas_widget:
            self.canvas_widget.update()
        if self._refresh_cb:
            self._refresh_cb()

    def _rotate_matrix(self, idx):
        """Fait pivoter une matrice/barre de 90° autour de son centre (bloc)."""
        from pixel_fixture import layout_pixels
        mid = getattr(self.projectors[idx], 'matrix_id', None)
        if mid is None:
            return
        members = [p for p in self.projectors if getattr(p, 'matrix_id', None) == mid]
        pixels  = [p for p in members if p.matrix_role == 'pixel']
        if not pixels:
            return
        # Centre actuel du bloc (suit un éventuel déplacement précédent)
        cx = sum(p.canvas_x for p in pixels) / len(pixels)
        cy = sum(p.canvas_y for p in pixels) / len(pixels)
        old_rot = int(getattr(pixels[0], 'matrix_rot', 0)) % 4
        new_rot = (old_rot + 1) % 4

        # L'espacement doit venir de la TAILLE ACTUELLE du bloc, pas d'une
        # constante : une barre de 16 pixels espacés de 0.070 occupait 1.12 en
        # normalisé, soit plus que la hauteur du plan. On mesure le pas réel en
        # pixels écran et on le reporte sur l'axe d'arrivée, pour que pivoter
        # ne change que l'orientation - jamais la longueur apparente.
        W = H = 0
        _cw = getattr(self, 'canvas_widget', None) or getattr(self, 'canvas', None)
        if _cw is not None:
            W, H = _cw.width(), _cw.height()
        W = W or 1100
        H = H or 700

        R = max(1, int(getattr(pixels[0], 'matrix_rows', 1) or 1))
        C = max(1, int(getattr(pixels[0], 'matrix_cols', 1) or 1))
        # Dimensions de la grille telle qu'elle est actuellement à l'écran
        GX, GY = (C, R) if old_rot in (0, 2) else (R, C)

        xs = [p.canvas_x for p in pixels]
        ys = [p.canvas_y for p in pixels]
        pitch_x = ((max(xs) - min(xs)) * W) / max(GX - 1, 1)
        pitch_y = ((max(ys) - min(ys)) * H) / max(GY - 1, 1)
        # Une barre 1D n'a d'étendue que sur un axe : l'autre pas est nul
        pitch_x = pitch_x or pitch_y
        pitch_y = pitch_y or pitch_x

        # 90° : ce qui courait en X court désormais en Y, et inversement
        layout_pixels(pixels, cx, cy, pitch_y / W, pitch_x / H, new_rot)
        for p in members:
            p.matrix_rot = new_rot
        if self.main_window and hasattr(self.main_window, 'save_dmx_patch_config'):
            self.main_window.save_dmx_patch_config()
        if self.canvas_widget:
            self.canvas_widget.update()
        if self._refresh_cb:
            self._refresh_cb()

    def _show_canvas_context_menu(self, global_pos, local_pos=None):
        # Calculer la position normalisée pour le placement à l'emplacement du clic
        norm_x, norm_y = 0.5, 0.5
        if local_pos is not None and self.canvas_widget:
            # Passer par le canvas : lui seul connaît le zoom en cours. Sans ça,
            # zoomé, la fixture ajoutée atterrissait loin du clic.
            _n2p = getattr(self.canvas_widget, '_px_to_norm', None)
            if callable(_n2p):
                norm_x, norm_y = _n2p(local_pos.x(), local_pos.y())
            else:
                norm_x = local_pos.x() / max(1, self.canvas_widget.width())
                norm_y = local_pos.y() / max(1, self.canvas_widget.height())
            norm_x = max(0.0, min(1.0, norm_x))
            norm_y = max(0.0, min(1.0, norm_y))

        menu = QMenu()
        menu.setStyleSheet(_MENU_STYLE)

        if getattr(self.canvas_widget, '_zoom', 1.0) != 1.0:
            menu.addAction(tr("pdf_zoom_reset"), self.canvas_widget.reset_view)
            menu.addSeparator()

        if self._add_cb:
            menu.addAction(tr("pdf_add_fixture_m"),
                           lambda: self._add_cb(norm_x, norm_y))
        menu.addSeparator()

        def _sel_all():
            g_cnt = {}
            for p in self.projectors:
                g = p.group; li = g_cnt.get(g, 0); g_cnt[g] = li + 1
                self.selected_lamps.add((g, li))

        menu.addAction(tr("pdf_select_all_plain"), _sel_all)
        menu.addAction(tr("pdf_deselect_all_plain"), lambda: self.selected_lamps.clear())

        if self.selected_lamps:
            menu.addSeparator()
            grp_menu = menu.addMenu(tr("pdf_assign_group"))
            for _letter in ["A", "B", "C", "D", "E", "F", "G", "H"]:
                grp_menu.addAction(_letter).triggered.connect(
                    lambda checked, l=_letter: self._assign_group_to_selected(l)
                )
            n = len(self.selected_lamps)
            menu.addAction(tr("pdf3_146", n=n) if n > 1 else tr("mwy_191"),
                           self._delete_selected_fixtures)

        if self.selected_lamps and (self._align_row_cb or self._distribute_cb):
            menu.addSeparator()
            if self._align_row_cb:
                menu.addAction(tr("pdf_align_row"), self._align_row_cb)
            if self._distribute_cb:
                menu.addAction(tr("pdf_distribute"),      self._distribute_cb)

        menu.exec(global_pos)

    # ── Assigner groupe ──────────────────────────────────────────────

    def _assign_group_to_selected(self, letter):
        _MAP = {"A": "face", "B": "lat", "C": "contre",
                "D": "douche1", "E": "douche2", "F": "douche3",
                "G": "groupe_g", "H": "groupe_h"}
        new_group = _MAP.get(letter, letter)
        g_cnt = {}
        to_update = []
        for i, proj in enumerate(self.projectors):
            li = g_cnt.get(proj.group, 0)
            if (proj.group, li) in self.selected_lamps:
                to_update.append(i)
            g_cnt[proj.group] = li + 1
        # Barre/matrice : un appareil = un seul groupe. Un pixel sélectionné
        # seul (Ctrl+Maj+clic) entraîne toute sa barre, comme dans le Patch.
        _mids = {getattr(self.projectors[i], 'matrix_id', None) for i in to_update}
        _mids.discard(None)
        if _mids:
            to_update = sorted(set(to_update) | {
                i for i, p in enumerate(self.projectors)
                if getattr(p, 'matrix_id', None) in _mids})
        for i in to_update:
            self.projectors[i].group = new_group
        self.selected_lamps.clear()
        if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
            self.main_window._rebuild_dmx_patch()
        if self._refresh_cb:
            self._refresh_cb()

    # ── Modifier / Supprimer ────────────────────────────────────────

    def _edit_fixture(self, idx):
        # Si le dialog Patch DMX est ouvert, basculer sur l'onglet Fixtures + sélectionner la carte
        if self._select_fixture_cb:
            self._select_fixture_cb(idx)
            return
        # Fallback : dialog autonome (si appelé hors du dialog Patch DMX)
        proj = self.projectors[idx]
        dlg = EditFixtureDialog(proj, self.projectors)
        if dlg.exec() == QDialog.Accepted:
            data = dlg.get_fixture_data()
            if data:
                proj.name         = data['name']
                proj.fixture_type = data['fixture_type']
                proj.group        = data['group']
                proj.start_address = data['start_address']
                if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
                    self.main_window._rebuild_dmx_patch()

    def _delete_fixture(self, idx):
        proj = self.projectors[idx]
        reply = QMessageBox.question(
            None, tr("pdf_delete"),
            tr("pdf_f_delete_q2", a0=proj.name or proj.group),
            QMessageBox.Yes | QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.projectors.pop(idx)
            self.selected_lamps.clear()
            if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
                self.main_window._rebuild_dmx_patch()

    def _delete_selected_fixtures(self):
        if not self.selected_lamps:
            return
        n = len(self.selected_lamps)
        reply = QMessageBox.question(
            None, tr("pdf_delete"),
            tr("pdf_f_delete_sel", n=n, a0='s' if n > 1 else '', a1='s' if n > 1 else ''),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        to_remove = set()
        g_cnt = {}
        for i, proj in enumerate(self.projectors):
            li = g_cnt.get(proj.group, 0)
            if (proj.group, li) in self.selected_lamps:
                to_remove.add(i)
            g_cnt[proj.group] = li + 1
        for i in sorted(to_remove, reverse=True):
            self.projectors.pop(i)
        self.selected_lamps.clear()
        if self.main_window and hasattr(self.main_window, '_rebuild_dmx_patch'):
            self.main_window._rebuild_dmx_patch()
        if self._refresh_cb:
            self._refresh_cb()


# ── PlanDeFeuPreview ──────────────────────────────────────────────────────────

class PlanDeFeuPreview(QWidget):
    """Previsualisation du plan de feu sous la timeline"""

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.setFixedHeight(120)
        self.setStyleSheet("background: #0a0a0a; border-top: 2px solid #3a3a3a;")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)

        title = QLabel(tr("pdf_preview_title"))
        title.setStyleSheet("color: white; font-weight: bold; font-size: 14px;")
        layout.addWidget(title)

        grid = QGridLayout()
        grid.setSpacing(5)

        self.projector_widgets = {}

        face_label = QLabel(tr("pdf_front"))
        face_label.setStyleSheet("color: #888; font-size: 11px;")
        grid.addWidget(face_label, 0, 0)
        self.face_widget = QLabel("O")
        self.face_widget.setFixedSize(40, 40)
        self.face_widget.setAlignment(Qt.AlignCenter)
        self.face_widget.setStyleSheet("background: #1a1a1a; border-radius: 20px; font-size: 20px;")
        grid.addWidget(self.face_widget, 0, 1)

        for i in range(3):
            douche_label = QLabel(tr("pdf_f_douche", a0=i + 1))
            douche_label.setStyleSheet("color: #888; font-size: 11px;")
            grid.addWidget(douche_label, 0, 2 + i*2)
            widget = QLabel("O")
            widget.setFixedSize(40, 40)
            widget.setAlignment(Qt.AlignCenter)
            widget.setStyleSheet("background: #1a1a1a; border-radius: 20px; font-size: 20px;")
            grid.addWidget(widget, 0, 3 + i*2)
            self.projector_widgets[f'douche{i+1}'] = widget

        contres_label = QLabel(tr("pdf_back_light"))
        contres_label.setStyleSheet("color: #888; font-size: 11px;")
        grid.addWidget(contres_label, 0, 8)
        self.contres_widget = QLabel("O")
        self.contres_widget.setFixedSize(40, 40)
        self.contres_widget.setAlignment(Qt.AlignCenter)
        self.contres_widget.setStyleSheet("background: #1a1a1a; border-radius: 20px; font-size: 20px;")
        grid.addWidget(self.contres_widget, 0, 9)

        layout.addLayout(grid)

        self.update_timer = QTimer()
        self.update_timer.timeout.connect(self.update_preview)
        self.update_timer.start(50)

    def update_preview(self):
        if not self.main_window or not hasattr(self.main_window, 'projectors'):
            return

        for proj in self.main_window.projectors:
            widget = None

            if proj.group == "face":
                widget = self.face_widget
            elif proj.group == "contre":
                pass
            elif proj.group == "douche":
                widget = self.projector_widgets.get(f'douche{proj.index + 1}')

            if widget and proj.level > 0:
                color = proj.color
                widget.setStyleSheet(f"""
                    background: {color.name()};
                    border-radius: 20px;
                    font-size: 20px;
                """)
            elif widget:
                widget.setStyleSheet("""
                    background: #1a1a1a;
                    border-radius: 20px;
                    font-size: 20px;
                """)
