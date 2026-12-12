# TechPulse V2.0

V2.0 adds resumable collection, cached model analysis and per-recipient delivery tracking. Administrators manage subscriptions and retries through the CLI. The website remains read-only. See the [upgrade and operations guide](DEPLOYMENT.md).

TechPulse tracks repositories mentioned on Hacker News and collects public GitHub metadata and star snapshots. Its dashboard shows trends and collection health. A separate AI digest pipeline selects and summarizes updates and can deliver an edition by email when SMTP is configured. [简体中文](README.zh-CN.md)

## Architecture

```mermaid
flowchart LR
  HN[Hacker News] --> Collector[Python collector]
  GH[GitHub API] --> Collector
  Collector --> DB[(SQLite)]
  DB --> API[Go read-only API]
  API --> UI[Vue dashboard]
  Feeds[Configured digest sources] --> Digest[Python digest]
  DB --> Digest
  Digest --> DB
  Digest --> SMTP[Optional SMTP delivery]
```

## Quick start with sample data

Use Python 3.12+, Go 1.27+ and Node.js 22+. The demo seeds synthetic sample data. The commands below use a dedicated database and leave the digest and schedulers idle.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -c collector/requirements-lock.txt -e 'collector[dev]'
npm --prefix frontend ci
export TECHPULSE_DB_PATH="$PWD/var/techpulse-demo.db"
python -m techpulse_collector init-db --dataset sample
python -m techpulse_collector seed-demo
go -C server run ./cmd/api
```

On Windows PowerShell activate with `.venv\Scripts\Activate.ps1` and set the shared absolute database path with `$env:TECHPULSE_DB_PATH = Join-Path (Get-Location).Path 'var/techpulse-demo.db'`. Use a second terminal for `npm --prefix frontend run dev` (Windows: `npm.cmd`). Open `http://localhost:5173`. The dashboard shows the ranking and `/monitor` shows collector runs. The API defaults to `127.0.0.1:8091` and exposes `/healthz`.

## Configuration and live operation

- The Python collector and Go API read process environment variables. Set the same absolute SQLite path for both. The environment template describes GitHub and model settings, budgets, SMTP and recipients. [Environment template](.env.example)
- Live collection uses a separate database initialized with `init-db --dataset live`. `run-once --smoke` makes real upstream requests with a reduced GitHub budget. Use the sample workflow when checking installation.
- See the [deployment outline](DEPLOYMENT.md) for service setup. Review the service user, environment, paths and schedules before enabling live jobs. The digest command can send mail; keep SMTP unset during local demo and use tests with injected senders.

## Run outcomes

The digest keeps run status and per-source diagnostics locally in `digest_run`. `success` can include a genuinely empty feed. `partial` means delivery succeeded with a failed source or model extraction fallback. `failed` covers unavailable network sources or unsuccessful delivery; skipped and interrupted runs have separate states. A successfully delivered partial edition exits with code 0 to keep delivery and scheduler retry behavior explicit.

Source limits, parse errors and transport failures can reduce coverage. The chart is based on observed snapshots. External article content, feed data, recipients, runtime databases and logs require separate review before redistribution. Link to primary articles and use a synthetic demo.

## Testing

```sh
python -m pytest collector/tests -q
go -C server test ./...
npm --prefix frontend run build
```

For Go integration tests set `TECHPULSE_TEST_PYTHON` to the absolute path of the Python environment above. Tests inject HTTP and mail behavior. CI runs these checks without configuring a scheduler or SMTP.

## License and acknowledgements

TechPulse v2.0.0 is offered under the [MIT License](LICENSE) for original project material. See [Third-party notices](THIRD_PARTY_NOTICES.md) for dependencies and content boundaries. SMTP acceptance and recording delivery cannot be made atomic. Check delivery before manually resending after an interruption. Maintainer: [EthanKai (EthanKaiYH)](https://github.com/EthanKaiYH). Development included AI-assisted work.
