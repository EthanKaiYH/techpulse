// HTTP 层：统一参数校验、分页、错误结构与数据库超时。
package api

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	defaultPageSize = 20
	maxPageSize     = 50
	defaultDays     = 30
	maxDays         = 30
	defaultHours    = 24
	maxHours        = 24
)

type Server struct {
	store *Store
	now   func() time.Time // 可注入时钟（测试用）
}

func New(dbPath string) (*Server, error) {
	store, err := Open(dbPath)
	if err != nil {
		return nil, err
	}
	return &Server{store: store, now: time.Now}, nil
}

func (s *Server) Close() error { return s.store.Close() }

func (s *Server) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.handleHealth)
	mux.HandleFunc("GET /api/v1/repos", s.handleRepos)
	mux.HandleFunc("GET /api/v1/repos/{id}", s.handleRepoDetail)
	mux.HandleFunc("GET /api/v1/runs/latest", s.handleLatestRun)
	mux.HandleFunc("GET /api/v1/runs/history", s.handleRunsHistory)
	mux.HandleFunc("GET /api/v1/runs/{id}/details", s.handleRunDetails)
	mux.HandleFunc("GET /api/v1/digest/metrics", s.digestMetrics)
	mux.HandleFunc("GET /api/v1/digest/issues", s.digestIssues)
	mux.HandleFunc("GET /api/v1/digest/issues/{date}", s.digestDetail)
	return mux
}

// ---- 响应工具 ----

type errorBody struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
}

func apiError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, errorBody{Code: code, Message: message})
}

func (s *Server) dbCtx(r *http.Request) (context.Context, context.CancelFunc) {
	return context.WithTimeout(r.Context(), QueryTimeout)
}

// mapDBError 统一把查询错误映射为 HTTP 状态与错误码。
func mapDBError(w http.ResponseWriter, err error) {
	if errors.Is(err, context.DeadlineExceeded) {
		apiError(w, http.StatusServiceUnavailable, "db_timeout", "数据库查询超时")
		return
	}
	log.Printf("db error: %v", err)
	apiError(w, http.StatusInternalServerError, "internal", "内部错误")
}

// ---- handlers ----

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	ok, reason := s.store.SchemaReady(ctx)
	dataset := ""
	if ok {
		dataset, _ = s.store.Dataset(ctx)
		writeJSON(w, http.StatusOK, map[string]any{
			"status":         "ok",
			"schema_version": SchemaVersion,
			"dataset":        dataset,
		})
		return
	}
	writeJSON(w, http.StatusServiceUnavailable, map[string]any{
		"status": "unavailable",
		"reason": reason,
	})
}

func parseQueryInt(w http.ResponseWriter, r *http.Request, name string, def int) (int, bool) {
	raw := r.URL.Query().Get(name)
	if raw == "" {
		return def, true
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"参数 "+name+" 必须是整数")
		return 0, false
	}
	return v, true
}

// maxQLength 是搜索关键词的最大字符数（去首尾空白后按 rune 计）。
const maxQLength = 80

