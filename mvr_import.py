"""Import d'un patch MVR (My Virtual Rig) - format ouvert d'échange de patch.

Un fichier .mvr est un ZIP qui contient :
  - GeneralSceneDescription.xml : les appareils (nom, adresse DMX, mode,
    position 3D en millimètres, calque) ;
  - un .gdtf par modèle d'appareil, lui-même un ZIP dont `description.xml`
    décrit les modes DMX canal par canal.

Les consoles et logiciels de plan de feu savent exporter ce format : c'est la
voie propre pour reprendre le patch d'un autre système (le showfile d'une
console, lui, est un format fermé et non documenté).

Ce module ne touche à rien : `parse_mvr(path)` rend des entrées au format de
`patch_import` (mêmes clés que le tableau ou le .qxw), plus `canvas_x` /
`canvas_y` / `fixture_height` tirés des positions. L'écran de relecture
(`patch_import_ui`) fait le reste.
"""
import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET

from i18n import tr

# Garde-fous : un MVR n'est qu'un ZIP, on refuse ce qui ne peut pas en être un
# plutôt que de geler l'appli sur un fichier de plusieurs centaines de Mo.
MAX_MVR_BYTES = 500 * 1024 * 1024
MAX_XML_BYTES = 64 * 1024 * 1024

# ──────────────────────────────────────────────────────────────────────────────
# Attributs GDTF -> types de canaux MyStrow (`artnet_dmx.CHANNEL_TYPES`)
# ──────────────────────────────────────────────────────────────────────────────
# Noms exacts de la spécification GDTF 1.x (DIN SPEC 15800). Ce qui n'est pas
# reconnu sort en « Unused » (0 en permanence) : surtout pas en « Mode », qui
# peut lancer les programmes internes d'un appareil.
_GDTF_EXACT = {
    "Dimmer": "Dim",
    "Pan": "Pan", "Tilt": "Tilt",
    # Rotation continue : un canal à part, qui ne doit pas recevoir la visée.
    "PanRotate": "Unused", "TiltRotate": "Unused",
    "PositionMSpeed": "Speed", "PanTiltMSpeed": "Speed", "PanMSpeed": "Speed",
    "TiltMSpeed": "Speed", "PositionMTime": "Speed",
    "ColorAdd_R": "R", "ColorAdd_G": "G", "ColorAdd_B": "B",
    "ColorRGB_Red": "R", "ColorRGB_Green": "G", "ColorRGB_Blue": "B",
    "ColorAdd_W": "W", "ColorAdd_WW": "W", "ColorAdd_CW": "W",
    "ColorRGB_White": "W",
    "ColorAdd_A": "Ambre", "ColorRGB_Amber": "Ambre",
    "ColorAdd_UV": "UV", "ColorAdd_L": "Lime", "ColorAdd_O": "Orange",
    "ColorAdd_C": "C", "ColorAdd_M": "M", "ColorAdd_Y": "Y",
    "ColorRGB_Cyan": "C", "ColorRGB_Magenta": "M", "ColorRGB_Yellow": "Y",
    "ColorSub_C": "C", "ColorSub_M": "M", "ColorSub_Y": "Y",
    "Color1": "ColorWheel", "Color2": "ColorWheel2",
    "CTO": "CTO", "CTB": "CTB", "CTC": "CTB",
    "Gobo1": "Gobo1", "Gobo2": "Gobo2",
    "Gobo1Pos": "Gobo1Rot", "Gobo1PosRotate": "Gobo1Rot",
    "Gobo2Pos": "Gobo2Rot", "Gobo2PosRotate": "Gobo2Rot",
    "Prism1": "Prism", "Prism1Pos": "PrismRot", "Prism1PosRotate": "PrismRot",
    "Zoom": "Zoom", "Focus1": "Focus", "Iris": "Iris",
    "Frost1": "Frost",
    "AnimationWheel1": "Anim", "AnimationWheel1Pos": "AnimRot",
    "AnimationWheel1PosRotate": "AnimRot",
    "Shutter1": "Shutter",
    "Shutter1Strobe": "Strobe", "Shutter1StrobePulse": "Strobe",
    "StrobeFrequency": "Strobe", "StrobeDuration": "Strobe",
    "Effects1": "Effects",
    "FixtureGlobalReset": "Reset", "LampControl": "Unused",
    "Fog": "Smoke", "Haze": "Smoke", "FogOutput": "Smoke", "FogType": "Unused",
    "Fan": "Fan", "FanMode": "Unused",
    "NoFeature": "Unused",
}

