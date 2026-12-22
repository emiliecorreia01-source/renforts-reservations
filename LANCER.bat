@echo off
title Renforts de reservations
cd /d "%~dp0"
echo Recherche d une mise a jour...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0maj.ps1"
echo.
echo Demarrage du site (le premier lancement peut prendre 30 secondes)...
echo Laissez cette fenetre ouverte pendant l utilisation. Fermez-la pour arreter.
start "" cmd /c "timeout /t 6 >nul & start http://localhost:8000"
"%~dp0python\python.exe" -m uvicorn app:app --port 8000
echo.
echo Le site s est arrete. Si un message d erreur est affiche au-dessus, faites une capture d ecran.
pause
