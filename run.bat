@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

rem PhotoSorter source launcher (Windows).
rem Python detection order: PHOTO_SORTER_PYTHON -> py -3 -> python.

set "PYEXE="
set "PYARG="

if defined PHOTO_SORTER_PYTHON goto :try_env
goto :try_py

:try_env
if exist "%PHOTO_SORTER_PYTHON%" (
  set "PYEXE=%PHOTO_SORTER_PYTHON%"
  goto :check_version
)
echo [photo-sorter] PHOTO_SORTER_PYTHON points to a missing file: %PHOTO_SORTER_PYTHON%
exit /b 1

:try_py
where py >nul 2>nul
if errorlevel 1 goto :try_python
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto :try_python
set "PYEXE=py"
set "PYARG=-3"
goto :check_version

:try_python
where python >nul 2>nul
if errorlevel 1 goto :not_found
python -c "import sys" >nul 2>nul
if errorlevel 1 goto :not_found
set "PYEXE=python"
goto :check_version

:check_version
"%PYEXE%" %PYARG% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 goto :old_python
"%PYEXE%" %PYARG% "%~dp0client_app.py" %*
exit /b %errorlevel%

:not_found
echo [photo-sorter] Python 3.11+ was not found.
echo [photo-sorter] 未找到 Python 3.11+，请先安装 Python 3.11 或更高版本并加入 PATH：
echo                 https://www.python.org/downloads/
exit /b 1

:old_python
echo [photo-sorter] Python 3.11 or newer is required.
echo [photo-sorter] 当前 Python 版本过低，请安装 Python 3.11 或更高版本后重试。
exit /b 1
