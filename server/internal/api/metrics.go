package api

import (
	"encoding/json"
	"net/http"
	"regexp"
)

// Only these fields are public. Notes also contain private network diagnostics.
type sourceMetric struct {
	Status    string `json:"status"`
	Stage     string `json:"stage"`
	MS        int    `json:"ms"`
	Requests  int    `json:"requests"`
	Count     int    `json:"count"`
	Observed  int    `json:"observed"`
	Successes int    `json:"successes"`
	Streak    int    `json:"streak"`
}

type editionMetrics struct {
	Date       string                  `json:"issue_date"`
	Sources    map[string]sourceMetric `json:"source_metrics"`
	Candidates int                     `json:"edition_candidates"`
	Selected   int                     `json:"edition_selected"`
	Repeated   int                     `json:"previously_sent_duplicates"`
	Tokens     *int                    `json:"tokens"`
}

var publicSource = regexp.MustCompile("^[A-Za-z0-9:/_.-]{1,90}$")

func (s *Server) digestMetrics(w http.ResponseWriter, r *http.Request) {
	if !s.store.ready(w) {
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	rows, err := s.store.db.QueryContext(ctx, `SELECT status, started_at, llm_calls, llm_failed, notes
        FROM digest_run WHERE json_valid(notes) AND json_type(notes,'$.source_metrics') = 'object'
        ORDER BY id DESC LIMIT 7`)
	if err != nil {
		mapDBError(w, err)
		return
	}
	defer rows.Close()
	var latest editionMetrics
	var state string
	var ts, calls, failures int64
	stopped := map[string]bool{}
	for rows.Next() {
		var status, notes string
		var started, total, failed int64
		if err := rows.Scan(&status, &started, &total, &failed, &notes); err != nil {
			mapDBError(w, err)
			return
		}
		var run editionMetrics
		if json.Unmarshal([]byte(notes), &run) != nil || run.Sources == nil {
			continue
		}
		if latest.Sources == nil {
			latest, state, ts, calls, failures = run, status, started, total, failed
			for name := range latest.Sources {
				if !publicSource.MatchString(name) {
					delete(latest.Sources, name)
				}
			}
		}
		for name, metric := range latest.Sources {
			switch run.Sources[name].Status {
			case "ok":
				metric.Observed++
				metric.Successes++
				stopped[name] = true
			case "failed":
				metric.Observed++
				if !stopped[name] {
					metric.Streak++
				}
			}
			latest.Sources[name] = metric
		}
	}
	if err := rows.Err(); err != nil {
		mapDBError(w, err)
		return
	}
	if latest.Sources == nil {
		writeJSON(w, 200, map[string]any{"edition": nil})
		return
	}
	var accepted, failed, unknown, pending, retries int
	err = s.store.db.QueryRowContext(ctx, `SELECT
        count(*) FILTER(WHERE status='accepted'),count(*) FILTER(WHERE status='failed'),
        count(*) FILTER(WHERE status='unknown'),count(*) FILTER(WHERE status IN ('pending','sending')),
        coalesce(sum(max(0, attempts-1)),0)
        FROM digest_delivery WHERE issue_id=(SELECT max(id) FROM digest_issue WHERE issue_date=?)`,
		latest.Date).Scan(&accepted, &failed, &unknown, &pending, &retries)
	if err != nil {
		mapDBError(w, err)
		return
	}
	writeJSON(w, 200, map[string]any{"edition": latest, "state": state, "started_at": ts, "calls": calls,
		"failures": failures, "accepted": accepted, "failed": failed, "unknown": unknown, "pending": pending, "retries": retries})
}
