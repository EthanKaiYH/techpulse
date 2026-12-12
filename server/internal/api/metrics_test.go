package api

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestMetricsPrivacy(t *testing.T) {
	env := buildDB(t, "live", false)
	code, b := doGet(t, env.Srv, "/api/v1/digest/metrics")
	if code != 200 || b["edition"] != nil {
		t.Fatalf("empty %d %v", code, b)
	}
	mustRunPy(t, env, `
import json,os,sqlite3
c=sqlite3.connect(os.environ["TECHPULSE_DB_PATH"])
for status in ("ok","failed","failed"):
    notes=json.dumps(dict(issue_date="2026-12-01",source_requests=["private"],source_metrics={"rss":{"status":status,"ms":12,"error":"private"},"a@private":{}}))
    c.execute("insert into digest_run(status,started_at,notes) values('success',1,?)",(notes,))
c.execute("""insert into digest_issue(issue_date,recipient,status,event_count,event_ids,body_html,body_text,run_id,attempts)
 values('2026-12-01','private','sent',0,'[]','private','private',3,1)""")
c.execute("insert into digest_delivery(issue_id,address,role,status,attempts) values(1,'private','owner','accepted',2)")
c.commit()
`)
	code, b = doGet(t, env.Srv, "/api/v1/digest/metrics")
	data, _ := json.Marshal(b)
	if code != 200 || b["accepted"] != float64(1) || b["retries"] != float64(1) ||
		strings.Contains(string(data), "private") || !strings.Contains(string(data), `"streak":2`) {
		t.Fatalf("metrics %d %s", code, data)
	}
}
