"""Fenetre manette : reglages actifs en direct, gardes par la croix, annulables.

    python test_gamepad_fenetre.py
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

import gamepad_link as gl

app = QApplication.instance() or QApplication(sys.argv)
gl.GamepadClient.start = lambda self: None
gl.GamepadClient.stop = lambda self: None


class Lyre:
    fixture_type = "Moving Head"
    group = "contre"
    pan = tilt = 32768
    pan_min = tilt_min = 0
    pan_max = tilt_max = 65535


class Fenetre(QWidget):
    def __init__(self):
        super().__init__()
        self.projectors = [Lyre()]
        self.sauvegardes = 0

    def _save_akai_config_auto(self):
        self.sauvegardes += 1


def ouvrir():
    w = Fenetre()
    link = gl.GamepadLink(w)
    d = gl.GamepadDialog(w, link)
    d.show()
    d._cible.setCurrentIndex(d._cible.findData(gl.CIBLE_TOUTES))
    return w, link, d


def pousser(link):
    for _ in range(5):
        link._dernier_t = time.monotonic() - 0.02      # 50 Hz, comme le client
        link._do_axes(1.0, 0.0, 0.0, 0.0)


# Sans « Activer » : rien ne bouge
w, link, d = ouvrir()
pousser(link)
assert w.projectors[0].pan == 32768

# « Activer » agit fenetre ouverte
d._actif.setChecked(True)
pousser(link)
assert w.projectors[0].pan != 32768, "la lyre doit suivre fenetre ouverte"

# La croix garde et enregistre
d.close()
assert link.enabled and link.cible == gl.CIBLE_TOUTES
assert w.sauvegardes == 1 and not link.suspendu and not d.isVisible()

# Annuler revient en arriere, sans enregistrer
w, link, d = ouvrir()
d._actif.setChecked(True)
d.reject()
assert not link.enabled and link.cible == gl.CIBLE_SELECTION
assert w.sauvegardes == 0 and not link.suspendu

# Enregistrer : une seule sauvegarde
w, link, d = ouvrir()
d._actif.setChecked(True)
d._enregistrer()
assert link.enabled and w.sauvegardes == 1

# Tient sur un petit ecran (1366x768 a 100 %, 1080p a 150 %)
w, link, d = ouvrir()
assert d.minimumSizeHint().height() <= 600, d.minimumSizeHint()
d.reject()
print("test_gamepad_fenetre : OK")
