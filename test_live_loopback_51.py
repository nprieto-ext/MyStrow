"""Musical IA sur une sortie 5.1 : ouverture au nombre de canaux natif.

    python test_live_loopback_51.py
"""
import types

import numpy as np

import live_audio as la

la._pyaudio_w = types.SimpleNamespace(paFloat32=1)


class PA:
    """WASAPI partage : refuse tout nombre de canaux different du format."""
    def __init__(self, accepte):
        self.accepte, self.essais = accepte, []

    def open(self, channels, **kw):
        self.essais.append(channels)
        if channels not in self.accepte:
            raise OSError(-9998, "Invalid number of channels")
        return "flux"


for natif, accepte, attendu in ((2, {2}, 2), (6, {6}, 6), (8, {8}, 8), (6, {2}, 2), (1, {1}, 1)):
    pa = PA(accepte)
    assert la._open_loopback(pa, 0, {"maxInputChannels": natif}, 48000, 2400) == ("flux", attendu)
    assert pa.essais[0] == natif
try:
    la._open_loopback(PA(set()), 0, {"maxInputChannels": 6}, 48000, 2400)
    raise SystemExit("l'echec total doit remonter")
except OSError:
    pass

# Lecture d'un flux 6 canaux : gauche/droite seuls, avec et sans numpy
trame = np.zeros((2400, 6), dtype=np.float32)
trame[:, 0] = trame[:, 1] = 0.2
for has_np in (True, False):
    recu = []

    class Flux:
        def read(self, n, exception_on_overflow=False):
            return trame.tobytes()

    s = la._PyAudioLoopbackStream(None, Flux(), lambda v: (recu.append(v), s.stop()),
                                  lambda m: None, 2400, 6, has_np)
    s._running = True
    s._reader()
    assert abs(recu[0] - 0.6) < 1e-3, (has_np, recu)
print("test_live_loopback_51 : OK")
