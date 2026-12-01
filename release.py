import subprocess
import sys
import re
import shutil
import hashlib
import json
import time
import urllib.request
import urllib.error
from pathlib import Path

# ------------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------------

def _find_project_dir():
    # Embarque dans l'exe AdminPanel, __file__ pointe dans dist\AdminPanel\_internal :
    # on remonte depuis l'exe jusqu'au dossier projet (celui qui contient installer\maestro.iss).
    if getattr(sys, "frozen", False):
        for d in Path(sys.executable).resolve().parents:
            if (d / "installer" / "maestro.iss").exists() and (d / "core.py").exists():
                return d
    return Path(__file__).resolve().parent

BASE_DIR = _find_project_dir()
CONFIG_FILE = BASE_DIR / "core.py"
ISS_FILE = BASE_DIR / "installer" / "maestro.iss"
DESKTOP = Path.home() / "Desktop"

# ------------------------------------------------------------------
# UTIL
# ------------------------------------------------------------------

def run(cmd, allow_fail=False):
    print(f"\n>>> {cmd}")
    result = subprocess.run(cmd, shell=True)
    if result.returncode != 0 and not allow_fail:
        print("Erreur detectee. Arret.")
        sys.exit(1)

# Vieux brouillons de patch jamais exécutés par l'appli (cassés exprès, à ignorer)
_SYNTAX_IGNORE_FILES = {"_build_repl.py", "_replacement.py"}
_SYNTAX_IGNORE_DIRS = {".git", ".claude", "venv", ".venv", "node_modules",
                       "build", "dist", "__pycache__", "mobile"}


def check_python_syntax():
    """Compile tous les .py du projet : une seule erreur de syntaxe = release
    bloquée (la 3.2.15 est partie avec un fichier cassé → appli impossible à
    ouvrir, même pas le splash)."""
    import os
    errors = []
    count = 0
    for root, dirs, files in os.walk(BASE_DIR):
        dirs[:] = [d for d in dirs if d not in _SYNTAX_IGNORE_DIRS]
        for name in files:
            if not name.endswith(".py") or name in _SYNTAX_IGNORE_FILES:
                continue
            path = Path(root) / name
            count += 1
            try:
                src = path.read_text(encoding="utf-8")
                compile(src, str(path), "exec")
            except SyntaxError as e:
                errors.append(f"{path.relative_to(BASE_DIR)}:{e.lineno} : {e.msg}")
            except (UnicodeDecodeError, ValueError) as e:
                errors.append(f"{path.relative_to(BASE_DIR)} : {e}")
    if errors:
        print("\n!!! ERREUR DE SYNTAXE - RELEASE BLOQUEE !!!")
        for err in errors:
            print("  " + err)
        sys.exit(1)
    print(f"Syntaxe OK ({count} fichiers .py)")


def get_current_version():
    content = CONFIG_FILE.read_text(encoding="utf-8")
    match = re.search(r'VERSION\s*=\s*"(.*?)"', content)
    return match.group(1) if match else None

def bump_version(current):
    """Auto-increment patch version: 2.5.3 -> 2.5.4, 3.1.99 -> 3.2.1"""
    parts = current.split(".")
    patch = int(parts[-1]) + 1
    if patch > 99 and len(parts) >= 2:
        parts[-2] = str(int(parts[-2]) + 1)
        patch = 1
    parts[-1] = str(patch)
    return ".".join(parts)

def update_version(new_version):
    # Update core.py
    content = CONFIG_FILE.read_text(encoding="utf-8")
    content = re.sub(
        r'VERSION\s*=\s*"(.*?)"',
        f'VERSION = "{new_version}"',
        content,
    )
    CONFIG_FILE.write_text(content, encoding="utf-8")

    # Update installer .iss
    iss_content = ISS_FILE.read_text(encoding="utf-8")
    iss_content = re.sub(
        r'AppVersion=.*',
        f'AppVersion={new_version}',
        iss_content,
    )
    ISS_FILE.write_text(iss_content, encoding="utf-8")

