"""Import GrandMA : le profil doit rester calé sur les adresses DMX.

Avant le 10/12/2026, les canaux fins autres que Pan/Tilt et les adresses non
décrites par le fichier étaient sautés : tout ce qui suivait était décalé
(Phocea Volcano 54 CH : couleur envoyée dans les couteaux).
"""
import unittest

import fixture_parser as fp


def _xml(channel_types: str, instances: str = '<Instance index="0" module_index="0" />') -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<MA><FixtureType name="Test" mode="Mode 8 CH"><manufacturer>Essai</manufacturer>
<Modules><Module index="0">{channel_types}</Module></Modules>
<Instances>{instances}</Instances></FixtureType></MA>""".encode()


class CanauxCales(unittest.TestCase):
    def test_fin_sans_equivalent_garde_son_adresse(self):
        fx = fp.parse_ma_xml(_xml(
            '<ChannelType attribute="DIM" coarse="1" fine="2"/>'
            '<ChannelType attribute="PAN" coarse="3" fine="4"/>'
            '<ChannelType attribute="SHUTTER" coarse="5"/>'))
        prof = fx["modes"][0]["profile"]
        self.assertEqual(prof, ["Dim", "Unused", "Pan", "PanFine", "Strobe"])

    def test_adresse_non_decrite_devient_unused(self):
        fx = fp.parse_ma_xml(_xml(
            '<ChannelType attribute="DIM" coarse="1"/>'
            '<ChannelType attribute="SHUTTER" coarse="3"/>'))
        m = fx["modes"][0]
        self.assertEqual(m["profile"], ["Dim", "Unused", "Strobe"])
        self.assertEqual(len(m["labels"]), 3)

    def test_ordre_du_fichier_sans_importance(self):
        fx = fp.parse_ma_xml(_xml(
            '<ChannelType attribute="SHUTTER" coarse="2"/>'
            '<ChannelType attribute="DIM" coarse="1"/>'))
        self.assertEqual(fx["modes"][0]["profile"], ["Dim", "Strobe"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
