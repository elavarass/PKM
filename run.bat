@echo off
setlocal EnableDelayedExpansion

set "PY_EXE="

for %%p in (python3.15 python python3) do (
    for /f "delims=" %%i in ('where %%p 2^>nul') do (
        "%%i" --version >nul 2>nul
        if !errorlevel!==0 (
            set "PY_EXE=%%i"
            goto :found
        )
    )
)

if exist "%USERPROFILE%\.local\bin\python3.15.exe" (
    set "PY_EXE=%USERPROFILE%\.local\bin\python3.15.exe"
    goto :found
)

echo Python 3.8+ was not found on PATH. Install Python or update run.bat with your python.exe path.
pause
exit /b 1

:found
echo Starting Synapse PKM using: %PY_EXE%
"%PY_EXE%" "%~dp0app.py" --seed --open %*
