@echo off
rem OPALE v2 - selection du Python et verification de l'installation. pushd : fonctionne aussi depuis un dossier reseau.
pushd "%~dp0"
setlocal enabledelayedexpansion

echo.
echo ============================================================
echo   OPALE v2 - Selection Python et verification installation
echo ============================================================
echo.
echo   Ne sont jamais retenus : le python.exe de WAPT ^(interpreteur embarque,
echo   inutilisable pour OPALE^) et l'alias du Microsoft Store ^(WindowsApps^).

rem ---------------------------------------------------------------
rem  ETAPE 1 : determiner quel Python utiliser
rem ---------------------------------------------------------------
set "PYTHON_EXE="

rem Choix deja memorise : on le propose, sauf s'il designe WAPT / le Store ou n'existe plus
if not exist python_exe.txt goto :detection
set /p PYTHON_EXE=<python_exe.txt
echo !PYTHON_EXE!| findstr /i /c:"\wapt" /c:"\WindowsApps" >nul
if errorlevel 1 goto :memo_pas_wapt
echo.
echo   Le Python memorise est celui de WAPT ou du Microsoft Store : IGNORE.
echo   ^(!PYTHON_EXE!^)
set "PYTHON_EXE="
goto :detection

:memo_pas_wapt
if exist "!PYTHON_EXE!" goto :proposer_memo
echo.
echo   Le Python memorise est introuvable : !PYTHON_EXE!
set "PYTHON_EXE="
goto :detection

:proposer_memo
echo.
echo   Python deja memorise : !PYTHON_EXE!
set /p REUTILISE="   Utiliser ce Python ? [O/n] : "
if /i "!REUTILISE!"=="n" set "PYTHON_EXE="
if not "!PYTHON_EXE!"=="" goto :valider

:detection
echo.
echo   Pythons trouves dans le PATH :
set "DEFAUT="
for /f "delims=" %%P in ('where python 2^>nul') do (
    echo %%P| findstr /i /c:"\wapt" /c:"\WindowsApps" >nul
    if errorlevel 1 (
        echo     %%P   [utilisable]
        if not defined DEFAUT set "DEFAUT=%%P"
    ) else (
        echo     %%P   [IGNORE : WAPT ou alias du Microsoft Store]
    )
)
if not defined DEFAUT echo     aucun utilisable

rem Detection via le Python Launcher (py.exe) : il ne liste que les vrais Python installes
where py >nul 2>&1
if errorlevel 1 goto :saisie_manuelle

echo.
echo   Versions Python installees sur ce poste :
echo   -------------------------------------------
py -0
echo   -------------------------------------------
echo.
echo   Recommandation : utilisez Python 3.13 ou superieur.
echo   tkinter ^(interface graphique^) peut etre absent sur les
echo   versions anterieures sous Windows.
echo.
echo   Entrez la version souhaitee ^(ex: 3.13^)
echo   ou le chemin complet vers python.exe
echo   [Entree = 3.13]
echo.
set /p CHOIX="   Votre choix : "
if "!CHOIX!"=="" set "CHOIX=3.13"

rem Version courte ^(ex: 3.13^) : resolue via le Launcher
echo !CHOIX!| findstr /r "^[0-9][0-9]*\.[0-9]" >nul
if errorlevel 1 goto :choix_chemin
for /f "delims=" %%P in ('py -!CHOIX! -c "import sys; print(sys.executable)" 2^>nul') do set "PYTHON_EXE=%%P"
if not "!PYTHON_EXE!"=="" goto :valider
echo.
echo   [ERR] Python !CHOIX! introuvable via le Python Launcher.
echo         Verifiez que cette version est bien installee.
goto :saisie_manuelle

:choix_chemin
set "PYTHON_EXE=!CHOIX!"
goto :valider

:saisie_manuelle
echo.
echo   Entrez le chemin complet vers python.exe :
echo   ex: C:\Users\mon_login\AppData\Local\Programs\Python\Python313\python.exe
if defined DEFAUT echo   [Entree = !DEFAUT!]
echo.
set "PYTHON_EXE="
set /p PYTHON_EXE="   Chemin : "
if "!PYTHON_EXE!"=="" set "PYTHON_EXE=!DEFAUT!"
if not "!PYTHON_EXE!"=="" goto :valider
echo.
echo   [ERR] Aucun Python utilisable. Installez Python 3.13 depuis https://www.python.org/downloads/
echo         ^(cocher Add python.exe to PATH^), puis relancez ce script.
popd
pause
exit /b 1

:valider
rem Refuser WAPT / Microsoft Store, meme choisi a la main
echo !PYTHON_EXE!| findstr /i /c:"\wapt" /c:"\WindowsApps" >nul
if errorlevel 1 goto :valider_exe
echo.
echo   [ERR] !PYTHON_EXE! est le Python de WAPT ou l'alias du Microsoft Store : inutilisable.
set "PYTHON_EXE="
goto :saisie_manuelle

:valider_exe
"!PYTHON_EXE!" --version >nul 2>&1
if errorlevel 1 (
    echo.
    echo   [ERR] Impossible d'executer : !PYTHON_EXE!
    echo         Verifiez le chemin et relancez ce script.
    popd
    pause
    exit /b 1
)
for /f "delims=" %%V in ('"!PYTHON_EXE!" --version 2^>^&1') do echo.   Version validee : %%V

rem Sauvegarder le choix pour Lancer_OPALE.bat
echo !PYTHON_EXE!>python_exe.txt
echo.
echo   Choix enregistre dans python_exe.txt
echo   Lancer_OPALE.bat utilisera automatiquement ce Python.

rem ---------------------------------------------------------------
rem  ETAPE 2 : lancer le test d'installation
rem ---------------------------------------------------------------
echo.
echo   Lancement du test avec : !PYTHON_EXE!
echo.
"!PYTHON_EXE!" Test_pr_install.py
popd
