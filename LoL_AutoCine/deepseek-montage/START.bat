@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul 2>&1

set "LOG=%~dp0start.log"
set "PYTHONUNBUFFERED=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONFAULTHANDLER=1"
if not defined MONTAGE_AI_MODEL set "MONTAGE_AI_MODEL=qwen3-janetto-text-v2:latest"
if not defined MONTAGE_VLM_MODEL set "MONTAGE_VLM_MODEL=qwen3-vl-janetto-v3:latest"

rem Keep the previous log so a second double-click does not erase
rem the evidence of the first failure.
if exist "%LOG%" copy /y "%LOG%" "%~dp0start_prev.log" >nul 2>&1
> "%LOG%" echo ==== Montage Studio START %DATE% %TIME% ====
if not errorlevel 1 goto log_ok
rem App folder is read-only (zip preview, Program Files, ...):
rem fall back to the temp folder instead of failing every write.
if not defined TEMP goto log_none
set "LOG=%TEMP%\montage_studio_start.log"
> "%LOG%" echo ==== Montage Studio START %DATE% %TIME% ====
if not errorlevel 1 goto log_ok
:log_none
set "LOG="
:log_ok

rem pushd (not cd) so UNC paths like \\server\share\... also work.
pushd "%~dp0"
if not errorlevel 1 goto cd_ok
call :both "[ERROR] Could not open the app folder."
call :both "Folder: %~dp0"
echo.
echo Press any key to close this window.
pause >nul
exit /b 1
:cd_ok
set "PUSHED=1"

call :both "Folder: %CD%"
if defined LOG call :both "Log file: %LOG%"
call :both "MONTAGE_AI_MODEL=%MONTAGE_AI_MODEL%"
call :both "MONTAGE_VLM_MODEL=%MONTAGE_VLM_MODEL%"

rem PowerShell is only used to show output and log it at the same
rem time. Verify it actually runs (execution policy can block it);
rem otherwise commands run directly in this window.
set "USE_PS="
powershell -NoProfile -ExecutionPolicy Bypass -Command "exit 0" >nul 2>&1
if not errorlevel 1 set "USE_PS=1"

echo.
echo [1/4] Checking Python...
call :log_only "[1/4] Checking Python..."