# ------------------------------------------------------------------
# BUILD LOCAL EXE
# ------------------------------------------------------------------

def generate_sig_file(exe_path):
    """Genere MyStrow.exe.sig (hash SHA256 + signature Ed25519)"""
    sha256 = hashlib.sha256()
    with open(exe_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            sha256.update(chunk)
    exe_hash = sha256.hexdigest()

    signature = ""
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        _KS = b"MC4CAQAwBQYDK2VwBCIEIO4dq7bapt3BQlEKe5aYxrP0aH9KbiN/Xdc/oij6uMQm"
        pem = b"-----BEGIN PRIVATE KEY-----\n" + _KS + b"\n-----END PRIVATE KEY-----\n"
        private_key = load_pem_private_key(pem, password=None)
        signature = private_key.sign(exe_hash.encode()).hex()
    except Exception as e:
        print(f"Avertissement: signature .sig non generee ({e})")

    sig_path = Path(str(exe_path) + ".sig")
    sig_path.write_text(json.dumps({"hash": exe_hash, "signature": signature}))
    print(f"Fichier .sig genere : {sig_path}")
    return sig_path


def _fetch_custom_fixtures_bundle():
    """
    Recupere les fixtures Firestore (`gdtf_fixtures`) et genere
    fixtures_bundle_custom.json.gz a cote de release.py.

    Delegue a generate_custom_fixtures_bundle.py : le meme script tourne dans
    les jobs CI Windows et macOS, ou il n a besoin d aucun identifiant (la
    collection est en lecture publique). Le jeton local est passe quand on en
    a un, sans etre requis. Non bloquant : un bundle vide, jamais un build
    interrompu.
    """
    print("")
    print("--- Fetch fixtures Firestore -> fixtures_bundle_custom.json.gz ---")
    token = None
    try:
        import sys as _sys
        _sys.path.insert(0, str(BASE_DIR))
        try:
            from license_manager import get_current_id_token
            token = get_current_id_token()
        except Exception:
            token = None
        import generate_custom_fixtures_bundle as _gcf
        _gcf.build(BASE_DIR / "fixtures_bundle_custom.json.gz", token)
    except Exception as e:
        print(f"AVERTISSEMENT: bundle fixtures non genere ({e}).")


def _fetch_controller_bundle():
    """
    Récupère les profils de contrôleurs MIDI approuvés (`controller_profiles`)
    et génère controllers_bundle.json.gz à côté de release.py.

    Délégué à generate_controllers_bundle.py : le même script tourne dans les
    jobs CI, où il n'a besoin d'aucun identifiant (la collection est en lecture
    publique). Non bloquant, comme son jumeau des fixtures.
    """
    print("\n--- Fetch profils de contrôleurs Firestore → controllers_bundle.json.gz ---")
    try:
        import sys as _sys
        _sys.path.insert(0, str(BASE_DIR))
        import generate_controllers_bundle as _gcb
        _gcb.build(BASE_DIR / "controllers_bundle.json.gz")
    except Exception as e:
        print(f"AVERTISSEMENT: catalogue de contrôleurs non généré ({e}).")


def build_local_installer(version):
    print("\n========== BUILD INSTALLEUR LOCAL ==========")
    dist_exe = BASE_DIR / "dist" / "MyStrow" / "MyStrow.exe"
    installer_out = BASE_DIR / "installer" / "installer_output" / "MyStrow_Setup.exe"

    # 1) Fetch fixtures Firestore → bundle embarqué dans l'exe
    _fetch_custom_fixtures_bundle()
    _fetch_controller_bundle()

    # 3) Nettoyage des anciens builds
    for d in ["dist", "build"]:
        p = BASE_DIR / d
        if p.exists():
            shutil.rmtree(p)

    # 4) Build EXE via un .bat execute par cmd.exe (contourne MINGW64)
    print("\n--- PyInstaller ---")
    python_win = sys.executable.replace("/", "\\")
    base_win = str(BASE_DIR).replace("/", "\\")

    _custom_bundle = BASE_DIR / "fixtures_bundle_custom.json.gz"
    _custom_bundle_flag = (
        f"--add-data \"fixtures_bundle_custom.json.gz;.\" "
        if _custom_bundle.exists() else ""
    )

    # Profils de contrôleurs approuvés en modération. Absent, l'exe se construit
    # quand même : la bibliothèque communautaire reste accessible à la demande.
    _ctrl_bundle = BASE_DIR / "controllers_bundle.json.gz"
    _ctrl_bundle_flag = (
        f"--add-data \"controllers_bundle.json.gz;.\" "
        if _ctrl_bundle.exists() else ""
    )

    # ffmpeg embarqué (décodage audio robuste sans dépendance PATH côté client).
    # Poser ffmpeg.exe à la racine du repo ; s'il est absent, on n'échoue pas
    # (repli PATH/miniaudio/Qt) mais on prévient car c'est le décodeur le plus sûr.
    _ffmpeg_bin = BASE_DIR / "ffmpeg.exe"
    _ffmpeg_flag = f"--add-binary \"ffmpeg.exe;.\" " if _ffmpeg_bin.exists() else ""
    if not _ffmpeg_bin.exists():
        print("⚠️  ffmpeg.exe absent de la racine - l'exe n'embarquera PAS ffmpeg "
              "(analyse audio sur repli miniaudio/Qt). Voir README pour l'ajouter.")

    bat_path = BASE_DIR / "_build_tmp.bat"
    bat_path.write_text(
        f"@echo off\n"
        f"cd /d \"{base_win}\"\n"
        f"\"{python_win}\" -m PyInstaller "
        f"--onedir --windowed "
        f"--icon=mystrow.ico "
        f"--add-data \"logo.png;.\" --add-data \"boitier_1an.png;.\" --add-data \"boitier_2mois.png;.\" "
        f"--add-data \"mystrow.ico;.\" "
        f"--add-data \"fixtures_qlcplus.json;.\" "
        f"--add-data \"plan_3d_web.html;.\" "
        # Three.js vendorisé : importé par chemin relatif au HTML. Sans lui, la
        # fenêtre 3D reste bloquée sur « Chargement Three.js… » (échec muet).
        f"--add-data \"vendor/three;vendor/three\" "
        # Décors 3D des scènes par défaut. Absents, les presets à modèle (« Scène
        # de concert », « Scène couverte ») retombent silencieusement sur une
        # scène vide : _push_scene_glb n'ecrit que sur stdout, invisible en
        # --windowed. Ne vit que dans MyStrow.spec sinon.
        f"--add-data \"scenes3d;scenes3d\" "
        # Interface tablette (PWA statique servie par tablet_server.py). SANS ces
        # fichiers dans l'exe, le serveur renvoie « Not found: tablet/index.html » (404).
        f"--add-data \"tablet/index.html;tablet\" "
        f"--add-data \"tablet/manifest.json;tablet\" "
        f"--add-data \"tablet/sw.js;tablet\" "
        f"--add-data \"tablet/fonts;tablet/fonts\" "
        f"--add-binary \"ftd2xx.dll;.\" "
        f"{_ffmpeg_flag}"
        f"{_custom_bundle_flag}"
        f"{_ctrl_bundle_flag}"
        f"--name=MyStrow "
        f"--paths=\"{base_win}\" "
        f"--hidden-import=rtmidi "
        f"--hidden-import=rtmidi._rtmidi "
        f"--collect-all rtmidi "
        f"--collect-all sounddevice "
        f"--collect-all _sounddevice_data "
        f"--collect-all pyaudiowpatch "
        # Assistant masqué (25/11/2026) : dictée et modèle hors de l'installeur.
        f"--exclude-module=faster_whisper --exclude-module=ctranslate2 --exclude-module=av --exclude-module=tokenizers --exclude-module=onnxruntime --exclude-module=llama_cpp "
        # pygame = pilote de manette (pan/tilt au stick). collect-all embarque
        # les binaires SDL2, sinon pygame._sdl2.controller casse dans l'exe.
        f"--collect-all pygame "
        f"--hidden-import=pygame._sdl2.controller "
        f"--hidden-import=numpy "
        f"--hidden-import=miniaudio "
        f"--hidden-import=node_connection "
        f"--hidden-import=brad_diagnostic "
        f"--hidden-import=streamdeck_api "
        # Import d'un patch QLC+/CSV : les deux modules ne sont importes
        # qu'a la demande, dans le corps de _import_foreign.
        f"--hidden-import=patch_import "
        f"--hidden-import=patch_import_ui "
        # « Créer votre fixture via IA » : importé dans le corps du handler.
        f"--hidden-import=fixture_ai_prompt "
        f"--hidden-import=artnet_dmx "
        f"--hidden-import=firebase_config "
        f"--collect-all certifi "
        f"--collect-all cryptography "
        f"--collect-all serial "
        # Annonce Bonjour du serveur tablette (découverte par l'app des stores).
        f"--collect-all zeroconf "
        f"--collect-all ifaddr "
        f"--hidden-import=serial.tools.list_ports "
        f"--collect-all ftd2xx "
        f"--hidden-import=ftd2xx "
        f"--hidden-import=ftd2xx.defines "
        f"--noupx "
        f"--noconfirm main.py\n"
    )

    # PyInstaller en ligne de commande RÉÉCRIT MyStrow.spec (spec minimal, sans
    # BUNDLE macOS ni données) : commité par la release, il a cassé le build Mac
    # de la 3.2.25 (01/12/2026, aucun .app produit). Le spec suivi est restauré.
    spec_path = BASE_DIR / "MyStrow.spec"
    spec_avant = spec_path.read_bytes() if spec_path.exists() else None
    try:
        result = subprocess.run(
            ["cmd.exe", "/c", str(bat_path).replace("/", "\\")],
            cwd=str(BASE_DIR),
        )
    finally:
        if spec_avant is not None:
            spec_path.write_bytes(spec_avant)
    bat_path.unlink(missing_ok=True)

    if result.returncode != 0:
        print("ERREUR PyInstaller. Arret.")
        sys.exit(1)

    if not dist_exe.exists():
        print("ERREUR: MyStrow.exe non trouve apres PyInstaller.")
        sys.exit(1)

    # Signer MyStrow.exe avant de l'embarquer dans l'installeur
    sign_exe(dist_exe)

    # Generer le fichier .sig (requis par check_exe_integrity)
    generate_sig_file(dist_exe)

    # 3) Génération des icônes StreamDeck
    print("\n--- Icônes StreamDeck ---")
    gen_icons = BASE_DIR / "streamdeck_plugin" / "generate_icons.py"
    if gen_icons.exists():
        result_icons = subprocess.run(
            [sys.executable, str(gen_icons)],
            cwd=str(BASE_DIR / "streamdeck_plugin"),
        )
        if result_icons.returncode != 0:
            print("AVERTISSEMENT: Génération icônes StreamDeck échouée (non bloquant).")
    else:
        print("AVERTISSEMENT: generate_icons.py introuvable, icônes StreamDeck ignorées.")

    # 4) Build installeur avec Inno Setup
    print("\n--- Inno Setup ---")
    iscc_paths = [
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe",
        "ISCC",  # si dans le PATH
    ]
    iscc = next((p for p in iscc_paths if Path(p).exists() or p == "ISCC"), None)
    if not iscc:
        print("ERREUR: Inno Setup (ISCC.exe) introuvable.")
        sys.exit(1)

    result = subprocess.run(
        f'"{iscc}" installer\\maestro.iss',
        shell=True, cwd=BASE_DIR
    )
    if result.returncode != 0:
        print("ERREUR Inno Setup. Arret.")
        sys.exit(1)

    if not installer_out.exists():
        print("ERREUR: MyStrow_Setup.exe non trouve apres Inno Setup.")
        sys.exit(1)

    # Signer l'installeur lui-même
    sign_exe(installer_out, description="MyStrow Setup")

    # 4) Copie de l'installeur sur le Bureau
    dest = DESKTOP / f"MyStrow_Setup_{version}.exe"
    shutil.copy2(installer_out, dest)
    print(f"\nInstalleur copie sur le bureau : {dest}")


def build_admin_panel_exe():
    print("\n========== BUILD ADMIN PANEL EXE ==========")
    dist_exe = BASE_DIR / "dist" / "MyStrow_Admin.exe"

    # Nettoyage partiel (garder dist si MyStrow.exe deja build)
    build_dir = BASE_DIR / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)

    print("\n--- PyInstaller (admin_panel) ---")
    python_win = sys.executable.replace("/", "\\")
    base_win = str(BASE_DIR).replace("/", "\\")

    bat_path = BASE_DIR / "_build_admin_tmp.bat"
    bat_path.write_text(
        f"@echo off\n"
        f"cd /d \"{base_win}\"\n"
        f"\"{python_win}\" -m PyInstaller "
        f"--onefile --windowed "
        f"--icon=mystrow.ico "
        f"--add-data \"logo.png;.\" "
        f"--add-data \"mystrow.ico;.\" "
        f"--name=MyStrow_Admin "
        f"--paths=\"{base_win}\" "
        f"--hidden-import=firebase_admin "
        f"--hidden-import=firebase_admin.credentials "
        f"--hidden-import=firebase_admin.auth "
        f"--hidden-import=firebase_admin._auth_utils "
        f"--hidden-import=firebase_admin._http_client "
        f"--hidden-import=google.auth "
        f"--hidden-import=google.auth.transport.requests "
        f"--hidden-import=google.oauth2 "
        f"--hidden-import=google.oauth2.service_account "
        f"--hidden-import=google.cloud.firestore "
        f"--hidden-import=google.cloud.storage "
        f"--hidden-import=smtp_config "
        f"--hidden-import=_socket "
        f"--hidden-import=socket "
        f"--collect-all firebase_admin "
        f"--collect-all google.auth "
        f"--collect-all google.cloud "
        f"--noconfirm admin_panel.py\n"
    )

    # PyInstaller en ligne de commande RÉÉCRIT MyStrow.spec (spec minimal, sans
    # BUNDLE macOS ni données) : commité par la release, il a cassé le build Mac
    # de la 3.2.25 (01/12/2026, aucun .app produit). Le spec suivi est restauré.
    spec_path = BASE_DIR / "MyStrow.spec"
    spec_avant = spec_path.read_bytes() if spec_path.exists() else None
    try:
        result = subprocess.run(
            ["cmd.exe", "/c", str(bat_path).replace("/", "\\")],
            cwd=str(BASE_DIR),
        )
    finally:
        if spec_avant is not None:
            spec_path.write_bytes(spec_avant)
    bat_path.unlink(missing_ok=True)

    if result.returncode != 0:
        print("ERREUR PyInstaller admin_panel. Arret.")
        sys.exit(1)

    if not dist_exe.exists():
        print("ERREUR: MyStrow_Admin.exe non trouve apres PyInstaller.")
        sys.exit(1)

    # Copie sur le Bureau
    dest = DESKTOP / "MyStrow_Admin.exe"
    shutil.copy2(dist_exe, dest)
    print(f"\nAdmin panel copie sur le bureau : {dest}")
    print("IMPORTANT: Placer service_account.json dans le meme dossier que l'exe.")


