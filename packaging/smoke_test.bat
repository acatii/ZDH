@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

rem ============================================================
rem  ZDH 1.0.0 离线冒烟测试（对 dist\ZDH.exe）
rem
rem  检查项（全部不需要游戏、不需要控制板）：
rem    1) 产物存在
rem    2) --version 退出码 0 且版本号为 1.0.0
rem    3) --help 退出码 0 且包含 --config-ui / --offline
rem    4) --offline 离线自检退出码 0，且自检报告 ok=true、fail=0
rem    5) --config-ui 配置页能启动（启动后立即关闭）
rem    6) 自检日志/报告落盘完整
rem
rem  每项独立判定，失败会累计；结束时给出总结并以非 0 退出码返回。
rem ============================================================

cd /d "%~dp0.."
set "ROOT=%CD%"
set "DIST=%ROOT%\dist"
set "EXE=%DIST%\ZDH.exe"
set "LOGDIR=%DIST%\logs"
set "REPORTDIR=%LOGDIR%\selfcheck"
set "OUT=%TEMP%\zdh_smoke_out.txt"
set "FAILED=0"

echo.
echo ============================================================
echo   ZDH 1.0.0 离线冒烟测试
echo   被测产物：%EXE%
echo ============================================================
echo.

rem ---------- 1/6 产物存在 ----------
echo [1/6] 检查 dist\ZDH.exe 是否存在...
if exist "%EXE%" goto :check_version
call :fail_check "未找到 %EXE%。请先双击 packaging\build_exe.bat 完成构建。"
goto :summary

rem ---------- 2/6 版本号 ----------
:check_version
echo [2/6] 检查 --version...
"%EXE%" --version >"%OUT%" 2>&1
set "RC=%ERRORLEVEL%"
type "%OUT%"
if not "%RC%"=="0" call :fail_check "--version 退出码为 %RC%（期望 0）"
findstr /C:"1.0.0" "%OUT%" >nul 2>&1
if errorlevel 1 call :fail_check "--version 输出中未找到版本号 1.0.0"
if "%FAILED%"=="0" echo       [通过] 版本号输出包含 1.0.0

rem ---------- 3/6 帮助信息 ----------
echo [3/6] 检查 --help...
"%EXE%" --help >"%OUT%" 2>&1
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" call :fail_check "--help 退出码为 %RC%（期望 0）"
findstr /C:"--config-ui" "%OUT%" >nul 2>&1
if errorlevel 1 call :fail_check "--help 缺少 --config-ui（配置页入口）"
findstr /C:"--offline" "%OUT%" >nul 2>&1
if errorlevel 1 call :fail_check "--help 缺少 --offline（离线自检入口）"

rem ---------- 4/6 离线自检 ----------
echo [4/6] 执行 --offline 离线自检（可能需要十几秒）...
"%EXE%" --offline >"%OUT%" 2>&1
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" call :fail_check "--offline 退出码为 %RC%（期望 0；FAIL 项见下方输出）"
type "%OUT%"

set "REPORT="
for /f "delims=" %%f in ('dir /b /o-d "%REPORTDIR%\selfcheck_*.json" 2^>nul') do if not defined REPORT set "REPORT=%REPORTDIR%\%%f"
if not defined REPORT goto :no_report
if not exist "%REPORT%" goto :no_report

powershell -NoProfile -Command "$j = Get-Content -Raw -Encoding UTF8 '%REPORT%' | ConvertFrom-Json; if ($j.ok -ne $true) { exit 3 }; if ($j.counts.fail -ne 0) { exit 4 }"
if errorlevel 1 call :fail_check "自检报告存在失败项：%REPORT%（打开 JSON 查看 detail 与 hint）"
goto :check_ui

:no_report
call :fail_check "未生成自检报告：%REPORTDIR%\selfcheck_*.json"

rem ---------- 5/6 配置页启动 ----------
:check_ui
echo [5/6] 检查配置页能否启动（--config-ui，12 秒后自动关闭）...
start "" "%EXE%" --config-ui
timeout /t 12 /nobreak >nul
tasklist /FI "IMAGENAME eq ZDH.exe" /NH 2>nul | findstr /I "ZDH.exe" >nul
if errorlevel 1 goto :ui_failed
echo       [通过] 配置页进程已启动
taskkill /IM ZDH.exe /F >nul 2>&1
goto :check_logs

:ui_failed
call :fail_check "配置页未启动或启动后立即退出（常见原因：tkinter 未打包、无桌面会话、缺少 VC 运行库）"
taskkill /IM ZDH.exe /F >nul 2>&1

rem ---------- 6/6 日志与报告 ----------
:check_logs
echo [6/6] 检查日志与自检报告落盘...
if not exist "%REPORTDIR%" goto :logs_missing
if not defined REPORT goto :logs_missing
for %%f in ("%REPORT%") do if %%~zf LSS 100 goto :logs_missing
echo       [通过] 自检 JSON 报告：%REPORT%
goto :summary

:logs_missing
call :fail_check "日志/报告落盘不完整：%REPORTDIR% 不存在、为空或文件过小"

rem ---------- 总结 ----------
:summary
echo.
if %FAILED% GTR 0 goto :summary_failed

echo ============================================================
echo   冒烟测试通过（离线范围，不代表实机链路已验证）
echo ============================================================
echo   版本、帮助、离线自检、配置页启动、日志落盘均正常。
echo   下一步：按 docs/packaging_plan.md 第 6 节在 Windows 实机继续验收，
echo   并把 dist\ZDH.exe 的 SHA256、构建日志、本窗口输出回传给开发者。
echo.
pause
exit /b 0

:summary_failed
echo ============================================================
echo   冒烟测试失败：共 %FAILED% 项
echo ============================================================
echo   请把本窗口完整输出（含上面每一项的实际输出）回传给开发者，
echo   不要只发最后一行。不要在不通过的情况下对外声称 exe 可用。
echo.
pause
exit /b 1

rem ============================================================
rem  子过程：累计失败项
rem ============================================================
:fail_check
echo       [失败] %~1
set /a FAILED+=1
exit /b 0
