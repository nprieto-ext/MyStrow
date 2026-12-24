"""Colonne SUPER (super_column.py) : pads maintenus, marche/arrêt, IA, réglages.

Ce que ces tests verrouillent :
  * au relâché, l'état du show est rendu À L'IDENTIQUE, même si un moteur
    repeint les projecteurs à chaque trame ;
  * c'est la SORTIE DMX qui est regardée, pas seulement le modèle ;
  * un pad « maintenu » ne peut pas rester collé (page changée, second appui) ;
  * aucune étincelle ni flamme n'est jamais déclenchée par la colonne.

    python test_super_column.py
"""
import os, sys, tempfile, time, types, unittest
from unittest import mock
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Jamais la vraie config de l'utilisateur.
_tmp = tempfile.mkdtemp()
os.environ["USERPROFILE"] = os.environ["HOME"] = _tmp

from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from PySide6.QtGui import QAction, QColor
app = QApplication.instance() or QApplication(sys.argv)

import main_window as mw
import super_column as sc
from artnet_dmx import ArtNetDMX
from i18n import TRANSLATIONS
from projector import Projector


class Fader:
    value = 0
    def update(self): pass


class Midi:
    midi_out = None
    def __init__(self): self.leds = {}
    def set_pad_led(self, r, c, v, brightness_percent=100, rgb=None):
        self.leds[(r, c)] = (v, brightness_percent)


class Panel:
    _ia_mode = "manuel"
    def _on_mode_selected(self, k): self._ia_mode = k


class Seq:
    def __init__(self): self.live_mode_active, self.live_panel = False, Panel()


def proj(nom, groupe, typ, profil, couleur="#ff0000", niveau=60, **kw):
    p = Projector(groupe, name=nom, fixture_type=typ)
    p.dmx_profile = profil
    p.base_color = QColor(couleur); p.set_level(niveau)
    for k, v in kw.items(): setattr(p, k, v)
    return p


class Win(sc.SuperColumnMixin, QWidget):
    toggle_blackout = mw.MainWindow.toggle_blackout
    _blackout_factor = mw.MainWindow._blackout_factor
    _apply_blackout_gate = mw.MainWindow._apply_blackout_gate
    _restore_flash_kill_gate = mw.MainWindow._restore_flash_kill_gate
    _KILL_EXTRA_CHANNELS = mw.MainWindow._KILL_EXTRA_CHANNELS
    BLACKOUT_FADE_S = 0.0001
    _nearest_cw_dmx = staticmethod(mw.MainWindow._nearest_cw_dmx)
    _manual_strobe_rate = mw.MainWindow._manual_strobe_rate
    on_midi_pad = mw.MainWindow.on_midi_pad
    on_midi_pad_released = mw.MainWindow.on_midi_pad_released
    _apply_tablet_event = mw.MainWindow._apply_tablet_event
    set_proj_level = mw.MainWindow.set_proj_level

    def __init__(self):
        super().__init__()
        self._init_super()
        self._fader_map = [{"type": "super", "label": "SUPER"}] + [
            {"type": "group", "group": g, "label": g} for g in "BCDEFGH"]
        self.pads = {(r, 0): QPushButton() for r in range(8)}
        self.faders = {i: Fader() for i in range(9)}
        self.midi_handler = Midi()
        self.akai_active_brightness, self.akai_inactive_brightness = 100, 20
        self.blackout_active, self._bo_t0, self.effect_speed = False, None, 80
        self.plan_de_feu = types.SimpleNamespace(strobe_affiche=False)
        self.seq = Seq(); self._center_view_key = "none"; self.saves = 0; self.log = []
        self.projectors = [
            proj("par", "face", "PAR LED", ["R", "G", "B", "Dim", "Strobe"]),
            proj("eteint", "lat", "PAR LED", ["R", "G", "B"], "#000000", 0),
            proj("lyre", "contre", "Moving Head", ["Pan", "Tilt", "Dim", "Shutter", "ColorWheel"],
                 "#0000ff", 40, color_wheel=90, shutter=0, uv=0,
                 color_wheel_slots=[{"color": "#ffffff", "dmx": 7}, {"color": "#ff0000", "dmx": 50}]),
            proj("fumee", "groupe_g", "Machine a fumee", ["Smoke"], niveau=0),
            proj("spark", "groupe_h", "Machine a etincelles", ["Spark"], niveau=0),
        ]
        self.dmx, a = ArtNetDMX(), 1
        self.adr = {}
        for i, p in enumerate(self.projectors):
            n = len(p.dmx_profile)
            self.dmx.set_projector_patch(f"{p.group}_{i}", list(range(a, a + n)),
                                         universe=0, profile=p.dmx_profile)
            self.adr[p.name] = {c: a + k for k, c in enumerate(p.dmx_profile)}
            a += n

    def _refresh_blackout_display(self): pass
    def _log_message(self, m, *_): self.log.append(m)
    def _save_akai_config_auto(self): self.saves += 1
    def set_center_view(self, v):
        self._center_view_key = v; self.seq.live_mode_active = v == "live"

    def trame(self):
        s = self._apply_super_gate(); b = self._apply_blackout_gate()
        self.dmx.update_from_projectors(self.projectors)
        self._restore_flash_kill_gate(b); self._restore_super_gate(s)
        return lambda nom, c: self.dmx.get_channel(self.adr[nom][c])

    def etat(self):
        return [{k: (v.name() if isinstance(v, QColor) else dict(v) if isinstance(v, dict) else v)
                 for k, v in vars(p).items()} for p in self.projectors]


