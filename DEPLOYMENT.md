# Deployment outline

Run the Python collector and the Go API with the same absolute SQLite database path. The collector needs write access to that directory, including SQLite sidecar files. Serve the built Vue frontend and proxy /api and /healthz to the loopback Go listener. Run schema initialization before starting the API.

Initialize a separate database with init-db --dataset live for authorized live collection. Start with the sample workflow from the README when testing installation. Configure scheduled execution through your own service manager using separate working directories and least-privilege runtime accounts. Keep secrets in protected environment configuration and keep the database, logs and recipients private.

SMTP is optional. Enable it only for authorized delivery. A mail server can accept a message before the local database records that result. Verify delivery before manually resending an interrupted edition.
