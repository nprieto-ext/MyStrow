"""Story de fin d'année : seulement ce que le client a fait, une seule fois."""
import json
import pathlib
import string
import tempfile
import unittest
import unittest.mock
from datetime import date

from PySide6.QtWidgets import QApplication

import i18n
import story_mystrow as s

_app = QApplication.instance() or QApplication([])
USINE = ("#ffffff", "#ff0000", "#ff8800", "#ffdd00", "#00ff00", "#00dddd", "#0000ff", "#ff00ff")


def usine(row, n=6):
    return {"cues": [{"label": "Cue 1", "projectors": [
        {"group": "face", "base_color": USINE[row], "level": 100},
        *[{"group": "lat", "base_color": "#000000", "level": 0}] * n]}],
        "loop": True, "fade": 0.0}


def perso(couleur="#ff0000"):
    return {"cues": [{"projectors": [{"group": "face", "base_color": couleur,
                                      "level": 100, "pan": 1}]}]}


class StoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._avant, s.DOSSIER = s.DOSSIER, pathlib.Path(self._tmp.name)
        self._langue = i18n.get_language()

    def tearDown(self):
        s.DOSSIER = self._avant
        i18n._LANG_CACHE = self._langue          # jamais set_language : il écrit
        self._tmp.cleanup()

    def pose(self, nom, contenu):
        (s.DOSSIER / nom).write_text(json.dumps(contenu), encoding="utf-8")

    def complet(self):
        self.pose(".maestro_dmx_patch.json", {"fixtures": [
            {"fixture_type": "Moving Head", "manufacturer": "Générique", "universe": u,
             "start_address": 1 + 10 * i, "profile": ["Dim"] * 10}
            for u in (0, 2) for i in range(3)]})
        self.pose(".mystrow_custom_effects.json", [
            {"name": n, "type": "Strobe", "layers": [{"speed": 50}]} for n in "abc"])
        self.pose(".maestro_akai_config.json",
                  {"memories": [[perso(), perso("#00ff00")] + [None] * 6]})
        show = s.DOSSIER / "a.tui"
        show.write_text(json.dumps({"sequence": [
            {"type": "media", "sequence": {"duration": 180000, "clips": [
                {"track": "Face", "start": 0, "duration": 90000, "color": "#ff0000"}]}},
            {"type": "media", "sequence": {"clips": [], "duration": 5}}]}))
        self.pose(".maestro_recent.json", [str(show), str(s.DOSSIER / "disparu.tui")])
        return s.donnees({"cached_created_utc": 1775500000}, {"c"})

    def test_chiffres(self):
        d = self.complet()
        self.assertEqual(d["projecteurs"]["n"], 6)
        self.assertEqual(d["projecteurs"]["marque"], "")
        self.assertEqual((d["univers"]["n"], d["univers"]["canaux"]), (2, 60))
        self.assertEqual(d["effets"]["n"], 2)                 # « c » est d'usine
        self.assertEqual(d["effets"]["tops"], [{"type": "Strobe", "n": 2, "couls": []}])
        self.assertEqual(d["memoires"]["n"], 2)
        self.assertEqual((d["rec"]["n"], d["rec"]["blocs"], d["rec"]["minutes"]), (1, 1, 3))

    def test_compte_neuf_aucune_matiere(self):
        self.pose(".maestro_akai_config.json",
                  {"memories": [[usine(r) for r in range(8)] for _ in range(8)]})
        self.assertEqual(s.matiere(s.donnees({})), 0)

    def test_memoire_usine_modifiee_compte(self):
        self.assertTrue(s.memoire_usine(0, 1, usine(1)))
        m = usine(1)
        m["cues"][0]["projectors"][0]["level"] = 60
        self.assertFalse(s.memoire_usine(0, 1, m))
        self.assertFalse(s.memoire_usine(0, 1, perso()))

    def test_fichiers_abimes(self):
        for f in (".maestro_dmx_patch.json", ".mystrow_custom_effects.json",
                  ".maestro_akai_config.json", ".maestro_recent.json"):
            (s.DOSSIER / f).write_text("{oups", encoding="utf-8")
        self.assertEqual(s.donnees({"cached_created_utc": "x"}), {})

    def test_une_fois_par_compte(self):
        self.assertFalse(s.deja_vue("u1"))
        s.marquer_vue("u1")
        self.assertTrue(s.deja_vue("u1"))
        self.assertFalse(s.deja_vue("u2"))

    def test_saison(self):
        self.assertTrue(s.en_saison(date(2026, 12, 28)))
        self.assertFalse(s.en_saison(date(2027, 2, 1)))

    def test_se_ferme_quand_le_spectacle_demarre(self):
        f = s.Story(self.complet(), occupe=lambda: True)
        f.setAttribute(s.Qt.WA_DeleteOnClose, False)
        f.show()
        f._tick()
        self.assertFalse(f.isVisible())

    def test_tous_les_ecrans_dans_toutes_les_langues(self):
        d = self.complet()
        d["light"] = {"sessions": 3, "pic": 47}
        d["morceaux"] = {"n": 24}
        d["couleur"] = {"nom": "jaune", "parts": [["jaune", "#ffdd00", 61], ["bleu", "#0000ff", 39]]}
        for langue in i18n._LANGS:
            i18n._LANG_CACHE = langue
            for e in s.ecrans(d):
                img = s.QImage(s.L, s.H, s.QImage.Format_RGB32)
                p = s.QPainter(img)
                s.dessiner(p, d, e, 99.0)
                p.end()

    def test_le_titre_ne_passe_jamais_sous_le_dessin(self):
        img = s.QImage(s.L, s.H, s.QImage.Format_RGB32)
        for langue in i18n._LANGS:
            i18n._LANG_CACHE = langue
            for cle in ("projos", "univers", "effets", "memoires", "rec", "morceaux", "light"):
                p = s.QPainter(img)
                bas = s._tete(p, 1234, cle, 99.0)
                p.end()
                self.assertLess(bas, 700, (langue, cle))

    def test_couleur_de_l_annee(self):
        C = s.Counter
        # Chaque origine pèse autant : 5000 blocs verts ne battent pas deux sources rouges.
        d = s.couleur_annee([C({"#ff0000": 3, "#0000ff": 1, "#ffffff": 50}),
                             C({"#ff0000": 2}), C({"#00ff00": 5000})])
        self.assertEqual(d["nom"], "rouge")
        self.assertEqual([p[2] for p in d["parts"]], [58, 33, 8])
        self.assertEqual(s.couleur_annee([C({"#ffffff": 9, "#000000": 4}), C(), C()]), {})

    def test_morceaux_comptes_une_fois(self):
        show = s.DOSSIER / "b.tui"
        show.write_text(json.dumps([{"type": "media", "p": p} for p in
                                    ("a.mp3", "A.MP3", "b.wav", "c.mp4", "logo.png")]))
        self.pose(".maestro_recent.json", [str(show)])
        self.assertEqual(s.donnees({})["morceaux"]["n"], 3)

    @unittest.skipUnless(s.video_possible(), "Qt < 6.8")
    def test_video_fabriquee_puis_arretee_si_on_ferme(self):
        f = s.Story({"depuis": date(2026, 4, 6)})
        f.setAttribute(s.Qt.WA_DeleteOnClose, False)
        dest = s.DOSSIER / "sortie.mp4"
        ouverts = []
        with unittest.mock.patch.object(s.QDesktopServices, "openUrl", ouverts.append):
            f._video = (*s.lancer_video(f._d), str(dest))
            dossier = f._video[1]
            fin = s.time.monotonic() + 60
            while f._video and s.time.monotonic() < fin:
                s.time.sleep(.1)
                f._suivre_video()
        self.assertEqual(f._info, i18n.tr("story_video_ok"))
        self.assertGreater(dest.stat().st_size, 100_000)
        self.assertIn(b"ftyp", dest.read_bytes()[:16])
        self.assertEqual((len(ouverts), dossier.exists()), (1, False))
        proc, dossier = s.lancer_video(f._d)
        f._video = (proc, dossier, str(dest))
        f.show()
        f.close()
        self.assertIsNotNone(proc.poll())
        self.assertFalse(dossier.exists())

    def test_un_telephone_dessine_par_telephone(self):
        for n in range(1, 21):
            h, places = s._gradins(n)
            self.assertEqual(len(places), n)
            self.assertGreaterEqual(min(x for x, *_ in places) - h / 2, 20, n)
            self.assertGreater(min(y for _, y, *_ in places) - h / 2, 690, n)
            self.assertLess(max(y for _, y, *_ in places) + h / 2, 1415, n)

    def test_traductions_completes(self):
        champs = lambda t: {c for _, c, _, _ in string.Formatter().parse(t) if c}
        for k, v in i18n.TRANSLATIONS.items():
            if k.startswith("story_"):
                self.assertEqual(set(v), set(i18n._LANGS), k)
                self.assertEqual(len({frozenset(champs(t)) for t in v.values()}), 1, k)


if __name__ == "__main__":
    unittest.main()
