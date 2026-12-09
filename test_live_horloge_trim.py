"""L'horloge du rendu LIVE ne doit jamais reculer (client, 06/12/2026).

`_trim_if_needed` retire 450 s à `_elapsed_ms` après ~16 min de Live (puis
toutes les ~8 min). Le rendu de main_window pose des échéances absolues
(flash / strobe jusqu'à t, changement de motif à t) : lues sur `_elapsed_ms`,
elles restaient 7 min 30 dans le futur - blanc ou strobe tenu, lumières
figées jusqu'au passage Ambiance IA -> Musique IA. Le rendu lit `show_ms`.
"""
import pathlib
import re
import unittest

from PySide6.QtCore import QCoreApplication

import live_audio

_app = QCoreApplication.instance() or QCoreApplication([])


class HorlogeShowTest(unittest.TestCase):
    def test_show_ms_ne_recule_jamais_au_trim(self):
        eng = live_audio.LiveAudioEngine()
        eng._running = True
        precedent = eng.show_ms
        trims = 0
        for _ in range(36000):          # 30 min de chunks de 50 ms
            avant = eng._elapsed_ms
            eng._process_chunk(0.2)
            if eng._elapsed_ms < avant:
                trims += 1
            self.assertGreaterEqual(eng.show_ms, precedent)
            precedent = eng.show_ms
        self.assertGreaterEqual(trims, 2, "le trim doit avoir eu lieu")
        self.assertEqual(eng.show_ms, 36000 * 50)
        # L'index interne reste borné (c'est le but du trim)
        self.assertLess(eng._elapsed_ms, 20000 * 50)

    def test_start_remet_l_horloge_a_zero(self):
        eng = live_audio.LiveAudioEngine()
        eng._trimmed_ms = 450000
        eng._open_stream = lambda: None
        eng.start('aucune', live_audio.QColor('white'), 50, 50)
        eng.stop()
        self.assertEqual(eng.show_ms, 0)

    def test_rendu_lit_show_ms(self):
        src = pathlib.Path(__file__).with_name('main_window.py').read_text(encoding='utf-8')
        self.assertNotRegex(src, r"live_engine\._elapsed_ms")
        self.assertGreaterEqual(len(re.findall(r"live_engine\.show_ms", src)), 5)


if __name__ == '__main__':
    unittest.main()