class Lumiere(unittest.TestCase):
    def setUp(self): self.w = Win()

    def _lance(self, **pad):
        self.w.super_pads[0] = sc.normalize_super_pad(pad)
        self.w.on_midi_pad(0, 0)
        return self.w.trame()

    def test_blackout_tenu_puis_relache(self):
        w = self.w; avant = w.etat(); o = w.trame()
        self.assertEqual((o("par", "R"), o("par", "Dim")), (255, 153))
        o = self._lance(a="blackout", m="hold")
        self.assertEqual((o("par", "Dim"), o("lyre", "Dim")), (0, 0))
        w.projectors[0].set_level(80)                 # un moteur repeint
        self.assertEqual(w.trame()("par", "Dim"), 0)
        w.projectors[0].set_level(60)
        w.on_midi_pad_released(0, 0)
        self.assertEqual(w.trame()("par", "Dim"), 153)
        self.assertEqual(w.etat(), avant)

    def test_full_blanc_allume_tout_et_rend_tout(self):
        w = self.w; avant = w.etat()
        o = self._lance(a="full", m="hold", c="#ffffff")
        self.assertEqual([o("par", c) for c in ("R", "G", "B", "Dim")], [255] * 4)
        self.assertEqual([o("eteint", c) for c in "RGB"], [255] * 3)
        self.assertEqual((o("lyre", "Dim"), o("lyre", "ColorWheel"), o("lyre", "Shutter")),
                         (255, 7, 255))
        self.assertEqual((o("fumee", "Smoke"), o("spark", "Spark")), (0, 0))
        w.on_midi_pad_released(0, 0)
        self.assertEqual(w.etat(), avant)

    def test_full_garde_les_couleurs(self):
        o = self._lance(a="full", m="hold", c="keep")
        self.assertEqual([o("par", c) for c in ("R", "G", "B", "Dim")], [255, 0, 0, 255])
        self.assertEqual(o("lyre", "ColorWheel"), 90)
        self.assertIn(tuple(o("eteint", c) for c in "RGB"), ((255, 0, 0), (0, 0, 255)))

    def test_fader_regle_la_puissance(self):
        self.w.set_proj_level(0, 70)
        self.assertEqual(self._lance(a="full", c="#ffffff")("par", "Dim"), 178)
        self.w.set_proj_level(0, 0)                   # à 0 : le show, pas un noir
        self.assertEqual(self.w.trame()("par", "Dim"), 153)

    def test_strobe(self):
        self._lance(a="strobe", c="#ffffff")
        vus, mat = set(), set()
        fin = time.monotonic() + 0.5
        while time.monotonic() < fin:
            o = self.w.trame(); vus.add(o("eteint", "R")); mat.add((o("par", "Dim"), o("par", "Strobe")))
            time.sleep(0.01)
        self.assertEqual(vus, {0, 255})               # haché sans canal Strobe
        self.assertEqual(len(mat), 1)                 # canal Strobe : niveau plein, fixe
        self.assertGreater(next(iter(mat))[1], 16)

    def test_strobe_visible_sur_le_plan(self):
        """Le canal Strobe bat dans l'appareil : à l'écran il paraissait fixe."""
        self._lance(a="strobe", c="#ffffff")
        par, vus = id(self.w.projectors[0]), set()
        fin = time.monotonic() + 0.6
        while time.monotonic() < fin:
            n, c = self.w._super_display()[par]; vus.add((n, c.name())); time.sleep(.01)
        self.assertEqual(vus, {(100, "#ffffff"), (0, "#000000")})
        self.assertTrue(self.w.plan_de_feu.strobe_affiche)
        self.w.on_midi_pad_released(0, 0)
        self.assertEqual(self.w._super_display(), {})
        self.assertFalse(self.w.plan_de_feu.strobe_affiche)

    def test_couleur_du_selecteur(self):
        w = self.w
        w.color_picker_block = types.SimpleNamespace(
            _current_qcolor=lambda: QColor.fromHsvF(1/3, 1.0, .2))   # vert, sombre
        o = self._lance(a="full", c="picker")
        self.assertEqual([o("par", c) for c in ("R", "G", "B", "Dim")], [0, 255, 0, 255])
        w.color_picker_block._current_qcolor = lambda: QColor("#0000ff")  # en direct
        w._on_picker_color_super()
        self.assertEqual([w.trame()("par", c) for c in "RGB"], [0, 0, 255])

    def test_solo(self):
        o = self._lance(a="solo", g="A", m="toggle")
        self.assertEqual((o("par", "Dim"), o("lyre", "Dim")), (153, 0))

    def test_le_noir_gagne(self):
        w = self.w
        w.on_midi_pad(0, 0); w.on_midi_pad(1, 0)
        self.assertEqual(w.trame()("par", "Dim"), 0)
        w.on_midi_pad_released(0, 0)
        self.assertEqual(w.trame()("par", "Dim"), 255)

    def test_fumee_seulement_la_fumee(self):
        o = self._lance(a="smoke")
        self.assertEqual((o("fumee", "Smoke"), o("spark", "Spark"), o("par", "Dim")), (255, 0, 153))
        self.w._super_on[0] -= sc.SMOKE_MAX_S + 1     # relâché perdu
        self.assertEqual(self.w.trame()("fumee", "Smoke"), 0)
        self.w.projectors.pop(3)
        self.w._super_press(0)
        self.assertEqual(self.w._super_on, {})
        self.assertEqual(sc.normalize_super_pad({"a": "smoke", "m": "toggle"})["m"], "hold")

    def test_affichage(self):
        self.assertEqual(self.w._super_display(), {})
        self._lance(a="full", c="#ff0000")
        n, c = self.w._super_display()[id(self.w.projectors[1])]
        self.assertEqual((n, c.name()), (100, "#ff0000"))


