@echo off
REM 個股期貨正價差監控 — Windows 一鍵啟動
REM 第一次執行會建立 venv 並安裝 fubon-neo，之後直接啟動。
setlocal
cd /d %~dp0
if not exist venv\Scripts\python.exe (
    echo 建立虛擬環境…
    python -m venv venv
    call venv\Scripts\activate.bat
    python -m pip install --upgrade pip
    pip install -r requirements.txt
) else (
    call venv\Scripts\activate.bat
)
python app.py
endlocal
