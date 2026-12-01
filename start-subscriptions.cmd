@echo off
rem Start the local vpnctl dashboard for the stable HTTPS subscription domain.
rem Only localhost:18766 is opened. 3x-ui requires an SSH tunnel on localhost:15117.
rem Close the "vpnctl Subscriptions" console window to stop the dashboard.
start "vpnctl Subscriptions" wsl.exe bash -lc "cd ~/vpnctl && . .venv/bin/activate && if [ -f private/xui-local.json ]; then exec python3 -m tools.subscription_ui --inventory inventory/local.yml --publish-host test_vps --base-url https://sub.aksellpllus.com --xui-config private/xui-local.json; else exec python3 -m tools.subscription_ui --inventory inventory/local.yml --publish-host test_vps --base-url https://sub.aksellpllus.com; fi"
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:18766/"