set "PY="
set "PY_FALLBACK="
call :try_python py -3
if not defined PY call :try_python python
if not defined PY call :try_python python3
if defined PY goto python_found
rem Python may be installed but not on PATH (the "Add python.exe
rem to PATH" checkbox was off). Look in the usual install folders
rem and retry, before giving up or using a fallback candidate.
call :search_python_path
call :try_python python
:python_found
if not defined PY set "PY=%PY_FALLBACK%"
if defined PY goto python_ok

call :both "[ERROR] Python 3.10+ (64-bit) was not found, or Python did not run."
call :both "Install Python from python.org and enable: Add python.exe to PATH"
goto fail

:python_ok
call :both "Python command: %PY%"
%PY% -c "import sys; print('Python exe:', sys.executable); print('Python version:', sys.version)"
set "RC=%ERRORLEVEL%"
if defined LOG %PY% -c "import sys; print('Python exe:', sys.executable); print('Python version:', sys.version)" >> "%LOG%" 2>&1
if "%RC%"=="0" goto pyside_check
call :both "[ERROR] Python check failed. Exit code: %RC%"
goto fail

:pyside_check
echo.
echo [2/4] Checking PySide6...
call :log_only "[2/4] Checking PySide6..."
rem Import QtWidgets, not just PySide6: a broken Qt DLL install can
rem pass "import PySide6" and still fail to open any window.
%PY% -c "from PySide6.QtWidgets import QApplication; import PySide6; print('PySide6 OK:', PySide6.__version__)"
set "RC=%ERRORLEVEL%"
if defined LOG %PY% -c "from PySide6.QtWidgets import QApplication; import PySide6; print('PySide6 OK:', PySide6.__version__)" >> "%LOG%" 2>&1
if "%RC%"=="0" goto pyside_ok

call :both "PySide6 check failed. Exit code: %RC%"
echo.
echo [3/4] Installing packages from requirements.txt...
call :log_only "[3/4] Installing packages from requirements.txt..."
if exist "requirements.txt" goto requirements_ok
call :both "[ERROR] requirements.txt was not found next to START.bat."
call :both "Extract/copy the whole app folder, then run START.bat again."
goto fail
:requirements_ok

%PY% -m pip --version >nul 2>&1
if not errorlevel 1 goto pip_ok
call :both "pip was not found. Trying ensurepip..."
%PY% -m ensurepip --upgrade
%PY% -m pip --version >nul 2>&1
if not errorlevel 1 goto pip_ok
call :both "[ERROR] pip is not available for this Python."
goto fail
:pip_ok

call :run_logged %PY% -m pip install --timeout 60 --retries 3 --force-reinstall -r requirements.txt
if "%RC%"=="0" goto pip_recheck
call :both "pip install failed. Exit code: %RC%"
rem A system-wide install can fail without admin rights; --user
rem installs into the user profile instead. (Not valid in a venv.)
%PY% -c "import sys; sys.exit(0 if sys.prefix == sys.base_prefix else 1)" >nul 2>&1
if errorlevel 1 goto pip_failed
call :both "Retrying with pip install --user..."
call :run_logged %PY% -m pip install --user --timeout 60 --retries 3 --force-reinstall -r requirements.txt
if "%RC%"=="0" goto pip_recheck
:pip_failed
call :both "[ERROR] pip install failed. Exit code: %RC%"
call :both "Check the network connection and the messages above."
goto fail

:pip_recheck
%PY% -c "from PySide6.QtWidgets import QApplication; import PySide6; print('PySide6 OK after install:', PySide6.__version__)"
set "RC=%ERRORLEVEL%"
if defined LOG %PY% -c "from PySide6.QtWidgets import QApplication; import PySide6; print('PySide6 OK after install:', PySide6.__version__)" >> "%LOG%" 2>&1
if "%RC%"=="0" goto pyside_ok
call :both "[ERROR] PySide6 still cannot be imported. Exit code: %RC%"
goto fail

:pyside_ok
call :both "PySide6 check finished."
where ffmpeg >nul 2>&1
if not errorlevel 1 goto ffmpeg_ok
call :both "[WARNING] ffmpeg was not found on PATH. Video generation will fail until FFmpeg is installed."
:ffmpeg_ok
if exist "montage_studio\one_click_ui.py" goto ui_files_ok
call :both "[ERROR] montage_studio\one_click_ui.py was not found."
call :both "Extract/copy the whole app folder, then run START.bat again."
goto fail
:ui_files_ok

echo.
echo [4/4] Starting UI...
call :log_only "[4/4] Starting UI..."
call :both "Preparing beat_this environment (first run can take a while)..."
call :run_logged %PY% -m montage_studio.beat_this_env --setup
call :both "beat_this setup exit code: %RC%"
if "%RC%"=="0" goto ui_start
call :both "[WARNING] beat_this setup failed. Continuing to UI startup so the UI error can be seen."

:ui_start
call :both "Starting UI now. If the UI window does not appear, read the error below."
call :run_logged %PY% -m montage_studio.one_click_ui
echo.
call :both "UI exited. Exit code: %RC%"
if defined LOG call :both "Log file: %LOG%"
if defined PUSHED popd
if "%RC%"=="0" exit /b 0
echo.
echo Press any key to close this window.
pause >nul
exit /b %RC%

:fail
echo.
call :both "[ERROR] Startup stopped."
if defined LOG call :both "Log file: %LOG%"
if defined PUSHED popd
echo.
echo Press any key to close this window.
pause >nul
exit /b 1

rem --- subroutines ---------------------------------------------------

:try_python
rem %* is a candidate command such as "py -3" or "python".
rem Prefer a candidate that already has a working PySide6; keep the
rem first merely-runnable one as PY_FALLBACK for pip install.
if defined PY goto :eof
set "CAND=%*"
call :both "Trying Python command: %CAND%"
rem Require 64-bit Python 3.10+: PySide6 has no 32-bit Windows
rem wheels, and the app uses 3.10+ stdlib features
rem (TemporaryDirectory ignore_cleanup_errors).
rem This also rejects the Microsoft Store python.exe stub.
%CAND% -c "import struct, sys; sys.exit(0 if sys.version_info >= (3, 10) and struct.calcsize('P') == 8 else 1)" >nul 2>&1
if not errorlevel 1 goto try_runnable
call :both "  not usable (not found, too old, or 32-bit): %CAND%"
goto :eof
:try_runnable
if not defined PY_FALLBACK set "PY_FALLBACK=%CAND%"
%CAND% -c "from PySide6.QtWidgets import QApplication" >nul 2>&1
if errorlevel 1 goto :eof
set "PY=%CAND%"
call :both "  PySide6 is ready in: %CAND%"
goto :eof

:search_python_path
rem Newest first: a plain Python3* glob is alphabetical and
rem would pick Python310 over Python312 (and Python39 last).
for %%V in (314 313 312 311 310) do call :add_python_version %%V
goto :eof

:add_python_version
if defined LocalAppData call :add_python_dir "%LocalAppData%\Programs\Python\Python%~1"
if defined ProgramFiles call :add_python_dir "%ProgramFiles%\Python%~1"
goto :eof

:add_python_dir
rem First usable install folder wins; skip 32-bit (Python312-32).
if defined PY_DIR_FOUND goto :eof
if not exist "%~1\python.exe" goto :eof
set "DNAME=%~nx1"
if not "%DNAME%"=="%DNAME:-32=%" goto :eof
set "PY_DIR_FOUND=1"
set "PATH=%~1;%~1\Scripts;%PATH%"
call :both "Found Python folder: %~1"
goto :eof

:run_logged
rem Run %* showing output on screen and appending it to the log.
rem Sets RC. Falls back to a direct run without PowerShell/log.
rem (Tee-Object has no -Encoding in Windows PowerShell 5.1 and would
rem append UTF-16LE into the UTF-8 log, so Add-Content is used.)
if not defined USE_PS goto run_direct
if not defined LOG goto run_direct
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; $LASTEXITCODE=1; & %* 2>&1 | ForEach-Object { $line=$_.ToString(); $line; try { Add-Content -LiteralPath $env:LOG -Value $line -Encoding UTF8 } catch {} }; exit $LASTEXITCODE"
set "RC=%ERRORLEVEL%"
goto :eof
:run_direct
%*
set "RC=%ERRORLEVEL%"
if defined LOG >> "%LOG%" echo [direct run, exit code %RC%: %*]
goto :eof

:log_only
set "MSG=%~1"
if not defined LOG goto :eof
setlocal EnableDelayedExpansion
>> "%LOG%" echo(!MSG!
endlocal
goto :eof

:both
rem Echo to screen and log. Delayed expansion inside the subroutine
rem keeps &, ! and other characters in paths from being parsed as
rem commands, while the call site stays in disabled mode.
set "MSG=%~1"
setlocal EnableDelayedExpansion
echo(!MSG!
if defined LOG >> "%LOG%" echo(!MSG!
endlocal
goto :eof
