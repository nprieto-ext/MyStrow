"""
LiveAudioEngine - Capture audio temps réel + beat detection + détection de section
Sources supportées : Loopback système, Micro/Line In, MIDI Clock, Virtual DJ HTTP
"""
import math
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

try:
    import numpy as _np
    HAS_NP = True
except ImportError:
    HAS_NP = False

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor

from audio_ai import AudioColorAI
from i18n import tr

# sounddevice est chargé À LA DEMANDE, jamais à l'import de ce module.
#
# `import sounddevice` exécute Pa_Initialize() de PortAudio, qui peut mourir en
# « Windows fatal exception: access violation » selon les pilotes et les
# périphériques audio présents. Ce n'est PAS une exception Python : le
# try/except qui entourait cet import ne rattrapait rien, le process était tué
# net. Et comme live_audio est importé par main_window, ça emportait TOUT le
# démarrage : splash affiché, puis plus rien, sans le moindre message.
#
# L'audio ne sert qu'au mode LIVE. On repousse donc l'import à ce moment-là :
# si PortAudio tombe, seul le mode LIVE est perdu, pas l'application.
sd = None
HAS_SD = False
_SD_ERR = "chargement différé"


def ensure_sounddevice():
    """Charge sounddevice au premier besoin réel. True s'il est utilisable."""
    global sd, HAS_SD, _SD_ERR
    if HAS_SD:
        return True
    try:
        import sounddevice as _sd
        sd = _sd
        HAS_SD = True
        _SD_ERR = ""
    except Exception as e:
        _SD_ERR = f"{type(e).__name__}: {e}"
        print(f"[LiveAudio] sounddevice indisponible : {_SD_ERR}")
    return HAS_SD


_PRELOAD_TEMOIN = Path.home() / '.mystrow_audio_preload'


def preload_sounddevice():
    """Charge sounddevice en arrière-plan : ~2 s de moins au premier LIVE.

    Pa_Initialize peut tuer le process (cf. plus haut), donc jamais d'office :
    l'appelant ne le demande que si un pad IA est sur la grille. Un fichier
    témoin compte les chargements jamais terminés ; au 2e, on renonce et le
    chargement redevient « à la demande ». (2 et non 1 : quitter l'application
    pendant ces 2 s laisse aussi le témoin.)
    """
    if HAS_SD:
        return
    try:
        echecs = int(_PRELOAD_TEMOIN.read_text() or 0) if _PRELOAD_TEMOIN.exists() else 0
        if echecs >= 2:
            return
        _PRELOAD_TEMOIN.write_text(str(echecs + 1))
    except (OSError, ValueError):
        return      # sans témoin, pas de garde-fou : on ne tente pas

    def _charger():
        ensure_sounddevice()
        try:
            _PRELOAD_TEMOIN.unlink()
        except OSError:
            pass
    threading.Thread(target=_charger, daemon=True, name='AudioPreload').start()

# pyaudiowpatch - WASAPI loopback natif sur Windows (Spotify, YouTube, etc.)
try:
    import pyaudiowpatch as _pyaudio_w
    HAS_PYAUDIOWPATCH = True
except ImportError:
    _pyaudio_w = None
    HAS_PYAUDIOWPATCH = False

# Import rtmidi (même pattern que midi_handler.py)
_rtmidi = None
try:
    import rtmidi as _rtmidi
except ImportError:
    try:
        import rtmidi2 as _rtmidi
    except ImportError:
        pass

_LOOPBACK_KEYWORDS = (
    'loopback',
    'stereo mix',       # Windows EN
    'mixage stéréo',    # Windows FR (Realtek Stereo Mix)
    'mixage stereo',    # variante sans accent
    'what u hear',      # Creative
    'wave out',
    'mix output',
    'output mix',
    'sum',              # ASIO4ALL
)

# Ports MIDI à exclure (contrôleurs scène déjà pris par MIDIHandler)
_MIDI_EXCLUDE = ('APC', 'LAUNCHPAD', 'MIDIMIX', 'GS WAVETABLE', 'MICROSOFT')


_DEV_EXCLUDE_KEYWORDS = (
    'mappeur de sons', 'microsoft sound mapper',
    'pilote de capture', 'capture driver',
    'périphérique audio principal', 'primary sound',
    '@system32', 'bthhfenum',
    'ksproxy', 'ksthunk',
    'loopmidi', 'loop midi',   # port MIDI virtuel - pas une carte son
    'midi mapper', 'midi through',
    'iac driver',              # Mac MIDI virtuel - pas une carte son
)

def get_audio_devices() -> list:
    """Retourne les périphériques audio WASAPI uniquement, dédoublonnés par nom.
    Format : [{'label': str, 'key': str, 'type': 'input'|'output'}]
    """
    devices = []
    if not ensure_sounddevice():
        return devices
    try:
        all_devs   = sd.query_devices()
        host_apis  = sd.query_hostapis()

        # Trouver l'index de l'API WASAPI
        wasapi_idx = None
        for i, api in enumerate(host_apis):
            if 'wasapi' in api.get('name', '').lower():
                wasapi_idx = i
                break

        seen_names_in  = set()
        seen_names_out = set()

        for idx, dev in enumerate(all_devs):
            name = dev.get('name', '').strip()

            # Ignorer vide, noms système, chemins système
            if not name:
                continue
            nl = name.lower()
            if any(kw in nl for kw in _DEV_EXCLUDE_KEYWORDS):
                continue
            # Ignorer les noms trop courts ou parenthèses vides
            if name in ('()', '( )', ''):
                continue

            # Si WASAPI disponible, ne garder que les devices WASAPI
            if wasapi_idx is not None:
                if dev.get('hostapi') != wasapi_idx:
                    continue

            in_ch  = dev.get('max_input_channels', 0)
            out_ch = dev.get('max_output_channels', 0)

            if in_ch > 0 and name not in seen_names_in:
                seen_names_in.add(name)
                is_lb = any(kw in nl for kw in _LOOPBACK_KEYWORDS)
                devices.append({
                    'label': f"🎤  {name}",
                    'key':   f"dev_in:{idx}",
                    'type':  'loopback' if is_lb else 'input',
                    'name':  name, 'idx': idx,
                })
            elif out_ch > 0 and in_ch == 0 and name not in seen_names_out:
                seen_names_out.add(name)
                devices.append({
                    'label': f"🔊  {name}",
                    'key':   f"dev_out:{idx}",
                    'type':  'output',
                    'name':  name, 'idx': idx,
                })

    except Exception as e:
        print(f"[LiveAudio] get_audio_devices: {e}")
    return devices


def _open_loopback(pa, idx: int, info: dict, sr: int, chunk_size: int):
    """Ouvre un loopback WASAPI. Retourne (flux, nombre de canaux).

    Nombre de canaux NATIF d'abord : WASAPI partage ne convertit pas, donc
    demander 2 canaux a une sortie 5.1 / 7.1 peut etre refuse (client Sound
    Blaster AE-5 Plus du 22/12/2026, Musical IA sans son). 2 puis 1 en repli.
    """
    natif = max(1, int(info.get('maxInputChannels', 2) or 2))
    essais = [natif] + [c for c in (2, 1) if c < natif]
    erreur = None
    for ch in essais:
        try:
            return pa.open(
                format=_pyaudio_w.paFloat32,
                channels=ch, rate=sr,
                frames_per_buffer=chunk_size,
                input=True,
                input_device_index=idx,
            ), ch
        except Exception as e:
            erreur = e
    raise erreur


