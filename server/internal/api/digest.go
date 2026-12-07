package api

import (
	"database/sql"
	"errors"
	"net/http"
	"time"
)

type digestIssue struct {
	Date       string `json:"issue_date"`
	Status     string `json:"status"`
	EventCount int    `json:"event_count"`
	SentAt     *int64 `json:"sent_at"`
}

type digestEvent struct {
	ID      int64  `json:"id"`
	Source  string `json:"source_id"`
	URL     string `json:"source_url"`
	Title   string `json:"title"`
	Summary string `json:"summary_zh"`
	Facts   string `json:"model_facts"`
	Kind    string `json:"event_type"`
}

func (s *Server) digestIssues(w http.ResponseWriter, r *http.Request) {
	if !s.store.ready(w) {
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	rows, err := s.store.db.QueryContext(ctx, `
        SELECT issue_date, status, event_count, sent_at
        FROM digest_issue AS issue
        WHERE id = (SELECT MAX(id) FROM digest_issue WHERE issue_date = issue.issue_date)
        ORDER BY issue_date DESC`)
	if err != nil {
		mapDBError(w, err)
		return
	}
	defer rows.Close()
	issues := make([]digestIssue, 0)
	for rows.Next() {
		var issue digestIssue
		if err := rows.Scan(&issue.Date, &issue.Status, &issue.EventCount, &issue.SentAt); err != nil {
			mapDBError(w, err)
			return
		}
		issues = append(issues, issue)
	}
	if err := rows.Err(); err != nil {
		mapDBError(w, err)
		return
	}
	day := s.now().In(time.FixedZone("Asia/Shanghai", 8*60*60)).AddDate(0, 0, -1).Format(time.DateOnly)
	if len(issues) == 0 || issues[0].Date < day {
		issues = append([]digestIssue{{Date: day, Status: "pending"}}, issues...)
	}
	writeJSON(w, http.StatusOK, map[string]any{"items": issues})
}

func (s *Server) digestDetail(w http.ResponseWriter, r *http.Request) {
	day := r.PathValue("date")
	if date, err := time.Parse(time.DateOnly, day); err != nil || date.Format(time.DateOnly) != day {
		apiError(w, http.StatusBadRequest, "invalid_parameter", "日期须为 YYYY-MM-DD")
		return
	}
	if !s.store.ready(w) {
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	issue := digestIssue{Date: day, Status: "pending"}
	events := make([]digestEvent, 0)
	var ids, body string
	err := s.store.db.QueryRowContext(ctx, `
        SELECT status, event_count, sent_at, event_ids, body_html
        FROM digest_issue WHERE issue_date = ? ORDER BY id DESC LIMIT 1`, day,
	).Scan(&issue.Status, &issue.EventCount, &issue.SentAt, &ids, &body)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		mapDBError(w, err)
		return
	}
	if err == nil {
		rows, err := s.store.db.QueryContext(ctx, `
            SELECT event.id, event.source_id, event.source_url, event.title,
                   COALESCE(event.summary_zh, ''), COALESCE(event.model_facts, ''), event.event_type
            FROM json_each(?) AS snapshot
            JOIN ai_event AS event ON event.id = snapshot.value
            ORDER BY CAST(snapshot.key AS INTEGER)`, ids)
		if err != nil {
			mapDBError(w, err)
			return
		}
		defer rows.Close()
		for rows.Next() {
			var event digestEvent
			if err := rows.Scan(&event.ID, &event.Source, &event.URL, &event.Title, &event.Summary, &event.Facts, &event.Kind); err != nil {
				mapDBError(w, err)
				return
			}
			events = append(events, event)
		}
		if err := rows.Err(); err != nil {
			mapDBError(w, err)
			return
		}
	}
	response := map[string]any{"issue": issue, "events": events, "generated": ids != ""}
	if r.URL.Query().Get("original") == "1" && ids != "" {
		response["body_html"] = body
	}
	writeJSON(w, http.StatusOK, response)
}
