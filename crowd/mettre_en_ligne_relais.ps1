# Met en ligne relay_server.py sur le serveur MyStrow Light (live.mystrow.fr).
# REDÉMARRE le relais : refuse de partir si une session est en cours.
#   powershell -ExecutionPolicy Bypass -File mettre_en_ligne_relais.ps1

$ErrorActionPreference = "Stop"
$serveur = "root@37.27.153.144"
$cle     = "$env:USERPROFILE\.ssh\mystrow_live"
$local   = Join-Path $PSScriptRoot "relay_server.py"
$distant = "/opt/mystrow-live/relay_server.py"
$sante   = "https://live.mystrow.fr/health"

function Get-CodeHttp($url) {
    try { return [int](Invoke-WebRequest $url -UseBasicParsing).StatusCode }
    catch { if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }; return 0 }
}

if (-not (Test-Path $local)) { throw "relay_server.py introuvable à côté du script" }

# 1. Personne ne doit être en show
$etat = Invoke-RestMethod $sante
if ($etat.sessions -gt 0) {
    throw "Session en cours ($($etat.sessions) session(s), $($etat.telephones) téléphone(s)) : réessayez plus tard."
}

# 2. Sauvegarde, envoi à côté, contrôle de syntaxe avant de remplacer
$date = Get-Date -Format "yyyyMMdd-HHmm"
Write-Host "1/3 Sauvegarde -> relay_server.py.$date.bak"
ssh -i $cle $serveur "cp $distant $distant.$date.bak"
if ($LASTEXITCODE -ne 0) { throw "Sauvegarde impossible (connexion SSH ?)" }

Write-Host "2/3 Envoi et redémarrage"
scp -i $cle $local "${serveur}:$distant.nouveau"
if ($LASTEXITCODE -ne 0) { throw "Envoi impossible" }
ssh -i $cle $serveur "python3 -m py_compile $distant.nouveau && mv $distant.nouveau $distant && chmod 644 $distant && systemctl restart mystrow-live"
if ($LASTEXITCODE -ne 0) { throw "Mise en place refusée : l'ancienne version reste en service" }

# 3. Le relais répond, et /mes-sessions existe (403 = ticket exigé, normal ici)
Write-Host "3/3 Vérification"
Start-Sleep -Seconds 4
if ((Get-CodeHttp $sante) -eq 200 -and (Get-CodeHttp "https://live.mystrow.fr/mes-sessions") -eq 403) {
    Write-Host "OK : le relais est à jour." -ForegroundColor Green
} else {
    Write-Host "ATTENTION : le relais ne répond pas comme prévu." -ForegroundColor Red
    Write-Host "Pour revenir en arrière : ssh -i $cle $serveur `"cp $distant.$date.bak $distant && systemctl restart mystrow-live`""
}
