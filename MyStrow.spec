# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [('logo.png', '.'), ('boitier_1an.png', '.'), ('boitier_2mois.png', '.'), ('mystrow.ico', '.'), ('fixtures_qlcplus.json', '.'), ('plan_3d_web.html', '.'), ('vendor/three', 'vendor/three'), ('scenes3d', 'scenes3d'), ('tablet/index.html', 'tablet'), ('tablet/manifest.json', 'tablet'), ('tablet/sw.js', 'tablet'), ('tablet/fonts', 'tablet/fonts'), ('fixtures_bundle_custom.json.gz', '.'), ('controllers_bundle.json.gz', '.')]
binaries = [('ftd2xx.dll', '.')]
hiddenimports = ['rtmidi', 'rtmidi._rtmidi', 'pygame._sdl2.controller', 'numpy', 'miniaudio', 'node_connection', 'brad_diagnostic', 'streamdeck_api', 'patch_import', 'patch_import_ui', 'fixture_ai_prompt', 'artnet_dmx', 'firebase_config', 'serial.tools.list_ports', 'ftd2xx', 'ftd2xx.defines']
tmp_ret = collect_all('rtmidi')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('sounddevice')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('_sounddevice_data')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pyaudiowpatch')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pygame')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('certifi')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('cryptography')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('serial')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('zeroconf')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('ifaddr')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('ftd2xx')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['main.py'],
    pathex=['C:\\Users\\nikop\\Desktop\\MyStrow\\App'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['faster_whisper', 'ctranslate2', 'av', 'tokenizers', 'onnxruntime', 'llama_cpp'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='MyStrow',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['mystrow.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='MyStrow',
)
