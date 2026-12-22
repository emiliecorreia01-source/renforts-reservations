# Mise a jour automatique : recupere la derniere version du code sur GitHub.
# Sans internet (ou si le depot n'est pas accessible), on garde la version actuelle.
$ErrorActionPreference = 'Stop'
$ici = Split-Path -Parent $MyInvocation.MyCommand.Path
$url = 'https://codeload.github.com/emiliecorreia01-source/renforts-reservations/zip/refs/heads/main'
$tmp = Join-Path $env:TEMP ('renforts_maj_' + [guid]::NewGuid().ToString('N'))
try {
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $zip = Join-Path $tmp 'maj.zip'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -TimeoutSec 20
    Expand-Archive -Path $zip -DestinationPath $tmp -Force
    $src = Get-ChildItem -Path $tmp -Directory | Select-Object -First 1
    $avant = ''
    if (Test-Path (Join-Path $ici 'VERSION')) { $avant = (Get-Content (Join-Path $ici 'VERSION') -Raw).Trim() }
    $apres = (Get-Content (Join-Path $src.FullName 'VERSION') -Raw).Trim()
    foreach ($f in @('moteur.py', 'app.py', 'calculer.py', 'regles_bureau.json', 'requirements.txt', 'VERSION', 'maj.ps1', 'LISEZMOI.txt')) {
        $s = Join-Path $src.FullName $f
        if (Test-Path $s) { Copy-Item $s (Join-Path $ici $f) -Force }
    }
    New-Item -ItemType Directory -Path (Join-Path $ici 'static') -Force | Out-Null
    Copy-Item (Join-Path $src.FullName 'static\*') (Join-Path $ici 'static') -Recurse -Force
    if ($avant -ne $apres) { Write-Host "Mise a jour installee : version $apres" -ForegroundColor Green }
    else { Write-Host "Version a jour : $apres" }
}
catch {
    Write-Host "Pas de mise a jour (pas d'internet ou depot inaccessible) : on garde la version actuelle."
}
finally {
    Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
