"""
crash_report.py - Savoir pourquoi MyStrow s'est fermé tout seul.

Un plantage natif tue le processus : rien ne peut partir à ce moment-là. Chaque
session pose donc un marqueur (session_<pid>.json) verrouillé tant qu'elle vit
et effacé quand elle se ferme normalement. Au lancement suivant, un marqueur
resté là sans verrou = la session d'avant est morte. On découpe alors SA partie
des logs, on la nettoie (emails, chemins, noms de fichiers du show) et on range
un rapport dans Logs/rapports, que crash_ui.py envoie si le client a dit oui.

Aucun import de Qt ici : ce module est chargé tout au début de main.py.
Aucune de ces fonctions ne lève : un outil de diagnostic ne doit rien casser.
"""
import atexit
import datetime
import hashlib
import json
import os
import platform
import re
import sys
import threading
import time
import traceback

_VERROU_POS = 1 << 20          # octet verrouillé, loin du texte (qui reste lisible)
_MAX_SEGMENT = 512 * 1024
_MAX_TRACE = 14_000
_MAX_JOURNAL = 8_000
_MAX_RAPPORTS = 10
_MAX_JOURNAL_FICHIER = 1024 * 1024
_ENTETE_EXC = "----- Exception Python non rattrapée -----"

_session = {"fd": None, "chemin": "", "infos": {}, "fatal": False, "erreurs": {}}
_log = None
_mutex = threading.RLock()


def actif() -> bool:
    """Seulement l'appli installée : les essais depuis les sources ne comptent pas."""
    return bool(getattr(sys, "frozen", False) or os.environ.get("MYSTROW_CRASH_TEST"))


def dossier() -> str:
    if os.environ.get("MYSTROW_CRASH_TEST"):
        return os.environ["MYSTROW_CRASH_TEST"]
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        return os.path.join(home, "AppData", "Local", "MyStrow", "Logs")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Logs", "MyStrow")
    return os.path.join(home, ".mystrow_logs")


def _dossier_rapports() -> str:
    return os.path.join(dossier(), "rapports")


# ── Accord du client ────────────────────────────────────────────────────────

def _fichier_accord() -> str:
    if os.environ.get("MYSTROW_CRASH_TEST"):
        return os.path.join(dossier(), "accord.json")
    return os.path.join(os.path.expanduser("~"), ".mystrow_crash.json")


def accord():
    """True, False, ou None tant que la question n'a pas été posée."""
    try:
        with open(_fichier_accord(), encoding="utf-8") as f:
            v = json.load(f).get("share")
        return v if isinstance(v, bool) else None
    except Exception:
        return None


def definir_accord(oui: bool):
    try:
        with open(_fichier_accord(), "w", encoding="utf-8") as f:
            json.dump({"share": bool(oui)}, f)
    except Exception:
        pass
    if not oui:
        for chemin, _r in rapports():
            supprimer(chemin)


# ── Marqueur de session ─────────────────────────────────────────────────────

def _verrouiller(fd) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, _VERROU_POS, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _ecrire_marqueur():
    fd = _session["fd"]
    if fd is None:
        return
    data = json.dumps(_session["infos"], ensure_ascii=False).encode("utf-8")
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
    except OSError:
        pass