# Familles reconnues par préfixe quand le nom exact n'est pas dans la table
# (Gobo1WheelSpin, Color1WheelIndex, Shutter1StrobeRandom…).
_GDTF_PREFIX = (
    ("Shutter1Strobe", "Strobe"),
    ("Color1", "ColorWheel"),
    ("Color2", "ColorWheel2"),
    ("Gobo1Pos", "Gobo1Rot"), ("Gobo1", "Gobo1"),
    ("Gobo2Pos", "Gobo2Rot"), ("Gobo2", "Gobo2"),
    ("Prism1Pos", "PrismRot"), ("Prism1", "Prism"),
    ("Focus", "Focus"), ("Zoom", "Zoom"), ("Iris", "Iris"), ("Frost", "Frost"),
)

_FINE = {"Pan": "PanFine", "Tilt": "TiltFine"}


def channel_type(attribute: str) -> str:
    """Type MyStrow d'un attribut GDTF (« Unused » si inconnu)."""
    a = (attribute or "").strip()
    if a in _GDTF_EXACT:
        return _GDTF_EXACT[a]
    for prefix, t in _GDTF_PREFIX:
        if a.startswith(prefix):
            return t
    return "Unused"


# ──────────────────────────────────────────────────────────────────────────────
# GDTF
# ──────────────────────────────────────────────────────────────────────────────

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str):
            el.tag = _local(el.tag)
    return root


def _offsets(raw):
    """« 1,2 » -> [1, 2] ; vide / « None » -> [] (canal virtuel, sans DMX)."""
    out = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            out.append(int(part))
    return out


def _channel_attribute(ch) -> str:
    lc = ch.find("LogicalChannel")
    if lc is None:
        return ""
    attr = lc.get("Attribute") or ""
    if not attr:
        cf = lc.find("ChannelFunction")
        if cf is not None:
            attr = cf.get("Attribute") or ""
    return attr


def _channel_label(ch, attr: str) -> str:
    lc = ch.find("LogicalChannel")
    cf = lc.find("ChannelFunction") if lc is not None else None
    name = (cf.get("Name") if cf is not None else "") or ""
    return name or attr


def _geometry_refs(ft):
    """{nom de géométrie modèle: [décalage DMX de chaque instance]}.

    Les barres pixel décrivent UNE cellule (géométrie modèle) puis la
    répètent par des `GeometryReference`, chacune avec son décalage DMX : un
    canal de la cellule existe donc une fois par référence.
    """
    refs = {}
    for gr in ft.iter("GeometryReference"):
        geo = gr.get("Geometry") or ""
        brk = gr.find("Break")
        off = _offsets(brk.get("DMXOffset") if brk is not None else "")
        if geo and off:
            refs.setdefault(geo, []).append(off[0])
    return refs


