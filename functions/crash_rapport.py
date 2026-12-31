"""Rapports de plantage : contrôle du corps reçu et bilan par mail (logique pure)."""
import re
from html import escape

MAX_OCTETS = 128 * 1024
PAR_JOUR = 20                    # par compte ; au-delà c'est une boucle
GENRES = ("natif", "gel", "fatal", "arret", "erreur")
_TEXTES = {"phase": 12, "version": 20, "os": 120, "langue": 5, "systeme": 2000,
           "trace": 16_000, "journal": 9_000}


def _entier(v, maxi):
    try:
        return max(0, min(int(v or 0), maxi))
    except (TypeError, ValueError, OverflowError):
        return 0


def nettoyer(body) -> dict | None:
    """Les champs attendus, tronqués ; None si ce n'est pas un rapport."""
    if not isinstance(body, dict) or body.get("genre") not in GENRES:
        return None
    sig = str(body.get("sig") or "")
    if not re.fullmatch(r"[0-9a-f]{10}", sig):
        return None
    out = {k: str(body.get(k) or "")[:n] for k, n in _TEXTES.items()}
    out.update(genre=body["genre"], sig=sig, ts=_entier(body.get("ts"), 2**40),
               duree=_entier(body.get("duree"), 2**31), fois=_entier(body.get("fois"), 9999) or 1)
    return out


# ── Bilan envoyé par mail deux fois par mois ────────────────────────────────

LIBELLES = {"natif": "Plantage", "gel": "Appli figée puis fermée", "fatal": "Lancement impossible",
            "arret": "Fermeture sans trace", "erreur": "Erreur sans plantage"}
GRAVES = ("natif", "gel", "fatal")
_MAX_BUGS = 10


def regrouper(rapports: list) -> list:
    """Un élément par BUG (même signature), les vrais plantages puis les plus répandus."""
    groupes = {}
    for r in rapports:
        groupes.setdefault(r.get("sig", ""), []).append(r)
    out = []
    for sig, rs in groupes.items():
        rs.sort(key=lambda r: r.get("ts") or 0, reverse=True)
        out.append({"sig": sig, "genre": rs[0].get("genre", ""), "dernier": rs[0],
                    "fois": sum(int(r.get("fois") or 1) for r in rs),
                    "clients": sorted({r.get("email") or "?" for r in rs}),
                    "versions": sorted({r.get("version") or "?" for r in rs}, reverse=True)})
    out.sort(key=lambda g: (g["genre"] in GRAVES, len(g["clients"]), g["fois"]), reverse=True)
    return out


def bilan(rapports: list, depuis: str) -> tuple:
    """(sujet, html). Tout ce qui vient des clients est échappé."""
    groupes = regrouper(rapports)
    graves = [g for g in groupes if g["genre"] in GRAVES]
    fois = sum(g["fois"] for g in graves)
    touches = len({c for g in graves for c in g["clients"]})
    if graves:
        sujet = f"💥 MyStrow - {fois} plantage(s), {len(graves)} bug(s), {touches} client(s)"
    else:
        sujet = "✅ MyStrow - aucun plantage remonté"
    h = [f"<p><b>Depuis le {escape(depuis)}</b> : {fois} plantage(s), {len(graves)} bug(s) "
         f"différent(s), {touches} client(s) touché(s).</p>"]
    if graves:
        h.append("<p>Pour corriger : colle ce mail dans Claude.</p>")
    h.append("<p style='color:#888;font-size:12px'>Seuls les clients qui ont accepté l'envoi "
             "sont comptés.</p>")
    for n, g in enumerate(groupes[:_MAX_BUGS], 1):
        r = g["dernier"]
        h.append(
            f"<h3>{n}. {escape(LIBELLES.get(g['genre'], g['genre']))} : {g['fois']} fois, "
            f"{len(g['clients'])} client(s)</h3>"
            f"<p>Clients : {escape(', '.join(g['clients'][:20]))}<br>"
            f"Versions : {escape(', '.join(g['versions']))}<br>"
            f"Système : {escape(r.get('os') or '')}<br>"
            f"Moment : {'au lancement' if r.get('phase') == 'demarrage' else 'en cours d’utilisation'}, "
            f"après {int(r.get('duree') or 0) // 60} min<br>"
            f"Signature : {escape(g['sig'])}</p>")
        for titre, cle, maxi in (("Vu par Windows / macOS", "systeme", 1500),
                                 ("Trace", "trace", 4000), ("Fin du journal", "journal", 2500)):
            t = r.get(cle) or ""
            if t:
                # Une trace se lit par le début, un journal par la fin.
                t = t[-maxi:] if cle == "journal" else t[:maxi]
                h.append(f"<p><b>{titre}</b></p><pre style='white-space:pre-wrap;font-size:11px;"
                         f"background:#f4f4f4;color:#222;padding:8px'>{escape(t)}</pre>")
    if len(groupes) > _MAX_BUGS:
        h.append(f"<p>… et {len(groupes) - _MAX_BUGS} autre(s) bug(s), moins répandu(s).</p>")
    return sujet, "\n".join(h)