class _PyAudioLoopbackStream:
    """
    Wrapper pyaudiowpatch en mode BLOCKING + thread Python.

    WASAPI loopback bloque stream.read() quand aucun audio ne joue sur le device.
    Pour éviter de bloquer l'engine, un thread watchdog émet du silence toutes les
    50 ms quand aucun chunk n'est reçu depuis plus de 150 ms.
    """
    _SILENCE_GAP = 0.15   # s sans chunk → émettre silence (WASAPI loopback inactif)

    def __init__(self, pa_instance, pa_stream, process_chunk_fn,
                 update_bands_fn, chunk_size: int, channels: int, has_np: bool):
        self._pa             = pa_instance
        self._stream         = pa_stream
        self._process_chunk  = process_chunk_fn
        self._update_bands   = update_bands_fn
        self._chunk_size     = chunk_size
        self._channels       = channels
        self._has_np         = has_np
        self._running        = False
        self._last_chunk_ts  = 0.0
        self._reader_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None

    def start(self):
        self._running       = True
        self._last_chunk_ts = time.monotonic()
        self._reader_thread   = threading.Thread(
            target=self._reader, daemon=True, name='PyAudioReader')
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, daemon=True, name='PyAudioWatchdog')
        self._reader_thread.start()
        self._watchdog_thread.start()

    def stop(self):
        self._running = False

    def close(self):
        """Extinction du flux - l'ORDRE est critique, il a fait crasher MyStrow.

        Avant, on fermait le stream d'abord, exprès, « pour débloquer le reader »
        coincé dans `stream.read()`. C'est précisément le geste interdit :
        `Pa_CloseStream` libère les tampons pendant que le thread de lecture
        écrit dedans. Deux crashs natifs relevés chez un utilisateur en sortant
        du mode LIVE - `access violation`, puis `0xc0000374` (corruption du tas),
        les deux avec `pyaudiowpatch.read`/`close` en haut de pile.

        Ordre correct : arrêter le flux (ce qui débloque la lecture SANS libérer
        les tampons), attendre la fin du thread, et seulement ensuite fermer.
        """
        self._running = False

        # 1. stop_stream() - débloque le read() en cours sans rien libérer.
        try:
            self._stream.stop_stream()
        except Exception:
            pass

        # 2. Attendre que le thread de lecture soit VRAIMENT sorti de read().
        lecteur_sorti = True
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=2.0)
            lecteur_sorti = not self._reader_thread.is_alive()
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=0.5)

        # 3. Fermer seulement si plus personne ne lit. Si le thread est encore
        #    dans read() (WASAPI muet peut y rester longtemps), on préfère fuir
        #    un flux - récupéré à la fermeture du process - plutôt que de libérer
        #    sous ses pieds la mémoire qu'il écrit : ça tuait l'application.
        if not lecteur_sorti:
            print("[live] flux audio laissé ouvert : thread de lecture encore bloqué")
            return

        try:
            self._stream.close()
        except Exception:
            pass
        try:
            self._pa.terminate()
        except Exception:
            pass

    def _watchdog(self):
        """Émet du silence si stream.read() bloque (WASAPI inactif = pas d'audio)."""
        while self._running:
            time.sleep(0.05)
            if not self._running:
                break
            if time.monotonic() - self._last_chunk_ts > self._SILENCE_GAP:
                self._process_chunk(0.0)
                self._last_chunk_ts = time.monotonic()

    def _reader(self):
        """Thread de lecture bloquante - stream.read() peut bloquer sans audio WASAPI."""
        import struct as _st
        ch   = self._channels
        size = self._chunk_size

        while self._running:
            try:
                raw_bytes = self._stream.read(size, exception_on_overflow=False)
            except OSError:
                # -9999 / -9981 : device inactif ou overflow → le watchdog gère le silence
                time.sleep(0.04)
                continue
            except Exception:
                time.sleep(0.05)
                continue

            if not self._running:
                break

            n = len(raw_bytes) // 4
            if n == 0:
                self._last_chunk_ts = time.monotonic()
                self._process_chunk(0.0)
                continue

            if self._has_np:
                import numpy as _np
                audio   = _np.frombuffer(raw_bytes, dtype=_np.float32).reshape(-1, ch)
                mono    = ((audio[:, 0] + audio[:, 1]) * 0.5
                           if ch >= 2 else audio[:, 0])
                raw_rms = float(((mono * mono).mean()) ** 0.5)
                rms     = raw_rms * 3.0 if raw_rms > 0.0003 else 0.0
                self._update_bands(mono)
            else:
                s       = _st.unpack(f'{n}f', raw_bytes)
                ms      = ([(s[i] + s[i+1]) * 0.5 for i in range(0, n - ch + 1, ch)]
                           if ch >= 2 else list(s))
                raw_rms = (sum(x * x for x in ms) / len(ms)) ** 0.5 if ms else 0.0
                rms     = raw_rms * 3.0 if raw_rms > 0.0003 else 0.0

            self._last_chunk_ts = time.monotonic()
            self._process_chunk(rms)


class _SilentStream:
    """Stream muet placeholder - utilisé pendant le retry pyaudiowpatch (3 s)."""
    def start(self):  pass
    def stop(self):   pass
    def close(self):  pass


