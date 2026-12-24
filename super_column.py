"""Colonne SUPER du contrôleur : blackout, plein feu, strobe, solo, modes IA…

Un pad SUPER prend la main sur TOUT le plateau. Les pads de lumière ne
modifient aucun état du show : comme le Blackout maintenu et FLASH KILL, ils
posent une porte juste avant l'envoi DMX et la défont aussitôt après
(`_apply_super_gate` / `_restore_super_gate`). Un moteur (Live IA, timeline,
effet) continue donc de tourner dessous, et au relâché la lumière repart
exactement où le show en est.

Chaque pad est un dict JSON, assignable au clic droit :
    {"a": action, "m": "hold" | "toggle", "c": "#rrggbb" | "keep" | "picker", "g": "A".."H"}
La table est commune à toutes les colonnes SUPER (comme les pads VFX).
"""

import time
from collections import Counter

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QMenu

from core import fixture_is_fx_machine, rgb_to_akai_velocity
from i18n import tr

# action : (clé i18n, glyphe, couleur du pad, famille)
#   light : porte de sortie, « maintenu » ou « marche / arrêt »
#   smoke : maintenu UNIQUEMENT - une fumée oubliée allumée remplit la salle
#   latch : marche / arrêt par nature (modes IA)
#   shot  : une action par appui
SUPER_ACTIONS = {
    "blackout":    ("sup_blackout",  "■",  "#ff2222", "light"),
    "full":        ("sup_full",      "☀",  "#ffffff", "light"),
    "strobe":      ("sup_strobe",    "⚡", "#ffee55", "light"),
    "solo":        ("sup_solo",      "◉",  "#33aaff", "light"),
    "smoke":       ("sup_smoke",     "☁",  "#9aa7b5", "smoke"),
    "ia_musical":  ("sup_ia_musical",  "♪", "#aa55ff", "latch"),
    "ia_ambiance": ("sup_ia_ambiance", "☾", "#00bbaa", "latch"),
    "tap":         ("sup_tap",       "T",  "#ff8800", "shot"),
    "stop_fx":     ("sup_stop_fx",   "✕",  "#ff6644", "shot"),
    "page_next":   ("sup_page",      "»",  "#3399ff", "shot"),
    "page_prev":   ("sup_page_prev", "«",  "#3399ff", "shot"),
    "playpause":   ("sup_play",      "▶",  "#22cc44", "shot"),
}

SUPER_COLORS = (
    ("#ffffff", "sup_c_white"), ("#ff0000", "sup_c_red"),
    ("#ff8800", "sup_c_orange"), ("#ffdd00", "sup_c_yellow"),
    ("#00ff00", "sup_c_green"), ("#00dddd", "sup_c_cyan"),
    ("#0000ff", "sup_c_blue"), ("#ff00ff", "sup_c_magenta"),
)

SUPER_GROUPS = {
    "A": "face", "B": "lat", "C": "contre", "D": "douche1",
    "E": "douche2", "F": "douche3", "G": "groupe_g", "H": "groupe_h",
}

# Menu du clic droit : volontairement court.
SUPER_MENU = (
    {"a": "blackout", "m": "hold"},
    {"a": "blackout", "m": "toggle"},
    {"a": "full", "c": "#ffffff"},
    {"a": "full", "c": "keep"},
    {"a": "full", "c": "picker"},
    {"a": "strobe", "c": "#ffffff"},
    {"a": "strobe", "c": "picker"},
    {"a": "smoke"},
    {"a": "ia_musical"},
    {"a": "ia_ambiance"},
)
SUPER_MENU_MORE = ({"a": "stop_fx"}, {"a": "tap"}, {"a": "page_next"},
                   {"a": "page_prev"}, {"a": "playpause"})

SMOKE_TYPES = ("Machine a fumee", "Machine a brouillard")
SMOKE_MAX_S = 30.0      # relâchement perdu (câble débranché) : on coupe

