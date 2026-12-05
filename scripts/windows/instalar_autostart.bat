@echo off
setlocal EnableExtensions
cd /d "%~dp0\..\.."

set "EXE=%~dp0\..\..\CentralCameras.exe"
for %%I in ("%EXE%") do set "EXE=%%~fI"

if not exist "%EXE%" (
    echo [ERRO] CentralCameras.exe nao encontrado nesta pasta.
    echo        Compile com build_windows.bat ou rode a partir do codigo.
    if not "%CI%"=="1" pause
    exit /b 1
)

if not exist "%~dp0\..\..\bin\ffmpeg.exe" (
    where ffmpeg >nul 2>nul
    if errorlevel 1 (
        echo [AVISO] FFmpeg nao encontrado. O video ao vivo pode nao abrir.
        echo         Coloque ffmpeg.exe em bin\ ou instale no PATH.
    )
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$startup = [Environment]::GetFolderPath('Startup');" ^
  "$link = Join-Path $startup 'LYSec Play.lnk';" ^
  "$shell = New-Object -ComObject WScript.Shell;" ^
  "$shortcut = $shell.CreateShortcut($link);" ^
  "$shortcut.TargetPath = '%EXE%';" ^
  "$shortcut.WorkingDirectory = '%~dp0\..\..';" ^
  "$shortcut.Description = 'LYSec Play - Central de Cameras';" ^
  "$shortcut.Save();" ^
  "Write-Host ('Atalho criado em ' + $link)"

if errorlevel 1 (
    echo [ERRO] Nao foi possivel criar o atalho de inicializacao.
    if not "%CI%"=="1" pause
    exit /b 1
)

echo.
echo Pronto. O LYSec Play abrira junto com o Windows para este usuario.
echo Para remover, execute remover_autostart.bat.
if not "%CI%"=="1" pause
exit /b 0
