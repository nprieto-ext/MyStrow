"""
test_effet_case_vitesse_generale.py - Case « GÉN » de l'éditeur d'effets.

Demande utilisateur (10/12/2026) : changer la vitesse d'un mouvement au fader
FX SANS changer la cadence du changement de gobo. Chaque ligne d'effet porte une
case « suit la vitesse générale », cochée par défaut. Décochée, la ligne « vit
sa vie » : elle ignore fader FX, BPM et tap tempo, et tourne à sa seule VIT.

    python test_effet_case_vitesse_generale.py
"""

import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from core import (layer_follows_master, layer_time, FREE_CLOCK_MULT,
                  fx_fader_mult, FX_FADER_KNEE, channel_layer_outputs)
from test_effet_changement_vitesse import FauxWin, CFG

_app = QApplication.instance() or QApplication(sys.argv)


def _layer(**kw):
    d = dict(CFG["layers"][0])
    d.update(kw)
    return d


def _jouer(w, cfg, secondes=4.0):
    for i in range(1, int(secondes / 0.04) + 1):
        with mock.patch("time.monotonic", return_value=i * 0.04):
            w._update_effect_from_layers(cfg)


class TestRegle(unittest.TestCase):

    def test_cochee_par_defaut(self):
        self.assertTrue(layer_follows_master({}))
        self.assertTrue(layer_follows_master({"follow_master": None}))
        self.assertFalse(layer_follows_master({"follow_master": False}))

    def test_horloge_choisie(self):
        self.assertEqual(layer_time({}, 5.0, 2.0), 5.0)
        self.assertEqual(layer_time({"follow_master": False}, 5.0, 2.0), 2.0)
        # Appelant sans horloge libre : repli sur l'horloge générale.
        self.assertEqual(layer_time({"follow_master": False}, 5.0), 5.0)

    def test_decocher_ne_change_rien_au_fader_par_defaut(self):
        self.assertAlmostEqual(FREE_CLOCK_MULT, fx_fader_mult(FX_FADER_KNEE))


class TestMoteur(unittest.TestCase):

    def test_ligne_libre_insensible_au_fader(self):
        cfg = {"layers": [_layer(follow_master=False)]}
        lent, rapide = FauxWin(speed=20), FauxWin(speed=100)
        _jouer(lent, cfg); _jouer(rapide, cfg)
        self.assertAlmostEqual(lent._effect_clock_free, rapide._effect_clock_free)
        self.assertEqual(lent.projectors[0].level, rapide.projectors[0].level)

    def test_ligne_cochee_suit_le_fader(self):
        cfg = {"layers": [_layer()]}
        lent, rapide = FauxWin(speed=20), FauxWin(speed=100)
        _jouer(lent, cfg, 1.0); _jouer(rapide, cfg, 1.0)
        self.assertNotEqual(lent.projectors[0].level, rapide.projectors[0].level)

    def test_libre_au_fader_par_defaut_identique_a_cochee(self):
        a, b = FauxWin(speed=FX_FADER_KNEE), FauxWin(speed=FX_FADER_KNEE)
        _jouer(a, {"layers": [_layer()]}, 2.3)
        _jouer(b, {"layers": [_layer(follow_master=False)]}, 2.3)
        self.assertEqual(a.projectors[0].level, b.projectors[0].level)

    def test_couche_canal_respecte_la_case(self):
        class P:
            group = "face"; dmx_profile = ["Gobo"]; fixture_type = "Lyre"
        lay = {"attribute": "Canal", "channel_type": "Gobo", "forme": "Montée",
               "speed": 50, "follow_master": False}
        p = P()
        o1 = channel_layer_outputs([lay], [p], t=1.0, t_free=0.3)
        o2 = channel_layer_outputs([lay], [p], t=9.0, t_free=0.3)
        self.assertEqual(o1, o2)


class TestEditeur(unittest.TestCase):

    def test_sauvegarde(self):
        from effect_editor import EffectLayer
        l = EffectLayer()
        self.assertNotIn("follow_master", l.to_dict())   # JSON inchangé si cochée
        l.follow_master = False
        d = l.to_dict()
        self.assertIs(d["follow_master"], False)
        self.assertFalse(EffectLayer.from_dict(d).follow_master)
        self.assertTrue(EffectLayer.from_dict({}).follow_master)

    def test_clic_droit_sur_vit_bloque_la_vitesse(self):
        from effect_editor import EffectLayer, LayerRow, LAYER_COLS
        self.assertNotIn("gen", [c[0] for c in LAYER_COLS])   # plus de colonne
        l = EffectLayer()
        row = LayerRow(l)
        vit = row._cells["vit"]
        self.assertFalse(vit._locked)
        row._set_speed_locked(True)
        self.assertFalse(l.follow_master)
        self.assertTrue(vit._locked)
        row._set_speed_locked(False)
        self.assertTrue(l.follow_master)
        self.assertFalse(vit._locked)

    def test_cadenas_affiche_a_l_ouverture(self):
        from effect_editor import EffectLayer, LayerRow
        l = EffectLayer.from_dict({"follow_master": False, "forme": "Fixe"})
        self.assertTrue(LayerRow(l)._cells["vit"]._locked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
