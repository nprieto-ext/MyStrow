"""Import de patch MVR (+ fixtures GDTF embarquées) - cf. mvr_import.py.

Les fichiers sont fabriqués ici selon la spécification MVR / GDTF 1.x :
lyre 16 bits (Pan/Tilt fins), PAR RGBW, barre pixel décrite par une cellule
répétée (`GeometryReference`), groupe imbriqué avec décalage, adresse absolue
et adresse « univers.adresse », GDTF absent du MVR.
"""
import io
import os
import tempfile
import unittest
import zipfile

import mvr_import
import patch_import


def _gdtf(manufacturer, name, modes, geometry_refs=""):
    xml_modes = ""
    for mname, chans in modes:
        rows = ""
        for offset, attr, geo in chans:
            rows += (f'<DMXChannel DMXBreak="1" Offset="{offset}" Geometry="{geo}">'
                     f'<LogicalChannel Attribute="{attr}">'
                     f'<ChannelFunction Name="{attr}" Attribute="{attr}"/>'
                     f'</LogicalChannel></DMXChannel>')
        xml_modes += (f'<DMXMode Name="{mname}" Geometry="Base">'
                      f'<DMXChannels>{rows}</DMXChannels></DMXMode>')
    desc = (f'<?xml version="1.0" encoding="UTF-8"?><GDTF DataVersion="1.2">'
            f'<FixtureType Name="{name}" LongName="{name}" Manufacturer="{manufacturer}">'
            f'<Geometries><Geometry Name="Base">{geometry_refs}</Geometry></Geometries>'
            f'<DMXModes>{xml_modes}</DMXModes></FixtureType></GDTF>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("description.xml", desc)
    return buf.getvalue()


SPOT = _gdtf("Robe", "Spot Test", [
    ("Std 16bit", [("1,2", "Pan", "Yoke"), ("3,4", "Tilt", "Head"),
                   ("5", "Color1", "Head"), ("6", "Gobo1", "Head"),
                   ("7", "Shutter1", "Head"), ("8,9", "Dimmer", "Head"),
                   ("", "ColorRGB_Red", "Head"),      # canal virtuel : pas de DMX
                   ("11", "Control1", "Head")]),      # trou au canal 10
    ("Basic", [("1", "Pan", "Yoke"), ("2", "Tilt", "Head"), ("3", "Dimmer", "Head")]),
])
PAR = _gdtf("Generic", "PAR RGBW", [
    ("4ch", [("1", "ColorAdd_R", "B"), ("2", "ColorAdd_G", "B"),
             ("3", "ColorAdd_B", "B"), ("4", "ColorAdd_W", "B")]),
])
# Barre 4 cellules RGB : la cellule est décrite une fois, répétée par référence.
BAR = _gdtf("Generic", "Pixel Bar", [
    ("12ch", [("1", "ColorAdd_R", "Cell"), ("2", "ColorAdd_G", "Cell"),
              ("3", "ColorAdd_B", "Cell")]),
], geometry_refs="".join(
    f'<GeometryReference Name="C{i}" Geometry="Cell"><Break DMXBreak="1" DMXOffset="{1 + 3 * i}"/>'
    f'</GeometryReference>' for i in range(4)))


def _fixture(name, spec, mode, address, x=0, y=0, z=0, fid=""):
    return (f'<Fixture name="{name}" uuid="{name}">'
            f'<Matrix>{{1,0,0}}{{0,1,0}}{{0,0,1}}{{{x},{y},{z}}}</Matrix>'
            f'<GDTFSpec>{spec}</GDTFSpec><GDTFMode>{mode}</GDTFMode>'
            f'<FixtureID>{fid}</FixtureID>'
            f'<Addresses><Address break="0">{address}</Address></Addresses></Fixture>')


def _mvr(path, fixtures_xml, gdtfs):
    scene = ('<?xml version="1.0" encoding="UTF-8"?>'
             '<GeneralSceneDescription verMajor="1" verMinor="6"><Scene><Layers>'
             f'<Layer name="Contres"><ChildList>{fixtures_xml}</ChildList></Layer>'
             '</Layers></Scene></GeneralSceneDescription>')
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("GeneralSceneDescription.xml", scene)
        for name, data in gdtfs.items():
            zf.writestr(name, data)


class MvrTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _path(self, name):
        return os.path.join(self.dir, name)

    def test_gdtf_lyre_16_bits(self):
        g = mvr_import.parse_gdtf(SPOT)
        self.assertEqual(g["manufacturer"], "Robe")
        prof = g["modes"]["Std 16bit"]["profile"]
        self.assertEqual(prof, ["Pan", "PanFine", "Tilt", "TiltFine", "ColorWheel",
                                "Gobo1", "Shutter", "Dim", "Unused", "Unused", "Unused"])
        self.assertEqual(g["modes"]["Basic"]["profile"], ["Pan", "Tilt", "Dim"])

    def test_gdtf_barre_pixel_par_references(self):
        prof = mvr_import.parse_gdtf(BAR)["modes"]["12ch"]["profile"]
        self.assertEqual(prof, ["R", "G", "B"] * 4)

    def test_mvr_complet(self):
        p = self._path("show.mvr")
        group = ('<GroupObject name="Pont"><Matrix>{1,0,0}{0,1,0}{0,0,1}{2000,3000,6000}</Matrix>'
                 '<ChildList>' + _fixture("Spot 2", "Robe@Spot_Test.gdtf", "Std 16bit", "1.21", x=1000)
                 + '</ChildList></GroupObject>')
        _mvr(p, _fixture("Spot 1", "Robe@Spot_Test.gdtf", "Std 16bit", 1, x=-4000, y=3000, z=6000)
             + _fixture("PAR face 1", "Generic@PAR_RGBW.gdtf", "4ch", 513, y=-2000, z=4000)
             + _fixture("Barre", "Generic@Pixel_Bar.gdtf", "12ch", 41)
             + _fixture("Inconnu", "Acme@Absent.gdtf", "8ch", 100)
             + group,
             {"Robe@Spot_Test.gdtf": SPOT, "Generic@PAR_RGBW.gdtf": PAR,
              "Generic@Pixel_Bar.gdtf": BAR})
        entries, warnings = mvr_import.parse_mvr(p)
        by = {e["name"]: e for e in entries}
        self.assertEqual(set(by), {"Spot 1", "Spot 2", "PAR face 1", "Barre", "Inconnu"})
        # Adresses : absolue 513 = U2 canal 1 ; « 1.21 » = U1 canal 21
        self.assertEqual((by["PAR face 1"]["universe"], by["PAR face 1"]["address"]), (1, 1))
        self.assertEqual((by["Spot 2"]["universe"], by["Spot 2"]["address"]), (0, 21))
        self.assertEqual(by["Spot 1"]["profile"][:4], ["Pan", "PanFine", "Tilt", "TiltFine"])
        self.assertEqual(by["Spot 1"]["manufacturer"], "Robe")
        self.assertEqual(by["Barre"]["channels"], 12)
        # GDTF absent : pas de profil, signalé, retrouvé (ou deviné) par la bibliothèque
        self.assertNotIn("profile", by["Inconnu"])
        self.assertTrue(any("Absent.gdtf" in w for w in warnings))
        # Groupe imbriqué : position composée (2 + 1 m, hauteur 6 m)
        self.assertEqual(by["Spot 2"]["fixture_height"], 6.0)
        # Plan : avant-scène (y négatif) plus bas que le lointain (cy plus grand)
        self.assertGreater(by["PAR face 1"]["canvas_y"], by["Spot 1"]["canvas_y"])
        self.assertLess(by["Spot 1"]["canvas_x"], by["Spot 2"]["canvas_x"])
        for e in entries:
            self.assertTrue(0.03 <= e["canvas_x"] <= 0.97)
            self.assertNotIn("_pos", e)
        # Calque « Contres » -> groupe contre
        self.assertEqual(by["Spot 1"]["group"], "contre")
        # Relecture : profils du fichier = confiance exacte, aucun blocage
        rows = patch_import.resolve(entries)
        spot = next(r for r in rows if r["name"] == "Spot 1")
        self.assertEqual(spot["confidence"], "exact")
        self.assertEqual(spot["fixture_type"], "Moving Head")
        self.assertFalse(any(r["blocking"] for r in rows))

    def test_mode_absent_premier_mode(self):
        p = self._path("m.mvr")
        _mvr(p, _fixture("S", "Robe@Spot_Test.gdtf", "Mode fantome", 1),
             {"Robe@Spot_Test.gdtf": SPOT})
        entries, warnings = mvr_import.parse_mvr(p)
        self.assertEqual(entries[0]["channels"], 11)
        self.assertTrue(warnings)

    def test_fichiers_qui_ne_sont_pas_des_mvr(self):
        bad = self._path("show.mvr")
        with open(bad, "wb") as f:
            f.write(os.urandom(4096))
        with self.assertRaises(ValueError):
            mvr_import.parse_mvr(bad)
        z = self._path("autre.mvr")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("readme.txt", "x")
        with self.assertRaises(ValueError):
            mvr_import.parse_mvr(z)

    def test_attributs(self):
        self.assertEqual(mvr_import.channel_type("Shutter1StrobeRandom"), "Strobe")
        self.assertEqual(mvr_import.channel_type("Gobo1PosRotate"), "Gobo1Rot")
        self.assertEqual(mvr_import.channel_type("Control1"), "Unused")
        self.assertEqual(mvr_import.channel_type("PanRotate"), "Unused")
        from artnet_dmx import CHANNEL_TYPES
        for t in set(mvr_import._GDTF_EXACT.values()) | {t for _, t in mvr_import._GDTF_PREFIX}:
            self.assertIn(t, CHANNEL_TYPES)


if __name__ == "__main__":
    unittest.main()
