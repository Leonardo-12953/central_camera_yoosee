@echo off
setlocal EnableExtensions

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'LYSec Play.lnk';" ^
  "if (Test-Path $link) { Remove-Item $link -Force; Write-Host 'Atalho de inicializacao removido.' }" ^
  "else { Write-Host 'Nenhum atalho de inicializacao encontrado.' }"

if not "%CI%"=="1" pause
exit /b 0