def demarrer(log, log_path: str):
    """Ouvre la session : exceptions suivies dans `log`, marqueur posé."""
    global _log
    _log = log
    _installer_hooks()
    if not actif():
        return
    try:
        os.makedirs(dossier(), exist_ok=True)
        chemin = os.path.join(dossier(), f"session_{os.getpid()}.json")
        fd = os.open(chemin, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        if not _verrouiller(fd):
            os.close(fd)
            return
        maintenant = time.time()
        try:
            position = os.path.getsize(log_path)
        except OSError:
            position = 0
        _session.update(fd=fd, chemin=chemin, fatal=False, infos={
            "pid": os.getpid(), "debut": maintenant, "vu": maintenant,
            "phase": "demarrage", "version": "",
            "log": log_path, "position": position})
        _ecrire_marqueur()
        atexit.register(fin_normale)
    except Exception:
        pass


def definir_version(version: str):
    with _mutex:
        _session["infos"]["version"] = version
        _ecrire_marqueur()


def battement():
    """Toutes les 30 s : distingue un plantage d'une coupure de courant."""
    with _mutex:
        _session["infos"]["vu"] = time.time()
        _ecrire_marqueur()
    try:                              # ffmpeg ou Chromium bavard : 2 Mo au plus
        natif = _fichier_natif(os.getpid())
        if os.path.getsize(natif) > 2 * _MAX_JOURNAL_FICHIER:
            os.truncate(natif, 0)
    except OSError:
        pass


def pret():
    """La fenêtre est affichée : un plantage n'est plus un échec de lancement."""
    with _mutex:
        _session["infos"]["phase"] = "pret"
    battement()


def noter_fatal(texte: str):
    """Erreur qui empêche MyStrow de continuer : fermeture « propre » mais plantage."""
    _session["fatal"] = True
    battement()
    try:
        print(f"{_ENTETE_EXC}\n[FATAL]\n{texte}", file=_log, flush=True)
    except Exception:
        pass


def fin_normale():
    """Fermeture voulue (quitter, mise à jour, arrêt de l'ordinateur)."""
    with _mutex:
        fd, _session["fd"] = _session["fd"], None
        if fd is None:
            return
        try:
            os.close(fd)
        except OSError:
            pass
        if _session["fatal"]:
            return                    # le marqueur reste : récolté au lancement suivant
        try:
            os.remove(_session["chemin"])
        except OSError:
            pass
        if _session["erreurs"]:
            inf = _session["infos"]
            trace = "\n".join(f"(x{e['n']}) {e['tb']}"
                              for e in list(_session["erreurs"].values())[-5:])
            _ranger(_rapport("erreur", inf, trace, "", time.time()))
            _session["erreurs"] = {}


# ── Exceptions Python ───────────────────────────────────────────────────────

def _installer_hooks():
    precedent = sys.excepthook

    def _hook(t, v, tb):
        noter_exception(t, v, tb)
        # Une erreur au milieu d'un dessin tue l'appli plus tard (nettoyage_memoire)
        if "PySide6.QtGui" in sys.modules:
            try:
                import nettoyage_memoire
                nettoyage_memoire.fermer_dessins(tb)
            except Exception:
                pass
        if not getattr(sys, "frozen", False):     # sinon déjà dans le log
            precedent(t, v, tb)

    def _hook_thread(args):
        if args.exc_type is not SystemExit:
            noter_exception(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _hook
    threading.excepthook = _hook_thread


def noter_exception(t, v, tb):
    """Écrit la pile, mais pas à l'infini : une erreur dans un timer à 40 Hz
    remplirait le disque. Au-delà de 3 fois, on compte seulement."""
    try:
        texte = "".join(traceback.format_exception(t, v, tb))
        # Sans le message : « KeyError: 12 », « KeyError: 13 »… = la même erreur.
        cle = signature("erreur", texte)
        with _mutex:
            e = _session["erreurs"].get(cle)
            if e is None:
                if len(_session["erreurs"]) >= 50:
                    return
                e = _session["erreurs"][cle] = {"n": 0, "tb": texte[-4000:]}
            e["n"] += 1
            n = e["n"]
        if n <= 3:
            print(f"{_ENTETE_EXC}\n{texte}", file=_log, flush=True)
    except Exception:
        pass


# ── Journal : ce que l'appli écrit avec print() ─────────────────────────────

class _Journal:
    """Remplace sys.stdout quand il n'existe pas (exe Windows sans console) :
    jusqu'ici tous les print() des clients étaient perdus. Deux fichiers de 1 Mo
    au plus (journal.log et journal_precedent.log)."""
    encoding = "utf-8"
    errors = "replace"
    closed = False

    def __init__(self, chemin):
        self._chemin = chemin
        self._lock = threading.RLock()
        self._ouvrir()

    def _ouvrir(self):
        self._f = open(self._chemin, "a", encoding="utf-8", errors="replace", buffering=1)
        self._taille = os.path.getsize(self._chemin)

    def write(self, s):
        try:
            with self._lock:
                self._f.write(s)
                self._taille += len(s)
                if self._taille > _MAX_JOURNAL_FICHIER:
                    self._f.close()
                    try:
                        os.replace(self._chemin, _journal_precedent(self._chemin))
                    except OSError:       # une 2e fenêtre MyStrow tient le fichier
                        open(self._chemin, "w").close()
                    self._ouvrir()
        except Exception:
            pass
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False

    def writable(self):
        return True


def _journal_precedent(chemin):
    return chemin[:-4] + "_precedent.log"


def ouvrir_journal():
    if sys.platform != "win32" or sys.stdout is not None or not actif():
        return
    try:
        os.makedirs(dossier(), exist_ok=True)
        j = _Journal(os.path.join(dossier(), "journal.log"))
        sys.stdout = j
        if sys.stderr is None:
            sys.stderr = j
        print(f"\n===== session {os.getpid()} {datetime.datetime.now().isoformat()} =====")
    except Exception:
        pass
    try:
        _capturer_stderr_natif()
    except Exception:
        pass


def _fichier_natif(pid) -> str:
    return os.path.join(dossier(), f"natif_{pid}.log")


def _capturer_stderr_natif():
    """Dernier mot de Qt et des bibliothèques C++ avant de tuer le processus
    (« QThread: Destroyed while thread is still running »). Sans console, il part
    dans le vide ; faulthandler, lui, ne montre que « Aborted »."""
    import ctypes
    os.environ["QT_FORCE_STDERR_LOGGING"] = "1"
    crt = ctypes.CDLL("ucrtbase")
    crt.__acrt_iob_func.restype = ctypes.c_void_p
    crt._wfreopen.restype = ctypes.c_void_p
    crt._wfreopen.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p]
    crt.setvbuf.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
    err = crt.__acrt_iob_func(2)
    if crt._wfreopen(_fichier_natif(os.getpid()), "a", err):
        crt.setvbuf(err, None, 4, 0)      # _IONBF : rien en attente au moment du crash


def _fin_journal(pid) -> str:
    chemin = os.path.join(dossier(), "journal.log")
    texte = _lire(_journal_precedent(chemin), 0) + _lire(chemin, 0)
    i = texte.rfind(f"===== session {pid} ")
    texte = texte[i:] if i >= 0 else ""
    natif = _lire(_fichier_natif(pid), 0).strip()[-2500:]
    if natif:
        natif = "\n-- Messages natifs (Qt, C++) --\n" + natif
    return texte[-(_MAX_JOURNAL - len(natif)):] + natif


# ── Récolte au lancement suivant ────────────────────────────────────────────

def _lire(chemin, position) -> str:
    """Au plus les 512 derniers Ko à partir de `position`."""
    try:
        taille = os.path.getsize(chemin)
        if position > taille:
            position = 0
        with open(chemin, "rb") as f:
            f.seek(max(position, taille - _MAX_SEGMENT))
            return f.read().decode("utf-8", "replace").replace("\r\n", "\n")
    except Exception:
        return ""


def _demarrage_pc() -> float:
    try:
        if sys.platform == "win32":
            import ctypes
            f = ctypes.windll.kernel32.GetTickCount64
            f.restype = ctypes.c_ulonglong
            return time.time() - f() / 1000.0
        if sys.platform == "darwin":
            import subprocess
            s = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True,
                               text=True, timeout=3).stdout
            return float(re.search(r"sec = (\d+)", s).group(1))
    except Exception:
        pass
    return 0.0


