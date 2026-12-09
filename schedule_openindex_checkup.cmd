@echo off
rem Double-click to run the OpenIndex problem board + scoreboard every 30 minutes (Windows Task Scheduler,
rem your user only, no admin). It runs openindex_checkup.py silently; notes go to data\openindex_checkup.log.
rem To stop it later:   schtasks /delete /tn "Trading-Bot OpenIndex checkup" /f
cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not exist "%PYW%" for /f "delims=" %%p in ('where pythonw 2^>nul') do set "PYW=%%p"
schtasks /create /tn "Trading-Bot OpenIndex checkup" /sc minute /mo 30 /tr "\"%PYW%\" \"%~dp0openindex_checkup.py\"" /f
if errorlevel 1 (echo Could not create the scheduled task. & pause & exit /b 1)
echo Running it once now...
"%PYW%" "%~dp0openindex_checkup.py"
echo Done. It will now run every 30 minutes. You can close this window.
pause
