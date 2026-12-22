@echo off
setlocal
title Monitor ESP32
set "PAGE=%~dp0dashboard\index.html"
if not exist "%PAGE%" (
  echo File dashboard\index.html tidak ditemukan.
  pause
  exit /b 1
)
set "URL=file:///%PAGE:\=/%"

rem Dashboard membaca USB lewat Web Serial: hanya Edge atau Chrome yang mendukung.
set "EDGE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE%" set "EDGE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if exist "%EDGE%" (
  start "" "%EDGE%" --app="%URL%"
  exit /b
)
for %%C in ("%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%LocalAppData%\Google\Chrome\Application\chrome.exe") do (
  if exist %%C (
    start "" %%C --app="%URL%"
    exit /b
  )
)
echo Microsoft Edge atau Google Chrome tidak ditemukan.
echo Dashboard butuh salah satunya untuk membaca port USB.
pause
exit /b 1
