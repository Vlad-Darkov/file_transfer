@echo off
rem Builds the standalone "fitr" command. Each output is one self-contained file.
rem
rem   build.cmd                build, then install fitr on this machine
rem   build.cmd --no-install   only build
rem
rem dist\fitr.cmd   Windows: copy into a folder that is on PATH
rem dist\fitr       Linux/macOS: chmod +x fitr, then sudo mv fitr /usr/local/bin/
rem
rem The machine that runs them needs Python 3.10 or newer, and nothing else.

setlocal
cd /d "%~dp0"

if not "%~1"=="" if /i not "%~1"=="--no-install" (
    echo Usage: build.cmd [--no-install]
    exit /b 1
)

python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 (
    echo Python 3.10 or newer is required and "python" must be on PATH.
    exit /b 1
)

set "WORK=%TEMP%\fitr-build-%RANDOM%%RANDOM%"
mkdir "%WORK%\app" || goto :fail

for %%f in (sender.py receiver.py update.py defaults.py progress.py network.py) do (
    copy /y "%%f" "%WORK%\app\" >nul || goto :fail
)
copy /y fitr_cli.py "%WORK%\app\__main__.py" >nul || goto :fail

if not exist dist mkdir dist

rem Windows: a few batch lines that run Python on the file itself, then the packed program.
> "%WORK%\header.cmd" (
    echo @echo off
    echo setlocal
    echo set "PY=python"
    echo where py ^>nul 2^>^&1 ^&^& set "PY=py"
    echo %%PY%% "%%~f0" %%*
    echo exit /b %%errorlevel%%
)
python -m zipapp "%WORK%\app" -o "%WORK%\fitr.zip" || goto :fail
copy /b /y "%WORK%\header.cmd" + "%WORK%\fitr.zip" dist\fitr.cmd >nul || goto :fail

rem Linux/macOS: the packed program with a "#!" line.
python -m zipapp "%WORK%\app" -o dist\fitr -p "/usr/bin/env python3" || goto :fail

rmdir /s /q "%WORK%"
echo Built "%~dp0dist\fitr.cmd" and "%~dp0dist\fitr"

if /i "%~1"=="--no-install" exit /b 0

set "BIN=%USERPROFILE%\.local\bin"
if not exist "%BIN%" mkdir "%BIN%" || goto :fail
copy /y dist\fitr.cmd "%BIN%\" >nul || goto :fail
echo Installed "%BIN%\fitr.cmd"

echo ";%PATH%;" | "%SystemRoot%\System32\find.exe" /i ";%BIN%;" >nul
if errorlevel 1 (
    echo Add "%BIN%" to your PATH, then open a new terminal and run: fitr --help
) else (
    echo Run: fitr --help
)
exit /b 0

:fail
echo.
echo Build failed, see the error above.
if defined WORK if exist "%WORK%" rmdir /s /q "%WORK%"
exit /b 1
