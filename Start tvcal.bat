@echo off
rem Starts TV Calibrator (laptop edition) and opens it in the browser.
cd /d "%~dp0"
set PYTHONUTF8=1
rem ArgyllCMS: if spotread isn't on PATH yet, look for it in the usual places.
where spotread >nul 2>nul
if errorlevel 1 (
  for /d %%d in ("C:\Argyll*" "%USERPROFILE%\Argyll*" "C:\Program Files\Argyll*" "C:\tvcal\Argyll*") do (
    if exist "%%~d\bin\spotread.exe" set "PATH=%%~d\bin;%PATH%"
  )
)
where py >nul 2>nul
if errorlevel 1 (
  python tvcal_app.py %*
) else (
  py -3 tvcal_app.py %*
)
pause
