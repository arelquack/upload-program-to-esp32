@echo off
setlocal
title ESP32 Uploader
set "APP=%~dp0esp32_uploader.py"

if not exist "%APP%" (
  echo File esp32_uploader.py tidak ditemukan.
  echo Letakkan esp32_uploader.py dan UPLOAD-ESP32.bat di folder yang sama.
  pause
  exit /b 1
)

call :find_python
if defined PY goto run

echo Python belum terpasang di komputer ini.
choice /c YT /m "Pasang Python sekarang secara otomatis (Y = ya, T = tidak)"
if errorlevel 2 goto manual
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :find_python
if defined PY goto run

:manual
echo.
echo Pasang Python dari https://www.python.org/downloads/ lalu klik file ini lagi.
pause
exit /b 1

:run
%PY% "%APP%" %1
if errorlevel 1 pause
exit /b

:find_python
set "PY="
py -3 -c "import tkinter" >nul 2>nul && set "PY=py -3" && exit /b
python -c "import tkinter" >nul 2>nul && set "PY=python" && exit /b
if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set PY="%LocalAppData%\Programs\Python\Python312\python.exe"
exit /b