# ------------------------------------------------------------------
# SUIVI GITHUB ACTIONS
# ------------------------------------------------------------------

GITHUB_REPO = "nprieto-ext/MAESTRO"


def _gh_api(path):
    """Appel API GitHub (sans auth, limite 60 req/h)"""
    url = f"https://api.github.com/repos/{GITHUB_REPO}{path}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "MyStrow-Release"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def _watch_github_actions(version):
    from datetime import datetime
    tag = f"v{version}"
    ICONS = {"queued": "⏳", "in_progress": "🔄"}
    CONCLUSION_ICONS = {"success": "✅", "failure": "❌", "cancelled": "⚠️",
                        "skipped": "⏭️", None: "🔄"}

    print("\nAttente du démarrage de GitHub Actions", end="", flush=True)

    # Attendre que le workflow apparaisse (max 60s)
    run_id = None
    for _ in range(30):
        time.sleep(2)
        data = _gh_api("/actions/runs?event=push&per_page=10")
        if data:
            for wr in data.get("workflow_runs", []):
                commit_msg = wr.get("head_commit", {}).get("message", "")
                if wr.get("name") == "Build & Release" and version in commit_msg:
                    run_id = wr["id"]
                    break
            if not run_id:
                for wr in data.get("workflow_runs", []):
                    if wr.get("name") == "Build & Release" and wr.get("status") in ("queued", "in_progress"):
                        run_id = wr["id"]
                        break
        if run_id:
            break
        print(".", end="", flush=True)

    if not run_id:
        print(f"\n\nImpossible de trouver le workflow. Suivi manuel :")
        print(f"  https://github.com/{GITHUB_REPO}/actions")
        return

    print(f"\n\nWorkflow démarré → https://github.com/{GITHUB_REPO}/actions/runs/{run_id}\n")

    last_jobs_state = {}
    spinner = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    spin_i = 0

    while True:
        time.sleep(5)

        run_data = _gh_api(f"/actions/runs/{run_id}")
        if not run_data:
            continue

        status     = run_data.get("status", "")
        conclusion = run_data.get("conclusion")

        jobs_data = _gh_api(f"/actions/runs/{run_id}/jobs")
        jobs = jobs_data.get("jobs", []) if jobs_data else []

        jobs_state = {j["name"]: (j["status"], j.get("conclusion")) for j in jobs}
        if jobs_state != last_jobs_state:
            print(f"  Build & Release  {spinner[spin_i % len(spinner)]}")
            for job in jobs:
                name    = job["name"]
                jstatus = job["status"]
                jconc   = job.get("conclusion")
                if jstatus == "completed":
                    icon = CONCLUSION_ICONS.get(jconc, "❓")
                else:
                    icon = ICONS.get(jstatus, "⏳")
                duration = ""
                if jstatus == "completed" and job.get("started_at") and job.get("completed_at"):
                    t1 = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
                    t2 = datetime.fromisoformat(job["completed_at"].replace("Z", "+00:00"))
                    secs = int((t2 - t1).total_seconds())
                    duration = f"  ({secs//60}m{secs%60:02d}s)"
                print(f"    {icon}  {name}{duration}")
            last_jobs_state = jobs_state

        spin_i += 1

        if status == "completed":
            print()
            if conclusion == "success":
                print(f"✅  Release v{version} créée avec succès !")
                print(f"    https://github.com/{GITHUB_REPO}/releases/tag/{tag}")
                return True
            else:
                print(f"❌  Build échoué (conclusion: {conclusion})")
                print(f"    https://github.com/{GITHUB_REPO}/actions/runs/{run_id}")
                return False


