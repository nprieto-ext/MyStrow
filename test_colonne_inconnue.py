"""Une colonne d'un type inconnu ne doit jamais bloquer le changement de page.

27/12/2026 : page 1 contenant SUPER, ouverte par la 3.2.29 qui ne la connaît
pas → KeyError 'mem_col', grille à moitié vide, pages 20 → 1 et 2 → 1 mortes.

    python test_colonne_inconnue.py
"""
import os, sys, tempfile, unittest
from unittest import mock
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["USERPROFILE"] = os.environ["HOME"] = tempfile.mkdtemp()
from PySide6.QtWidgets import QApplication, QGridLayout, QWidget
app = QApplication.instance() or QApplication(sys.argv)
import main_window as mw

M = mw.MainWindow


class Faux(mock.MagicMock):
    """Fenêtre factice : seules les méthodes testées sont les vraies."""


def fenetre(slot):
    w = Faux()
    w._bank_pages = [mw._default_page_slots(i) for i in range(mw._N_BANK_PAGES)]
    w._bank_pages[0][7] = slot
    w._bank_page_idx, w._custom_bank_slots = 1, w._bank_pages[1]
    w._mem_flash = w._pad_bump_cols = None
    w.pads, w.projectors, w.active_memory_pads, w.active_pads = {}, [], {}, {}
    w._hote = QWidget(); w._pads_grid = QGridLayout(w._hote)
    w._group_pad_colors = lambda projs: ([mw.QColor("#ffffff")] * 8, [None] * 8)
    w._fader_label_widgets = []
    def rebuild():
        w._fader_map = w._custom_bank_slots
        M._rebuild_akai_pads(w)
    w._rebuild_akai_pads = rebuild
    w._bank_memory_slots = lambda: M._bank_memory_slots(w)
    w._bank_pos_slots = lambda: M._bank_pos_slots(w)
    w._apply_active_bank_layout = lambda: M._apply_active_bank_layout(w)
    w._set_bank_page = lambda i: M._set_bank_page(w, i)
    return w


class Pages(unittest.TestCase):
    CAS = ({"type": "hologramme", "label": "HOLO"}, {"type": "memory", "label": "MEM ?"})

    def test_tour_complet_dans_les_deux_sens(self):
        for slot in self.CAS:
            w = fenetre(dict(slot))
            for pas in (M._prev_bank_page, M._next_bank_page):
                vues = []
                for _ in range(mw._N_BANK_PAGES):
                    pas(w); vues.append(w._bank_page_idx)
                    self.assertEqual(len(w.pads), 64)
                self.assertEqual(sorted(vues), list(range(mw._N_BANK_PAGES)))
            self.assertEqual(w._bank_pages[0][7], slot)      # rien de perdu

    def test_appui_sur_la_colonne_inconnue(self):
        for slot in self.CAS:
            w = fenetre(dict(slot)); w._set_bank_page(0)
            w._on_memory_pad_pressed.reset_mock()
            M.on_midi_pad(w, 0, 7)
            w._on_memory_pad_pressed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
