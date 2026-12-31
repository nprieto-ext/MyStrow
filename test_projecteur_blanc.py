"""Un projecteur qui n'a que du blanc (blinder) s'affiche en BLANC.

Client Maxime (28/12/2026) : un blinder posé sur une couleur s'affichait coloré
dans le Plan de feu et en 3D. Point unique : `core.white_display_color`.
"""
import os
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

_app = QApplication.instance() or QApplication([])

import main_window as mw
from artnet_dmx import ArtNetDMX
from core import WHITE_TINTS
from plan_de_feu import FixtureCanvas
from projector import Projector
from test_3d_barre_tilt_moteur import _to_data


def _mk(prof, couleur="#0000ff", niveau=100, tint='', kind="PAR LED"):
    p = Projector('face', "Blinder", kind)
    p.dmx_profile = list(prof)
    p.white_tint = tint
    p.set_color(QColor(couleur), niveau)
    return p


def _2d(p, htp=None):
    c = FixtureCanvas.__new__(FixtureCanvas)
    c.pdf = types.SimpleNamespace(_htp_overrides=htp)
    return FixtureCanvas._get_fill_color(c, p).getRgb()[:3]


def _3d(p):
    d = _to_data([p])[0]
    return d['r'], d['g'], d['b']


def test_toujours_blanc_en_2d_et_3d():
    for couleur in ["#ff0000", "#00ff00", "#0000ff", "#ffffff"]:
        for prof in [["W"], ["W", "Dim"], ["W", "W", "Strobe"], ["W", "W", "W", "W", "Dim"]]:
            p = _mk(prof, couleur)
            r, g, b = _2d(p)
            assert r == g == b > 0
            assert _3d(p) == (r, g, b)


def test_intensite_egale_a_la_sortie_dmx():
    for niveau in [100, 40]:
        for couleur in ["#ff0000", "#0000ff", "#ffffff"]:
            p = _mk(["W"], couleur, niveau)
            dmx = ArtNetDMX()
            dmx.set_projector_patch("face_0", [1], 0, profile=["W"])
            dmx.update_from_projectors([p])
            assert abs(_2d(p)[0] - dmx.dmx_data[0][0]) <= 1


def test_teinte_choisie():
    for tint in ["warm", "cold"]:
        p = _mk(["W", "Dim"], "#ffffff", tint=tint)
        assert _2d(p) == _3d(p) == WHITE_TINTS[tint]


def test_memoire_au_fader():
    p = _mk(["W"], "#000000", 0)
    assert len(set(_2d(p, {id(p): (100, QColor("#ff0000"))}))) == 1


def test_curseur_brut_blanc():
    p = _mk(["W"], "#ff0000")
    p.channel_extras = {"W": 128}
    assert _2d(p) == _3d(p) == (128, 128, 128)


def test_eteint_reste_eteint():
    p = _mk(["W"], "#ffffff", 0)
    assert _2d(p) == QColor("#1a1a1a").getRgb()[:3]
    assert _3d(p) == (0, 0, 0)


def test_les_autres_ne_changent_pas():
    """Dont le gradateur : sa gélatine peut être rouge."""
    for prof in [["R", "G", "B"], ["R", "G", "B", "W", "Dim"], ["C", "M", "Y", "Dim"], ["Dim"]]:
        p = _mk(prof, "#ff0000")
        assert _2d(p) == _3d(p) == (255, 0, 0)


def test_gradateur_blanc_seulement_si_choisi():
    p = _mk(["Dim"], "#ff0000", 50, "cold", kind="Gradateur")
    r, g, b = _2d(p)
    assert b > r and _3d(p) == (r, g, b)
    p.white_tint = ''
    assert _2d(p) == (255, 110, 50)            # ambre d'origine


def test_ambre_seul_reste_visible():
    p = _mk(["W", "Ambre"], "#000000")
    p.amber_boost = 255
    assert _2d(p) == (255, 153, 0)


def test_annuler_dans_le_patch_garde_la_teinte():
    p, q = _mk(["W"], tint="warm"), _mk(["W"])
    mw._apply_scene3d_meta(q, mw._scene3d_meta(p))
    assert q.white_tint == "warm"


if __name__ == "__main__":
    for _n, _f in list(globals().items()):
        if _n.startswith("test_"):
            _f(); print("OK", _n)
