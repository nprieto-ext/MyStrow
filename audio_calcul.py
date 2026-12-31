"""
audio_calcul.py - Calculs audio lourds, sans figer MyStrow.

Forme d'onde du REC Lumière et pré-analyse « IA Lumière » parcouraient chaque
échantillon en Python sur le thread graphique : 9 à 12 s de gel chez un club
(28/12/2026), lumière comprise. Ici le calcul passe par numpy, et
`en_arriere_plan` le sort du thread graphique. Sans numpy, repli en Python pur :
plus lent, même résultat.
"""
import array
import threading
import time

try:
    import numpy as np
except Exception:
    np = None


def en_arriere_plan(fonction, cancel_check=None):
    """Exécute `fonction` dans un thread en laissant vivre l'interface.

    Rend son résultat ou relève son exception ; None si `cancel_check()` devient
    vrai. `fonction` ne doit toucher à aucun widget.
    """
    from PySide6.QtWidgets import QApplication
    resultat, erreur = [None], [None]

    def _run():
        try:
            resultat[0] = fonction()
        except BaseException as e:
            erreur[0] = e

    thread = threading.Thread(target=_run, name="calcul-audio", daemon=True)
    thread.start()
    annule = False
    while thread.is_alive():
        if cancel_check and cancel_check():
            annule = True
            thread.join(2)      # laisse refermer le fichier temporaire
            break
        QApplication.processEvents()
        thread.join(0.01)
    if annule:
        return None
    if erreur[0] is not None:
        raise erreur[0]
    return resultat[0]


def _pcm(frames, sampwidth):
    """Octets WAV 8 ou 16 bits -> entiers centrés sur zéro."""
    if np is not None:
        if sampwidth == 1:
            return np.frombuffer(frames, dtype=np.uint8).astype(np.int32) - 128
        return np.frombuffer(frames, dtype='<i2').astype(np.int32)
    if sampwidth == 1:
        return [x - 128 for x in frames]
    return array.array('h', frames)


def forme_onde(frames, sampwidth, n_channels, max_samples):
    """Crêtes normalisées 0.0-1.0, environ `max_samples` points."""
    x = _pcm(frames, sampwidth)
    if n_channels == 2:
        n = len(x) // 2 * 2
        if np is not None:
            x = np.abs(x[0:n:2] + x[1:n:2]) // 2
        else:
            x = [abs(x[i] + x[i + 1]) // 2 for i in range(0, n, 2)]
    else:
        x = np.abs(x) if np is not None else [abs(v) for v in x]
    if len(x) == 0:
        return []
    pas = max(1, len(x) // max_samples)
    if np is not None:
        cretes = np.maximum.reduceat(x, np.arange(0, len(x), pas)).tolist()
    else:
        cretes = [max(x[i:i + pas]) for i in range(0, len(x), pas)]
    maxi = max(cretes)
    return [c / maxi for c in cretes] if maxi > 0 else cretes


def mono_22050(frames, sampwidth, n_channels, framerate):
    """Échantillons mono 22050 Hz normalisés -1.0 à 1.0 (tableau numpy ou liste)."""
    x = _pcm(frames, sampwidth)
    if n_channels == 2:
        n = len(x) // 2 * 2
        if np is not None:
            x = (x[0:n:2] + x[1:n:2]) / 2
        else:
            x = [(x[i] + x[i + 1]) / 2 for i in range(0, n, 2)]
    if framerate != 22050 and len(x):
        ratio = framerate / 22050
        n = int(len(x) / ratio) + 2
        if np is not None:
            idx = (np.arange(n) * ratio).astype(np.int64)
            x = x[idx[idx < len(x)]]
        else:
            x = [x[j] for j in (int(k * ratio) for k in range(n)) if j < len(x)]
    if np is not None:
        maxi = float(np.abs(x).max()) if len(x) else 0.0
        return x / maxi if maxi > 0 else x.astype(float)
    maxi = max((abs(v) for v in x), default=0)
    return [v / maxi for v in x] if maxi > 0 else [float(v) for v in x]


def energie(samples, fenetre):
    """Énergie RMS par fenêtre, normalisée 0.0-1.0."""
    if len(samples) == 0:
        return []
    if np is not None:
        carres = np.asarray(samples, dtype=float) ** 2
        debuts = np.arange(0, len(carres), fenetre)
        tailles = np.diff(np.append(debuts, len(carres)))
        e = np.sqrt(np.add.reduceat(carres, debuts) / tailles).tolist()
    else:
        e = []
        for i in range(0, len(samples), fenetre):
            bloc = samples[i:i + fenetre]
            e.append((sum(s * s for s in bloc) / len(bloc)) ** 0.5)
    maxi = max(e)
    return [v / maxi for v in e] if maxi > 0 else e
