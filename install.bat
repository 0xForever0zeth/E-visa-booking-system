@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo == api_bot.py installer (Windows) ==

where python >nul 2>nul
if errorlevel 1 (
  echo ERROR: python not found on PATH.
  echo Install Python 3.9+ from https://www.python.org/downloads/ and tick "Add python.exe to PATH" during setup.
  exit /b 1
)

for /f "tokens=*" %%v in ('python --version 2^>^&1') do set PYVER_STR=%%v
echo Found: %PYVER_STR%

python -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)"
if errorlevel 1 (
  echo ERROR: Python 3.9+ is required ^(the bot uses zoneinfo^). Found: %PYVER_STR%
  exit /b 1
)

if not exist venv (
  echo Creating virtual environment ^(venv\^)...
  python -m venv venv
) else (
  echo venv\ already exists - reusing it.
)

echo Upgrading pip...
venv\Scripts\python.exe -m pip install --quiet --upgrade pip

echo Installing Python dependencies ^(requirements.txt, includes patchright^)...
venv\Scripts\python.exe -m pip install --quiet -r requirements.txt

echo Installing patchright's driver + bundled Chromium fallback...
venv\Scripts\python.exe -m patchright install chromium

echo Checking for a real Google Chrome install...
set CHROME_FOUND=0
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set CHROME_FOUND=1
if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set CHROME_FOUND=1
if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set CHROME_FOUND=1
if "%CHROME_FOUND%"=="1" (
  echo Google Chrome found.
) else (
  echo WARNING: Google Chrome was not found in the usual install locations.
  echo The bot launches with channel="chrome" ^(patchright's stealth needs a real
  echo Chrome binary, not just the bundled Chromium^) - install it from:
  echo   https://www.google.com/chrome/
)

echo.
if not exist .env (
  echo WARNING: no .env file found in %cd%.
  echo Create one before running the bot - see README.md for the required keys
  echo ^(CAPSOLVER_API_KEY / ANTICAPTCHA_API_KEYS, CREDS_FILE, PROXY_LIST_FILE, ...^).
) else (
  echo .env found.
)
if not exist creds_2.csv echo NOTE: creds_2.csv not found yet - add it before running the bot.
if not exist verified_proxies.txt echo NOTE: verified_proxies.txt not found yet - add it before running the bot.

echo.
echo == Install complete. ==
echo Run the bot with:
echo   venv\Scripts\python.exe api_bot.py

endlocal
