"""
nettoyage_memoire.py - Le ramasse-miettes de Python ne détruit plus rien de natif.

28/12/2026, 3 plantages chez un club en 3.2.29 : « Aborted » pendant
« Garbage-collecting ». Python nettoie sa mémoire n'importe quand (au chargement
d'un show, pendant la synchro…) et dans n'importe quel thread ; s'il tombe sur un
objet Qt ou MIDI encore en service, le C++ coupe tout MyStrow.

Ici le passage automatique est coupé. Un minuteur le fait sur le thread principal,
quand rien ne joue, en deux temps : on LISTE d'abord ce qui est à jeter, on met de
côté les objets natifs encore vivants (gardés jusqu'à la fermeture), puis on jette
le reste. Les noms mis de côté vont dans le journal : c'est là qu'est le coupable.

Seul cas qui donne exactement la trace de ce club (693 classes Qt essayées une à
une en 6.12) : une image détruite pendant qu'un QPainter dessine encore dessus.
Une erreur au milieu d'un dessin suffit, le plantage vient bien plus tard. D'où
`fermer_dessins`, appelé aussi à chaque erreur non rattrapée (crash_report).

Le comptage de références (l'essentiel de la mémoire de Python) n'est pas touché.
"""
import gc
import threading
import time

_retenus = []                  # objets natifs qu'on ne détruit pas
_vus = {}                      # nom de classe -> nombre, pour le journal
_SEUIL = 20_000                # objets créés en plus depuis le dernier passage
_SEUIL_SPECTACLE = 3_000_000   # en plein spectacle : seulement pour ne pas saturer
_PERIODE_MS = 10_000
_MODULES_NATIFS = ("rtmidi", "_rtmidi", "pyaudiowpatch", "_portaudiowpatch", "pyaudio",
                   "sounddevice", "miniaudio", "_miniaudio", "serial", "pygame", "ftd2xx")


def _dangereux(o) -> bool:
    """Objet natif encore vivant, que Python détruirait lui-même."""
    try:
        t = type(o)
        module = t.__module__ or ""
        if module.split(".")[0] in _MODULES_NATIFS:
            return not isinstance(o, type)
        from PySide6.QtCore import QObject
        if not isinstance(o, QObject):
            return False
        import shiboken6
        return shiboken6.isValid(o) and shiboken6.ownedByPython(o)
    except Exception:
        return False


def _fermer_dessin(o) -> bool:
    """Termine un dessin abandonné : après `end()`, l'image se détruit sans risque."""
    try:
        from PySide6.QtGui import QPainter
        if isinstance(o, QPainter):
            import shiboken6
            if shiboken6.isValid(o) and shiboken6.ownedByPython(o) and o.isActive():
                o.end()
                return True
    except Exception:
        pass
    return False


def fermer_dessins(tb) -> int:
    """Termine les dessins laissés en plan par une erreur (`tb` : sa pile)."""
    if threading.current_thread() is not threading.main_thread():
        return 0
    n = 0
    while tb is not None:
        try:
            for o in list(tb.tb_frame.f_locals.values()):
                n += _fermer_dessin(o)
        except Exception:
            pass
        tb = tb.tb_next
    return n


_fils = []


def garder_fil(thread, *avec) -> None:
    """Garde un QThread (et son worker) jusqu'à sa vraie fin : fermer sa fenêtre
    pendant qu'il tourne coupait MyStrow net, sans aucune trace."""
    # Les finis partent au prochain appel, et pas sur `finished` : ce signal peut
    # arriver dans le fil lui-même, qui se détruirait alors tout seul.
    _fils[:] = [lot for lot in _fils if not _fini(lot[0])]
    _fils.append((thread, *avec))


def _fini(thread) -> bool:
    try:
        return thread.isFinished()
    except RuntimeError:        # déjà détruit côté Qt
        return True


def _nom(o) -> str:
    t = type(o)
    try:
        nom = o.objectName()
    except Exception:
        nom = ""
    return f"{t.__module__}.{t.__qualname__}" + (f" « {nom} »" if nom else "")


def nettoyer() -> tuple:
    """(objets jetés, noms des objets natifs mis de côté). Thread principal seulement."""
    if threading.current_thread() is not threading.main_thread():
        return 0, []
    avant = gc.get_debug()
    debut = len(gc.garbage)
    noms = []
    try:
        gc.set_debug(gc.DEBUG_SAVEALL)      # liste dans gc.garbage au lieu de détruire
        gc.collect()
        a_jeter = gc.garbage[debut:]
        del gc.garbage[debut:]
        natifs = [o for o in a_jeter if _dangereux(o)]
        _retenus.extend(natifs)
        noms = [_nom(o) for o in natifs]
        noms += ["dessin abandonné" for o in a_jeter if _fermer_dessin(o)]
        n = len(a_jeter)
        del a_jeter, natifs
    finally:
        gc.set_debug(avant)
    # Les natifs sont référencés par _retenus : eux, et ce qu'ils utilisent, restent.
    gc.collect()
    for nom in noms:
        _vus[nom] = _vus.get(nom, 0) + 1
        if _vus[nom] in (1, 10, 100, 1000):
            print(f"[Mémoire] objet natif neutralisé (n°{_vus[nom]}) : {nom}")
    return n, noms


class Nettoyeur:
    """`en_spectacle()` : vrai quand une pause de quelques ms se verrait."""

    def __init__(self, parent, en_spectacle):
        from PySide6.QtCore import QTimer
        self._en_spectacle = en_spectacle
        gc.disable()
        self._timer = QTimer(parent)
        self._timer.timeout.connect(self.passer)
        self._timer.start(_PERIODE_MS)

    def passer(self):
        try:
            en_attente = gc.get_count()[0]
            if en_attente < _SEUIL:
                return
            if self._en_spectacle() and en_attente < _SEUIL_SPECTACLE:
                return
            t0 = time.perf_counter()
            n, noms = nettoyer()
            ms = (time.perf_counter() - t0) * 1000
            if ms > 200 or noms:
                print(f"[Mémoire] {n} objets jetés, {len(noms)} neutralisés, {ms:.0f} ms")
        except Exception as e:
            print(f"[Mémoire] {e}")