_ABSENT = object()
_EXTRAS = ("uv", "white_boost", "amber_boost", "orange_boost")


def super_defaults():
    """Colonne prête à l'emploi, de haut en bas."""
    return [normalize_super_pad(d) for d in (
        {"a": "blackout", "m": "hold"},
        {"a": "full", "m": "hold", "c": "#ffffff"},
        {"a": "full", "m": "hold", "c": "keep"},
        {"a": "strobe", "m": "hold", "c": "#ffffff"},
        {"a": "blackout", "m": "toggle"},
        {"a": "ia_musical", "m": "toggle"},
        {"a": "ia_ambiance", "m": "toggle"},
        {"a": "stop_fx"},
    )]


def normalize_super_pad(d):
    """Pad valide, ou None. Une action retirée d'une version à l'autre ne doit
    pas laisser un pad qui pointe dans le vide."""
    if not isinstance(d, dict) or d.get("a") not in SUPER_ACTIONS:
        return None
    a = d["a"]
    famille = SUPER_ACTIONS[a][3]
    pad = {"a": a}
    if famille == "light":
        pad["m"] = "toggle" if d.get("m") == "toggle" else "hold"
    elif famille == "latch":
        pad["m"] = "toggle"
    else:
        pad["m"] = "hold"
    if a in ("full", "strobe"):
        c = d.get("c")
        if c not in ("keep", "picker"):
            c = QColor(c).name() if isinstance(c, str) and QColor(c).isValid() else "#ffffff"
        pad["c"] = c
    if a == "solo":
        pad["g"] = d.get("g") if d.get("g") in SUPER_GROUPS else "A"
    return pad


def normalize_super_pads(data):
    """Table de 8 pads depuis la config ; absente = réglage par défaut."""
    if not isinstance(data, list):
        return super_defaults()
    pads = [normalize_super_pad(d) for d in data[:8]]
    return pads + [None] * (8 - len(pads))


def super_pad_label(pad):
    texte = tr(SUPER_ACTIONS[pad["a"]][0])
    if pad["a"] in ("full", "strobe"):
        texte += " - " + (tr("sup_c_" + pad["c"]) if pad["c"] in ("keep", "picker") else
                          next((tr(k) for c, k in SUPER_COLORS if c == pad["c"]), pad["c"]))
    elif pad["a"] == "solo":
        texte += " " + pad["g"]
    return texte


def super_pad_color(pad):
    if pad["a"] in ("full", "strobe") and pad["c"].startswith("#"):
        return QColor(pad["c"])
    if pad["a"] == "full":
        return QColor("#ffaa33")
    return QColor(SUPER_ACTIONS[pad["a"]][2])