class Pads(unittest.TestCase):
    def setUp(self): self.w = Win()

    def test_blackout_fixe(self):
        w = self.w
        w.on_midi_pad(4, 0); w.on_midi_pad_released(4, 0); time.sleep(.05)
        self.assertTrue(w.blackout_active); self.assertEqual(w.trame()("par", "Dim"), 0)
        self.assertEqual(w.midi_handler.leds[(4, 0)][1], 100)
        w.on_midi_pad(4, 0); time.sleep(.05)
        self.assertEqual(w.trame()("par", "Dim"), 153)

    def test_modes_ia(self):
        w = self.w
        w.on_midi_pad(5, 0)
        self.assertEqual((w._center_view_key, w.seq.live_panel._ia_mode), ("live", "musical"))
        w.on_midi_pad(6, 0)                           # passe de l'un à l'autre
        self.assertEqual((w._center_view_key, w.seq.live_panel._ia_mode), ("live", "ambiance"))
        self.assertEqual((w._super_row_active(5), w._super_row_active(6)), (False, True))
        w.on_midi_pad(6, 0)
        self.assertEqual(w._center_view_key, "none")  # retour à la vue d'avant

    def test_jamais_colle(self):
        w = self.w
        w.on_midi_pad(0, 0); w.on_midi_pad(0, 0)      # contrôleur sans relâché
        self.assertEqual(w._super_on, {})
        w.super_pads[7] = {"a": "full", "m": "toggle", "c": "keep"}
        w.on_midi_pad(1, 0); w.on_midi_pad(7, 0)
        w._super_release_holds()                      # page reconstruite
        self.assertEqual(list(w._super_on), [7])      # marche/arrêt conservé
        w._fader_map[0] = {"type": "group", "group": "A"}
        w._super_release_holds()                      # plus de colonne pour l'éteindre
        self.assertEqual(w._super_on, {})

    def test_tablette(self):
        w = self.w
        w._apply_tablet_event({"type": "pad", "row": 0, "col": 0})
        self.assertIn(0, w._super_on)
        w._apply_tablet_event({"type": "padup", "row": 0, "col": 0})
        self.assertEqual(w._super_on, {})
        w._apply_tablet_event({"type": "padup", "row": 0, "col": 3})   # autre colonne : rien

    def test_assigner(self):
        w = self.w
        w.on_midi_pad(1, 0)
        w._assign_super_pad(1, {"a": "strobe", "c": "keep"})
        self.assertEqual(w.super_pads[1], {"a": "strobe", "m": "hold", "c": "keep"})
        self.assertEqual((w._super_on, w.saves), ({}, 1))
        w._assign_super_pad(1, None); w.on_midi_pad(1, 0)
        self.assertEqual(w._super_on, {})

    def test_menu(self):
        w = self.w
        def feuilles(m):
            return [a for a in m.findChildren(QAction)
                    if not a.isSeparator() and a.menu() is None]
        for r in range(8):
            for i in range(len(feuilles(w._build_super_menu(r)))):
                m = w._build_super_menu(r)
                feuilles(m)[i].trigger()
                self.assertEqual(len(w.super_pads), 8)
                w.super_pads = sc.super_defaults()

    def test_detecteur_de_logiciels_ne_bloque_pas(self):
        """tasklist (1 à 2 s) figeait interface et DMX toutes les 2 s en Live."""
        import live_audio
        res = [("Spotify", "loopback")]
        class Lent(live_audio.SoftwareDetector):
            def _scan(self): time.sleep(.2); return res[0]
        def attendre():
            fin = time.monotonic() + 2
            while d._busy and time.monotonic() < fin: app.processEvents(); time.sleep(.01)
        t = time.monotonic(); d = Lent(); d._poll()
        self.assertLess(time.monotonic() - t, .1)
        vus = []; d.software_changed.connect(lambda *a: vus.append(a))
        attendre(); self.assertEqual(vus, [])         # déjà ouvert : source gardée
        res[0] = ("VLC", "loopback"); d.force_check(); attendre()
        self.assertEqual(vus, [("VLC", "loopback")])
        res[0] = ("", ""); d.force_check(); d.stop(); attendre()
        self.assertEqual(len(vus), 1)                 # Live quitté entre-temps
        d.deleteLater()

    def test_prechargement_audio_garde_fou(self):
        import live_audio
        from pathlib import Path
        f = Path(_tmp) / "temoin"
        with mock.patch.multiple(live_audio, _PRELOAD_TEMOIN=f, HAS_SD=False), \
                mock.patch.object(live_audio, "ensure_sounddevice") as charge:
            f.write_text("2"); live_audio.preload_sounddevice()
            time.sleep(.05); charge.assert_not_called()
            f.unlink(); live_audio.preload_sounddevice()
            time.sleep(.1); charge.assert_called_once(); self.assertFalse(f.exists())

    def test_pages(self):
        w, vus = self.w, []
        w._next_bank_page = lambda: vus.append(1); w._prev_bank_page = lambda: vus.append(-1)
        for i, a in enumerate(("page_next", "page_prev")):
            w._assign_super_pad(i, {"a": a}); w.on_midi_pad(i, 0); app.processEvents()
        self.assertEqual(vus, [1, -1])

    def test_config(self):
        self.assertEqual(sc.normalize_super_pads(None), sc.super_defaults())
        self.assertEqual(sc.normalize_super_pads(sc.super_defaults()), sc.super_defaults())
        sale = [{"a": "inconnu"}, None, 3, {"a": "full", "c": "zzz", "m": 4}]
        self.assertEqual(sc.normalize_super_pads(sale),
                         [None, None, None, {"a": "full", "m": "hold", "c": "#ffffff"}] + [None] * 4)

    def test_sept_langues(self):
        cles = [v[0] for v in sc.SUPER_ACTIONS.values()] + [k for _, k in sc.SUPER_COLORS] + [
            "sup_section", "sup_col_tooltip", "sup_c_keep", "sup_c_picker", "sup_group", "sup_hold",
            "sup_toggle", "sup_empty", "sup_more", "sup_none", "sup_no_smoke"]
        for k in cles:
            self.assertEqual(set(TRANSLATIONS[k]), {"en", "fr", "es", "de", "pt", "ja", "it"}, k)


if __name__ == "__main__":
    unittest.main()
