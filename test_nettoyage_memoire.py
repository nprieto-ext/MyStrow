"""Le ramasse-miettes ne détruit plus d'objet natif vivant."""
import gc
import os
import subprocess
import sys
import unittest

ICI = os.path.dirname(os.path.abspath(__file__))
CODE = """
import sys, gc; sys.path.insert(0, {ici!r})
from PySide6.QtCore import QThread, QObject, QCoreApplication
app = QCoreApplication([])
gc.disable()
t = QThread(); t.setObjectName("fil"); t.start(); t.moi = t; del t
if {protege}:
    import nettoyage_memoire as nm
    n, noms = nm.nettoyer()
    assert noms == ["PySide6.QtCore.QThread « fil »"], noms
    assert nm._retenus[0].isRunning()
    assert nm.nettoyer()[1] == []            # pas recompté au passage suivant
    print("SURVIT", flush=True)
    nm._retenus[0].quit(); nm._retenus[0].wait()
else:
    gc.collect(); print("SURVIT", flush=True)
"""


def jouer(protege):
    return subprocess.run([sys.executable, "-c", CODE.format(ici=ICI, protege=protege)],
                          capture_output=True, timeout=40,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


class Nettoyage(unittest.TestCase):
    def test_sans_protection_ca_plante(self):
        r = jouer(False)
        self.assertNotIn(b"SURVIT", r.stdout)
        self.assertNotEqual(r.returncode, 0)

    def test_avec_protection_ca_tient(self):
        r = jouer(True)
        self.assertIn(b"SURVIT", r.stdout, r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_objets_python_bien_liberes(self):
        import weakref
        import nettoyage_memoire as nm

        class Noeud:
            pass
        n = Noeud()
        n.moi = n
        ref = weakref.ref(n)
        gc.disable()
        try:
            del n
            self.assertIsNotNone(ref())
            nm.nettoyer()
            self.assertEqual([o for o in gc.get_objects() if type(o) is Noeud], [])
            self.assertEqual(gc.garbage, [])
        finally:
            gc.enable()

    def test_jamais_en_plein_spectacle(self):
        import nettoyage_memoire as nm
        passages = []
        vrai, nm.nettoyer = nm.nettoyer, lambda: passages.append(1) or (0, [])
        try:
            n = nm.Nettoyeur.__new__(nm.Nettoyeur)
            gc.collect()
            gc.disable()
            garde = [[] for _ in range(nm._SEUIL + 500)]
            n._en_spectacle = lambda: True
            n.passer()
            self.assertEqual(passages, [])
            n._en_spectacle = lambda: False
            n.passer()
            self.assertEqual(passages, [1])
            del garde
        finally:
            nm.nettoyer = vrai
            gc.enable()


DESSIN = """
import sys, gc, time; sys.path.insert(0, {ici!r}); gc.disable()
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtGui import QImage, QPixmap, QPainter
app = QApplication([])
def tourne(s):
    fin = time.time() + s
    while time.time() < fin:
        try: app.processEvents()
        except ZeroDivisionError: sys.excepthook(*sys.exc_info())   # PySide 6.10
        time.sleep(.002)
def oublie():
    for n in ("last_exc", "last_value", "last_traceback", "last_type"):
        if hasattr(sys, n): delattr(sys, n)
cas = {cas!r}
if cas.startswith("image"):
    class H: pass
    h = H(); h.moi = h; h.i = QImage(50, 50, QImage.Format_RGB32); h.p = QPainter(h.i); del h
    if cas == "image_protegee":
        import nettoyage_memoire as nm
        assert nm.nettoyer()[1] == ["dessin abandonné"]
    gc.collect()
elif cas.startswith("erreur"):
    if cas == "erreur_protegee":
        import crash_report; crash_report._installer_hooks()
    class V(QWidget):
        def paintEvent(self, e):
            pm = QPixmap(self.size()); p = QPainter(pm); 1 / 0
    v = V(); v.resize(90, 60); v.show(); tourne(.2); v.hide()
    oublie(); gc.collect()
elif cas == "onde_sans_duree":
    import light_timeline as lt
    t = lt.LightTrack("Dimmers", 0, None); t.waveform_data = [.5] * 300
    t.resize(600, 60); t.show(); tourne(.3); t.hide()
    oublie(); gc.collect()
print("SURVIT", flush=True)
import os; os._exit(0)
"""


class Dessins(unittest.TestCase):
    """« Aborted » pendant « Garbage-collecting » : la trace des 3 plantages."""

    def _jouer(self, cas):
        return subprocess.run([sys.executable, "-X", "faulthandler", "-c",
                               DESSIN.format(ici=os.environ.get("APP_TESTEE", ICI), cas=cas)],
                              capture_output=True, timeout=50,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8",
                                   "QT_FORCE_STDERR_LOGGING": "1",
                                   "QT_QPA_PLATFORM": "offscreen"})

    def _tient(self, cas):
        r = self._jouer(cas)
        self.assertIn(b"SURVIT", r.stdout, r.stderr.decode("utf-8", "replace")[-1500:])

    def test_trace_du_client(self):
        r = self._jouer("image_nue")
        self.assertNotIn(b"SURVIT", r.stdout)
        self.assertIn(b"Aborted", r.stderr)
        self.assertIn(b"Garbage-collecting", r.stderr)

    def test_image_protegee(self):
        self._tient("image_protegee")

    def test_erreur_en_plein_dessin_tue(self):
        self.assertNotIn(b"SURVIT", self._jouer("erreur_nue").stdout)

    def test_erreur_en_plein_dessin_protegee(self):
        self._tient("erreur_protegee")

    def test_onde_media_sans_duree(self):
        self._tient("onde_sans_duree")


class PortsMidi(unittest.TestCase):
    def test_ferme_avant_d_oublier(self):
        import midi_handler as mh
        ordre = []

        class Port:
            def close_port(self):
                ordre.append("fermé")
                raise RuntimeError("débranché")
        h = mh.MIDIHandler.__new__(mh.MIDIHandler)
        h.midi_in, h.midi_out = Port(), Port()
        try:
            h._abandonner_ports()
        except RuntimeError:            # QObject non initialisé : sans objet ici
            pass
        self.assertEqual(ordre, ["fermé", "fermé"])
        self.assertIsNone(h.midi_in)


if __name__ == "__main__":
    unittest.main()