def recolter():
    """À appeler AVANT d'ouvrir les logs : sur Mac, crash.log est remis à zéro à
    chaque lancement et la trace du plantage partait avec."""
    if not actif():
        return
    try:
        noms = [n for n in os.listdir(dossier()) if re.fullmatch(r"session_\d+\.json", n)]
    except OSError:
        return
    for nom in noms:
        chemin = os.path.join(dossier(), nom)
        fd = None
        try:
            fd = os.open(chemin, os.O_RDWR | getattr(os, "O_BINARY", 0))
            if not _verrouiller(fd):
                continue              # une autre fenêtre MyStrow, bien vivante
            os.lseek(fd, 0, os.SEEK_SET)
            brut = os.read(fd, 65536)
        except OSError:
            continue
        finally:
            if fd is not None:
                os.close(fd)
        try:
            if accord() is not False:
                r = _analyser(json.loads(brut.decode("utf-8")))
                if r:
                    _ranger(r)
        except Exception:
            pass
        supprimer(chemin)
    # Journaux natifs des sessions finies (ceux des sessions vivantes sont ouverts,
    # donc ineffaçables sous Windows, seul système où ils existent).
    for nom in os.listdir(dossier()):
        if re.fullmatch(r"natif_\d+\.log", nom):
            supprimer(os.path.join(dossier(), nom))


