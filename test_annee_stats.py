"""Compteur de l'année : totaux justes, rien de perdu, vraie config jamais touchée."""
import json
import pathlib
import tempfile
import types
import unittest
from datetime import datetime, timedelta

from PySide6.QtGui import QColor

import annee_stats as a


def r(**k):
    base = dict(allume=True, sortie=True, couleurs={"rouge": 1}, effets=set(),
                morceau=None, position=0, live=False, projecteurs=4)
    base.update(k)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._avant, a.DOSSIER = a.DOSSIER, pathlib.Path(self._tmp.name)
        self.t, self.h, self.uid = 0.0, datetime(2027, 3, 6, 22, 0), "u1"
        self.c = self.compteur()

    def tearDown(self):
        a.DOSSIER = self._avant
        self._tmp.cleanup()

    def compteur(self):
        return a.Compteur(uid=lambda: self.uid, maintenant=lambda: self.h,
                          mono=lambda: self.t)

    def joue(self, s, c=None, **k):
        for i in range(s):
            self.t += 1
            self.h += timedelta(seconds=1)
            kk = dict(k)
            if "depuis" in kk:
                kk["position"] = kk.pop("depuis") + i * 1000
            (c or self.c).tick(r(**kk))


class CompteurTest(Base):
    def test_soiree_a_cheval_sur_minuit(self):
        self.joue(4 * 3600)
        self.c.ecrire()
        x = a.resume(2027, "u1")
        self.assertEqual(x["soirees"], 1)
        self.assertEqual(x["plus_longue"]["date"], "2027-03-06")
        self.assertAlmostEqual(x["lumiere_s"], 4 * 3600, delta=5)

    def test_reveillon_compte_pour_l_annee_qui_finit(self):
        self.h = datetime(2027, 12, 31, 23, 0)
        self.joue(3 * 3600)
        self.c.ecrire()
        self.assertEqual(a.resume(2027, "u1")["soirees"], 1)
        self.assertEqual(a.lire(2028, "u1"), {})

    def test_veille_du_pc_ne_compte_pas(self):
        self.joue(10)
        self.t += 7200
        self.h += timedelta(hours=2)
        self.joue(10)
        self.c.ecrire()
        s = a.lire(2027, "u1")["soirees"]["2027-03-06"]["lumiere_s"]
        self.assertLessEqual(s, 20)

    def test_preparation_sans_sortie_n_est_pas_une_soiree(self):
        self.joue(2 * 3600, sortie=False)
        self.c.ecrire()
        x = a.resume(2027, "u1")
        self.assertNotIn("soirees", x)
        self.assertIn("lumiere_s", x)

    def test_morceau_compte_apres_30_s_et_une_fois_par_ecoute(self):
        self.joue(20, morceau="zappé", depuis=0)
        self.joue(100, morceau="tube", depuis=0)
        self.joue(30)                                          # pause
        self.joue(50, morceau="tube", depuis=100000)           # reprise
        self.joue(60, morceau="tube", depuis=0)                # relance
        self.c.ecrire()
        self.assertEqual([(n, k) for n, k, _ in a.resume(2027, "u1")["morceaux"]],
                         [("tube", 2)])

    def test_effet_un_lancement_par_apparition(self):
        self.joue(10, effets={"Strobe"})
        self.joue(5)
        self.joue(10, effets={"Strobe", "Chase"})
        self.c.ecrire()
        self.assertEqual([(n, k) for n, k, _ in a.resume(2027, "u1")["effets"]],
                         [("Strobe", 2), ("Chase", 1)])

    def test_deux_mystrow_ouverts_s_additionnent(self):
        c2 = self.compteur()
        self.joue(100)
        self.joue(100, c=c2)
        self.c.ecrire()
        c2.ecrire()
        s = a.lire(2027, "u1")["soirees"]["2027-03-06"]["lumiere_s"]
        self.assertGreaterEqual(s, 195)

    def test_comptes_separes(self):
        self.joue(30)
        self.c.ecrire()
        self.uid = "u2"
        self.assertEqual(a.lire(2027, "u2"), {})
        self.assertNotIn("u1", a.chemin(2027, "u1").name)

    def test_ecrit_tout_seul_chaque_minute(self):
        self.joue(61)
        self.assertTrue(a.chemin(2027, "u1").exists())

    def test_fichier_abime_repart_de_la_copie(self):
        self.joue(100)
        self.c.ecrire()
        self.joue(100)
        self.c.ecrire()
        a.chemin(2027, "u1").write_text("{abîmé", encoding="utf-8")
        self.joue(10)
        self.c.ecrire()
        s = a.lire(2027, "u1")["soirees"]["2027-03-06"]["lumiere_s"]
        self.assertGreaterEqual(s, 105)

    def test_echec_d_ecriture_ne_perd_rien(self):
        vrai, a.ajouter = a.ajouter, lambda *x: False
        try:
            self.joue(100)
            self.c.ecrire()
        finally:
            a.ajouter = vrai
        self.c.ecrire()
        self.assertGreaterEqual(
            a.lire(2027, "u1")["soirees"]["2027-03-06"]["lumiere_s"], 95)

    def test_mystrow_light_garde_le_pic(self):
        self.joue(5, telephones=12, allume=False)
        self.joue(5, telephones=48)
        self.joue(5, telephones=3)
        self.c.ecrire()
        self.assertEqual(a.resume(2027, "u1")["light"], {"soirees": 1, "pic": 48})

    def test_annee_vide_aucun_ecran(self):
        self.assertEqual(a.resume(2027, "u1"), {})


class ReleveTest(unittest.TestCase):
    def fen(self, **k):
        p = types.SimpleNamespace(level=80, muted=False, color=QColor(0, 0, 200),
                                  fixture_type="PAR LED")
        f = types.SimpleNamespace(projectors=[p], blackout_active=False,
                                  _stacked_effects=[], active_effect="Chase",
                                  dmx=types.SimpleNamespace(connected=True))
        f.__dict__.update(k)
        return f

    def test_lumiere_et_blackout(self):
        x = a.releve(self.fen())
        self.assertTrue(x["allume"] and x["sortie"])
        self.assertEqual((x["couleurs"], x["effets"]), ({"bleu": 1}, {"Chase"}))
        self.assertFalse(a.releve(self.fen(blackout_active=True))["allume"])

    def test_machine_a_fumee_n_est_pas_de_la_lumiere(self):
        f = self.fen()
        f.projectors[0].fixture_type = "Machine a fumee"
        self.assertFalse(a.releve(f)["allume"])

    def test_couleurs(self):
        for rgb, nom in (((255, 0, 0), "rouge"), ((255, 0, 40), "rouge"),
                         ((0, 255, 0), "vert"), ((255, 255, 255), "blanc"),
                         ((255, 0, 200), "rose"), ((255, 230, 0), "jaune")):
            c = QColor(*rgb)
            self.assertEqual(a.nom_couleur(c.hue(), c.saturation()), nom, rgb)

    def test_jamais_envoye_au_compte(self):
        import cloud_sync
        self.assertFalse([p for p in cloud_sync.FILES.values() if "annee" in p.name])


if __name__ == "__main__":
    unittest.main()
