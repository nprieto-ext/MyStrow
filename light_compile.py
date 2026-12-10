"""light_compile.py — MyStrow Light, show préparé : la lumière d'un titre REC,
calculée à l'avance pour les zones MyStrow Light, SANS jouer le titre.

Pourquoi : pour des milliers de téléphones, on n'envoie plus la couleur 25 fois
par seconde ; chaque téléphone reçoit la « bande » du titre (couleur des zones,
25 images/s) et la joue lui-même, calé sur l'horloge du serveur (cf. crowd_link).

Comment, sans réécrire le moteur : on refait EXACTEMENT les étapes de la
restitution (`Sequencer._do_update_timeline_playback` + `apply_timeline_to_dmx`
+ `_handle_timeline_effect`) image par image, mais sur des COPIES des
projecteurs et avec une horloge qu'on fixe nous-mêmes :
  - blocs couleur : mêmes calculs (fades, bicolore, fondu enchaîné, anciens
    effets de bloc), mêmes fonctions partagées ;
  - mémoires : `light_timeline.apply_seq_memories_htp`, la vraie ;
  - effets : la VRAIE méthode `MainWindow._update_effect_from_layers`, appelée
    sur un « bac » (_Bac) qui prête tout l'état de la fenêtre en lecture mais
    garde ses écritures pour lui, et dont l'horloge de phase est posée à la
    main (`_effect_clock`, `_effect_clock_ts = None` → pas de time.monotonic).
    Les couches Pan/Tilt sont neutralisées : elles appellent des méthodes qui
    écrivent dans l'état live des lyres (et ne changent rien à la couleur).
Rien n'est donc écrit sur les vrais projecteurs ni sur la fenêtre.

Ce qui ne peut pas être prévu (faders/pads AKAI, mode hybride = état manuel
entre deux blocs, effets audio, départ au milieu d'un effet) est rattrapé en
direct par crowd_link (corrections par-dessus la bande).
"""
import bisect
import copy
import hashlib
import json

from PySide6.QtGui import QColor

IMG_MS = 40          # 25 images/s, même cadence que crowd_link / relais / phone.html
_ATTR_NEUTRALISES = ("Pan", "Tilt", "Pan/Tilt")


class _Bac:
    """Prête l'état de la fenêtre en LECTURE ; toute écriture reste dans le bac."""

    def __init__(self, win, projectors):
        object.__setattr__(self, "_w", win)
        self.projectors = projectors
        self._fx_clip_ids = set()
        self._fx_level_ids = set()
        self._stacked_tick = None
        self.effect_saved_colors = {}
        # Le moteur d'effets teste `hasattr(self.seq, 'timeline_playback_row')`
        # (mode REC) : on lui présente une restitution en cours.
        self.seq = type("_SeqREC", (), {"timeline_playback_row": 0})()

    def __getattr__(self, nom):
        return getattr(object.__getattribute__(self, "_w"), nom)


def _copier_projecteurs(projectors):
    out = []
    for p in projectors:
        c = copy.copy(p)
        # Dicts / listes à soi : sinon un effet « Canal » écrirait dans ceux du live.
        for k, v in list(vars(c).items()):
            if isinstance(v, (dict, list, set)):
                setattr(c, k, copy.copy(v))
        out.append(c)
    return out


