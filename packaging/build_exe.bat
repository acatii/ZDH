@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

rem ============================================================
rem  ZDH 1.0.0 Windows 一键构建脚本（PyInstaller onefile）
rem
rem  做的事：
rem    1) 检查 Python 3.13（必须与运行时一致）
rem    2) 创建/复用独立构建 venv：.venv-build
rem    3) 安装 requirements.txt 与 pyinstaller
rem    4) 静态检查 packaging/zdh.spec
rem    5) 运行 PyInstaller -> dist\ZDH.exe
rem    6) 校验产物并复制外置资源（config/maps/docs、models/logs）
rem    7) 计算 SHA256，打印冒烟测试步骤
rem
rem  失败时给出中文原因并暂停，不会静默退出。
rem  本脚本只在 Windows 构建机使用；Linux 上无法产出可用的 ZDH.exe。
rem ============================================================

cd /d "%~dp0.."
set "ROOT=%CD%"
set "SPEC=%ROOT%\packaging\zdh.spec"
set "DIST=%ROOT%\dist"
set "EXE=%DIST%\ZDH.exe"
set "VENV=%ROOT%\.venv-build"
set "PY=%VENV%\Scripts\python.exe"

echo.
echo ============================================================
echo   ZDH 1.0.0 Windows 一键构建
echo   仓库目录：%ROOT%
echo ============================================================
echo.

rem ---------- 1/7 检查 Python 3.13 ----------
echo [1/7] 检查 Python 3.13...
py -3.13 -V >nul 2>&1
if not errorlevel 1 goto :python_launcher_found
python -V >nul 2>&1
if errorlevel 1 goto :err_no_python
set "PY_LAUNCHER=python"
goto :python_version

:python_launcher_found
set "PY_LAUNCHER=py -3.13"

:python_version
for /f "delims=" %%v in ('%PY_LAUNCHER% -c "import sys;print(str(sys.version_info.major)+'.'+str(sys.version_info.minor))" 2^>nul') do set "PY_VER=%%v"
if not "%PY_VER%"=="3.13" goto :err_bad_python
echo       解释器：%PY_LAUNCHER%（Python %PY_VER%）

rem ---------- 2/7 独立构建 venv ----------
echo [2/7] 准备独立构建 venv：%VENV%
if exist "%PY%" goto :venv_ready
%PY_LAUNCHER% -m venv "%VENV%"
if errorlevel 1 goto :err_venv
if not exist "%PY%" goto :err_venv

:venv_ready
echo       venv 就绪：%PY%

rem ---------- 3/7 安装依赖 ----------
echo [3/7] 安装构建依赖（requirements.txt + pyinstaller）...
"%PY%" -m pip install --disable-pip-version-check --upgrade pip
if errorlevel 1 goto :err_pip
"%PY%" -m pip install --disable-pip-version-check -r "%ROOT%\requirements.txt"
if errorlevel 1 goto :err_pip
"%PY%" -m pip install --disable-pip-version-check "pyinstaller>=6.16.0"
if errorlevel 1 goto :err_pip
echo       依赖安装完成

rem ---------- 4/7 静态检查 spec ----------
echo [4/7] 静态检查 packaging\zdh.spec...
"%PY%" "%ROOT%\packaging\build_exe.py" --check-only
if errorlevel 1 goto :err_spec

rem ---------- 5/7 运行 PyInstaller ----------
echo [5/7] 运行 PyInstaller（onefile，可能需要几分钟）...
if exist "%EXE%" del /q "%EXE%" >nul 2>&1
if exist "%ROOT%\build" rmdir /s /q "%ROOT%\build" >nul 2>&1
"%PY%" -m PyInstaller --clean --noconfirm --distpath "%DIST%" --workpath "%ROOT%\build" "%SPEC%"
if errorlevel 1 goto :err_build
if not exist "%EXE%" goto :err_build

