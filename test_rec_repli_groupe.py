"""
test_rec_repli_groupe.py - Repli d'un groupe dans le REC Lumiere.

Un groupe de 130 boules met 130 lignes « un projecteur seul » sous sa piste.
La fleche de l'en-tete du groupe replie SON paquet, et seulement le sien ;
au-dela de 12 projecteurs, le groupe part replie tant que l'utilisateur n'a
rien regle. Purement visuel : les pistes existent toujours.

    python test_rec_repli_groupe.py
"""

import os
import sys
import types
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QRect

from light_timeline import LightTrack
import timeline_editor as te

_app = QApplication.instance() or QApplication(sys.argv)


class FauxWin:
    GROUP_DISPLAY = {"contre": "C", "groupe_g": "G"}
    projectors = []
    rec_view_folded_groups = None

    def get_track_to_indices(self):
        return {}


def _editeur(n_g=130, n_c=6, saved=None):
    ed = types.SimpleNamespace()
    ed.main_window = FauxWin()
    ed.main_window.rec_view_folded_groups = saved
    ed._view_proj_open = True
    ed.track_map, ed.tracks, ed._projector_tracks = {}, [], []
    for g, n in (("G", n_g), ("C", n_c)):
        t = LightTrack(g, 60000, ed, "#4488ff")
        t.foldable, t._n_proj = True, n
        ed.tracks.append(t); ed.track_map[g] = t
        for k in range(n):
            p = LightTrack(f"@{g}{k + 1}", 60000, ed, "#66ddaa")
            p.is_projector_track = True
            ed.tracks.append(p); ed.track_map[p.name] = p; ed._projector_tracks.append(p)
    ed._save_view_prefs = lambda: None
    for nom in ("_sync_track_visibility", "_folded_groups_set", "toggle_group_fold"):
        setattr(ed, nom, types.MethodType(getattr(te.LightTimelineEditor, nom), ed))
    ed._projector_key_group = te.LightTimelineEditor._projector_key_group
    ed._FOLD_AUTO_MIN = te.LightTimelineEditor._FOLD_AUTO_MIN
    return ed


def _visible(ed, t):
    t.setVisible(True)
    ed._sync_track_visibility(t)
    return not t.isHidden()


class ReplieGroupe(unittest.TestCase):

    def test_cle_vers_groupe(self):
        f = te.LightTimelineEditor._projector_key_group
        self.assertEqual(f("@G12"), "G")
        self.assertEqual(f("@Lyres3"), "Lyres")
        self.assertEqual(f("Effet"), "")

    def test_gros_groupe_replie_par_defaut(self):
        ed = _editeur()
        self.assertFalse(_visible(ed, ed.track_map["@G1"]))
        self.assertTrue(_visible(ed, ed.track_map["@C1"]))
        self.assertTrue(ed.track_map["G"].folded)

    def test_fleche_ne_replie_que_son_groupe(self):
        ed = _editeur()
        ed._folded_groups_set()
        ed.toggle_group_fold("C")
        self.assertFalse(_visible(ed, ed.track_map["@C3"]))
        ed.toggle_group_fold("G")
        self.assertTrue(_visible(ed, ed.track_map["@G7"]))
        self.assertFalse(_visible(ed, ed.track_map["@C3"]))
        self.assertEqual(ed.main_window.rec_view_folded_groups, ["C"])

    def test_reglage_sauve_prime(self):
        ed = _editeur(saved=[])
        self.assertTrue(_visible(ed, ed.track_map["@G1"]))

    def test_fleche_dans_l_en_tete(self):
        ed = _editeur()
        t = ed.track_map["G"]
        t.resize(800, 40)
        r = t._header_rects(0)
        self.assertIn("fold", r)
        self.assertEqual(t.header_hit(r["fold"].center().x(), r["fold"].center().y()), "fold")
        self.assertNotIn("fold", ed.track_map["@G1"]._header_rects(0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
