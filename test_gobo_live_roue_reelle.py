"""Gobos du LIVE : une tuile = un gobo de la VRAIE roue (07/12/2026).

Avant, la grille montrait les seize motifs symboliques mais envoyait le X-ième
gobo de la roue, ou X × 16 quand la roue était plus courte (valeur qui peut
tomber dans une plage de rotation / shake).
"""
import os
import unittest
from types import SimpleNamespace as NS

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core import (live_gobo_reference, live_gobo_tiles, live_gobo_dmx,
                  gobo_slot_dmx, GOBO_SLOT_COUNT, GOBO_ICON_UNKNOWN, GOBO_SLOT_ICONS)


def _lyre(slots, t="Moving Head"):
    return NS(fixture_type=t, gobo_wheel_slots=[dict(s) for s in slots])


ROUE_A = [{"name": "Open", "dmx": 0}, {"name": "Gobo 1", "dmx": 10, "shape": 4},
          {"name": "Gobo 2", "dmx": 20, "shape": 10}, {"name": "Gobo 3", "dmx": 30}]
ROUE_B = [{"name": "Open", "dmx": 0}, {"name": "Breakup", "dmx": 8, "shape": 10},
          {"name": "Star", "dmx": 16, "shape": 4}]


class TestReference(unittest.TestCase):
    def test_modele_majoritaire(self):
        rig = [_lyre(ROUE_B), _lyre(ROUE_A), _lyre(ROUE_A), NS(fixture_type="PAR LED")]
        self.assertEqual([s["dmx"] for s in live_gobo_reference(rig)], [0, 10, 20, 30])

    def test_sans_roue(self):
        self.assertIsNone(live_gobo_reference([_lyre([]), NS(fixture_type="PAR LED")]))
        self.assertEqual(len(live_gobo_tiles(None)), GOBO_SLOT_COUNT)

    def test_tuiles_suivent_la_roue(self):
        tiles = live_gobo_tiles(ROUE_A)
        self.assertEqual([n for _, n in tiles], ["Open", "Gobo 1", "Gobo 2", "Gobo 3"])
        self.assertEqual(tiles[1][0], GOBO_SLOT_ICONS[4])       # forme renseignée
        self.assertEqual(tiles[3][0], GOBO_ICON_UNKNOWN)        # forme inconnue


class TestResolution(unittest.TestCase):
    def test_meme_modele_meme_position(self):
        a = _lyre(ROUE_A)
        self.assertEqual(live_gobo_dmx(a, 2, ROUE_A), 20)

    def test_autre_modele_meme_forme(self):
        b = _lyre(ROUE_B)
        self.assertEqual(live_gobo_dmx(b, 1, ROUE_A), 16)   # étoile -> Star
        self.assertEqual(live_gobo_dmx(b, 2, ROUE_A), 8)    # breakup -> Breakup

    def test_meme_nom_sinon_position(self):
        b = _lyre(ROUE_B)
        self.assertEqual(live_gobo_dmx(b, 0, ROUE_A), 0)    # « Open » par le nom

    def test_roue_plus_courte_jamais_hors_roue(self):
        b = _lyre(ROUE_B)
        # « Gobo 3 » : ni forme ni nom chez B, position 3 absente -> dernier gobo
        self.assertEqual(live_gobo_dmx(b, 3, ROUE_A), 16)
        self.assertIn(live_gobo_dmx(b, 15, ROUE_A), {s["dmx"] for s in ROUE_B})

    def test_lyre_sans_roue_dmx_symbolique_de_la_forme(self):
        nue = _lyre([])
        self.assertEqual(live_gobo_dmx(nue, 1, ROUE_A), gobo_slot_dmx(4))
        self.assertEqual(live_gobo_dmx(nue, 5, None), gobo_slot_dmx(5))


class TestPanneauLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_grille_et_pool(self):
        from sequencer import LiveModePanel
        lp = LiveModePanel()
        lp._gobo_pool = {0, 2, 9}
        lp._current_gobo = 9
        lp._update_gobo_tiles([_lyre(ROUE_A)])
        visibles = [t for t in lp._gobo_tiles if not t.isHidden()]
        self.assertEqual(len(visibles), 4)
        self.assertEqual(lp._gobo_tiles[1]._title_full, "Gobo 1")
        self.assertEqual(lp.gobo_pool, [0, 2])       # 9 masqué : ne joue pas
        self.assertLess(lp.current_gobo, 4)
        self.assertEqual(lp._gobo_pool, {0, 2, 9})   # réglage conservé
        lp._update_gobo_tiles([])                     # plus de roue : 16 motifs
        self.assertEqual(sum(not t.isHidden() for t in lp._gobo_tiles), GOBO_SLOT_COUNT)


if __name__ == "__main__":
    unittest.main()
