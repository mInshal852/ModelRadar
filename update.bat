@echo off
rem Updates and starts ModelRadar on Windows. Docker Desktop must be running.
rem Safe to repeat: it never deletes collected announcements and never changes .env.
cd /d "%~dp0"

echo [1/4] Building the app...
docker compose --profile tools build || goto failed
echo [2/4] Updating the database...
docker compose stop worker
docker compose run --rm migrate || goto failed
echo [3/4] Loading companies and sources...
docker compose run --rm worker python -m worker.cli sync-config || goto failed
echo [4/4] Starting everything...
docker compose up -d || goto failed

echo.
echo Done. The website is at http://localhost:3000
echo Older announcements are collected in the background over the next hours.
start "" http://localhost:3000
pause
exit /b 0

:failed
echo.
echo Something went wrong. Is Docker Desktop running? The message above says more.
pause
exit /b 1