func (s *Server) handleRepos(w http.ResponseWriter, r *http.Request) {
	page, ok := parseQueryInt(w, r, "page", 1)
	if !ok {
		return
	}
	pageSize, ok := parseQueryInt(w, r, "page_size", defaultPageSize)
	if !ok {
		return
	}
	if page < 1 || pageSize < 1 || pageSize > maxPageSize {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"page 必须 ≥1，page_size 必须在 1..50")
		return
	}

	// window：24h | 7d | 30d，默认 7d；显式给出空值或非法值一律 400
	window := Window7d
	if r.URL.Query().Has("window") {
		window = r.URL.Query().Get("window")
		if _, ok := windowDurations[window]; !ok {
			apiError(w, http.StatusBadRequest, "invalid_parameter",
				"window 必须是 24h、7d 或 30d")
			return
		}
	}

	// sort：mentions | stars，默认 mentions
	sortBy := r.URL.Query().Get("sort")
	if sortBy == "" {
		sortBy = SortMentions
	}
	if sortBy != SortMentions && sortBy != SortStars {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"sort 必须是 mentions 或 stars")
		return
	}

	// q：去首尾空白，最多 80 字符
	q := strings.TrimSpace(r.URL.Query().Get("q"))
	if utf8.RuneCountInString(q) > maxQLength {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"q 最多 "+strconv.Itoa(maxQLength)+" 个字符")
		return
	}

	// language：忽略大小写及首尾空白，空值表示全部
	language := strings.TrimSpace(r.URL.Query().Get("language"))

	ctx, cancel := s.dbCtx(r)
	defer cancel()
	if !s.store.ready(w) {
		return
	}
	resp, err := s.store.ListRepos(ctx, s.now(), ListParams{
		Window:   window,
		Q:        q,
		Language: language,
		Sort:     sortBy,
		Page:     page,
		PageSize: pageSize,
	})
	if err != nil {
		mapDBError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleRepoDetail(w http.ResponseWriter, r *http.Request) {
	idRaw := r.PathValue("id")
	id, err := strconv.ParseInt(idRaw, 10, 64)
	if err != nil || id <= 0 {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"仓库 ID 必须是正整数")
		return
	}
	days, ok := parseQueryInt(w, r, "days", defaultDays)
	if !ok {
		return
	}
	if days < 1 || days > maxDays {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"days 必须在 1..30")
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	if !s.store.ready(w) {
		return
	}
	detail, err := s.store.RepoDetail(ctx, s.now(), id, days)
	if err != nil {
		mapDBError(w, err)
		return
	}
	if detail == nil {
		apiError(w, http.StatusNotFound, "not_found", "未知仓库 ID")
		return
	}
	writeJSON(w, http.StatusOK, detail)
}

func (s *Server) handleLatestRun(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	if !s.store.ready(w) {
		return
	}
	run, freshness, dataset, err := s.store.LatestRun(ctx, s.now())
	if err != nil {
		mapDBError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, RunsLatestResponse{Dataset: dataset, Run: run, Freshness: freshness})
}

// handleRunsHistory 采集运行历史（大屏用）。窗口按同一 UTC 时刻闭合区间取数。
func (s *Server) handleRunsHistory(w http.ResponseWriter, r *http.Request) {
	hours, ok := parseQueryInt(w, r, "hours", defaultHours)
	if !ok {
		return
	}
	if hours < 1 || hours > maxHours {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"hours 必须在 1..24")
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	if !s.store.ready(w) {
		return
	}
	resp, err := s.store.RunHistory(ctx, s.now(), hours)
	if err != nil {
		mapDBError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

// handleRunDetails 按运行编号返回运行摘要与分组原因（大屏「查看详情」用）。
func (s *Server) handleRunDetails(w http.ResponseWriter, r *http.Request) {
	idRaw := r.PathValue("id")
	id, err := strconv.ParseInt(idRaw, 10, 64)
	if err != nil || id <= 0 {
		apiError(w, http.StatusBadRequest, "invalid_parameter",
			"运行编号必须是正整数")
		return
	}
	ctx, cancel := s.dbCtx(r)
	defer cancel()
	if !s.store.ready(w) {
		return
	}
	details, err := s.store.RunDetails(ctx, id)
	if err != nil {
		mapDBError(w, err)
		return
	}
	if details == nil {
		apiError(w, http.StatusNotFound, "not_found", "未知运行编号")
		return
	}
	writeJSON(w, http.StatusOK, details)
}

// ready 当数据库文件缺失（未初始化）时返回统一的 503。
func (st *Store) ready(w http.ResponseWriter) bool {
	if st.db == nil {
		apiError(w, http.StatusServiceUnavailable, "unavailable",
			"数据库文件不存在（尚未 init-db）")
		return false
	}
	return true
}