def contexte(win) -> str:
    """Ce qui, en dehors des blocs du titre, change la lumière calculée :
    le patch (rang de chaque fixture dans les effets), les mémoires, les effets
    perso. Recalculé ~1 fois/s par crowd_link, pas à chaque image."""
    patch = [(getattr(p, "group", ""), getattr(p, "name", ""), getattr(p, "fixture_type", ""),
              getattr(p, "manufacturer", ""), tuple(getattr(p, "dmx_profile", None) or ()))
             for p in getattr(win, "projectors", []) or []]
    try:
        from effect_editor import _CUSTOM_EFFECTS_FILE
        fx = _CUSTOM_EFFECTS_FILE.stat().st_mtime_ns
    except Exception:
        fx = 0
    brut = json.dumps({"p": patch, "m": getattr(win, "memories", None), "fx": fx},
                      sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(brut.encode("utf-8")).hexdigest()


def _effet_combine(effet_clips, catalogue):
    """Port fidèle de `Sequencer._handle_timeline_effect` (fusion des pistes Effet)."""
    from light_timeline import scope_layers_to_groups
    merged_layers, merged_names, merged_tg = [], [], []
    merged_type, has_all_groups, merged_no_color = "", False, False
    for clip in effet_clips:
        eff_name = clip.get("effect_name", "")
        eff_layers = list(clip.get("effect_layers", []))
        eff_type = clip.get("effect_type", "")
        eff_tg = list(clip.get("effect_target_groups", []))
        _cat = next((_e for _e in catalogue if _e.get("name") == eff_name), None)
        if _cat:
            if not eff_layers:
                eff_layers = [dict(l) for l in _cat.get("layers", [])]
                eff_type = _cat.get("type", "")
            if _cat.get("no_color"):
                merged_no_color = True
        eff_layers = scope_layers_to_groups(eff_layers, eff_tg)
        merged_layers.extend(eff_layers)
        if eff_name:
            merged_names.append(eff_name)
        if not merged_type:
            merged_type = eff_type
        if not eff_tg:
            has_all_groups = True
        else:
            for g in eff_tg:
                if g not in merged_tg:
                    merged_tg.append(g)
    if not merged_names or not merged_layers:
        return None
    layers = []
    for ld in merged_layers:
        ld = dict(ld)
        if ld.get("attribute") in _ATTR_NEUTRALISES:
            ld["attribute"] = "_neutralisee"
        layers.append(ld)
    return {"name": " + ".join(merged_names), "type": merged_type, "layers": layers,
            "play_mode": "loop", "target_groups": [] if has_all_groups else merged_tg,
            "speed_override": effet_clips[0].get("effect_speed", 50),
            "no_color": merged_no_color}


def _intensite(clip, t):
    """= Sequencer.calculate_clip_intensity (sans état)."""
    start, duration = clip.get("start", 0), clip.get("duration", 0)
    base = clip.get("intensity", 100)
    if duration <= 0:
        return int(base)
    fade_in, fade_out = clip.get("fade_in", 0), clip.get("fade_out", 0)
    rel = (t - start) / duration
    v = base
    if fade_in > 0 and rel < fade_in / duration:
        v *= rel / (fade_in / duration)
    if fade_out > 0 and rel > 1 - fade_out / duration:
        v *= (1 - rel) / (fade_out / duration)
    return int(v)


def _effet_de_bloc(effect, speed, tick, idx_pos, color, intensity):
    """Anciens effets portés par un bloc couleur (cf. apply_timeline_to_dmx)."""
    import math
    import random
    sf = max(1, int(10 - speed / 12))
    if effect == "Strobe":
        return (QColor(255, 255, 255), intensity) if (tick // sf) % 2 == 0 else (QColor("black"), 0)
    if effect == "Flash":
        return (color, intensity) if (tick // sf) % 2 == 0 else (QColor("black"), 0)
    if effect == "Pulse":
        return color, int(intensity * (math.sin(tick * 0.15 / max(1, sf / 5)) * 0.5 + 0.5))
    if effect == "Wave":
        return color, int(intensity * (math.sin((tick + idx_pos * 3) * 0.2 / max(1, sf / 5)) * 0.5 + 0.5))
    if effect == "Random":
        if tick % sf == 0 and random.random() > 0.5:
            return color, 0
        return color, intensity
    if effect == "Sparkle":
        rng = random.Random((tick // max(1, sf)) * 100 + idx_pos * 37)
        return (color, 0) if rng.random() > 0.5 else (color, intensity)
    if effect == "Rainbow":
        return QColor.fromHsv((tick * 4 // max(1, sf) + idx_pos * 40) % 360, 255, 255), intensity
    if effect == "Fire":
        rng = random.Random((tick + idx_pos * 7) * 3)
        return QColor(min(255, 175 + int(rng.random() * 80)), int(rng.random() * 80), 0), intensity
    return color, intensity


def compiler(win, sequence: dict, zones_idx: list, strobe_de):
    """Générateur : calcule la bande du titre, en rendant la main régulièrement
    (yield None) pour ne pas figer l'interface ; le dernier yield rend les
    octets ([R, G, B, Strobe] par zone, 25 images/s), ou b"" si rien à faire.

    `zones_idx` : index des fixtures MyStrow Light dans win.projectors.
    `strobe_de(proj)` : valeur du canal strobe (crowd_link.CrowdLink._strobe).
    """
    from core import is_projector_track, fx_fader_mult, apply_special_block, FREE_CLOCK_MULT
    from light_timeline import (xfade_resolve, xfade_dict_get, reset_beam_channels,
                                apply_seq_memories_htp)
    clips = sequence.get("clips") or []
    if not clips or not zones_idx:
        yield b""
        return
    pistes = {}
    for c in clips:
        pistes.setdefault(c.get("track", "Face"), []).append(c)
    tri = {}
    fin = 0
    for nom, lst in sorted(pistes.items(), key=lambda kv: is_projector_track(kv[0])):
        sc = sorted(lst, key=lambda c: c.get("start", 0))
        tri[nom] = (sc, [c.get("start", 0) for c in sc])
        for c in sc:
            fin = max(fin, c.get("start", 0) + c.get("duration", 0))
    if fin <= 0:
        yield b""
        return

    projs = _copier_projecteurs(win.projectors)
    bac = _Bac(win, projs)
    mapping = win.get_track_to_indices()
    memoires = getattr(win, "memories", None)
    try:
        catalogue = win.seq._fx_catalog()
    except Exception:
        catalogue = []
    effet_fn = type(win)._update_effect_from_layers
    zones = [projs[i] for i in zones_idx if i < len(projs)]

    cle_effet, cfg_effet, debut_effet = None, None, 0
    sortie = bytearray()
    n = int(fin // IMG_MS) + 1
    for i in range(n):
        t = i * IMG_MS
        actifs = {}
        for nom, (sc, starts) in tri.items():
            j = bisect.bisect_right(starts, t) - 1
            if j < 0:
                continue
            c = sc[j]
            start = c.get("start", 0)
            if not (start <= t <= start + c.get("duration", 0)):
                continue
            inten = _intensite(c, t)
            col = QColor(c.get("color", "#000000"))
            col2 = QColor(c["color2"]) if c.get("color2") else None
            xr = xfade_resolve(c, sc[j - 1] if j > 0 else None,
                               sc[j + 1] if j + 1 < len(sc) else None, t, xfade_dict_get)
            if xr:
                col, xc2, inten = xr
                if xc2 is not None:
                    col2 = xc2
            actifs[nom] = {"c": c, "color": col, "color2": col2, "intensity": inten,
                           "_fx_key": (nom, start, c.get("duration", 0))}

        effet_clips = [actifs.pop(nom) for nom in list(actifs)
                       if nom == "Effet" or nom.startswith("Effet ")]

        reset_beam_channels(projs, blackout=True)
        bac._fx_clip_ids = set()
        for nom, a in actifs.items():
            c = a["c"]
            for pos_i, idx in enumerate(mapping.get(nom, [])):
                if idx >= len(projs):
                    continue
                p = projs[idx]
                coul = a["color"] if not a["color2"] or pos_i % 2 == 0 else a["color2"]
                coul, inten = _effet_de_bloc(c.get("effect"), c.get("effect_speed", 50),
                                             i, pos_i, coul, a["intensity"])
                bac._fx_clip_ids.add(id(p))
                if apply_special_block(p, coul, inten):
                    continue
                p.level = inten
                p.base_color = coul
                p.color = QColor(int(coul.red() * inten / 100), int(coul.green() * inten / 100),
                                 int(coul.blue() * inten / 100))
        entrees = [{"memory_ref": a["c"].get("memory_ref"), "cue_index": a["c"].get("cue_index"),
                    "brightness": a["intensity"] / 100.0}
                   for a in actifs.values() if a["c"].get("memory_ref")]
        if entrees:
            apply_seq_memories_htp(entrees, memoires, projs, bac)

        if effet_clips:
            cle = tuple(sorted(a["_fx_key"] for a in effet_clips))
            if cle != cle_effet:
                cle_effet = cle
                cfg_effet = _effet_combine([dict(a["c"]) for a in effet_clips], catalogue)
                # L'horloge de l'effet repart à 0 à la 1re image où le jeu de
                # clips change (comme `_handle_timeline_effect`).
                debut_effet = t
            if cfg_effet:
                bac._effect_clock = (t - debut_effet) / 1000.0 * fx_fader_mult(cfg_effet["speed_override"])
                # Couches « GÉN » décochées : horloge libre, sans la vitesse du clip.
                bac._effect_clock_free = (t - debut_effet) / 1000.0 * FREE_CLOCK_MULT
                bac._effect_clock_ts = None     # → dt = 0 : t = notre horloge, pas time.monotonic
                bac.effect_t0 = 0
                bac.active_effect = cfg_effet["name"]
                bac.active_effect_config = cfg_effet
                try:
                    effet_fn(bac, cfg_effet)
                except Exception as e:      # effet exotique : la correction en direct prendra le relais
                    print(f"[MyStrow Light] effet non calculable ({cfg_effet['name']}) : {e}")
                    cfg_effet = None
        else:
            cle_effet, cfg_effet = None, None

        for p in zones:
            col = p.color
            sortie += bytes((col.red(), col.green(), col.blue(), max(0, min(255, int(strobe_de(p))))))
        if i % 4 == 3:
            yield None
    yield bytes(sortie)
