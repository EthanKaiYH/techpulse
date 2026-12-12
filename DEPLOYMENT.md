# Deployment outline

Run the Python collector and the Go API with the same absolute SQLite database path. The collector needs write access to that directory, including SQLite sidecar files. Serve the built Vue frontend and proxy /api and /healthz to the loopback Go listener. Run schema initialization before starting the API.

Initialize a separate database with init-db --dataset live for authorized live collection. Start with the sample workflow from the README when testing installation. Configure scheduled execution through your own service manager using separate working directories and least-privilege runtime accounts. Keep secrets in protected environment configuration and keep the database, logs and recipients private.

SMTP is optional. Enable it only for authorized delivery. A mail server can accept a message before the local database records that result. Verify delivery before manually resending an interrupted edition.

## Upgrade to V2.0

Stop schedulers and wait for active jobs to finish. Take a consistent SQLite backup and test the migration on a copy. Install the new collector with its migrations, then run `python -m techpulse_collector init-db --dataset live` against the intended live database. Use `sample` for demo databases. Start the matching Go API, check that `/healthz` reports schema `0004`, verify past editions and recipients, and serve the new frontend before resuming schedulers. Keep the previous application and database together for rollback. Reconcile any deliveries and subscription changes made after the backup before restoring it.

## Manage subscriptions

Run the following locally with the same database path and recipient configuration as the scheduled digest. List commands display email addresses. Keep the output private. The configured primary address remains the edition owner. Configured Cc recipients still see each other. CLI subscribers receive separate messages.

```sh
python -m techpulse_collector subscriptions list
python -m techpulse_collector subscriptions add reader@example.org
python -m techpulse_collector subscriptions remove reader@example.org
python -m techpulse_collector deliveries list 2026-12-11
```

The optional `digest --collect-only` command contacts sources and saves candidates without calling the model or sending mail. Running it again reuses successful inputs for the same edition, including empty feeds. The regular digest reuses those inputs too. The read-only dashboard at `/monitor` shows aggregate results from `/api/v1/digest/metrics`.

## Recover delivery

SMTP acceptance does not guarantee inbox delivery. After a crash, check the mail provider before resolving an uncertain result. Use `deliveries resolve YYYY-MM-DD ADDRESS accepted` or `deliveries resolve YYYY-MM-DD ADDRESS failed` only after verifying the outcome. Neither command sends mail.

The following command **sends real mail** to an active recipient using the saved edition. It skips addresses already recorded as accepted. Legacy editions have no per-address Cc history, so check the provider before targeting an old Cc recipient.

```sh
python -m techpulse_collector digest --resend 2026-12-11 --target reader@example.org
```

See the [Chinese operations guide](docs/TechPulse-V2.md) for recovery details.