def _analyser(inf: dict) -> dict | None:
    segment = _lire(inf.get("log", ""), int(inf.get("position") or 0))
    genre, trace = analyser_log(segment)
    vu = float(inf.get("vu") or 0)
    if genre == "arret" and _demarrage_pc() > vu:
        return None                   # l'ordinateur a redémarré : coupure, pas un plantage
    return _rapport(genre, inf, trace, _fin_journal(inf.get("pid")), vu)


def analyser_log(segment: str) -> tuple:
    """(genre, extrait utile) pour la partie de log d'une session morte."""
    exceptions = [m.start() for m in re.finditer(re.escape(_ENTETE_EXC), segment)]
    if exceptions and segment[exceptions[-1]:].startswith(f"{_ENTETE_EXC}\n[FATAL]"):
        return "fatal", segment[exceptions[-1]:][:_MAX_TRACE]
    # Sous Windows faulthandler note aussi des erreurs que le système rattrape :
    # seule la dernière peut être celle qui a tué le processus.
    natifs = [m.start() for m in re.finditer(
        r"^(Fatal Python error|Windows fatal exception)", segment, re.M)]
    gels = [m.start() for m in re.finditer(r"^Timeout \(", segment, re.M)]
    if gels and "[Gel]" not in segment[gels[-1]:] and (not natifs or natifs[-1] < gels[-1]):
        return "gel", segment[gels[-1]:][:_MAX_TRACE]
    if natifs:
        avant = segment[exceptions[-1]:natifs[-1]][-3000:] if (
            exceptions and exceptions[-1] < natifs[-1]) else ""
        return "natif", (segment[natifs[-1]:][:_MAX_TRACE - len(avant)]
                         + ("\n\n(avant)\n" + avant if avant else ""))
    if exceptions:
        return "arret", segment[exceptions[-1]:][:_MAX_TRACE]
    return "arret", ""


def signature(genre: str, trace: str, systeme: str = "") -> str:
    """Même bug = même signature, d'une version à l'autre : ni numéros de ligne,
    ni adresses, ni message."""
    if genre in ("natif", "gel"):
        # La pile du thread en cause, du plus profond au plus haut. Pour un gel,
        # c'est la dernière du dump : faulthandler finit par le thread principal.
        m = re.search(r"^Current thread.*?$(.*?)(?:^\s*$|\Z)", trace, re.M | re.S)
        if m:
            bloc = m.group(1)
        else:
            blocs = [b for b in trace.split("\n\n") if "(most recent call first)" in b]
            bloc = blocs[-1] if blocs else trace
        pile = re.findall(r'File "([^"]+)", line \d+ in (\S+)', bloc)[:3]
        if "Garbage-collecting" in bloc:
            pile = [("gc", "gc")]     # le code en cours n'y est pour rien
        tete = trace.split("\n", 1)[0] if genre == "natif" else ""
    else:
        pile = re.findall(r'File "([^"]+)", line \d+, in (\S+)', trace)[-3:]
        lignes = [l for l in trace.strip().splitlines() if re.match(r"^[A-Za-z_][\w.]*(:|$)", l)]
        tete = lignes[-1].split(":")[0] if lignes else ""
    cle = "|".join([genre, tete, systeme]
                   + [f"{re.split(r'[\\/]', f)[-1]}:{fn}" for f, fn in pile])
    return hashlib.sha1(cle.encode("utf-8")).hexdigest()[:10]


