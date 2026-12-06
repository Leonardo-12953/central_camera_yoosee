@echo off
setlocal EnableExtensions
cd /d "%~dp0\..\.."

echo === LYSec Play - Instalacao ===
echo.

call "%~dp0verificar_requisitos.bat"
echo.

call "%~dp0instalar_autostart.bat"
if errorlevel 1 exit /b 1

echo.
echo --- Yoosee Desktop (inicio automatico) ---
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$startup = [Environment]::GetFolderPath('Startup');" ^
  "$candidates = @(" ^
  "  (Join-Path $env:ProgramFiles 'Yoosee\Yoosee.exe')," ^
  "  (Join-Path ${env:ProgramFiles(x86)} 'Yoosee\Yoosee.exe')," ^
  "  (Join-Path $env:LOCALAPPDATA 'Yoosee\Yoosee.exe')," ^
  "  (Join-Path $env:ProgramFiles 'Yoosee Desktop\Yoosee.exe')," ^
  "  (Join-Path ${env:ProgramFiles(x86)} 'Yoosee Desktop\Yoosee.exe')" ^
  ");" ^
  "$exe = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1;" ^
  "if (-not $exe) { Write-Host '[AVISO] Yoosee Desktop nao encontrado automaticamente. Se usar o Yoosee, marque-o para iniciar com o Windows nas configuracoes do proprio Yoosee.'; exit 0 }" ^
  "$link = Join-Path $startup 'Yoosee Desktop.lnk';" ^
  "$shell = New-Object -ComObject WScript.Shell;" ^
  "$shortcut = $shell.CreateShortcut($link);" ^
  "$shortcut.TargetPath = $exe;" ^
  "$shortcut.WorkingDirectory = Split-Path $exe;" ^
  "$shortcut.Save();" ^
  "Write-Host ('Atalho do Yoosee criado em ' + $link)"

echo.
echo Instalacao concluida.
if not "%CI%"=="1" pause
exit /b 0
