"""Rapports de plantage : de VRAIS processus plantent, la session suivante récolte."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

ICI = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [ICI, os.path.join(ICI, "functions")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

DEBUT = """
import sys, os, faulthandler, threading, time, ctypes
sys.path.insert(0, {ici!r})
import crash_report as cr
cr.recolter()
p = os.path.join(cr.dossier(), "faulthandler.log")
log = open(p, "a", encoding="utf-8", buffering=1)
faulthandler.enable(file=log)
cr.demarrer(log, p); cr.definir_version("9.9.9"); cr.pret()
"""
CAS = {
    "natif": "def boum(): faulthandler._sigsegv()\nboum()",
    "abort": "def boum(): os.abort()\nboum()",
    # Mort que faulthandler ne voit pas (comme l'arrêt volontaire de Chromium)
    "muet": "os._exit(3)",
    "gel": "faulthandler.dump_traceback_later(0.3, file=log)\ndef bloque(): time.sleep(1)\nbloque()\nos._exit(1)",
    "fatal": "cr.noter_fatal('Traceback\\nImportError: x'); sys.exit(1)",
    "propre": "pass",
    "maj": "cr.fin_normale(); os._exit(0)",
    "erreur": "def f(): raise KeyError('mem_col')\n"
              "for i in range(500):\n    t = threading.Thread(target=f); t.start(); t.join()",
}


class Plantages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.racine = tempfile.mkdtemp()
        with ThreadPoolExecutor(4) as ex:
            cls.res = dict(zip(CAS, ex.map(cls._jouer, CAS)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.racine, ignore_errors=True)

    @classmethod
    def _lancer(cls, d, code):
        env = {**os.environ, "MYSTROW_CRASH_TEST": d, "PYTHONIOENCODING": "utf-8"}
        return subprocess.run([sys.executable, "-c", DEBUT.format(ici=ICI) + code], env=env,
                              capture_output=True, timeout=40)

    @classmethod
    def _jouer(cls, nom):
        d = os.path.join(cls.racine, nom)
        os.makedirs(d)
        cls._lancer(d, CAS[nom])
        cls._lancer(d, "pass")           # le lancement suivant
        rd = os.path.join(d, "rapports")
        out = []
        for n in sorted(os.listdir(rd)) if os.path.isdir(rd) else []:
            with open(os.path.join(rd, n), encoding="utf-8") as f:
                out.append(json.load(f))
        restes = [n for n in os.listdir(d) if n.startswith("session_")]
        return out, restes

    def _un(self, nom, genre):
        rapports, restes = self.res[nom]
        self.assertEqual(restes, [])
        self.assertEqual([r["genre"] for r in rapports], [genre], nom)
        self.assertEqual(rapports[0]["version"], "9.9.9")
        return rapports[0]

    def test_natif(self):
        self.assertIn("boum", self._un("natif", "natif")["trace"])
        self.assertIn("boum", self._un("abort", "natif")["trace"])

    def test_muet(self):
        self._un("muet", "arret")

    def test_gel(self):
        self.assertIn("bloque", self._un("gel", "gel")["trace"])

    def test_fatal(self):
        self.assertIn("ImportError", self._un("fatal", "fatal")["trace"])

    def test_fermetures_normales(self):
        self.assertEqual(self.res["propre"], ([], []))
        self.assertEqual(self.res["maj"], ([], []))

    @unittest.skipUnless(sys.platform == "win32", "exe Windows sans console")
    def test_dernier_mot_de_qt(self):
        """Comme l'exe : aucune console. Un QThread détruit en marche."""
        d = os.path.join(self.racine, "qt")
        os.makedirs(d)
        code = DEBUT.format(ici=ICI).replace("cr.recolter()\n", "cr.recolter(); cr.ouvrir_journal()\n") + (
            "from PySide6.QtCore import QThread, QCoreApplication\nimport gc\n"
            "a = QCoreApplication([]); print('avant')\n"
            "t = QThread(); t.start(); t.moi = t; del t; gc.collect()")
        subprocess.run([os.path.join(os.path.dirname(sys.executable), "pythonw.exe"), "-c", code],
                       env={**os.environ, "MYSTROW_CRASH_TEST": d}, timeout=40)
        self._lancer(d, "pass")
        rd = os.path.join(d, "rapports")
        with open(os.path.join(rd, os.listdir(rd)[0]), encoding="utf-8") as f:
            r = json.load(f)
        self.assertEqual(r["genre"], "natif")
        self.assertIn("avant", r["journal"])
        self.assertIn("QThread: Destroyed", r["journal"])   # Windows coupe parfois la fin
        self.assertEqual([n for n in os.listdir(d) if n.startswith("natif_")], [])

    def test_erreur_repetee(self):
        r = self._un("erreur", "erreur")
        self.assertIn("(x500)", r["trace"])
        with open(os.path.join(self.racine, "erreur", "faulthandler.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertEqual(log.count("KeyError"), 3)      # le disque n'est pas inondé

    def test_session_vivante_epargnee(self):
        d = os.path.join(self.racine, "deux")
        os.makedirs(d)
        env = {**os.environ, "MYSTROW_CRASH_TEST": d}
        p = subprocess.Popen([sys.executable, "-c", DEBUT.format(ici=ICI)
                              + "print('ok', flush=True); time.sleep(30)"],
                             env=env, stdout=subprocess.PIPE)
        try:
            p.stdout.readline()
            self._lancer(d, "pass")
            self.assertTrue(os.path.exists(os.path.join(d, f"session_{p.pid}.json")))
            self.assertFalse(os.path.isdir(os.path.join(d, "rapports")))
        finally:
            p.kill()
            p.wait()
            p.stdout.close()


class Logique(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.environ["MYSTROW_CRASH_TEST"] = self.d

    def tearDown(self):
        del os.environ["MYSTROW_CRASH_TEST"]
        shutil.rmtree(self.d, ignore_errors=True)

    def test_nettoyage(self):
        import crash_report as cr
        t = cr.nettoyer("Lecture de C:\\Users\\Jean Paul\\Ma Musique\\mon titre.mp3 ok\n"
                        "compte jean.p@example.com jeton eyJhbGciOiJSUzI1NiJ9.abc.def\n"
                        "File \"C:\\Users\\Jean Paul\\app\\main.py\", line 3\n/Users/lea/x.txt 'gala 2026.tui'")
        for secret in ("Jean", "titre", "example", "eyJ", "lea", "gala"):
            self.assertNotIn(secret, t)
        self.assertIn("Lecture de <fichier>.mp3 ok", t)
        self.assertIn("main.py", t)

    def test_nettoyage_rapide(self):
        import crash_report as cr
        t0 = time.process_time()
        for motif in ("x", "/a", "a.", "'b", "C:\\x "):
            cr.nettoyer(motif * (22000 // len(motif)))
        self.assertLess(time.process_time() - t0, 3)

    def test_signature_stable(self):
        import crash_report as cr
        t = ('Windows fatal exception: access violation\n\nCurrent thread 0x{} (most recent call first):\n'
             '  File "a.py", line {} in f\n  File "main.py", line 9 in main\n\nThread 0x1 (most recent call first):\n')
        self.assertEqual(cr.signature("natif", t.format("01", 5)), cr.signature("natif", t.format("ff", 88)))
        self.assertNotEqual(cr.signature("natif", t.format("01", 5)),
                            cr.signature("natif", t.format("01", 5).replace("in f", "in g")))

    def test_nettoyage_memoire_meme_bug(self):
        """Log réel du 28/12/2026 : 3 plantages identiques, à 2 endroits du code."""
        import crash_report as cr
        t = ("Fatal Python error: Aborted\n\nCurrent thread 0x1 (most recent call first):\n"
             "  Garbage-collecting\n  File \"{}\", line 1 in f\n\nExtension modules: x\n")
        self.assertEqual(cr.signature("natif", t.format("main_window.py")),
                         cr.signature("natif", t.format("cloud_sync.py")))

    def test_gel_repris_puis_tue(self):
        import crash_report as cr
        self.assertEqual(cr.analyser_log("Timeout (0:00:05)!\npile\n[Gel] reprise\n")[0], "arret")

    def test_evenement_windows(self):
        import crash_report as cr
        xml = ("<Event x><Data Name='AppName'>MyStrow.exe</Data><Data Name='ModuleName'>Qt6WebEngineCore.dll</Data>"
               "<Data Name='ExceptionCode'>80000003</Data><Data Name='FaultingOffset'>0000012f</Data>"
               "<Data Name='ProcessId'>0x10ec</Data></Event>")
        self.assertEqual(cr.lire_evenements(xml, 0x10ec), "Qt6WebEngineCore.dll code 80000003 +0x12f")
        self.assertEqual(cr.lire_evenements(xml, 1), "")

    def test_refus_efface(self):
        import crash_report as cr
        cr._ranger(cr._rapport("natif", {"pid": 1}, "x", "", 1))
        self.assertEqual(len(cr.rapports()), 1)
        cr.definir_accord(False)
        self.assertEqual(cr.rapports(), [])
        cr._ranger(cr._rapport("natif", {"pid": 1}, "x", "", 1))
        self.assertEqual(cr.rapports(), [])

    def test_serveur(self):
        import crash_rapport as srv
        import crash_report as cr
        r = cr._rapport("natif", {"pid": 1, "version": "1"}, "x y " * 12500, "", 1)
        self.assertEqual(len(srv.nettoyer({**r, "intrus": 1})["trace"]), 16000)
        self.assertNotIn("intrus", srv.nettoyer({**r, "intrus": 1}))
        for mauvais in ([], {}, {**r, "genre": "z"}, {**r, "sig": "../x"}):
            self.assertIsNone(srv.nettoyer(mauvais))


class Bilan(unittest.TestCase):
    R = {"sig": "a" * 10, "genre": "natif", "ts": 1, "trace": "Fatal <script>", "email": "client-a",
         "version": "1", "duree": 600, "phase": "pret"}

    def test_mail(self):
        import crash_rapport as srv
        sujet, html = srv.bilan([
            {**self.R, "sig": "b" * 10, "genre": "erreur", "fois": 900}, self.R,
            {**self.R, "email": "client-b", "ts": 2, "fois": 3}], "15/12/2026")
        self.assertIn("4 plantage(s), 1 bug(s), 2 client(s)", sujet)
        self.assertNotIn("<script>", html)
        self.assertLess(html.index("1. Plantage"), html.index("2. Erreur sans plantage"))

    def test_mail_vide(self):
        import crash_rapport as srv
        self.assertIn("aucun plantage", srv.bilan([], "x")[0])

    def test_vrai_log_alpazur_dans_le_mail(self):
        import crash_rapport as srv
        import crash_report as cr
        t = "Fatal Python error: Aborted\n\nCurrent thread 0x1 (most recent call first):\n  Garbage-collecting\n"
        r = srv.nettoyer(cr._rapport("natif", {"pid": 1, "version": "3.2.29"}, t, "QThread: Destroyed", 5))
        html = srv.bilan([{**r, "email": "x"}], "x")[1]
        self.assertIn("Garbage-collecting", html)
        self.assertIn("QThread: Destroyed", html)


class Interface(unittest.TestCase):
    """Question → oui → envoi (faux serveur) → rapport effacé ; non → rien ne part."""

    def _parcours(self, oui, code=200):
        from PySide6.QtWidgets import QApplication, QWidget
        import crash_report as cr
        import crash_ui
        import firebase_client as fc
        import license_manager as lm
        app = QApplication.instance() or QApplication([])
        d = tempfile.mkdtemp()
        os.environ["MYSTROW_CRASH_TEST"] = d
        envoyes = []
        vrais = fc.send_crash_report, lm._get_fresh_token
        fc.send_crash_report = lambda p, t: envoyes.append(p) or code
        lm._get_fresh_token = lambda: "jeton"

        def attendre(cond):
            fin = time.monotonic() + 12
            while not cond() and time.monotonic() < fin:
                app.processEvents()
                time.sleep(0.01)
            self.assertTrue(cond())
        try:
            cr._ranger(cr._rapport("natif", {"pid": 1, "phase": "pret"}, "Fatal Python error: x", "", time.time()))
            w = QWidget()
            app._crash_travail = None
            s = crash_ui.Suivi(w)
            s.verifier()
            attendre(lambda: s._box is not None)
            self.assertEqual(envoyes, [])            # rien ne part sans accord
            (s._box._oui if oui else s._box._non).click()
            if oui:
                attendre(lambda: envoyes and not s._travail.isRunning())
            else:
                fin = time.monotonic() + 1
                while time.monotonic() < fin:
                    app.processEvents()
            s._travail.wait(5000)
            reste = len(cr.rapports())
            s._coeur.stop()
            return envoyes, reste
        finally:
            fc.send_crash_report, lm._get_fresh_token = vrais
            del os.environ["MYSTROW_CRASH_TEST"]
            shutil.rmtree(d, ignore_errors=True)

    def test_oui(self):
        e, reste = self._parcours(True)
        self.assertEqual((len(e), reste), (1, 0))

    def test_non(self):
        self.assertEqual(self._parcours(False), ([], 0))

    def test_hors_ligne_garde(self):
        e, reste = self._parcours(True, code=0)
        self.assertEqual(reste, 1)


if __name__ == "__main__":
    unittest.main()
