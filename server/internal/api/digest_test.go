package api

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestDigestPublicSnapshot(t *testing.T) {
	env := buildDB(t, "live", false)
	env.Srv.now = func() time.Time { return time.Date(2026, 12, 1, 21, 0, 0, 0, time.UTC) }
	mustRunPy(t, env, `
import sqlite3, os
c = sqlite3.connect(os.environ["TECHPULSE_DB_PATH"])
c.execute("INSERT INTO digest_run (id, status, started_at, notes) VALUES (1, 'failed', 1, '{}')")
for n in range(1, 4):
    c.execute("""INSERT INTO ai_event (id, source_id, dedup_key, source_url, title, event_type,
                 first_seen_at, llm_status, raw_json) VALUES (?, 'rss:example', ?, ?, ?, 'model_data', 1,
                 'ok', 'raw-private@example.org')""",
              (n, str(n), f"https://example.org/{n}", f"Title {n}"))
c.execute("""INSERT INTO digest_issue (issue_date, recipient, status, event_count, event_ids,
             attempts, body_html, body_text, error, run_id)
             VALUES ('2026-11-30', 'recipient-private@example.org', 'failed', 2, '[2,1]', 2,
             '<p>Exact edition</p>', 'Exact edition', 'smtp-password-private', 1)""")
c.commit()
`)
	code, body := doGet(t, env.Srv, "/api/v1/digest/issues")
	if code != http.StatusOK {
		t.Fatalf("issues: %d %v", code, body)
	}
	issues := items(t, body)
	if len(issues) != 2 || issues[0]["issue_date"] != "2026-12-01" || issues[0]["status"] != "pending" ||
		issues[1]["status"] != "failed" {
		t.Fatalf("unexpected issues: %v", issues)
	}
	code, body = doGet(t, env.Srv, "/api/v1/digest/issues/2026-11-30?original=1")
	if code != http.StatusOK || body["generated"] != true || body["body_html"] != "<p>Exact edition</p>" {
		t.Fatalf("detail: %d %v", code, body)
	}
	events := body["events"].([]any)
	if len(events) != 2 || events[0].(map[string]any)["id"] != float64(2) || events[1].(map[string]any)["id"] != float64(1) {
		t.Fatalf("unexpected snapshot: %v", events)
	}
	encoded, _ := json.Marshal(body)
	for _, forbidden := range []string{"raw_json", "recipient", "@example.org", "smtp-password-private"} {
		if strings.Contains(string(encoded), forbidden) {
			t.Fatalf("unexpected private field %q", forbidden)
		}
	}
	code, body = doGet(t, env.Srv, "/api/v1/digest/issues/2026-12-01")
	if code != http.StatusOK || body["generated"] != false || len(body["events"].([]any)) != 0 {
		t.Fatalf("missing issue: %d %v", code, body)
	}
	code, _ = doGet(t, env.Srv, "/api/v1/digest/issues/2026-02-31")
	if code != http.StatusBadRequest {
		t.Fatalf("invalid date: %d", code)
	}
	code, body = doGet(t, env.Srv, "/api/v1/runs/history")
	if code != http.StatusOK || len(items(t, body)) != 0 {
		t.Fatalf("digest leaked into existing history: %d %v", code, body)
	}
}