class LiveAudioEngine(QObject):
    """
    Moteur audio/MIDI temps réel pour le mode LIVE.

    Flux de données (audio) :
      sounddevice callback (thread audio)  → _process_chunk()
      QTimer 40 ms (thread Qt)             → _emit_state()

    Flux de données (MIDI Clock) :
      rtmidi callback (thread C++)          → _pending_beat_energy = 1.0
      QTimer 50 ms (thread Qt)              → _midi_beat_tick() → _process_chunk()

    Flux de données (Virtual DJ HTTP) :
      QTimer 200 ms  → _vdj_poll() : lecture BPM
      QTimer 50 ms   → _vdj_tick() → _process_chunk()
    """

    device_info       = Signal(str)         # nom du device/port actif
    connection_status = Signal(str)         # 'off' | 'waiting' | 'connected'
    energy_updated    = Signal(float)       # niveau 0–100 pour le VU mètre
    status_updated    = Signal(float, str)  # (bpm, section)
    state_ready       = Signal(object)      # dict état lumière → projecteurs
    transient_hit     = Signal(str)         # 'kick' | 'snare' | 'hihat'
    beat_detected     = Signal()            # flash indicateur beat

    def __init__(self, parent=None):
        super().__init__(parent)

        self.audio_ai = AudioColorAI()
        self.audio_ai.analyzed = True

        self._running        = False
        self._stream         = None
        self._fallback_tmr   = None
        self._vdj_poll_tmr   = None
        self._midi_clock_in  = None
        self._ctrl_midi      = None          # MIDIHandler du contrôleur (horloge partagée)
        self._clock_src      = None
        self._clock_port_name = ""
        self._source_key     = "loopback"
        self._nervosity      = 0.5
        self._sensitivity    = 0.7
        self._max_dimmers    = {}            # {groupe: 0–100} plafond de niveau par groupe
        self._accent_groups  = None          # groupes D→H peuplés (None = tous)

        # Historiques (~4 s = 80 chunks × 50 ms)
        self._rms_history    = deque(maxlen=80)
        self._norm_history   = deque(maxlen=80)  # valeurs normalisées

        # Beat tracking
        self._beat_times     = deque(maxlen=16)
        self._last_beat_ts   = 0.0
        self._bpm            = 0.0
        self._elapsed_ms     = 0
        # Total retiré par `_trim_if_needed` : `show_ms` = horloge qui ne recule jamais.
        self._trimmed_ms     = 0

        # Section (détection temps réel)
        self._section_state  = 'verse'
        self._section_votes  = deque(maxlen=6)   # 6 × 50 ms = 300 ms

        # MIDI Clock
        self._clock_ticks    = 0
        self._last_clock_ts  = 0.0
        self._clock_intervals = deque(maxlen=48)  # 2 beats de marge
        self._pending_beat_energy = 0.2
        self.midi_paused          = False

        # Virtual DJ HTTP
        self._vdj_beat_phase = 0.0
        self._vdj_last_bpm   = 0.0

        # FFT frequency bands (numpy)
        self._band_sr        = 44100
        self._band_short     = {k: deque(maxlen=6)  for k in ('sub', 'bass', 'mids', 'highs')}
        self._band_long      = {k: deque(maxlen=80) for k in ('sub', 'bass', 'mids', 'highs')}
        self._band_norm      = {'sub': 0.0, 'bass': 0.0, 'mids': 0.0, 'highs': 0.0}

        # Transient detection
        self._last_transient     = {'kick': 0.0, 'snare': 0.0, 'hihat': 0.0}
        self._pending_transients: list = []

        # Beat pending flag (thread-safe via Qt timer)
        self._beat_pending = False
        self._manual_bpm   = False

        # Timer Qt émetteur d'état lumière (25 ms = 40 fps, aligné sur le DMX)
        # 40 fps évite les paliers visibles sur le mouvement des lyres en mode live.
        self._state_timer = QTimer(self)
        self._state_timer.timeout.connect(self._emit_state)

    # ── Contrôle public ────────────────────────────────────────────────────

    def start(self, source_key: str, dominant_color: QColor,
              nervosity: int, sensitivity: int):
        self._source_key  = source_key
        self._nervosity   = nervosity  / 100.0
        self._sensitivity = sensitivity / 100.0

        self.audio_ai.reset()
        self.audio_ai.analyzed   = True
        self.audio_ai.energy_map = []
        self.audio_ai.beats      = []
        self.audio_ai.sections   = []
        self.audio_ai.drops      = []
        self.audio_ai.set_dominant_color(dominant_color)

        self._elapsed_ms          = 0
        self._trimmed_ms          = 0
        self._manual_bpm          = False
        self._last_beat_ts        = time.monotonic()
        self._last_clock_ts       = 0.0
        self._clock_ticks         = 0
        self._pending_beat_energy = 0.2
        self._vdj_beat_phase      = 0.0
        self._vdj_last_bpm        = 0.0
        self._bpm                 = 0.0
        self._section_state       = 'verse'
        self._beat_times.clear()
        self._rms_history.clear()
        self._norm_history.clear()
        self._clock_intervals.clear()
        self._section_votes.clear()
        for dq in self._band_short.values():
            dq.clear()
        for dq in self._band_long.values():
            dq.clear()
        self._band_norm        = {'sub': 0.0, 'bass': 0.0, 'mids': 0.0, 'highs': 0.0}
        self._last_transient   = {'kick': 0.0, 'snare': 0.0, 'hihat': 0.0}
        self._pending_transients = []
        self._running = True

        self._open_stream()
        self._state_timer.start(25)   # 40 fps (aligné DMX) - mouvement lyres plus fluide

    def stop(self):
        self._running = False
        self._state_timer.stop()

        if self._fallback_tmr:
            self._fallback_tmr.stop()
            self._fallback_tmr = None
        if self._vdj_poll_tmr:
            self._vdj_poll_tmr.stop()
            self._vdj_poll_tmr = None
        self._close_clock_port()
        h = getattr(self, '_ctrl_midi', None)
        if h is not None and h.clock_listener == self._midi_clock_cb:
            h.clock_listener = None
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def update_color(self, color: QColor):
        self.audio_ai.set_dominant_color(color)

    def update_nervosity(self, value_0_100: int):
        self._nervosity = value_0_100 / 100.0

    def update_sensitivity(self, value_0_100: int):
        self._sensitivity = value_0_100 / 100.0

    def update_dimmers(self, dimmers: dict):
        """Plafond de niveau par groupe (0–100) appliqué en temps réel au mode LIVE."""
        self._max_dimmers = dict(dimmers or {})

    def update_accent_groups(self, groups):
        """Groupes d'accent (D→H) qui portent un projecteur.

        Le moteur n'a pas le plan de feu : `main_window` le lui pousse à chaque
        image. Sans ça, le chenillard s'arrêterait sur des groupes vides.
        None = pas d'info, tous les groupes d'accent tournent.
        """
        self._accent_groups = list(groups) if groups is not None else None

    def set_manual_bpm(self, bpm: float):
        """Active le BPM manuel et remplace la détection automatique."""
        self._manual_bpm = True
        self._bpm = max(40.0, min(220.0, bpm))

    def release_manual_bpm(self):
        """Repasse en mode détection BPM automatique."""
        self._manual_bpm = False

    # ── Routage source ─────────────────────────────────────────────────────

    def _is_audio_source(self) -> bool:
        """La source est-elle un signal audio (et non un tempo MIDI / VDJ) ?

        Seule une source audio doit détecter ses beats dans le signal. Le test
        valait `in ('loopback', 'mic')` : il ignorait les entrées choisies
        par périphérique (`dev_in:N`, `dev_out:N`) - VU-mètre vivant mais zéro
        beat, BPM à 0, et le plan de feu figé en Musical IA.
        """
        return self._source_key not in ('midi_clock', 'rekordbox', 'virtualdj')

    def _open_stream(self):
        if self._source_key == "midi_clock":
            self._open_midi_clock()
        elif self._source_key == "rekordbox":
            self._open_midi_clock(hint="Rekordbox")
        elif self._source_key == "virtualdj":
            self._open_vdj_http()
        else:
            self._open_audio()

    # ── Sources audio (Loopback / Micro) ───────────────────────────────────

    def _open_audio(self):
        # Premier point où l'audio est réellement nécessaire : c'est ici que
        # sounddevice est chargé (cf. ensure_sounddevice en haut du module).
        if not ensure_sounddevice():
            import sys
            if getattr(sys, 'frozen', False):
                # EXE PyInstaller : sounddevice absent du bundle → rebuild nécessaire
                self.device_info.emit(tr("la3_002"))
            else:
                self.device_info.emit(tr("la3_003"))
            self.connection_status.emit('off')
            self._start_audio_fallback()
            return
        try:
            if self._source_key == "loopback":
                stream = self._try_loopback()
            elif self._source_key == "virtualdj":
                self._open_vdj_http()
                return
            elif self._source_key.startswith("dev_in:"):
                stream = self._try_input_device(int(self._source_key.split(":")[1]))
            elif self._source_key.startswith("dev_out:"):
                stream = self._try_loopback_device(int(self._source_key.split(":")[1]))
            else:
                stream = self._try_input()
            if stream:
                stream.start()
                self._stream = stream
                return
        except Exception as e:
            print(f"LiveAudio: erreur stream ({e})")
            self.device_info.emit(tr("la3_012", e=e))
            self.connection_status.emit('off')
            self._start_audio_fallback()
            return
        # stream is None
        if self._source_key.startswith("dev_out:"):
            self.device_info.emit(
                tr("la3_015"))
        elif self._source_key == "loopback":
            self.device_info.emit(
                tr("la3_017"))
        else:
            err = getattr(self, '_last_input_error', '')
            self.device_info.emit(
                tr("la3_018") + (f" - {err}" if err else ""))
        self.connection_status.emit('off')
        self._start_audio_fallback()

    def _try_loopback(self):
        # ── 1. pyaudiowpatch WASAPI loopback (Windows - capture n'importe quel device) ──
        if HAS_PYAUDIOWPATCH:
            stream = self._try_loopback_pyaudio()
            if stream:
                return stream
            # pyaudiowpatch a échoué - programmer un retry dans 3 s
            # (device USB/HDMI pas encore prêt juste après le démarrage Windows)
            if self._fallback_tmr is None:  # pas déjà en fallback
                print("LiveAudio: pyaudiowpatch échoué - retry dans 3 s")
                self.device_info.emit(tr("la3_019"))
                self.connection_status.emit('waiting')
                self._loopback_retry_count = getattr(self, '_loopback_retry_count', 0) + 1
                if self._loopback_retry_count <= 3:
                    QTimer.singleShot(3000, self._retry_loopback_pyaudio)
                    return _SilentStream()  # stream muet, évite le fallback Stéréo Mix

        # ── 2. sounddevice - devices loopback nommés (Stereo Mix, Wave Out…) ──
        # ⚠ Ces devices ne capturent QUE la sortie de leur propre carte son.
        # Si la sortie par défaut Windows est sur un autre périphérique (USB, HDMI),
        # le signal sera vide. Dans ce cas, pyaudiowpatch est la seule vraie solution.
        if HAS_SD:
            # Identifier la carte du device de sortie par défaut Windows
            default_out_hint = ""
            try:
                default_out = sd.query_devices(kind='output')
                default_out_hint = default_out.get('name', '').lower()
            except Exception:
                pass

            try:
                all_devs = sd.query_devices()
            except Exception:
                all_devs = []
            for i, dev in enumerate(all_devs):
                if dev.get('max_input_channels', 0) < 1:
                    continue
                name = dev.get('name', '').lower()
                if any(k in name for k in _LOOPBACK_KEYWORDS):
                    sr = int(dev.get('default_samplerate', 44100))
                    ch = max(1, min(2, int(dev.get('max_input_channels', 2))))
                    self._band_sr = sr
                    try:
                        stream = sd.InputStream(
                            device=i, channels=ch, samplerate=sr,
                            blocksize=int(sr * 0.05),
                            callback=self._audio_cb,
                        )
                        # Vérifier si la carte Stéréo Mix correspond à la sortie par défaut.
                        # Ex: sortie=USB PnP + Stéréo Mix=Realtek → signal vide.
                        # On considère OK seulement si le mot-clé de la carte de sortie
                        # est explicitement dans le nom du device loopback (hors mots génériques).
                        _GENERIC = {'audio', 'sound', 'device', 'input', 'output',
                                    'hd', 'driver', 'display', 'microsoft', 'for'}
                        out_words = {
                            w for w in default_out_hint.replace('(', ' ').replace(')', ' ').split()
                            if len(w) > 3 and w not in _GENERIC
                        }
                        dev_name_lower = dev['name'].lower()
                        # Externe si sortie est USB, HDMI, Bluetooth - Stéréo Mix ne les capture pas
                        out_is_external = any(k in default_out_hint for k in ('usb', 'hdmi', 'bluetooth', 'bt'))
                        same_card = (not out_is_external) and bool(
                            out_words and any(w in dev_name_lower for w in out_words)
                        )
                        if not same_card and out_is_external:
                            warn = tr("la3_020")
                        elif not same_card:
                            warn = tr("la3_021")
                        else:
                            warn = ""
                        self.device_info.emit(f"Loopback : {dev['name']}{warn}")
                        self.connection_status.emit('connected' if same_card else 'waiting')
                        print(f"LiveAudio: loopback nommé → {dev['name']}{warn}")
                        return stream
                    except Exception:
                        continue
        return None

    def _retry_loopback_pyaudio(self):
        """Retry pyaudiowpatch après délai (device USB pas encore prêt au boot)."""
        if not self._running:
            return
        n = getattr(self, '_loopback_retry_count', 1)
        print(f"LiveAudio: retry pyaudiowpatch loopback #{n}…")
        self._log_audio(f"retry pyaudiowpatch #{n}")
        stream = self._try_loopback_pyaudio()
        if stream:
            # Remplacer le stream muet par le vrai stream
            if self._stream:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
            stream.start()
            self._stream = stream
            self._loopback_retry_count = 0
            self._log_audio("retry pyaudiowpatch OK")
        elif n < 3:
            self._loopback_retry_count = n + 1
            QTimer.singleShot(3000, self._retry_loopback_pyaudio)
        else:
            # Tous les retries épuisés → fallback sounddevice Stéréo Mix
            self._log_audio("retry pyaudiowpatch épuisé → fallback sounddevice")
            print("LiveAudio: retries pyaudiowpatch épuisés → fallback sounddevice")
            self.device_info.emit(
                tr("la3_026"))
            self.connection_status.emit('off')
            self._loopback_retry_count = 0

    @staticmethod
    def _log_audio(msg: str):
        """Log dans un fichier texte - visible même depuis l'EXE PyInstaller."""
        try:
            import os, datetime
            log_path = os.path.join(os.path.expanduser('~'), 'mystrow_audio_debug.log')
            with open(log_path, 'a', encoding='utf-8') as f:
                f.write(f"[{datetime.datetime.now():%H:%M:%S}] {msg}\n")
        except Exception:
            pass

    def _try_loopback_pyaudio(self):
        """
        Capture WASAPI loopback via pyaudiowpatch (mode blocking + thread).

        Stratégie : essayer le device loopback par défaut en premier, puis
        tous les autres devices loopback disponibles.  Un "sondage" rapide
        (200 ms) distingue :
          - -9999 immédiat → device ne supporte pas WASAPI loopback (skip)
          - timeout (blocage) → WASAPI OK, pas encore d'audio  (utiliser !)
          - données reçues  → fonctionne parfaitement            (utiliser !)
        """
        try:
            p = _pyaudio_w.PyAudio()
        except Exception as e:
            self._log_audio(f"PyAudio() échoué: {e}")
            return None

        # ── Collecter tous les devices loopback ────────────────────────────
        loopback_devices = []
        try:
            default = p.get_default_wasapi_loopback()
            loopback_devices.append(default)
        except Exception:
            pass
        try:
            for i in range(p.get_device_count()):
                d = p.get_device_info_by_index(i)
                if d.get('isLoopbackDevice') and d not in loopback_devices:
                    loopback_devices.append(d)
        except Exception:
            pass

        if not loopback_devices:
            p.terminate()
            self._log_audio("pyaudiowpatch: aucun device loopback trouvé")
            return None

        # ── Sonder chaque device (timeout 200 ms pour détecter les -9999) ─
        for dev_info in loopback_devices:
            sr   = int(dev_info.get('defaultSampleRate', 48000))
            idx  = dev_info['index']
            name = dev_info.get('name', 'inconnu')
            chunk_size = int(sr * 0.05)

            self._log_audio(f"sonde [{idx}] {name}")

            try:
                pa_stream, ch = _open_loopback(p, idx, dev_info, sr, chunk_size)
            except Exception as e:
                self._log_audio(f"  p.open() échoué: {type(e).__name__}: {e}")
                continue

            # Sondage rapide : lit 1 chunk avec timeout 200 ms
            probe_result = [None]  # None=timeout, bytes=OK, Exception=erreur
            probe_done   = threading.Event()

            def _probe(s=pa_stream, r=probe_result, ev=probe_done):
                try:
                    r[0] = s.read(chunk_size, exception_on_overflow=False)
                except Exception as ex:
                    r[0] = ex
                ev.set()

            threading.Thread(target=_probe, daemon=True, name='PAProbe').start()
            got_data = probe_done.wait(timeout=0.20)

            if got_data and isinstance(probe_result[0], Exception):
                # -9999 ou autre erreur immédiate → device inopérant
                err = probe_result[0]
                self._log_audio(f"  skip {name}: {err}")
                print(f"LiveAudio: skip [{idx}] {name}: {err}")
                try:
                    pa_stream.close()
                except Exception:
                    pass
                continue  # Essayer le suivant

            # Timeout (WASAPI attend audio) OU données reçues → device valide !
            status = "données reçues" if got_data else "WASAPI en attente (OK)"
            self._log_audio(f"  → {name}: {status}")
            print(f"LiveAudio: pyaudiowpatch loopback [{idx}] {name} ({status})")

            self._band_sr = sr
            self.device_info.emit(f"Loopback WASAPI : {name}")
            self.connection_status.emit('connected')
            return _PyAudioLoopbackStream(
                p, pa_stream,
                process_chunk_fn=self._process_chunk,
                update_bands_fn=self._update_bands,
                chunk_size=chunk_size,
                channels=ch,
                has_np=HAS_NP,
            )

        # Tous les devices loopback ont échoué
        p.terminate()
        self._log_audio("pyaudiowpatch: tous les devices loopback ont échoué")
        return None

    def _try_input(self):
        try:
            dev = sd.query_devices(kind='input')
        except Exception as e:
            self._last_input_error = str(e)
            self._log_audio(f"micro : pas d'entrée par défaut ({e})")
            print(f"LiveAudio: micro erreur ({e})")
            return None
        stream = self._open_input_robust(dev.get('index'), dev)
        if stream:
            self.device_info.emit(tr("la3_031", a=dev['name']))
            self.connection_status.emit('connected')
            print(f"LiveAudio: micro → {dev['name']}")
        return stream

    def _open_input_robust(self, dev_idx, dev):
        """Ouvre une entrée audio en essayant plusieurs réglages.

        Une seule tentative (WASAPI, fréquence « par défaut », 2 canaux) ne
        suffit pas : les cartes son pro (Focusrite Scarlett, etc.) refusent
        souvent l'ouverture WASAPI partagée si leur horloge (réglée dans leur
        propre logiciel) ne correspond pas à la fréquence annoncée à Windows,
        ou si un logiciel ASIO / leur panneau tient la carte. Le client ne
        voyait alors que « Aucun micro / entrée ligne détecté », sans la cause.

        Ordre : même périphérique (fréquence par défaut, 48 k, 44,1 k ; stéréo
        puis mono), puis le même nom sur les autres API Windows (DirectSound,
        MME - où le nom est tronqué à 31 caractères). Toutes les erreurs vont
        dans ~/mystrow_audio_debug.log.
        """
        self._last_input_error = ""
        name = (dev or {}).get('name', '').strip()
        cands = []                       # (idx, dev)
        if dev_idx is not None:
            cands.append((dev_idx, dev))
        try:
            all_devs = sd.query_devices()
            apis = sd.query_hostapis()
            prefix = name[:31].lower()
            for i, d in enumerate(all_devs):
                if i == dev_idx or d.get('max_input_channels', 0) < 1:
                    continue
                dn = d.get('name', '').strip().lower()
                if prefix and (dn.startswith(prefix) or prefix.startswith(dn[:31])) and len(dn) >= 8:
                    cands.append((i, d))
            def _api(d):
                try:
                    return apis[d.get('hostapi', 0)].get('name', '')
                except Exception:
                    return ''
        except Exception:
            def _api(d):
                return ''
        if dev_idx is None and dev:
            cands.append((None, dev))

        errors = []
        for idx, d in cands:
            max_ch = int(d.get('max_input_channels', 1) or 1)
            rates = []
            for r in (int(d.get('default_samplerate', 0) or 0), 48000, 44100):
                if r and r not in rates:
                    rates.append(r)
            chans = []
            for c in (min(2, max_ch), 1):
                if c >= 1 and c not in chans:
                    chans.append(c)
            for sr in rates:
                for ch in chans:
                    try:
                        kw = dict(channels=ch, samplerate=sr,
                                  blocksize=int(sr * 0.05), callback=self._audio_cb)
                        if idx is not None:
                            kw['device'] = idx
                        stream = sd.InputStream(**kw)
                    except Exception as e:
                        msg = f"{d.get('name', '?')} [{_api(d)}] {sr} Hz {ch} can. → {e}"
                        errors.append(msg)
                        self._log_audio(f"entrée refusée : {msg}")
                        continue
                    self._band_sr = sr
                    if errors:
                        self._log_audio(
                            f"entrée OUVERTE après {len(errors)} échec(s) : "
                            f"{d.get('name', '?')} [{_api(d)}] {sr} Hz {ch} can.")
                    return stream
        if errors:
            # La 1re erreur (WASAPI, réglage d'origine) est la plus parlante.
            self._last_input_error = str(errors[0]).split('→')[-1].strip()
        return None

    def _try_input_device(self, dev_idx: int):
        """Ouvre un périphérique d'entrée spécifique par son index sounddevice."""
        try:
            dev = sd.query_devices(dev_idx)
            name = dev.get('name', '').lower()
            # Rejeter les ports MIDI qui se glissent dans la liste audio
            if any(kw in name for kw in ('loopmidi', 'loop midi', 'midi', 'iac driver')):
                self.device_info.emit(tr("la3_033", a=dev['name']))
                self.connection_status.emit('off')
                self._start_audio_fallback()
                return None
            stream = self._open_input_robust(dev_idx, dev)
            if stream:
                self.device_info.emit(tr("la3_035", a=dev['name']))
                self.connection_status.emit('connected')
                print(f"LiveAudio: entrée → {dev['name']} (idx {dev_idx})")
            return stream
        except Exception as e:
            print(f"LiveAudio: entrée {dev_idx} erreur ({e})")
            return None

    def _try_loopback_device(self, dev_idx: int):
        """Loopback WASAPI sur un périphérique de sortie spécifique (par nom)."""
        # Récupérer le nom du device depuis sounddevice
        sd_name = ""
        if HAS_SD:
            try:
                sd_name = sd.query_devices(dev_idx).get('name', '').strip()
            except Exception:
                pass

        # Méthode 1 : pyaudiowpatch - matcher le loopback par nom
        if HAS_PYAUDIOWPATCH:
            try:
                pa = _pyaudio_w.PyAudio()
                # Collecter tous les devices loopback disponibles
                loopback_devices = []
                for i in range(pa.get_device_count()):
                    d = pa.get_device_info_by_index(i)
                    if d.get('isLoopbackDevice'):
                        loopback_devices.append((i, d))

                # Chercher le loopback correspondant au device sélectionné (matching partiel)
                loopback_idx = None
                lb_name_found = ""
                if sd_name:
                    # Mots-clés du nom du device (ex: "DDJ-400" → ['DDJ', '400'])
                    keywords = [w for w in sd_name.replace('-', ' ').split() if len(w) >= 3]
                    for lb_idx, lb_info in loopback_devices:
                        lb_n = lb_info.get('name', '')
                        if any(kw.lower() in lb_n.lower() for kw in keywords):
                            loopback_idx = lb_idx
                            lb_name_found = lb_n
                            break

                # Fallback : premier loopback dispo
                if loopback_idx is None and loopback_devices:
                    loopback_idx, lb_d = loopback_devices[0]
                    lb_name_found = lb_d.get('name', '')

                if loopback_idx is not None:
                    lb_info    = pa.get_device_info_by_index(loopback_idx)
                    sr         = int(lb_info.get('defaultSampleRate', 48000))
                    chunk_size = int(sr * 0.05)
                    try:
                        pa_stream, ch = _open_loopback(
                            pa, loopback_idx, lb_info, sr, chunk_size)
                    except Exception as oe:
                        print(f"LiveAudio: p.open loopback erreur ({oe})")
                        pa.terminate()
                        raise
                    self._band_sr = sr
                    display = sd_name or lb_name_found
                    self.device_info.emit(f"Loopback : {display}")
                    self.connection_status.emit('connected')
                    print(f"LiveAudio: loopback → {lb_name_found} (idx {loopback_idx})")
                    return _PyAudioLoopbackStream(
                        pa, pa_stream,
                        process_chunk_fn=self._process_chunk,
                        update_bands_fn=self._update_bands,
                        chunk_size=chunk_size,
                        channels=ch,
                        has_np=HAS_NP,
                    )
                pa.terminate()
            except Exception as e:
                print(f"LiveAudio: loopback pyaudio erreur ({e})")

        # Méthode 2 : sounddevice - tenter capture directe si le device a des canaux entrée
        if HAS_SD and dev_idx >= 0:
            try:
                dev = sd.query_devices(dev_idx)
                sr  = int(dev.get('default_samplerate', 44100))
                ch  = max(1, min(2, int(dev.get('max_input_channels', 0))))
                if ch > 0:
                    self._band_sr = sr
                    self.device_info.emit(f"Capture : {sd_name}")
                    self.connection_status.emit('connected')
                    return sd.InputStream(
                        device=dev_idx, channels=ch, samplerate=sr,
                        blocksize=int(sr * 0.05),
                        callback=self._audio_cb,
                    )
            except Exception as e:
                print(f"LiveAudio: capture sd erreur ({e})")

        self.device_info.emit(tr("la3_039", sd_name=sd_name))
        self.connection_status.emit('off')
        return None

    def _start_audio_fallback(self):
        self._fallback_tmr = QTimer(self)
        self._fallback_tmr.timeout.connect(self._fallback_tick)
        self._fallback_tmr.start(50)

    def _fallback_tick(self):
        if not self._running:
            return
        self._process_chunk(0.0)  # aucun device = silence, pas de faux signal

    # ── Source MIDI Clock ──────────────────────────────────────────────────

    def set_controller_midi(self, handler):
        """MIDIHandler du contrôleur de scène : l'horloge se lit aussi sur SES ports.

        Sous Windows un port MIDI n'accepte qu'un client. Une table DJ utilisée
        comme contrôleur (DJM-2000…) n'a qu'un port, déjà ouvert par le
        MIDIHandler : le rouvrir ici échouait, d'où « horloge OU contrôleur ».
        Le MIDIHandler nous relaie donc les 0xF8 qu'il reçoit (`clock_listener`).
        """
        self._ctrl_midi = handler

    def _ctrl_held_ports(self) -> set:
        h = getattr(self, '_ctrl_midi', None)
        try:
            return set(h.open_input_names()) if h else set()
        except Exception:
            return set()

    def _clock_candidates(self, ports, hint: str):
        """Ports à essayer, du plus probable au moins probable.

        Même priorité qu'avant (port « MyStrow », puis le logiciel détecté, puis
        loopMIDI, puis n'importe quel port), mais en LISTE : si le premier reste
        muet on passe au suivant, au lieu de rester collé au premier port que
        Windows a énuméré. Les ports du contrôleur sont exclus - on les écoute
        déjà par le MIDIHandler.
        """
        held = self._ctrl_held_ports()

        def rank(name):
            low, up = name.lower(), name.upper()
            if 'mystrow' in low:
                return 0
            if hint and hint.lower() in low:
                return 1
            if 'loop' in low:
                return 2
            if any(ex in up for ex in _MIDI_EXCLUDE):
                return 4
            return 3
        ranked = sorted((rank(n), i, n) for i, n in enumerate(ports) if n not in held)
        return [(i, n) for _, i, n in ranked]

    def _clock_list_ports(self):
        """Ports d'entrée, sonde réutilisée (cf. MIDIHandler.scan_ports). None = échec."""
        try:
            if getattr(self, '_clock_probe', None) is None:
                self._clock_probe = _rtmidi.MidiIn()
            return list(self._clock_probe.get_ports())
        except Exception:
            self._clock_probe = None
            return None

    def _close_clock_port(self):
        if self._midi_clock_in:
            try:
                self._midi_clock_in.close_port()
                del self._midi_clock_in
            except Exception:
                pass
        self._midi_clock_in = None
        self._clock_port_name = ""

    def _clock_label(self, name: str) -> str:
        hint = getattr(self, '_clock_hint', '')
        return f"{'Rekordbox' if hint else 'MIDI Clock'} : {name}"

    def _clock_open_next(self, ports) -> bool:
        """Ouvre le prochain port candidat pas encore essayé.

        Rien d'ouvrable : on reste à l'écoute du contrôleur seul (s'il y en a
        un) - c'est le cas d'une DJM branchée en contrôleur, parfaitement
        valable.
        """
        self._close_clock_port()
        for idx, name in self._clock_candidates(ports, self._clock_hint):
            if name in self._clock_tried:
                continue
            self._clock_tried.add(name)
            try:
                port = _rtmidi.MidiIn()
                port.open_port(idx)
            except Exception as e:
                # Tenu par un autre logiciel (rekordbox…) : on passe au suivant.
                self._log_audio(f"MIDI Clock : « {name} » indisponible ({e})")
                continue
            port.ignore_types(sysex=True, timing=False, active_sense=True)
            port.set_callback(lambda event, data=None, n=name: self._midi_clock_cb(event, n))
            self._midi_clock_in = port
            self._clock_port_name = name
            self._clock_port_since = time.monotonic()
            self._log_audio(f"MIDI Clock : écoute de « {name} » (en attente d'horloge…)")
            held = sorted(self._ctrl_held_ports())
            self.device_info.emit(self._clock_label(" + ".join([name] + held)))
            return True
        self._clock_exhausted = True
        held = sorted(self._ctrl_held_ports())
        if held:
            self.device_info.emit(self._clock_label(" + ".join(held)))
            self._log_audio(f"MIDI Clock : écoute du contrôleur seul ({held})")
        elif not ports:
            self.device_info.emit(tr("la3_041"))
            self._log_audio("MIDI Clock : AUCUN port MIDI (IAC en ligne ?)")
        else:
            self.device_info.emit(tr("la3_042", target_name=", ".join(ports)))
        return False

    def _open_midi_clock(self, hint: str = ""):
        if _rtmidi is None:
            self.device_info.emit(tr("la3_040"))
            self._start_beat_timer()
            return
        self._midi_clock_logged = False
        self._midi_ever_beat    = False
        self._clock_hint        = hint
        self._clock_src         = None     # port d'où vient l'horloge, une fois trouvée
        self._clock_tried       = set()
        self._clock_exhausted   = False
        self._clock_port_name   = ""
        self._clock_port_since  = 0.0
        self._clock_next_check  = time.monotonic() + 1.0
        try:
            h = getattr(self, '_ctrl_midi', None)
            if h is not None:
                h.clock_listener = self._midi_clock_cb
            ports = self._clock_list_ports() or []
            self._clock_ports_seen = ports
            self._log_audio(f"MIDI Clock : ports détectés = {ports}")
            self._clock_open_next(ports)
            self.connection_status.emit('waiting')
        except Exception as e:
            self.device_info.emit(tr("la3_046", e=e))
            print(f"LiveAudio: MIDI Clock erreur ({e})")

        # Timer 50ms pour faire avancer le temps entre les beats MIDI
        self._start_beat_timer()

    def _clock_hunt(self):
        """Appelé chaque seconde (thread GUI) par `_midi_beat_tick`.

        - un appareil branché APRÈS le lancement du LIVE est vu ici : avant, la
          liste n'était lue qu'au démarrage et il fallait repasser LIVE → Séquence
          → LIVE ;
        - un port qui reste muet 3 s cède la place au candidat suivant ;
        - une fois l'horloge trouvée ailleurs (sur le contrôleur), notre port ne
          sert plus : on le ferme pour le rendre aux autres logiciels.
        """
        ports = self._clock_list_ports()
        if ports is None:
            return
        src = self._clock_src
        if src is not None:
            if src not in ports:
                self._log_audio(f"MIDI Clock : « {src} » débranché - nouvelle recherche")
                self._clock_src = None
                self._clock_tried = set()
                self._clock_exhausted = False
                self._clock_ports_seen = ports
                self._clock_open_next(ports)
            elif self._midi_clock_in and self._clock_port_name != src:
                self._close_clock_port()
            return
        if ports != self._clock_ports_seen:
            self._log_audio(f"MIDI Clock : ports modifiés = {ports}")
            self._clock_ports_seen = ports
            self._clock_tried = set()
            self._clock_exhausted = False
            self._clock_open_next(ports)
            return
        if self._clock_exhausted:
            return
        if time.monotonic() - self._clock_port_since >= 3.0:
            if not self._clock_open_next(ports):
                # Tout essayé, rien n'émet : on se repose sur le meilleur
                # candidat (comportement d'avant) en attendant que l'émetteur
                # démarre. Plus de rotation tant que les ports ne changent pas.
                self._clock_tried = set()
                self._clock_open_next(ports)
                self._clock_exhausted = True

    def _start_beat_timer(self):
        """Timer 50ms pour avancer _elapsed_ms et le VU mètre (MIDI Clock / VDJ)."""
        self._fallback_tmr = QTimer(self)
        self._fallback_tmr.timeout.connect(self._midi_beat_tick)
        self._fallback_tmr.start(50)

    def _midi_clock_cb(self, event, data=None):
        """Callback rtmidi - 0xF8 = timing clock (24 messages par beat)."""
        if not self._running:
            return
        msg, dt = event
        if not msg:
            return

        if msg[0] != 0xF8:
            return

        # Deux sources possibles (notre port + ceux du contrôleur) : on garde la
        # première qui émet, sinon deux horloges mêlées donneraient un BPM faux.
        src = data or ""
        if self._clock_src is None:
            self._clock_src = src
            self.device_info.emit(self._clock_label(src))
            self._log_audio(f"MIDI Clock : horloge trouvée sur « {src} »")
        elif src != self._clock_src:
            return

        # Diagnostic : confirme (une fois) que l'horloge arrive bien du logiciel DJ
        if not getattr(self, '_midi_clock_logged', False):
            self._midi_clock_logged = True
            self._log_audio("MIDI Clock : premier 0xF8 reçu ✓ (l'émetteur envoie bien)")

        now = time.monotonic()
        if self._last_clock_ts > 0:
            interval = now - self._last_clock_ts
            if 0.001 < interval < 0.5:
                self._clock_intervals.append(interval)
                if len(self._clock_intervals) >= 6:
                    avg = sum(self._clock_intervals) / len(self._clock_intervals)
                    self._bpm = 60.0 / (24.0 * avg) if avg > 0 else 0.0
        self._last_clock_ts = now

        self._clock_ticks += 1
        if self._clock_ticks >= 24:
            self._clock_ticks = 0
            now2 = time.monotonic()
            self.audio_ai.beats.append(self._elapsed_ms)
            self._beat_times.append(now2)
            self._last_beat_ts = now2
            self._pending_beat_energy = 1.0
            self._beat_pending = True
            if not getattr(self, '_midi_ever_beat', True):
                self._midi_ever_beat = True
                self.connection_status.emit('connected')

    def _midi_beat_tick(self):
        """Tick 50ms pour MIDI Clock et VDJ (avance le temps, décroît l'énergie)."""
        if not self._running:
            return

        # Si aucun beat MIDI reçu depuis > 2 s → platine en pause
        if self._source_key in ('midi_clock', 'rekordbox') and self._last_beat_ts > 0:
            since_beat = time.monotonic() - self._last_beat_ts
            if since_beat > 2.0:
                self._pending_beat_energy = 0.0
                self.midi_paused = True
                self.energy_updated.emit(0.0)
                return
        self.midi_paused = False

        if self._source_key in ('midi_clock', 'rekordbox') and _rtmidi is not None:
            now = time.monotonic()
            if now >= getattr(self, '_clock_next_check', 0.0):
                self._clock_next_check = now + 1.0
                try:
                    self._clock_hunt()
                except Exception as e:
                    self._log_audio(f"MIDI Clock : recherche en échec ({e})")

        rms = self._pending_beat_energy
        self._pending_beat_energy = max(0.12, self._pending_beat_energy * 0.78)

        # Simulateur pur si pas de MIDI connecté (fallback)
        if _rtmidi is None and self._source_key in ('midi_clock', 'rekordbox'):
            t = time.monotonic()
            phase = (t % 0.5) / 0.5
            rms = 0.45 + 0.45 * max(0.0, math.sin(phase * 2 * math.pi))
            if phase < 0.04 and self._bpm == 0.0:
                self._bpm = 120.0

        self._process_chunk(rms)

    # ── Source Virtual DJ HTTP ─────────────────────────────────────────────

    # Port du plugin Network Control de VirtualDJ (Config → Extensions → Network Control)
    VDJ_HTTP_PORT = 80

    def _open_vdj_http(self):
        self._vdj_beat_phase = 0.0
        self._vdj_last_bpm   = 0.0
        self._vdj_ever_connected = False
        self._pending_beat_energy = 0.2
        self.device_info.emit(
            f"Virtual DJ : Network Control port {self.VDJ_HTTP_PORT}…")
        self.connection_status.emit('waiting')

        # Timer 50ms → tick énergie + génération beats depuis BPM connu
        self._fallback_tmr = QTimer(self)
        self._fallback_tmr.timeout.connect(self._vdj_tick)
        self._fallback_tmr.start(50)

        # Timer 200ms → polling HTTP BPM
        self._vdj_poll_tmr = QTimer(self)
        self._vdj_poll_tmr.timeout.connect(self._vdj_poll)
        self._vdj_poll_tmr.start(200)

    def _vdj_poll(self):
        """Lit le BPM depuis le plugin Network Control de VirtualDJ.

        Requiert VDJ 2023+, licence Pro, plugin 'Network Control' installé et actif.
        URL : http://127.0.0.1:<port>/query?script=<vdj_script>
        """
        base = f'http://127.0.0.1:{self.VDJ_HTTP_PORT}/query?script='
        # Essayer deck 1, deck 2, puis master clock
        for script_enc in ('deck%201%20currentBPM', 'deck%202%20currentBPM', 'masterBPM'):
            try:
                with urllib.request.urlopen(base + script_enc, timeout=0.15) as resp:
                    text = resp.read().decode('utf-8').strip()
                    bpm  = float(text)
                    if 40.0 <= bpm <= 220.0:
                        self._bpm          = bpm
                        self._vdj_last_bpm = bpm
                        self.device_info.emit(f"Virtual DJ : {bpm:.1f} BPM")
                        if not self._vdj_ever_connected:
                            self._vdj_ever_connected = True
                            self.connection_status.emit('connected')
                        return
            except Exception:
                pass

        if self._vdj_last_bpm == 0.0:
            self.device_info.emit(
                tr("la3_051", VDJ_HTTP_PORT=self.VDJ_HTTP_PORT))
            self.connection_status.emit('waiting')

    def _vdj_tick(self):
        """Tick 50ms pour VDJ : génère les beats depuis le BPM HTTP."""
        if not self._running:
            return
        dt = 0.05
        if self._bpm > 0:
            beat_len = 60.0 / self._bpm
            self._vdj_beat_phase += dt / beat_len
            if self._vdj_beat_phase >= 1.0:
                self._vdj_beat_phase -= 1.0
                now = time.monotonic()
                self.audio_ai.beats.append(self._elapsed_ms)
                self._beat_times.append(now)
                self._last_beat_ts = now
                self._pending_beat_energy = 1.0
                self._beat_pending = True

        rms = self._pending_beat_energy
        self._pending_beat_energy = max(0.12, self._pending_beat_energy * 0.78)
        self._process_chunk(rms)

    # ── Callback audio ─────────────────────────────────────────────────────

    def _audio_cb(self, indata, frames, time_info, status):
        """Callback sounddevice - thread audio (GIL protège les list.append).

        Ce callback s'exécute dans le thread C de PortAudio. Une exception qui
        s'en échappe traverse la frontière C/CFFI et peut faire crasher tout
        MyStrow (access violation) sur certains micros/pilotes → on encapsule
        TOUT le corps et on avale l'erreur (on saute juste ce chunk).
        """
        if not self._running:
            return
        try:
            if indata.ndim < 2 or indata.shape[1] < 1:
                return
            mono = (indata[:, 0] + indata[:, 1]) * 0.5 if indata.shape[1] >= 2 else indata[:, 0]
            raw  = float(((mono * mono).mean()) ** 0.5)
            rms  = raw * 3.0 if raw > 0.0003 else 0.0
            if HAS_NP:
                self._update_bands(mono)
            self._process_chunk(rms)
        except Exception as e:
            print(f"LiveAudio: _audio_cb erreur ignorée ({e})")

    def _update_bands(self, mono):
        """Analyse FFT des bandes fréquentielles depuis le chunk audio brut."""
        n = len(mono)
        if n < 64:
            return
        window = _np.hanning(n)
        spec   = _np.abs(_np.fft.rfft(mono * window))
        freqs  = _np.fft.rfftfreq(n, d=1.0 / self._band_sr)

        def _band_rms(lo, hi):
            mask = (freqs >= lo) & (freqs < hi)
            if not mask.any():
                return 0.0
            return float(_np.sqrt((spec[mask] ** 2).mean())) / max(n * 0.5, 1.0)

        raws = {
            'sub':   _band_rms(20,    80),
            'bass':  _band_rms(80,   300),
            'mids':  _band_rms(300,  3000),
            'highs': _band_rms(3000, 16000),
        }
        for k, v in raws.items():
            self._band_short[k].append(v)
            self._band_long[k].append(v)

        for k in raws:
            long_max = max(self._band_long[k]) if self._band_long[k] else 0.0
            cur      = self._band_short[k][-1] if self._band_short[k] else 0.0
            self._band_norm[k] = min(1.0, cur / max(long_max, 1e-9))

        self._detect_transients()

    def _detect_transients(self):
        """Détecte kick/snare/hihat depuis les spikes de bandes FFT."""
        now = time.monotonic()

        def _spike(band_key, hit_key, threshold, refract):
            if not self._band_long[band_key] or not self._band_short[band_key]:
                return False
            long_avg = sum(self._band_long[band_key]) / len(self._band_long[band_key])
            cur      = self._band_short[band_key][-1]
            if long_avg < 1e-9:
                return False
            return (cur > long_avg * threshold
                    and now - self._last_transient[hit_key] > refract)

        # Kick drum : 20-80 Hz sub-bass - marqueur de beat le plus fiable en EDM/house.
        # refract=0.35 s → max 171 BPM, évite le double-kick (deux spikes rapprochés).
        # En source audio (loopback / mic) : le kick pilote directement le BPM,
        # bien plus précis que la détection RMS full-spectre (snare/hihat polluent).
        if _spike('sub',   'kick',  threshold=1.9, refract=0.35):
            self._last_transient['kick'] = now
            self._pending_transients.append('kick')
            if self._is_audio_source() and not self._manual_bpm:
                self._last_beat_ts = now
                self.audio_ai.beats.append(self._elapsed_ms)
                self._beat_times.append(now)
                self._beat_pending = True
                self._update_bpm()

        if _spike('mids',  'snare', threshold=1.7, refract=0.15):
            self._last_transient['snare'] = now
            self._pending_transients.append('snare')

        if _spike('highs', 'hihat', threshold=1.5, refract=0.08):
            self._last_transient['hihat'] = now
            self._pending_transients.append('hihat')

    # ── Traitement signal (commun à toutes les sources) ────────────────────

    _MAX_ENERGY_FRAMES = 18000   # 15 min à 50 ms/chunk
    _TRIM_TO           = 9000    # garder 7.5 min après trim

    @property
    def show_ms(self) -> int:
        """Temps du show (ms) pour le rendu : ne recule JAMAIS.

        `_elapsed_ms` indexe `energy_map` / `beats` et recule donc de 450 s à
        chaque trim (~16 min de Live, puis toutes les ~8 min). Le rendu de
        main_window pose des échéances absolues (flash / strobe jusqu'à t,
        changement de motif à t) : avec `_elapsed_ms`, elles se retrouvaient
        7 min 30 dans le futur - blanc ou strobe tenu, lumières figées, qu'on
        ne débloquait qu'en changeant de mode IA (client, 06/12/2026).
        """
        return self._elapsed_ms + self._trimmed_ms

    def _trim_if_needed(self):
        """Borne energy_map et beats pour éviter une croissance infinie."""
        em = self.audio_ai.energy_map
        n  = len(em)
        if n <= self._MAX_ENERGY_FRAMES:
            return
        trim_n  = n - self._TRIM_TO
        trim_ms = trim_n * 50
        del em[:trim_n]
        self.audio_ai.beats = [b - trim_ms for b in self.audio_ai.beats if b >= trim_ms]
        self._elapsed_ms   -= trim_ms
        self._trimmed_ms   += trim_ms   # `show_ms` continue, lui, sans à-coup
        # Soft reset des indices de beat (transition ~1 bar)
        self.audio_ai._last_beat_idx   = len(self.audio_ai.beats) - 1
        self.audio_ai._beat_group_count = max(0, self.audio_ai._beat_group_count - trim_n)
        print(f"LiveAudio: trim {trim_n} frames ({trim_ms//1000}s) - {len(em)} restants")

    def _process_chunk(self, rms: float):
        """Met à jour energy_map, détecte beats, section, avance le temps."""
        self._rms_history.append(rms)

        # Floor à 0.001 - laisse la normalisation adapter les signaux loopback faibles
        local_max = max(max(self._rms_history) if self._rms_history else 0.01, 0.001)
        norm      = min(1.0, rms / local_max)

        self._norm_history.append(norm)
        self.audio_ai.energy_map.append(norm)
        self._elapsed_ms += 50

        # Trim tous les 1000 chunks (~50 s)
        if len(self.audio_ai.energy_map) % 1000 == 0:
            self._trim_if_needed()

        self.energy_updated.emit(min(100.0, norm * 100.0))

        # ── Mise à jour section (machine d'états avec vote) ───────────────
        self._section_votes.append(self._detect_section_live())
        if len(self._section_votes) >= 4:
            counts = {}
            for s in self._section_votes:
                counts[s] = counts.get(s, 0) + 1
            dominant = max(counts, key=counts.get)
            if counts[dominant] >= 4:
                self._section_state = dominant

        # ── Détection de beat (audio seulement - MIDI/VDJ ont leur propre) ─
        if self._is_audio_source() and len(self._rms_history) >= 12:
            now = time.monotonic()
            # Si numpy dispo, le kick FFT (_detect_transients) pilote le BPM.
            # La détection RMS full-spectre (snare/hihat/voix) reste en fallback
            # uniquement si aucun kick n'a été détecté depuis 4 s (musique sans kick).
            _kick_recent = HAS_NP and (now - self._last_transient['kick']) < 4.0
            if not _kick_recent:
                avg       = sum(self._rms_history) / len(self._rms_history)
                # Seuil plus élevé qu'avant pour réduire les faux positifs (snare / hihat)
                # Base 2.0 ± sensibilité (1.7 à 2.35)
                threshold = avg * (2.0 + (self._sensitivity - 0.5) * 0.7)
                # gap min 340–430 ms → max ~176 BPM ; évite détection en double-temps
                min_gap   = 0.43 - self._nervosity * 0.09
                # norm > 0.20 : ignorer les beats fantômes en quasi-silence
                if norm > threshold and norm > 0.20 and (now - self._last_beat_ts) > min_gap:
                    self._last_beat_ts = now
                    self.audio_ai.beats.append(self._elapsed_ms)
                    self._beat_times.append(now)
                    self._beat_pending = True
                    self._update_bpm()

    # Fenêtre au-delà de laquelle l'absence de temps compte comme un silence.
    # 2,5 s = 5 temps à 120 BPM : couvre un break court sans éteindre la salle.
    _BEAT_ALIVE_S = 2.5

    def beats_recent(self) -> bool:
        """True si un temps a été détecté il y a moins de `_BEAT_ALIVE_S`."""
        ts = self._last_beat_ts or 0.0
        return ts > 0.0 and (time.monotonic() - ts) < self._BEAT_ALIVE_S

    def _detect_section_live(self) -> str:
        """Détecte la section musicale depuis l'historique d'énergie normalisée."""
        h = self._norm_history
        n = len(h)
        if n < 10:
            return 'quiet'

        # Gate de silence absolu : si le signal brut moyen est quasi nul → silence.
        # SAUF si des temps arrivent encore : un micro de portable posé loin de
        # l'enceinte reste sous 0.01 en absolu alors que la détection de beat
        # (relative) bat parfaitement la mesure. Sans cette garde, Musical IA
        # passait en « quiet » et éteignait tout en pleine musique (client
        # César, MacBook + micro intégré, 14/11/2026).
        if self._rms_history and not self.beats_recent():
            recent_raw = list(self._rms_history)[-20:]
            if sum(recent_raw) / len(recent_raw) < 0.01:
                return 'quiet'

        curr = sum(list(h)[-10:]) / 10          # 500 ms courant
        long = sum(h) / n                        # ~4 s moyen
        past = sum(list(h)[-40:-20]) / 20 if n >= 40 else long  # 2 s passés

        jump  = curr - long    # saut d'énergie vs moyenne longue
        trend = curr - past    # tendance récente

        if jump > 0.26 and curr > 0.55:
            return 'drop'
        if curr > 0.55 and long > 0.48:
            return 'high'
        if trend > 0.11 and curr > 0.30:
            return 'build'
        if curr < 0.18:
            return 'quiet'
        return 'verse'

    def _update_bpm(self):
        if self._manual_bpm:
            return
        if len(self._beat_times) < 4:
            return

        # Intervalles bruts entre les derniers beats (fenêtre 8 derniers)
        recent = list(self._beat_times)[-8:]
        raw_ivs = [recent[i+1] - recent[i] for i in range(len(recent)-1)]

        # Plage DJ : 60–185 BPM = 0.32–1.0 s
        valid = [iv for iv in raw_ivs if 0.32 < iv < 1.0]
        if len(valid) < 3:
            return

        # ── Clustering : trouver l'intervalle dominant ────────────────────
        # On cherche le cluster le plus dense dans ±15 % autour de chaque valeur.
        # Évite que quelques faux positifs à 0.4 s tirent la médiane vers 149 BPM
        # quand le vrai beat est à 0.49 s (122 BPM).
        best_center, best_count = valid[0], 0
        for candidate in valid:
            count = sum(1 for iv in valid if abs(iv - candidate) / candidate < 0.15)
            if count > best_count:
                best_count, best_center = count, candidate

        # Moyenne des intervalles dans ce cluster
        cluster = [iv for iv in valid if abs(iv - best_center) / best_center < 0.15]
        median_iv = sum(cluster) / len(cluster)

        new_bpm = 60.0 / median_iv

        # Correction octave : si new_bpm est ~2× ou ~0.5× le BPM courant, recadrer
        if self._bpm > 0:
            ratio = new_bpm / self._bpm
            if 1.8 < ratio < 2.2:
                new_bpm /= 2.0   # double détection → diviser par 2
            elif 0.45 < ratio < 0.56:
                new_bpm *= 2.0   # demi détection → multiplier par 2

        # Lissage adaptatif : plus lent si la différence est grande (stabilise l'affichage)
        if self._bpm > 0:
            diff_pct = abs(new_bpm - self._bpm) / self._bpm
            alpha    = 0.25 if diff_pct < 0.08 else 0.12   # conservateur si grand écart
            self._bpm = self._bpm * (1.0 - alpha) + new_bpm * alpha
        else:
            self._bpm = new_bpm

    # ── Émission état lumière (thread Qt, 40 ms) ───────────────────────────

    def _emit_state(self):
        if not self._running or self._elapsed_ms == 0:
            return
        state = self.audio_ai.get_state_at(
            self._elapsed_ms, 0, max_dimmers=self._max_dimmers,
            accent_groups=self._accent_groups)
        state['section'] = self._section_state
        state['bands']   = dict(self._band_norm)
        # Transitoires AVANT l'état : `_on_live_transient` pose les fenêtres de
        # flash (contre / flash / strobe) que `_apply_live_state` rend aussitôt.
        # Dans l'ordre inverse, le flash d'un kick ne partait qu'au tick suivant :
        # 25 ms de retard systématique sur la grosse caisse (client, 26/11/2026 :
        # « effets légèrement en retard sur la musique »).
        for t in self._pending_transients:
            self.transient_hit.emit(t)
        self._pending_transients.clear()
        if self._beat_pending:
            self._beat_pending = False
            self.beat_detected.emit()
        self.state_ready.emit(state)
        self.status_updated.emit(self._bpm, self._section_state)