# ── Nettoyage ───────────────────────────────────────────────────────────────

_EXT_SHOW = (r"(?:mp4|mov|avi|mkv|webm|m4v|mpe?g|wmv|mp3|wav|flac|ogg|aac|m4a|aiff?|"
             r"png|jpe?g|gif|bmp|webp|pptx?|pdf|tui|msp|lrec)")


def nettoyer(texte: str) -> str:
    """Retire ce qui identifie le client ou décrit son show."""
    t = re.sub(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+", "<email>", texte or "")
    t = re.sub(r"eyJ[\w-]{10,}(?:\.[\w-]+)*", "<jeton>", t)
    t = re.sub(r"[A-Za-z0-9_\-]{60,}", "<jeton>", t)
    # Chemin complet vers un média ou un show (espaces compris), puis nom seul.
    t = re.sub(r"(?:[A-Za-z]:[\\/]|/|\\\\)[^\n\"'<>|*?]{0,300}?\.(" + _EXT_SHOW + r")\b", r"<fichier>.\1", t, flags=re.I)
    t = re.sub(r"(['\"])[^'\"\n]{0,300}?\.(" + _EXT_SHOW + r")\1", r"\1<fichier>.\2\1", t, flags=re.I)
    t = re.sub(r"[^\s\"'<>/\\]{1,200}\.(" + _EXT_SHOW + r")\b", r"<fichier>.\1", t, flags=re.I)
    t = re.sub(r"([A-Za-z]:[\\/]+Users[\\/]+|/Users/|/home/)[^\\/\n\"']+", r"\1<moi>", t)
    return t


# ── Rapports en attente ─────────────────────────────────────────────────────

def _rapport(genre, inf, trace, journal, ts) -> dict:
    trace = nettoyer(trace)
    return {"genre": genre, "ts": int(ts or time.time()),
            "phase": inf.get("phase", ""), "version": inf.get("version", ""),
            "duree": max(0, int((ts or 0) - (inf.get("debut") or ts or 0))),
            "pid": inf.get("pid"), "os": f"{platform.system()} {platform.release()} "
                                         f"{platform.version()} {platform.machine()}"[:120],
            "sig": signature(genre, trace), "trace": trace, "journal": nettoyer(journal),
            "systeme": ""}


def _ranger(r: dict):
    try:
        if accord() is False:
            return
        d = _dossier_rapports()
        os.makedirs(d, exist_ok=True)
        # Un même bug qui revient en boucle : un seul rapport en attente, compté.
        for chemin, vieux in rapports():
            if vieux.get("sig") == r["sig"] and vieux.get("version") == r["version"] and r["trace"]:
                r["fois"] = int(vieux.get("fois") or 1) + 1
                supprimer(chemin)
        chemin = os.path.join(d, f"{r['ts']}_{r['pid']}_{r['sig']}.json")
        with open(chemin, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False)
        for vieux, _ in rapports()[:-_MAX_RAPPORTS]:
            supprimer(vieux)
    except Exception:
        pass


def rapports() -> list:
    """[(chemin, rapport)] du plus ancien au plus récent."""
    out = []
    try:
        for nom in sorted(os.listdir(_dossier_rapports())):
            chemin = os.path.join(_dossier_rapports(), nom)
            try:
                with open(chemin, encoding="utf-8") as f:
                    out.append((chemin, json.load(f)))
            except Exception:
                supprimer(chemin)
    except OSError:
        pass
    return out


def supprimer(chemin):
    try:
        os.remove(chemin)
    except OSError:
        pass


def est_plantage(r: dict) -> bool:
    """Vrai si le client a vu MyStrow planter. Un « arret » sans autre indice peut
    être une fermeture par le gestionnaire des tâches : on ne dérange personne."""
    return r.get("genre") in ("natif", "gel", "fatal") or bool(r.get("systeme"))


def completer(chemin: str, r: dict) -> dict:
    """Ajoute ce que le SYSTÈME sait du plantage (module fautif, code). Seule
    source quand faulthandler n'a rien vu (arrêt volontaire de Chromium, corruption
    de tas). Appelé dans un thread : wevtutil peut prendre un instant."""
    if r.get("systeme") or r.get("vu_systeme") or r.get("genre") in ("erreur", "fatal"):
        return r
    try:
        if sys.platform == "win32":
            s = _evenement_windows(r)
        elif sys.platform == "darwin":
            s = _rapport_mac(r)
        else:
            s = ""
    except Exception:
        s = ""
    r["vu_systeme"] = True
    if s:
        r["systeme"] = nettoyer(s)
        if r["genre"] == "arret":
            r["genre"] = "natif"
            r["sig"] = signature("natif", r["trace"], s.split(" +")[0])
    try:
        with open(chemin, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False)
    except OSError:
        pass
    return r


def _evenement_windows(r) -> str:
    import subprocess
    age = int((time.time() - r["ts"] + r.get("duree", 0) + 3600) * 1000)
    q = ("*[System[Provider[@Name='Application Error' or @Name='Application Hang'] "
         f"and TimeCreated[timediff(@SystemTime) <= {age}]]]")
    p = subprocess.run(["wevtutil", "qe", "Application", f"/q:{q}", "/c:50", "/rd:true", "/f:xml"],
                       capture_output=True, timeout=10, creationflags=0x08000000)
    return lire_evenements(p.stdout.decode("utf-8", "replace"), r.get("pid"))


def lire_evenements(xml: str, pid) -> str:
    """« ntdll.dll code c0000374 +0x112f75 » pour l'événement de CE processus."""
    for ev in re.findall(r"<Event .*?</Event>", xml, re.S):
        d = dict(re.findall(r"<Data Name='(\w+)'>([^<]*)</Data>", ev))
        if not d:                     # anciens Windows : champs sans nom, même ordre
            v = re.findall(r"<Data>([^<]*)</Data>", ev)
            if "Application Error" in ev and len(v) >= 9:
                d = {"ModuleName": v[3], "ExceptionCode": v[6],
                     "FaultingOffset": v[7], "ProcessId": v[8]}
            elif "Application Hang" in ev and len(v) >= 3:
                d = {"ProcessId": v[2]}
        try:
            if int(d.get("ProcessId", "0"), 16) != int(pid):
                continue
        except (TypeError, ValueError):
            continue
        if d.get("ModuleName"):
            return (f"{d['ModuleName']} code {d.get('ExceptionCode', '?')} "
                    f"+0x{d.get('FaultingOffset', '0').lstrip('0') or '0'}")
        return "Windows : l'application ne répondait plus"
    return ""


def _rapport_mac(r) -> str:
    d = os.path.join(os.path.expanduser("~"), "Library", "Logs", "DiagnosticReports")
    for nom in sorted(os.listdir(d), reverse=True):
        if not (nom.startswith("MyStrow") and nom.endswith(".ips")):
            continue
        with open(os.path.join(d, nom), encoding="utf-8", errors="replace") as f:
            f.readline()              # 1re ligne : en-tête à part
            data = json.loads(f.read())
        if data.get("pid") != r.get("pid"):
            continue
        exc, images = data.get("exception") or {}, data.get("usedImages") or []
        lignes = []
        for fr in (data["threads"][data.get("faultingThread", 0)].get("frames") or [])[:15]:
            i = fr.get("imageIndex", -1)
            img = images[i].get("name", "?") if 0 <= i < len(images) else "?"
            lignes.append(f"{img} {fr.get('symbol', '')}")
        premier = lignes[0] if lignes else "?"
        return (f"{premier} code {exc.get('type', '')}/{exc.get('signal', '')} +\n"
                + "\n".join(lignes))
    return ""
