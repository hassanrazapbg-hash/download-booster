# Privacy Policy — Download Booster Connector

**Last updated:** December 25, 2026

Download Booster Connector ("the Extension") is a companion browser extension for the local Download Booster Windows desktop application.

## 1. Local-Only Operation
The Extension operates **100% locally** on your device. It communicates exclusively with your own Download Booster desktop app over loopback (`http://127.0.0.1`). It does **not** connect to any remote server, cloud service, or third party.

## 2. Data Collection & Transmission
The Extension collects, stores, sells, and transmits **zero** personal or browsing data to the developer or any external party. There is no analytics, telemetry, advertising, or tracking of any kind.

## 3. Data Accessed for Download Handoff
When download interception is enabled and you initiate an HTTP/HTTPS download, the Extension temporarily reads:
- The download URL, suggested filename, and referrer URL
- Your browser `User-Agent` header
- Cookies associated with the download URL (via the `cookies` permission)

This information is forwarded **directly and exclusively** to your local Download Booster desktop app (`http://127.0.0.1:<port>/add`), authenticated with your local token, solely to complete the download you initiated.

## 4. Local Settings Storage
The Extension stores only your configuration in `chrome.storage.local`:
- Interception enabled/disabled toggle
- Local bridge port
- Minimum file size threshold (MB)
- Local authentication token

This data never leaves your browser profile except when sent to `http://127.0.0.1` as an authentication header (`X-Auth-Token`).

## 5. Contact & Source Code
Project repository and issue tracker: https://github.com/hassanrazapbg-hash/download-booster
