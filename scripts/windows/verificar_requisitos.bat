@echo off
setlocal EnableExtensions
cd /d "%~dp0\..\.."

echo ============================================
echo  LYSec Play - verificacao de requisitos
echo ============================================
echo.

set "OK=0"
set "FALHAS=0"

if exist "CentralCameras.exe" (
    echo [OK] CentralCameras.exe encontrado.
    set /a OK+=1
) else if exist "app.py" (
    echo [OK] app.py encontrado ^(modo codigo-fonte^).
    set /a OK+=1
) else (
    echo [FALHA] CentralCameras.exe ^(ou app.py^) nao encontrado nesta pasta.
    set /a FALHAS+=1
)

where ffmpeg >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%F in ('where ffmpeg') do (
        echo [OK] FFmpeg no PATH: %%F
        goto :ffmpeg_ok
    )
)
if exist "bin\ffmpeg.exe" (
    echo [OK] FFmpeg incluido: bin\ffmpeg.exe
    set /a OK+=1
    goto :ffmpeg_ok
)
if exist "_internal\bin\ffmpeg.exe" (
    echo [OK] FFmpeg incluido: _internal\bin\ffmpeg.exe
    set /a OK+=1
    goto :ffmpeg_ok
)
echo [AVISO] FFmpeg nao encontrado. Coloque ffmpeg.exe em bin\ ou instale no PATH.
set /a FALHAS+=1
:ffmpeg_ok

if exist "config.json" (
    echo [OK] config.json encontrado.
    set /a OK+=1
) else (
    echo [AVISO] config.json ainda nao existe; ele sera criado no primeiro inicio.
)

if exist "live_viewer_data" (
    echo [OK] Pasta de dados do viewer: live_viewer_data
    set /a OK+=1
)

echo.
echo Testando a porta 5000...
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1',5000); $c.Close(); exit 1 } catch { exit 0 }"
if errorlevel 1 (
    echo [AVISO] A porta 5000 ja esta em uso. Feche o outro programa ou use PORT=outra.
) else (
    echo [OK] Porta 5000 livre.
)

echo.
if "%FALHAS%"=="0" (
    echo Tudo pronto para iniciar.
) else (
    echo Ha %FALHAS% aviso^(s^)/falha^(s^). Corrija antes de usar.
)
echo.
if not "%CI%"=="1" pause
exit /b 0
