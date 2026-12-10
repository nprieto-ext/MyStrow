"""
test_effet_categorie_perso.py - Catégories personnalisées des effets perso.

Demande client (vidéo WhatsApp 10/12/2026) : tous ses effets tombaient dans
« Mes Effets » ; il modifiait les effets d'usine pour avoir ses cercles et ses
strobes rangés. Il peut maintenant choisir la catégorie d'un effet perso depuis
l'en-tête de l'éditeur, ou en créer une.

    python test_effet_categorie_perso.py
"""

import os
import sys
import tempfile
import types
import pathlib
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QMenu

import effect_editor as ee

_app = QApplication.instance() or QApplication(sys.argv)

CUSTOM = [
    {"name": "Mon strobe", "emoji": "★", "category": "Mes Effets", "type": "Custom",
     "layers": [{"attribute": "Strobe", "forme": "Flash", "speed": 100}]},
    {"name": "Cercle large", "emoji": "★", "category": "Cercles", "type": "Custom",
     "layers": [{"attribute": "Pan/Tilt", "forme": "Sinus", "speed": 40}]},
]


class TestRegles(unittest.TestCase):

    def test_categories_perso(self):
        self.assertEqual(ee.custom_categories(CUSTOM), ["Mes Effets", "Cercles"])
        self.assertEqual(ee.custom_categories([{"name": "x"}]), ["Mes Effets"])

    def test_menus_ajoutent_les_categories_perso(self):
        base = ["Strobe / Flash", "Mes Effets"]
        self.assertEqual(ee.effect_menu_categories(base, CUSTOM),
                         ["Strobe / Flash", "Mes Effets", "Cercles"])


class TestEditeur(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        f = pathlib.Path(self.tmp.name) / "custom.json"
        import json
        f.write_text(json.dumps(CUSTOM), encoding="utf-8")
        self.p = mock.patch.object(ee, "_CUSTOM_EFFECTS_FILE", f)
        self.p.start()
        mw = types.SimpleNamespace(projectors=[], effect_speed=80, position_presets=[])
        self.dlg = ee.EffectEditorDialog([], mw)
        self.f = f

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def _titres(self):
        out = []
        for i in range(self.dlg._list_vl.count()):
            w = self.dlg._list_vl.itemAt(i).widget()
            if isinstance(w, QLabel):
                out.append(w.text())
        return out

    def test_section_cercles_dans_la_bibliotheque(self):
        self.assertIn("CERCLES", self._titres())

    def test_entete_cliquable_seulement_sur_effet_perso(self):
        perso = next(e for e in self.dlg._custom_effects if e["name"] == "Cercle large")
        self.dlg._apply_preset(perso)
        self.assertTrue(self.dlg._simple_panel._eff_cat.isEnabled())
        usine = ee.BUILTIN_EFFECTS[0]
        self.dlg._apply_preset(usine)
        self.assertFalse(self.dlg._simple_panel._eff_cat.isEnabled())

    def test_creer_une_categorie(self):
        perso = next(e for e in self.dlg._custom_effects if e["name"] == "Mon strobe")
        self.dlg._apply_preset(perso)

        class FauxMenu(QMenu):
            def exec(self, *_a, **_k):
                return self.actions()[-1]      # « + Nouvelle catégorie… »
        with mock.patch.object(ee, "QMenu", FauxMenu), \
             mock.patch.object(ee, "_ask_name", return_value=("Strobes", True)):
            self.dlg._choose_custom_category(perso)
        self.assertEqual(perso["category"], "Strobes")
        self.assertIn("Strobes", self.f.read_text(encoding="utf-8"))   # sauvegardé
        self.assertIn("STROBES", self._titres())
        self.assertTrue(self.dlg._simple_panel._eff_cat.text().startswith("STROBES"))

    def test_ranger_dans_une_categorie_d_usine(self):
        perso = next(e for e in self.dlg._custom_effects if e["name"] == "Mon strobe")
        self.dlg._apply_preset(perso)

        class FauxMenu(QMenu):
            def exec(self, *_a, **_k):
                return next(a for a in self.actions() if a.text().strip() == "Permut")
        with mock.patch.object(ee, "QMenu", FauxMenu):
            self.dlg._choose_custom_category(perso)
        self.assertEqual(perso["category"], "Permut")
        # Pas de section perso « PERMUT » en double : il est dans celle d'usine.
        self.assertEqual(self._titres().count("PERMUT"), 1)
        self.assertNotIn("Permut", ee.custom_categories(self.dlg._custom_effects))
        # Et il reste cliquable (effet perso).
        self.assertTrue(self.dlg._simple_panel._eff_cat.isEnabled())

    def test_dupliquer_garde_la_categorie(self):
        perso = next(e for e in self.dlg._custom_effects if e["name"] == "Cercle large")
        self.dlg._duplicate_custom_effect(perso)
        copies = [e for e in self.dlg._custom_effects
                  if e["name"] != "Cercle large" and e.get("category") == "Cercles"]
        self.assertEqual(len(copies), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
