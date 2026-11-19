@echo off
chcp 65001 >nul
rem ===== 健保藥品查詢瀏覽器 啟動檔 =====
rem 優先使用上層資料夾已有的 .venv,找不到才在此資料夾建立一個。
cd /d "%~dp0"

rem 資料庫來源(依序):環境變數 PHARMA_DB → data\db\current.json(網頁重建後的版本)→ 本資料夾的 pharma.db
if defined PHARMA_DB goto db_ok
if exist "data\db\current.json" goto db_ok
if exist "pharma.db" goto db_ok
echo [錯誤] 找不到資料庫。
echo 請把 pharma.db 放在這個資料夾,或先設定 PHARMA_DB 環境變數。
goto fail
:db_ok

set "PY="
for %%D in (".venv" "..\.venv" "..\..\.venv" "..\..\..\.venv") do (
  if not defined PY if exist "%%~D\Scripts\python.exe" set "PY=%%~fD\Scripts\python.exe"
)
if defined PY goto venv_ok

echo 找不到既有環境,建立虛擬環境 .venv ...
python -m venv .venv
if errorlevel 1 goto no_python
set "PY=%~dp0.venv\Scripts\python.exe"
:venv_ok
echo 使用的 Python: %PY%

rem 不只檢查套件存在,也檢查 Streamlit 夠新(新版程式用 width="stretch",舊版不認得)。不需要網路。
"%PY%" -c "import inspect, streamlit as st, pandas; raise SystemExit('width' not in inspect.signature(st.button).parameters)" >nul 2>&1
if not errorlevel 1 goto deps_ok
echo 安裝或更新所需套件 ...
"%PY%" -m pip install -r requirements.txt
if not errorlevel 1 goto deps_ok
echo pip 不可用,改用 uv 安裝 ...
uv pip install --python "%PY%" -r requirements.txt
if errorlevel 1 goto fail
:deps_ok

if not exist ".streamlit\secrets.toml" echo [提醒] 尚未設定管理者密碼,管理者功能無法登入。請見 README 的「管理者功能」。

echo 啟動中,瀏覽器會自動開啟。關閉此視窗即可停止程式。
"%PY%" -m streamlit run app.py
goto end

:no_python
echo [錯誤] 無法建立虛擬環境,請確認已安裝 Python 並加入 PATH。
:fail
echo.
pause
exit /b 1

:end
pause
