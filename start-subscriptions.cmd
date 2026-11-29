@echo off
rem Start local vpnctl dashboard in WSL and open it in the Windows browser.
rem Close the "vpnctl Subscriptions" console window to stop the dashboard.
start "vpnctl Subscriptions" wsl.exe bash -lc "cd ~/vpnctl && . .venv/bin/activate && python3 -m tools.subscription_ui --inventory inventory/local.yml --publish-host test_vps --base-url https://sub-test.aksellpllus.com"
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:18766/"
