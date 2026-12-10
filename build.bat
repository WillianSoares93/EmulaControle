@echo off
setlocal
cd /d "%~dp0"

echo [1/4] Verificando o driver ViGEmBus em redist\ ...
if not exist "redist\ViGEmBus_1.22.0_x64_x86_arm64.exe" (
    echo ERRO: coloque ViGEmBus_1.22.0_x64_x86_arm64.exe na pasta redist\
    echo       Veja redist\LEIA-ME.txt
    exit /b 1
)

echo [2/4] Instalando dependencias de build...
python -m pip install --upgrade pip pyinstaller vgamepad pygame || exit /b 1

echo [3/4] Gerando controle_ps4.exe...
if not exist assets mkdir assets
python -m PyInstaller --noconfirm --onefile --windowed --add-data "assets;assets" --name controle_ps4 --collect-all vgamepad controle_ps4.py || exit /b 1

echo [4/4] Gerando o instalador com Inno Setup...
set ISCC="%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist %ISCC% set ISCC="%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist %ISCC% (
    echo ERRO: Inno Setup 6 nao encontrado. Baixe em https://jrsoftware.org/isdl.php
    exit /b 1
)
%ISCC% instalador.iss || exit /b 1

echo.
echo Pronto! O instalador esta em: saida\Instalador_ControlePS4.exe
endlocal