class SoftwareDetector(QObject):
    """Détecte en temps réel les logiciels DJ/audio tournant sur le système.

    Interroge la liste des processus toutes les 2 secondes via tasklist (Windows).
    Émet software_changed(display_name, source_key) quand l'état change.
    display_name/source_key sont vides ("", "") quand aucun logiciel n'est détecté.
    """

    software_changed = Signal(str, str)  # (display_name, source_key)
    _scanned         = Signal(str, str)  # résultat du thread → thread Qt

    # (mot-clé dans le nom de l'exe, nom affiché, clé source LiveModePanel, priorité)
    # Tous mappés sur loopback : capture l'audio en sortie sans config requise.
    # Les sources "Virtual DJ" (HTTP) et "Rekordbox" (MIDI) restent dispo manuellement.
    _KNOWN = [
        ("virtualdj",   "Virtual DJ",    "loopback",    10),
        ("rekordbox",   "Rekordbox",     "loopback",     9),
        ("traktor",     "Traktor",       "loopback",     8),
        ("serato",      "Serato DJ",     "loopback",     7),
        ("ableton",     "Ableton Live",  "loopback",     6),
        ("mixxx",       "Mixxx",         "loopback",     5),
        ("fl64",        "FL Studio",     "loopback",     4),
        ("spotify",     "Spotify",       "loopback",     3),
        ("deezer",      "Deezer",        "loopback",     2),
        ("vlc",         "VLC",           "loopback",     1),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_name   = ""
        self._current_src    = ""
        self._busy           = False
        self._first          = True
        self._scanned.connect(self._on_scanned, Qt.QueuedConnection)
        self._timer          = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(2000)
        self._poll()

    @property
    def detected_name(self) -> str:
        return self._current_name

    @property
    def detected_source(self) -> str:
        return self._current_src

    def _poll(self):
        """Lance un relevé dans un thread.

        `tasklist` prend 0,8 à 1,8 s : appelé dans le thread Qt, il figeait
        l'interface ET l'envoi DMX toutes les 2 s pendant tout le LIVE, et
        retardait d'autant son lancement (mesuré le 23/12/2026).
        """
        if self._busy or sys.platform != "win32":
            return
        self._busy = True

        def _releve():
            res = self._scan()
            try:
                self._scanned.emit(*res)
            except RuntimeError:
                pass        # application en cours de fermeture
        threading.Thread(target=_releve, daemon=True, name='TasklistScan').start()

    def _on_scanned(self, name, src):
        self._busy = False
        if not self._timer.isActive():
            return          # LIVE quitté pendant le relevé
        if self._first:
            # Logiciel déjà ouvert au 1er relevé : on n'écrase pas la source
            # choisie par l'utilisateur (comportement d'origine).
            self._first = False
            self._current_name, self._current_src = name, src
            return
        if (name, src) != (self._current_name, self._current_src):
            self._current_name = name
            self._current_src  = src
            self.software_changed.emit(name, src)

    def _scan(self):
        """Retourne (display_name, source_key) du logiciel prioritaire détecté."""
        if sys.platform != "win32":
            return ("", "")
        try:
            result = subprocess.run(
                ["tasklist", "/fo", "CSV", "/nh"],
                capture_output=True, text=True, timeout=2,
                creationflags=0x08000000,   # CREATE_NO_WINDOW
            )
            if result.returncode != 0:
                return ("", "")

            running_exes = set()
            for line in result.stdout.splitlines():
                if line.startswith('"'):
                    parts = line.split('"')
                    if len(parts) > 1:
                        running_exes.add(parts[1].lower())

            best_name, best_src, best_prio = "", "", -1
            for keyword, name, src, prio in self._KNOWN:
                if any(keyword in exe for exe in running_exes) and prio > best_prio:
                    best_name, best_src, best_prio = name, src, prio

            return (best_name, best_src)
        except Exception:
            return ("", "")

    def force_check(self):
        """Forcer un check immédiat (utile au démarrage du mode LIVE)."""
        self._poll()

    def stop(self):
        self._timer.stop()
