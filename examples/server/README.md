# Shared server templates

Templates for running `bin/ki-http` on a server for a team. Replace the placeholders
(`ki.example.com`, `api.example.com`, `/srv/ki`, user `ki`) with yours.

| File | What |
|---|---|
| `ki-http.service` | systemd unit: `KI_SERVER=on`, the two webhooks, memory limits |
| `nginx-ki.conf` | TLS in front of `127.0.0.1:8790`, only `POST /mcp` passes |
| `crontab.txt` | `bin/ki-refresh` every minute + a nightly forced rebuild |

The server, its variables and the identity contract are described in the main README, section
"Shared server (off by default)".