class SuperColumnMixin:
    """Méthodes de MainWindow propres à la colonne SUPER."""

    def _init_super(self):
        self.super_pads = super_defaults()
        self.super_level = 100       # fader de la colonne ; non persisté (cf. video_dimmer)
        self._super_on = {}          # {ligne: instant d'appui}, dans l'ordre d'appui
        self._super_shot = None      # ligne dont l'action ponctuelle vient de partir
        self._super_preloaded = False
        self._super_3d = False       # la 3D affiche-t-elle notre surcouche ?

    def _super_columns(self):
        return [c for c, s in enumerate(self._fader_map) if s.get("type") == "super"]

    def _super_pad(self, row):
        return self.super_pads[row] if 0 <= row < 8 else None

    # ── Appui / relâché ───────────────────────────────────────────────────

    def _super_press(self, row):
        pad = self._super_pad(row)
        if pad is None:
            return
        a, famille = pad["a"], SUPER_ACTIONS[pad["a"]][3]
        if famille == "latch":
            self._super_toggle_ia(a[3:])
        elif famille == "shot":
            self._super_fire(a, row)
        elif a == "blackout" and pad["m"] == "toggle":
            self.toggle_blackout()
        elif row in self._super_on:
            # Marche / arrêt, ou second appui sur un pad « maintenu » : sortie
            # de secours quand le relâché n'arrive jamais (contrôleur muet).
            del self._super_on[row]
        else:
            if a == "smoke" and not any(
                    getattr(p, "fixture_type", "") in SMOKE_TYPES for p in self.projectors):
                self._log_message(tr("sup_no_smoke"), "info")
                return
            self._super_on[row] = time.monotonic()
        self._refresh_super()

    def _super_release(self, row):
        pad = self._super_pad(row)
        if pad is not None and pad["m"] == "hold" and row in self._super_on:
            del self._super_on[row]
            self._refresh_super()

    def _super_release_holds(self):
        """La grille va changer : le relâché des pads tenus n'arrivera plus."""
        visible = bool(self._super_columns())
        for row in list(self._super_on):
            pad = self._super_pad(row)
            if pad is None or pad["m"] == "hold" or not visible:
                del self._super_on[row]

    def _super_all_off(self):
        """CLEAR : plus aucun pad de lumière tenu."""
        if self._super_on:
            self._super_on.clear()
            self._refresh_super()

    def _super_toggle_ia(self, mode):
        """Lance le Live IA dans `mode`, ou l'arrête s'il y est déjà."""
        if self._super_ia_active(mode):
            self.set_center_view(getattr(self, "_super_prev_view", None) or "media")
            return
        if not self.seq.live_mode_active:
            vue = getattr(self, "_center_view_key", "media")
            self._super_prev_view = vue if vue != "live" else "media"
        # Le mode AVANT le lancement : sinon l'ancien mode joue un instant.
        self.seq.live_panel._on_mode_selected(mode)
        self.set_center_view("live")

    def _super_preload_audio(self):
        """Un pad IA est sur la grille : préparer l'audio avant l'appui.
        Différé, pour ne pas charger le démarrage de l'application."""
        if (self._super_preloaded or not self._super_columns()
                or not any(p and p["a"].startswith("ia_") for p in self.super_pads)):
            return
        self._super_preloaded = True
        from live_audio import preload_sounddevice
        QTimer.singleShot(3000, preload_sounddevice)

    def _super_ia_active(self, mode):
        seq = getattr(self, "seq", None)
        if seq is None or not getattr(seq, "live_mode_active", False):
            return False
        return getattr(seq.live_panel, "_ia_mode", None) == mode

    def _super_fire(self, action, row):
        if action == "tap":
            self._tap_bpm_press()
        elif action == "stop_fx":
            self._stop_button_effects(tr("sup_stop_fx"))
        elif action in ("page_next", "page_prev"):
            # Différé : la page reconstruit la grille, dont le bouton cliqué.
            QTimer.singleShot(0, self._next_bank_page if action == "page_next"
                              else self._prev_bank_page)
            return
        elif action == "playpause":
            self.toggle_play()
        self._super_shot = row
        QTimer.singleShot(150, self._super_shot_done)

    def _super_shot_done(self):
        self._super_shot = None
        self._refresh_super()

    def _super_row_active(self, row):
        pad = self._super_pad(row)
        if pad is None:
            return False
        if pad["a"].startswith("ia_"):
            return self._super_ia_active(pad["a"][3:])
        if pad["a"] == "blackout" and pad["m"] == "toggle":
            return bool(self.blackout_active)
        return row in self._super_on or self._super_shot == row

    # ── Porte de sortie ───────────────────────────────────────────────────

    def _super_light(self):
        """Pad de lumière qui commande : le noir gagne, sinon le dernier pressé."""
        gagnant = None
        for row in self._super_on:
            pad = self._super_pad(row)
            if pad is None or SUPER_ACTIONS[pad["a"]][3] != "light":
                continue
            if pad["a"] == "blackout":
                return pad
            gagnant = pad
        return gagnant

    def _super_smoke_on(self):
        for row, t0 in list(self._super_on.items()):
            pad = self._super_pad(row)
            if pad is not None and pad["a"] == "smoke":
                if time.monotonic() - t0 > SMOKE_MAX_S:
                    del self._super_on[row]
                    self._refresh_super()
                    continue
                return True
        return False

    def _super_tint(self, pad):
        """Couleur d'un pad FULL / STROBE. « picker » = teinte du sélecteur,
        toujours à pleine luminosité : la puissance, c'est le fader."""
        if pad["c"] != "picker":
            return QColor(pad["c"])
        bloc = getattr(self, "color_picker_block", None)
        c = bloc._current_qcolor() if bloc is not None else QColor("#ffffff")
        return QColor.fromHsvF(max(0.0, c.hsvHueF()), c.hsvSaturationF(), 1.0)

    def _on_picker_color_super(self, *_):
        """Le sélecteur a bougé : les pads qui le suivent changent de couleur."""
        if any(p and p.get("c") == "picker" for p in self.super_pads):
            self._refresh_super()

    def _super_frame(self):
        """[(projecteur, {attribut: valeur})] à poser sur cette trame."""
        if not self._super_on:
            return []
        niveau = max(0, min(100, int(self.super_level)))
        frame = []
        if self._super_smoke_on():
            frame += [(p, {"level": niveau}) for p in self.projectors
                      if getattr(p, "fixture_type", "") in SMOKE_TYPES]
        pad = self._super_light()
        if pad is None:
            return frame
        lampes = [p for p in self.projectors if not fixture_is_fx_machine(p)]
        noir = {"level": 0, "color": QColor(0, 0, 0), "base_color": QColor(0, 0, 0),
                "strobe_speed": 0, "effect_channels": {}, **{c: 0 for c in _EXTRAS}}
        if pad["a"] == "blackout":
            return frame + [(p, dict(noir)) for p in lampes]
        if pad["a"] == "solo":
            garde = SUPER_GROUPS[pad["g"]]
            return frame + [(p, dict(noir)) for p in lampes if p.group != garde]

        # FULL / STROBE. Fader à 0 : le pad ne fait rien, plutôt qu'un noir.
        if niveau == 0:
            return frame
        garder = pad["c"] == "keep"
        teinte = None if garder else self._super_tint(pad)
        # Un projecteur éteint n'a pas de couleur : il prend la plus répandue.
        repli = QColor("#ffffff")
        if garder:
            vues = Counter(QColor(p.base_color).name() for p in lampes
                           if p.level > 0 and QColor(p.base_color).name() != "#000000")
            if vues:
                repli = QColor(vues.most_common(1)[0][0])
        strobe = pad["a"] == "strobe"
        vitesse = self._manual_strobe_rate() if strobe else 0
        hz = 2.0 + vitesse / 100.0 * 8.0          # 2 à 10 Hz, suit le fader 9
        eclat = int(time.monotonic() * hz * 2) % 2 == 0
        for p in lampes:
            base = teinte
            if garder:
                base = QColor(p.base_color)
                if p.level <= 0 or base.name() == "#000000":
                    base = repli
            n = niveau
            profil = getattr(p, "dmx_profile", None) or []
            # Strobe matériel si l'appareil en a un ; sinon on hache le niveau.
            # Barre à pixels : le canal est sur le master seul, on hache tout.
            materiel = (strobe and not getattr(p, "matrix_id", None)
                        and any(c in profil for c in ("Strobe", "Shutter", "DimStrobe")))
            if strobe and not materiel and not eclat:
                n = 0
            ch = {"level": n, "base_color": QColor(base),
                  "color": QColor(base.red() * n // 100, base.green() * n // 100,
                                  base.blue() * n // 100),
                  "strobe_speed": vitesse if materiel else 0,
                  "shutter": 255, "effect_channels": {}}
            if not garder:
                ch.update({c: 0 for c in _EXTRAS})
                slots = getattr(p, "color_wheel_slots", None)
                if slots:
                    ch["color_wheel"] = self._nearest_cw_dmx(base, slots)
            frame.append((p, ch))
        return frame

    def _apply_super_gate(self):
        """Pose la trame SUPER ; rend de quoi la défaire après l'envoi."""
        saved = []
        for p, ch in self._super_frame():
            # Certains attributs (strobe_speed…) n'existent qu'une fois utilisés :
            # on les pose quand même, et on les retire après l'envoi.
            avant = {k: getattr(p, k, _ABSENT) for k in ch}
            for k, v in ch.items():
                setattr(p, k, v)
            saved.append((p, avant))
        return saved

    def _restore_super_gate(self, saved):
        for p, avant in reversed(saved or []):
            for k, v in avant.items():
                if v is _ABSENT:
                    delattr(p, k)
                else:
                    setattr(p, k, v)

    def _super_display(self):
        """Ce que les pads imposent à l'écran : {id(proj): (niveau, couleur émise)}.

        La porte est défaite avant le repaint : sans cette surcouche, le plan 2D
        et la 3D montreraient le show et non ce qui sort sur les lampes.
        """
        blanc = QColor("#ffffff")
        pad = self._super_light()
        strobe = (pad is not None and pad["a"] == "strobe" and self.super_level > 0)
        # Cadence du plan 2D : à 100 ms, un strobe passe entre deux dessins.
        self.plan_de_feu.strobe_affiche = strobe
        if not strobe:
            return {id(p): (ch["level"], ch.get("color", blanc))
                    for p, ch in self._super_frame()}
        # À l'écran tout clignote ensemble, y compris les appareils dont c'est
        # le canal Strobe qui bat (niveau fixe : ils paraissaient allumés en
        # continu). Plus lent qu'en vrai (5 Hz maxi) pour rester visible.
        hz = 1.5 + self._manual_strobe_rate() / 100.0 * 3.5
        eclat = int(time.monotonic() * hz * 2) % 2 == 0
        out = {}
        for p, ch in self._super_frame():
            if "base_color" not in ch:              # fumée
                out[id(p)] = (ch["level"], blanc)
                continue
            n = int(self.super_level) if eclat else 0
            b = ch["base_color"]
            out[id(p)] = (n, QColor(b.red() * n // 100, b.green() * n // 100,
                                    b.blue() * n // 100))
        return out

    def _push_super_3d(self, display):
        p3d = getattr(self, "_plan3d", None)
        if p3d is None or not (display or self._super_3d):
            return
        try:
            if display and p3d.isVisible():
                p3d.set_fx_overrides({
                    id(p): (display[id(p)][0] / 100.0, display[id(p)][1],
                            getattr(p, "pan", 32768), getattr(p, "tilt", 32768))
                    for p in self.projectors if id(p) in display})
                self._super_3d = True
            elif self._super_3d:
                self._super_3d = False
                p3d.set_fx_overrides(None)
        except RuntimeError:
            pass        # fenêtre 3D déjà détruite côté C++

    # ── Affichage des pads ────────────────────────────────────────────────

    def _refresh_super(self, *_):
        if not hasattr(self, "pads"):
            return
        midi = getattr(self, "midi_handler", None)
        for c in self._super_columns():
            for r in range(8):
                pad, btn = self._super_pad(r), self.pads.get((r, c))
                actif = self._super_row_active(r)
                if pad is None:
                    if btn is not None:
                        btn.setText("")
                        btn.setToolTip(tr("sup_empty"))
                        btn.setProperty("base_color", QColor("#101018"))
                        btn.setStyleSheet(
                            "QPushButton { background: #0a0a12; border: 1px solid #1a1a24; "
                            "border-radius: 4px; }")
                    if midi is not None:
                        midi.set_pad_led(r, c, 0, brightness_percent=0)
                    continue
                qc = (self._super_tint(pad) if pad.get("c") == "picker"
                      else super_pad_color(pad))
                if btn is not None:
                    btn.setText(SUPER_ACTIONS[pad["a"]][1])
                    btn.setToolTip(super_pad_label(pad) + self._super_mode_suffix(pad))
                    btn.setProperty("base_color", qc)
                    if actif:
                        btn.setStyleSheet(
                            f"QPushButton {{ background: {qc.name()}; "
                            f"color: {'#000000' if qc.lightness() > 140 else '#ffffff'}; "
                            f"border: 2px solid #ffffff; border-radius: 4px; "
                            f"font-size: 12px; font-weight: bold; }}")
                    else:
                        # Un pad « marche / arrêt » porte un liseré clair : sur
                        # la grille, il se distingue du même pad « maintenu ».
                        bord = qc.name() if pad["m"] == "toggle" else qc.darker(230).name()
                        btn.setStyleSheet(
                            f"QPushButton {{ background: {qc.darker(300).name()}; "
                            f"color: {qc.name()}; border: 1px solid {bord}; "
                            f"border-radius: 4px; font-size: 12px; font-weight: bold; }}")
                if midi is not None:
                    # Sans condition sur midi_out : set_pad_led prévient aussi
                    # la tablette (led_observer).
                    midi.set_pad_led(
                        r, c, rgb_to_akai_velocity(qc),
                        brightness_percent=(self.akai_active_brightness if actif
                                            else self.akai_inactive_brightness),
                        rgb=(qc.red(), qc.green(), qc.blue()))

    @staticmethod
    def _super_mode_suffix(pad):
        if SUPER_ACTIONS[pad["a"]][3] == "shot":
            return ""
        return " (" + tr("sup_hold" if pad["m"] == "hold" else "sup_toggle") + ")"

    def _sync_super_fader(self, index, slot=None):
        """Aligne le fader sur la puissance, sans la baisser (cf. _sync_vfx_fader)."""
        val = max(0, min(100, int(self.super_level)))
        if index in self.faders:
            self.faders[index].value = val
            self.faders[index].update()
        return val

    # ── Clic droit ────────────────────────────────────────────────────────

    def _show_super_context_menu(self, pos, row, btn):
        self._build_super_menu(row).exec(btn.mapToGlobal(pos))

    def _build_super_menu(self, row):
        """Une ligne = un réglage complet, un seul clic. Les actions moins
        courantes sont dans « Autres »."""
        menu = QMenu(self)
        cur = self._super_pad(row)

        def ajouter(parent, pad):
            pad = normalize_super_pad(pad)
            texte = f"{SUPER_ACTIONS[pad['a']][1]}  {super_pad_label(pad)}"
            if pad["a"] == "blackout":      # le seul proposé dans les deux modes
                texte += f" ({tr('sup_hold' if pad['m'] == 'hold' else 'sup_toggle').lower()})"
            act = parent.addAction(texte)
            act.setCheckable(True)
            act.setChecked(cur == pad)
            act.triggered.connect(lambda _=False, d=pad: self._assign_super_pad(row, d))

        for pad in SUPER_MENU:
            ajouter(menu, pad)
        autres = menu.addMenu(tr("sup_more"))
        for pad in SUPER_MENU_MORE:
            ajouter(autres, pad)
        menu.addSeparator()
        # « Vider le pad » faisait peur (Nicolas) : on croyait perdre une mémoire.
        vider = menu.addAction(tr("sup_none"))
        vider.setCheckable(True)
        vider.setChecked(cur is None)
        vider.triggered.connect(lambda: self._assign_super_pad(row, None))
        return menu

    def _assign_super_pad(self, row, pad):
        if not (0 <= row < 8):
            return
        # Un pad changé pendant qu'il agit laisserait son action sans bouton
        # pour l'arrêter. (Le blackout fixe garde son bandeau rouge cliquable.)
        self._super_on.pop(row, None)
        if pad is not None and "m" not in pad:
            ancien = self._super_pad(row) or {}
            pad = {**pad, "m": ancien.get("m", "hold")}
        self.super_pads[row] = normalize_super_pad(pad)
        self._super_preload_audio()
        self._refresh_super()
        self._save_akai_config_auto()
