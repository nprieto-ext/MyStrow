# -*- coding: utf-8 -*-
"""Forme d'onde et pré-analyse IA : mêmes résultats, sans figer l'interface.

28/12/2026, un club : 11,6 s de gel à l'ouverture du REC Lumière et 9 s au
passage d'une ligne en IA. Le minuteur ci-dessous joue le rôle de la lumière
(40 ms) : il doit continuer de battre pendant le calcul.
"""
import array, math, os, random, sys, tempfile, time, wave
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QTableWidget, QTableWidgetItem
app = QApplication.instance() or QApplication([])

import audio_calcul as ac
from audio_ai import AudioColorAI
from light_timeline import LightTrack
from sequencer import Sequencer, QMediaPlayer


def _wav(secondes, rate=44100, canaux=2, largeur=2):
    r = random.Random(3)
    motif = [int(9000 * math.sin(i * .05) * (1.8 if i % 22050 < 3000 else .5)
                 + r.randint(-3000, 3000)) for i in range(rate * canaux)]
    octets = (array.array('h', motif).tobytes() if largeur == 2
              else bytes((v >> 8) + 128 for v in motif))
    fd, chemin = tempfile.mkstemp(suffix=".wav"); os.close(fd)
    with wave.open(chemin, "wb") as w:
        w.setnchannels(canaux); w.setsampwidth(largeur); w.setframerate(rate)
        for _ in range(secondes):
            w.writeframes(octets)
    return chemin, octets * secondes


def _proches(a, b, tol=1e-9):
    assert len(a) == len(b), (len(a), len(b))
    assert all(abs(x - y) <= tol for x, y in zip(a, b))