# ------------------------------------------------------------------
# DISCORD
# ------------------------------------------------------------------
#
# Le coeur vit ici, et pas dans tools/discord_release.py, pour une raison
# precise : admin_panel.py importe deja `release`, donc PyInstaller embarque
# ce fichier dans MyStrow_Admin.exe. Un module range dans tools/ ne serait
# importe par personne, donc jamais embarque, et la mise a jour Discord
# marcherait depuis le script mais pas depuis l'admin panel.

DISCORD_WEBHOOK_FILE = Path.home() / ".mystrow_discord_webhook_release.txt"
DISCORD_STATE_FILE   = Path.home() / ".mystrow_discord_release.json"

_DL_CF = "https://us-central1-mystrow-907be.cloudfunctions.net/download_redirect?p="
_MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
         "août", "septembre", "octobre", "novembre", "décembre")


def discord_load_webhook():
    """URL du webhook, ou "" si non configure. Ne leve jamais."""
    import os
    url = os.environ.get("MYSTROW_DISCORD_WEBHOOK_RELEASE", "").strip()
    if not url:
        try:
            url = DISCORD_WEBHOOK_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            return ""
    return url.rstrip("/") if "discord.com/api/webhooks/" in url else ""


def discord_embed_latest(version):
    from datetime import date
    d = date.today()
    liens = (
        f"🪟  **Windows 10 / 11** - [télécharger l'installeur]({_DL_CF}win)\n"
        f"🍎  **macOS Apple Silicon** (M1 → M5) - [télécharger le .dmg]({_DL_CF}mac)\n"
        f"🍏  **macOS Intel** - [télécharger le .dmg]({_DL_CF}mac_intel)"
    )
    return {
        "title": f"⬇️  MyStrow {version} - dernière version",
        "url": "https://mystrow.fr/telecharger",
        "color": 0xE2CE16,
        "description": (
            f"{liens}\n\n"
            "Les liens ci-dessus pointent **toujours** vers la version la plus "
            "récente : pas besoin de revenir chercher un nouveau lien à chaque "
            "mise à jour.\n\n"
            "L'application se met aussi à jour toute seule au démarrage."
        ),
        "fields": [
            {"name": "Version", "value": version, "inline": True},
            {"name": "Mise en ligne",
             "value": f"{d.day} {_MOIS[d.month - 1]} {d.year}", "inline": True},
        ],
        "footer": {"text": "Gratuit pour démarrer · la sortie DMX demande une "
                           "licence Pro ou Lifetime · mystrow.fr"},
    }


