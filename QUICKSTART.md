# ThetaBot — Quickstart

The short version. Full detail: **[README.md](./README.md)**. Setting up with an AI assistant? Point it at **[AGENTS.md](./AGENTS.md)**.

> Reads Robinhood, scans, and posts alerts to a webhook. It scores each alert and never places an order. Only the read-only allowlist can be sent, and `/health` reports `orders_possible: false`. A person who trades an alert can still be assigned — only watch names you will own. Not financial advice.

## Before you start
- A **Robinhood** account with **options enabled** and **agentic access** (set up in the Robinhood app).
- A small VPS.

## 1. Get your Robinhood token (on your computer, once)
```bash
python -m agentic.tools.rh_login
```
Creates `data/rh_oauth.json`. Keep it secret — never commit or share it.

## 2. Get a server
Create a VPS (Hostinger — **https://www.hostinger.com?REFERRALCODE=LRBKTHIELNOA**), choose **Ubuntu**, and paste this into the **"Post-install script"** field:
```
#!/bin/bash
curl -fsSL https://raw.githubusercontent.com/drwatson93/ThetaBot/main/scripts/bootstrap.sh | bash
```
(Or SSH in later and run that one line yourself.)

## 3. Configure
```bash
nano ~/ThetaBot/.env            # DASHBOARD_PASSWORD and CONTROL_TOKEN (optional PAUSE_TOKEN)
nano ~/ThetaBot/config.yaml     # watchlist; market_data: robinhood
```
Upload the token from your computer:
```bash
scp data/rh_oauth.json root@YOUR_VPS_IP:~/ThetaBot/data/
```
Old `mode` and `i_understand_live_trading` keys are ignored.

## 4. Start
```bash
cd ~/ThetaBot && docker compose up -d --build
```

## 5. Check health and the ops JSON
```bash
ssh -L 8000:localhost:8000 root@YOUR_VPS_IP
curl -s http://localhost:8000/health
curl -s -u VIEWER_USER:VIEWER_PASSWORD http://localhost:8000/api/ops
```
There is no HTML page. `/health` is public. The view-only login reads `/api/ops`, `/api/scan-status`, `/api/alerts`, `/api/audit`, `/api/positions`, and `/api/decisions`. For an always-on URL, see **README → Accessing the JSON API**.

## 6. Confirm it is scanning
`/health` should show `"orders_hard_disabled":true`, `"orders_possible":false`, `"practice":true`, and a `scanner` object. Edit `config.yaml` to change the watchlist, then `docker compose up -d`.