rem ---------- 6/7 校验产物 + 外置资源 ----------
echo [6/7] 校验 dist\ZDH.exe 并复制外置资源...
"%PY%" "%ROOT%\packaging\build_exe.py" --stage-only
if errorlevel 1 goto :err_stage
if not exist "%EXE%" goto :err_stage

rem ---------- 7/7 SHA256 ----------
echo [7/7] 计算 SHA256...
set "SHA256="
for /f "usebackq delims=" %%h in (`powershell -NoProfile -Command "(Get-FileHash -Algorithm SHA256 -LiteralPath '%EXE%').Hash"`) do set "SHA256=%%h"
if not defined SHA256 goto :err_hash
> "%DIST%\ZDH.exe.sha256.txt" echo %SHA256%  ZDH.exe
for %%f in ("%EXE%") do set "EXE_SIZE=%%~zf"

echo.
echo ============================================================
echo   构建成功（Windows 实机产物，未在本机运行）
echo ============================================================
echo   产物路径：%EXE%
echo   文件大小：%EXE_SIZE% 字节
echo   SHA256  ：%SHA256%
echo   SHA256 记录文件：%DIST%\ZDH.exe.sha256.txt
echo   外置资源：%DIST%\config  maps  docs  models  logs
echo.
echo   下一步（冒烟测试，不需要游戏、不需要控制板）：
echo     1) 双击 packaging\smoke_test.bat（推荐，自动逐项判定）
echo     2) 或手动执行：
echo          dist\ZDH.exe --version
echo          dist\ZDH.exe --help
echo          dist\ZDH.exe --offline
echo          dist\ZDH.exe --config-ui
echo     3) 请回传：exe 的 SHA256、本窗口完整构建日志、smoke_test.bat 输出
echo.
pause
exit /b 0

rem ============================================================
rem  失败分支：中文提示 + 暂停，绝不静默退出
rem ============================================================

:err_no_python
set "ERR=未找到 Python。请安装 Python 3.13 x64，并在安装时勾选 Add python.exe to PATH。"
goto :fail

:err_bad_python
set "ERR=当前 Python 版本为 %PY_VER%，必须使用 3.13.x 构建（与运行时一致）。"
goto :fail

:err_venv
set "ERR=创建独立构建 venv 失败：%VENV%。请检查磁盘空间与目录权限。"
goto :fail

:err_pip
set "ERR=依赖安装失败（pip）。请检查网络/代理、磁盘空间，或先手动执行 pip install -r requirements.txt。"
goto :fail

:err_spec
set "ERR=PyInstaller spec 静态检查未通过。请把上面的检查输出回传，不要改 spec 关键节点。"
goto :fail

:err_build
set "ERR=PyInstaller 构建失败，或构建结束但未生成 dist\ZDH.exe。请把上面的完整构建日志回传。"
goto :fail

:err_stage
set "ERR=外置资源复制失败，或 dist\ZDH.exe 在复制阶段丢失。请检查 dist 目录写入权限。"
goto :fail

:err_hash
set "ERR=计算 SHA256 失败（PowerShell Get-FileHash 不可用）。可手动执行：certutil -hashfile dist\ZDH.exe SHA256"
goto :fail

:fail
echo.
echo ============================================================
echo   构建失败
echo ============================================================
echo   原因：%ERR%
echo.
echo   常见错误与处理：
echo     - 缺少 VC 运行库：安装 Microsoft Visual C++ 2015-2022 Redistributable (x64) 后重试
echo     - 杀毒软件误报/拦截：把仓库目录加入白名单后重试（构建产物本身也可能被误报）
echo     - tkinter 缺失：用 python.org 官方安装包重装 3.13，并确认包含 tcl/tk
echo     - 磁盘空间不足：至少预留 3 GB 给 build\ 与 dist\
echo.
echo   请把本窗口完整输出回传给开发者，不要只发最后一行。
echo.
pause
exit /b 1