def _discord_send(url, payload, method="POST"):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method=method,
        headers={"Content-Type": "application/json", "User-Agent": "MyStrow/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read().decode("utf-8")
    return json.loads(body) if body.strip() else {}


def notify_discord_latest(version):
    """Cree ou re-edite LE message "derniere version" du canal telechargement.

    Renvoie (ok: bool, message: str). Ne leve jamais : une release reussie ne
    doit pas ressembler a un echec parce qu'un webhook est mort.
    """
    webhook = discord_load_webhook()
    if not webhook:
        return False, "webhook Discord non configuré - canal inchangé"

    payload = {"username": "MyStrow",
               "avatar_url": "https://mystrow.fr/og-image.webp",
               "embeds": [discord_embed_latest(version)]}

    import os

    state = {}
    try:
        state = json.loads(DISCORD_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    # Le runner GitHub n'a pas le fichier d'etat : sans l'ID du message, chaque
    # build reposterait un message neuf au lieu de re-editer celui qui est
    # epingle. La CI le fournit donc par variable de depot.
    mid = (state.get("latest_message_id")
           or os.environ.get("MYSTROW_DISCORD_LATEST_MSG_ID", "").strip())

    def _save():
        """Persiste l'etat. Un disque en lecture seule (CI) ne doit jamais
        transformer un envoi reussi en echec : l'ecriture est best-effort."""
        try:
            DISCORD_STATE_FILE.write_text(json.dumps(state, indent=2),
                                          encoding="utf-8")
        except Exception:
            pass

    try:
        if mid:
            try:
                _discord_send(f"{webhook}/messages/{mid}",
                              {"embeds": payload["embeds"]}, method="PATCH")
                state["latest_message_id"] = mid
                state["latest_version"] = version
                _save()
                return True, f"message Discord mis à jour → {version}"
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                # message supprime a la main : on en repost un
        res = _discord_send(f"{webhook}?wait=true", payload)
        state["latest_message_id"] = res.get("id")
        state["latest_version"] = version
        _save()
        # L'ID est repris dans le message : en CI c'est la seule trace, et il
        # faut le recopier dans la variable DISCORD_LATEST_MSG_ID du depot,
        # sinon la release suivante reposte encore un message neuf.
        return True, (f"message Discord publié → {version} "
                      f"(pense à l'épingler ; ID {res.get('id')})")
    except Exception as e:
        return False, f"échec Discord : {e}"


def discord_live_version():
    """Version reellement affichee par le message du canal, lue chez Discord.

    Depuis que l'annonce part de GitHub Actions, le fichier d'etat local n'est
    plus le temoin fiable : la CI met le canal a jour sans rien ecrire sur ce
    poste. Seul un GET sur le message dit la verite. Ne poste rien, ne modifie
    rien. Renvoie None si la question ne peut pas etre tranchee.
    """
    import os

    webhook = discord_load_webhook()
    if not webhook:
        return None
    try:
        state = json.loads(DISCORD_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    mid = (state.get("latest_message_id")
           or os.environ.get("MYSTROW_DISCORD_LATEST_MSG_ID", "").strip())
    if not mid:
        return None
    try:
        req = urllib.request.Request(
            f"{webhook}/messages/{mid}",
            headers={"User-Agent": "MyStrow/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            msg = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    for embed in msg.get("embeds", []):
        for field in embed.get("fields", []):
            if field.get("name", "").lower() == "version":
                return (field.get("value") or "").strip() or None
    return None


def _notify_discord(version):
    """Met a jour le canal #telechargement_MyStrow apres une release reussie.

    Volontairement non bloquant : un probleme de reseau ou un webhook revoque
    ne doit jamais faire echouer une release deja publiee sur GitHub.
    """
    print("\n---------- DISCORD ----------")
    ok, msg = notify_discord_latest(version)
    print(("✅  " if ok else "⚠️  ") + msg)
    if not ok:
        print("    Relance à la main : python tools/discord_release.py --latest")
        return

    script = BASE_DIR / "tools" / "discord_release.py"
    if not script.exists():
        return

    # L'annonce notifie tous les membres : elle reste un choix explicite,
    # pour ne pas spammer le serveur a chaque correctif.
    rep = input("\nAnnoncer aussi cette version dans le canal ? [o/N] : ").strip().lower()
    if rep in ("o", "oui", "y", "yes"):
        notes = input("Quoi de neuf (vide = juste les liens) : ").strip()
        cmd = [sys.executable, str(script), "--announce"]
        if notes:
            cmd += ["--notes", notes]
        subprocess.run(cmd)


# ------------------------------------------------------------------
# RELEASE
# ------------------------------------------------------------------

def main():
    print("========== RELEASE MYSTROW ==========")
    check_python_syntax()

    current_version = get_current_version()
    print(f"Version actuelle : {current_version}")

    new_version = input(f"Nouvelle version ? [{bump_version(current_version)}] : ").strip()
    if not new_version:
        new_version = bump_version(current_version)

    print("\nQue veux-tu faire ?")
    print("  1) Installeur local seulement (Bureau)")
    print("  2) Push GitHub seulement (CI build)")
    print("  3) Les deux")
    print("  4) Admin panel exe seulement (Bureau)")
    choix = input("Choix [3] : ").strip() or "3"

    if choix not in ("1", "2", "3", "4"):
        print("Choix invalide. Arret.")
        sys.exit(1)

    if choix == "4":
        build_admin_panel_exe()
        return

    # Regles Firestore en ligne = firestore.rules local, puis activation reelle
    # d'un poste de test. La 3.2.15 ecrivait des champs que les regles en ligne
    # refusaient : plus aucun nouveau client ne pouvait s'activer (13/11/2026).
    try:
        import firestore_rules_check
        firestore_rules_check.check(deploy=True)
    except Exception as e:
        print(f"\n[ERREUR] Regles Firestore / activation : {e}")
        print("Release annulee. (Test seul : python firestore_rules_check.py --test)")
        sys.exit(1)

    print(f"\nMise a jour vers {new_version}...")
    update_version(new_version)

    if choix in ("1", "3"):
        build_local_installer(new_version)

    if choix in ("2", "3"):
        # Fetch fixtures Firestore → bundle embarqué dans l'exe CI (GitHub Actions)
        _fetch_custom_fixtures_bundle()
        run("git add -A")
        run(f'git commit -m "Release {new_version}"', allow_fail=True)
        run(f"git tag v{new_version}")
        run("git push origin main")
        run(f"git push origin v{new_version}")
        print(f"\n========== TAG v{new_version} POUSSE ==========")
        if _watch_github_actions(new_version):
            # Uniquement si le build a reussi : les liens de telechargement
            # pointent vers releases/latest, qui n'existe pas si la CI a echoue.
            _notify_discord(new_version)


if __name__ == "__main__":
    main()