def _reference_onde(frames, largeur, canaux, maxi):
    """L'ancien calcul, échantillon par échantillon."""
    a = array.array('h', frames) if largeur == 2 else [x - 128 for x in frames]
    a = ([abs(a[i] + a[i + 1]) // 2 for i in range(0, len(a), 2)] if canaux == 2
         else [abs(x) for x in a])
    pas = max(1, len(a) // maxi)
    o = [max(a[i:i + pas]) for i in range(0, len(a), pas)]
    return [x / max(o) for x in o]


def _reference_energie(frames, largeur, canaux, rate):
    a = array.array('h', frames) if largeur == 2 else [(x - 128) * 256 for x in frames]
    m = [(a[i] + a[i + 1]) / 2 for i in range(0, len(a), 2)] if canaux == 2 else list(a)
    if rate != 22050:
        pos, r = 0.0, []
        while int(pos) < len(m):
            r.append(m[int(pos)]); pos += rate / 22050
        m = r
    e = [math.sqrt(sum(s * s for s in m[i:i + 1102]) / len(m[i:i + 1102]))
         for i in range(0, len(m), 1102)]
    return [x / max(e) for x in e]


def _comparer():
    for rate, canaux, largeur in ((44100, 2, 2), (22050, 1, 2), (48000, 2, 2), (44100, 1, 1)):
        chemin, f = _wav(4, rate, canaux, largeur); os.remove(chemin)
        _proches(ac.forme_onde(f, largeur, canaux, 5000), _reference_onde(f, largeur, canaux, 5000))
        # 48 kHz : arrondi de position, un échantillon d'écart possible
        _proches(ac.energie(ac.mono_22050(f, largeur, canaux, rate), 1102),
                 _reference_energie(f, largeur, canaux, rate), 1e-9 if rate != 48000 else 1e-2)


def test_memes_resultats_qu_avant():
    _comparer()


def test_memes_resultats_sans_numpy():
    vrai, ac.np = ac.np, None
    try:
        _comparer()
    finally:
        ac.np = vrai


def test_silence_et_vide():
    for f in (b"", bytes(4000)):
        ac.forme_onde(f, 2, 2, 5000)
        ac.energie(ac.mono_22050(f, 2, 2, 44100), 1102)


class _Pouls:
    """Plus long trou entre deux battements d'un minuteur de 40 ms."""
    def __enter__(self):
        self.t = time.perf_counter(); self.pire = 0; self.n = 0
        self.m = QTimer(); self.m.setTimerType(Qt.PreciseTimer)
        self.m.timeout.connect(self._bat); self.m.start(40)
        return self

    def _bat(self):
        t = time.perf_counter(); self.pire = max(self.pire, t - self.t); self.t = t; self.n += 1

    def __exit__(self, *a):
        self._bat(); self.m.stop()


def _piste():
    p = LightTrack.__new__(LightTrack)      # sans fenêtre d'éditeur
    p.waveform_data = None
    return p


def test_forme_d_onde_ne_fige_pas():
    chemin, _ = _wav(420)
    try:
        for f in (LightTrack.generate_waveform, LightTrack._extract_waveform_ffmpeg):
            p = _piste(); t = time.perf_counter()
            with _Pouls() as pouls:
                onde = f(p, chemin, 5000)
            print(f"   {f.__name__} : {time.perf_counter() - t:.2f} s, pire trou {pouls.pire * 1000:.0f} ms")
            assert onde and p.waveform_data == onde and pouls.pire < 0.5
    finally:
        os.remove(chemin)


def test_annulation():
    chemin, _ = _wav(60)
    p = _piste()
    assert LightTrack.generate_waveform(p, chemin, 5000, cancel_check=lambda: True) is None
    assert p.waveform_data is None
    os.remove(chemin)


def test_erreur_relevee():
    def casse():
        raise wave.Error("x")
    try:
        ac.en_arriere_plan(casse)
    except wave.Error:
        return
    raise AssertionError("exception perdue")


class _Lecteur:
    etat = QMediaPlayer.PlayingState
    def playbackState(self): return self.etat


def _seq(chemin, en_cours):
    s = Sequencer.__new__(Sequencer)
    from PySide6.QtWidgets import QFrame
    super(Sequencer, s).__init__() if isinstance(s, QFrame) else None
    s.table = QTableWidget(3, 5)
    it = QTableWidgetItem("x"); it.setData(Qt.UserRole, chemin); s.table.setItem(1, 1, it)
    s.player_ui = type("P", (), {})()
    s.player_ui.audio_ai = AudioColorAI(); s.player_ui.player = _Lecteur()
    s.player_ui.audio_ai.load_analysis({"energy_map": [.5] * 100, "beats": [7]})
    s.ia_analysis = {}; s.current_row = en_cours; s._ia_loaded_row = en_cours
    s.get_dmx_mode = lambda r: "IA Lumiere"
    return s


def test_ia_ne_fige_pas_et_laisse_le_morceau_en_cours():
    chemin, _ = _wav(420)
    try:
        s = _seq(chemin, en_cours=0)
        with _Pouls() as pouls:
            t = time.perf_counter()
            s._analyze_ia_for_row(1, QColor("#00f"))
        print(f"   IA : {time.perf_counter() - t:.2f} s, pire trou {pouls.pire * 1000:.0f} ms")
        assert pouls.pire < 0.5
        assert len(s.ia_analysis[1]["energy_map"]) > 8000 and s.ia_analysis[1]["beats"]
        assert s.player_ui.audio_ai.beats == [7] and s._ia_loaded_row == 0
        # Rien ne joue : l'analyse est chargée tout de suite, comme avant.
        s.player_ui.player.etat = QMediaPlayer.StoppedState
        s._analyze_ia_for_row(1, QColor("#00f"))
        assert s.player_ui.audio_ai.beats == s.ia_analysis[1]["beats"] and s._ia_loaded_row == 1
    finally:
        os.remove(chemin)


if __name__ == "__main__":
    for nom, f in list(globals().items()):
        if nom.startswith("test_"):
            f(); print("OK", nom)