def parse_gdtf(data: bytes) -> dict:
    """Lit un .gdtf (bytes) -> {manufacturer, model, modes: {nom: {profile, labels}}}."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            name = next((n for n in zf.namelist()
                         if n.lower().rsplit("/", 1)[-1] == "description.xml"), None)
            if name is None:
                raise ValueError(tr("mvr_e_gdtf_desc"))
            if zf.getinfo(name).file_size > MAX_XML_BYTES:
                raise ValueError(tr("mvr_e_too_big"))
            xml = zf.read(name)
    except zipfile.BadZipFile:
        raise ValueError(tr("mvr_e_gdtf_zip"))
    root = _strip_ns(ET.fromstring(xml))
    ft = root if root.tag == "FixtureType" else root.find("FixtureType")
    if ft is None:
        raise ValueError(tr("mvr_e_gdtf_desc"))
    refs = _geometry_refs(ft)
    modes = {}
    for mode in ft.iter("DMXMode"):
        slots = {}           # offset (1-based) -> (type, libellé)
        for ch in mode.iter("DMXChannel"):
            offs = _offsets(ch.get("Offset"))
            if not offs:
                continue
            attr = _channel_attribute(ch)
            t = channel_type(attr)
            label = _channel_label(ch, attr)
            starts = refs.get(ch.get("Geometry") or "")
            bases = [s - 1 for s in starts] if starts else [0]
            for base in bases:
                o = [base + x for x in offs]
                slots.setdefault(o[0], (t, label))
                for extra in o[1:]:
                    slots.setdefault(extra, (_FINE.get(t, "Unused"),
                                             f"{label} (fin)"))
        if not slots:
            continue
        n = max(slots)
        profile = [slots.get(i, ("Unused", ""))[0] for i in range(1, n + 1)]
        labels = [slots.get(i, ("Unused", ""))[1] for i in range(1, n + 1)]
        # Pan/Tilt : un seul canal de chaque, sinon la visée part deux fois.
        for axis in ("Pan", "Tilt"):
            seen = False
            for i, t in enumerate(profile):
                if t == axis:
                    if seen:
                        profile[i] = "Unused"
                    seen = True
        modes[mode.get("Name") or f"Mode {len(modes) + 1}"] = {
            "profile": profile, "labels": labels}
    return {"manufacturer": ft.get("Manufacturer") or "",
            "model": ft.get("LongName") or ft.get("Name") or "",
            "modes": modes}


# ──────────────────────────────────────────────────────────────────────────────
# Scène MVR
# ──────────────────────────────────────────────────────────────────────────────

_IDENT = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (0.0, 0.0, 0.0))


def _matrix(el):
    """<Matrix>{ux,uy,uz}{vx,vy,vz}{wx,wy,wz}{ox,oy,oz}</Matrix> (mm)."""
    m = el.find("Matrix")
    if m is None or not (m.text or "").strip():
        return _IDENT
    vecs = re.findall(r"\{([^}]*)\}", m.text)
    try:
        rows = [tuple(float(v) for v in vec.split(",")) for vec in vecs]
        if len(rows) == 4 and all(len(r) == 3 for r in rows):
            return tuple(rows)
    except ValueError:
        pass
    return _IDENT


def _compose(parent, local):
    """Position/axes de `local` exprimés dans le repère de la scène."""
    pu, pv, pw, po = parent
    def rot(vec):
        return tuple(vec[0] * pu[k] + vec[1] * pv[k] + vec[2] * pw[k]
                     for k in range(3))
    lu, lv, lw, lo = local
    o = rot(lo)
    return (rot(lu), rot(lv), rot(lw), tuple(po[k] + o[k] for k in range(3)))


def _address(fx):
    """(univers base 0, adresse 1-512) - valeur absolue ou « univers.adresse »."""
    addrs = fx.find("Addresses")
    el = addrs.find("Address") if addrs is not None else None
    raw = (el.text or "").strip() if el is not None else ""
    if not raw:
        return None, None
    if "." in raw:
        u, _, a = raw.partition(".")
        if u.strip().isdigit() and a.strip().isdigit():
            return max(0, int(u) - 1), int(a)
        return None, None
    if not raw.isdigit() or int(raw) < 1:
        return None, None
    v = int(raw) - 1
    return v // 512, v % 512 + 1


def _walk(el, matrix, layer, out):
    for child in el:
        tag = child.tag
        if tag == "ChildList":
            _walk(child, matrix, layer, out)
            continue
        if tag not in ("Fixture", "GroupObject", "Truss", "SceneObject",
                       "Support", "VideoScreen", "Projector"):
            continue
        m = _compose(matrix, _matrix(child))
        if tag == "Fixture":
            out.append((child, m, layer))
        cl = child.find("ChildList")
        if cl is not None:
            _walk(cl, m, layer, out)


def _spec_name(spec: str):
    """« Robe@Robin_MegaPointe@v1.gdtf » -> (Robe, Robin MegaPointe)."""
    base = os.path.splitext(os.path.basename(spec or ""))[0]
    parts = base.split("@")
    mfr = parts[0].replace("_", " ") if len(parts) > 1 else ""
    model = (parts[1] if len(parts) > 1 else parts[0]).replace("_", " ")
    return mfr, model


def _place(entries):
    """Positions MVR (m) -> plan 2D normalisé + hauteur d'accroche.

    Plan MyStrow : x = (cx - 0.5) × 18 m, profondeur = (cy - 0.5) × 10 m,
    cy = 0 en arrière-scène. MVR : y positif vers le lointain. Le rig est
    recentré, et réduit seulement s'il déborde la scène du plan.
    """
    pts = [e for e in entries if e.get("_pos") is not None]
    if not pts:
        return
    xs = [e["_pos"][0] for e in pts]
    ys = [e["_pos"][1] for e in pts]
    cx0, cy0 = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    w, d = max(xs) - min(xs), max(ys) - min(ys)
    k = min(1.0, 16.0 / w if w > 0 else 1.0, 8.6 / d if d > 0 else 1.0)
    for e in pts:
        x, y, z = e["_pos"]
        e["canvas_x"] = round(max(0.03, min(0.97, ((x - cx0) * k + 9.0) / 18.0)), 4)
        e["canvas_y"] = round(max(0.03, min(0.97, (5.0 - (y - cy0) * k) / 10.0)), 4)
        if z > 0.3:
            e["fixture_height"] = round(z, 2)


def parse_mvr(path):
    """Lit un .mvr et rend (entrées, avertissements) pour `patch_import.resolve`."""
    from patch_import import guess_group
    if os.path.getsize(path) > MAX_MVR_BYTES:
        raise ValueError(tr("mvr_e_too_big"))
    warnings = []
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError(tr("mvr_e_not_zip"))
    with zf:
        names = {n.lower().rsplit("/", 1)[-1]: n for n in zf.namelist()}
        scene_name = names.get("generalscenedescription.xml")
        if scene_name is None:
            raise ValueError(tr("mvr_e_no_scene"))
        if zf.getinfo(scene_name).file_size > MAX_XML_BYTES:
            raise ValueError(tr("mvr_e_too_big"))
        root = _strip_ns(ET.fromstring(zf.read(scene_name)))

        found = []
        for layer in root.iter("Layer"):
            _walk(layer, _compose(_IDENT, _matrix(layer)),
                  layer.get("name") or layer.get("Name") or "", found)

        gdtf_cache = {}

        def gdtf(spec):
            key = os.path.basename(spec or "").lower()
            if not key.endswith(".gdtf"):
                key += ".gdtf"
            if key not in gdtf_cache:
                member = names.get(key)
                if member is None:
                    gdtf_cache[key] = None
                else:
                    try:
                        gdtf_cache[key] = parse_gdtf(zf.read(member))
                    except Exception as e:
                        warnings.append(tr("mvr_w_gdtf", f=os.path.basename(member), e=e))
                        gdtf_cache[key] = None
            return gdtf_cache[key]

        entries, missing = [], set()
        for fx, m, layer in found:
            name = (fx.get("name") or fx.get("Name") or "").strip()
            spec = (fx.findtext("GDTFSpec") or "").strip()
            mode_name = (fx.findtext("GDTFMode") or "").strip()
            fid = (fx.findtext("FixtureID") or "").strip()
            uni, addr = _address(fx)
            mfr, model = _spec_name(spec)
            if not name:
                name = f"{model} {fid}".strip() or tr("mvr_unnamed")
            if addr is None:
                warnings.append(tr("mvr_w_no_address", name=name))
                continue
            entry = {"name": name, "manufacturer": mfr, "model": model,
                     "mode": mode_name, "universe": uni, "address": addr,
                     "fixture_type": "", "group": guess_group(name, layer),
                     "source": "mvr",
                     "_pos": tuple(v / 1000.0 for v in m[3])}
            g = gdtf(spec) if spec else None
            if g:
                entry["manufacturer"] = g["manufacturer"] or mfr
                entry["model"] = g["model"] or model
                md = g["modes"].get(mode_name)
                if md is None and g["modes"]:
                    md = next(iter(g["modes"].values()))
                    warnings.append(tr("mvr_w_mode", name=name, mode=mode_name or "?"))
                if md:
                    entry["profile"] = list(md["profile"])
                    entry["channel_labels"] = list(md["labels"])
                    entry["channels"] = len(md["profile"])
            elif spec:
                missing.add(os.path.basename(spec))
            entries.append(entry)

    for f in sorted(missing):
        warnings.append(tr("mvr_w_missing_gdtf", f=f))
    _place(entries)
    for e in entries:
        e.pop("_pos", None)
    entries.sort(key=lambda e: (e["universe"], e["address"]))
    if not entries:
        warnings.append(tr("mvr_w_empty"))
    return entries, warnings
