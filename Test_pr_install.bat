@echo off
cd /d "%~dp0"
setlocal enabledelayedexpansion

echo.
echo ============================================================
echo   OPALE v2 - Selection Python et verification installation
echo ============================================================

:: ─────────────────────────────────────────────────────────────
::  ETAPE 1 : determiner quel Python utiliser
:: ─────────────────────────────────────────────────────────────

set PYTHON_EXE=

:: Si un choix a deja ete memorise, le proposer en defaut
if exist python_exe.txt (
    set /p PYTHON_EXE=<python_exe.txt
    echo.
    echo   Python deja memorise : !PYTHON_EXE!
    set /p REUTILISE="   Utiliser ce Python ? [O/n] : "
    if /i "!REUTILISE!"=="n" set PYTHON_EXE=
    if /i "!REUTILISE!"=="N" set PYTHON_EXE=
)

if not "!PYTHON_EXE!"=="" goto lancer_test

:: Detection via Python Launcher (py.exe)
where py >nul 2>&1
if %errorlevel% neq 0 goto saisie_manuelle

echo.
echo   Versions Python installees sur ce poste :
echo   -------------------------------------------
py -0
echo   -------------------------------------------
echo.
echo   Recommandation : utilisez Python 3.13 ou superieur.
echo   tkinter (interface graphique) peut etre absent sur les
echo   versions anterieures sous Windows.
echo.
echo   Entrez la version souhaitee (ex: 3.13)
echo   ou le chemin complet vers python.exe
echo   [Entree = 3.13]
echo.
set /p CHOIX="   Votre choix : "
if "!CHOIX!"=="" set CHOIX=3.13

:: Si c'est une version courte (ex: 3.13), resoudre via le Launcher
echo !CHOIX! | findstr /r "^[0-9][0-9]*\.[0-9]" >nul
if %errorlevel%==0 (
    for /f "delims=" %%P in ('py -!CHOIX! -c "import sys; print(sys.executable)" 2^>nul') do set PYTHON_EXE=%%P
    if "!PYTHON_EXE!"=="" (
        echo.
        echo   [ERR] Python !CHOIX! introuvable via le Python Launcher.
        echo         Verifiez que cette version est bien installee.
        goto saisie_manuelle
    )
) else (
    set PYTHON_EXE=!CHOIX!
)
goto valider

:saisie_manuelle
echo.
echo   Python Launcher (py.exe) non disponible ou version introuvable.
echo   Entrez le chemin complet vers python.exe :
echo   ex: C:\Users\mon_login\AppData\Local\Programs\Python\Python313\python.exe
echo.
set /p PYTHON_EXE="   Chemin : "
if "!PYTHON_EXE!"=="" set PYTHON_EXE=python

:valider
:: Verifier que l'executable est fonctionnel
"!PYTHON_EXE!" --version >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo   [ERR] Impossible d'executer : !PYTHON_EXE!
    echo         Verifiez le chemin et relancez ce script.
    pause
    exit /b 1
)
for /f "delims=" %%V in ('"!PYTHON_EXE!" --version 2^>&1') do echo.   Version validee : %%V

:: Sauvegarder le choix pour Lancer_OPALE.bat
echo !PYTHON_EXE!>python_exe.txt
echo.
echo   Choix enregistre dans python_exe.txt
echo   Lancer_OPALE.bat utilisera automatiquement ce Python.

:: ─────────────────────────────────────────────────────────────
::  ETAPE 2 : lancer le test d'installation
:: ─────────────────────────────────────────────────────────────
:lancer_test
echo.
echo   Lancement du test avec : !PYTHON_EXE!
echo.
"!PYTHON_EXE!" Test_pr_install.py
