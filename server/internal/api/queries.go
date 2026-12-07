// 查询与响应类型：指标口径全部按 UTC 自然日。
package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"
)

const day = int64(86400)
const observeWindowDays = 7

// 榜单时间窗口与排序方式的合法取值。
const (
	Window24h    = "24h"
	Window7d     = "7d"
	Window30d    = "30d"
	SortMentions = "mentions"
	SortStars    = "stars"
)

var windowDurations = map[string]int64{
	Window24h: day,
	Window7d:  observeWindowDays * day,
	Window30d: 30 * day,
}

// ListParams 是 /api/v1/repos 的已校验查询参数。
type ListParams struct {
	Window   string // 24h | 7d | 30d
	Q        string // 去除首尾空白后的关键词（≤80 字符）
	Language string // 空值表示全部
	Sort     string // mentions | stars
	Page     int
	PageSize int
}

type GrowthDates struct {
	Current  string `json:"current"`
	Previous string `json:"previous"`
}

type RepoItem struct {
	ID               int64        `json:"id"`
	CanonicalName    string       `json:"canonical_name"`
	DisplayName      string       `json:"display_name"`
	HTMLURL          string       `json:"html_url"`
	Language         string       `json:"language"`
	Description      string       `json:"description"`
	LatestStars      *int64       `json:"latest_stars"`
	LatestForks      *int64       `json:"latest_forks"`
	LastObservedAt   *int64       `json:"last_observed_at"`
	LastObservedDate string       `json:"last_observed_date"`
	Available        bool         `json:"available"`
	Mentions         int64        `json:"mentions"` // 当前请求窗口内的提及数
	Mentions7d       int64        `json:"mentions_7d"`
	StarGrowth7d     *int64       `json:"star_growth_7d"`
	GrowthDates      *GrowthDates `json:"growth_dates"`
	Topics           []string     `json:"topics,omitempty"`         // GitHub topics（仅详情）
	DescriptionZh    *string      `json:"description_zh,omitempty"` // 中文简介（LLM 翻译缓存）
}

type ReposResponse struct {
	Dataset   string     `json:"dataset"`
	Window    string     `json:"window"`
	Sort      string     `json:"sort"`
	Total     int64      `json:"total"`
	Page      int        `json:"page"`
	PageSize  int        `json:"page_size"`
	Languages []string   `json:"languages"`
	Items     []RepoItem `json:"items"`
}

type StoryItem struct {
	ID          int64  `json:"id"`
	Title       string `json:"title"`
	URL         string `json:"url"`
	HNURL       string `json:"hn_url"`
	Score       *int64 `json:"score"`
	Descendants *int64 `json:"descendants"`
	PostedAt    *int64 `json:"posted_at"`
}

type SnapshotPoint struct {
	Date       string `json:"date"`
	Stars      *int64 `json:"stars"`
	Forks      *int64 `json:"forks"`
	ObservedAt *int64 `json:"observed_at"`
}

type RepoDetail struct {
	Dataset   string          `json:"dataset"`
	Repo      RepoItem        `json:"repo"`
	Stories   []StoryItem     `json:"stories"`
	Snapshots []SnapshotPoint `json:"snapshots"`
}

type RunInfo struct {
	ID             int64   `json:"id"`
	Status         string  `json:"status"`
	Mode           string  `json:"mode"`
	Dataset        string  `json:"dataset"`
	StartedAt      int64   `json:"started_at"`
	FinishedAt     *int64  `json:"finished_at"`
	HnTopCount     *int64  `json:"hn_top_count"`
	HnNewCount     *int64  `json:"hn_new_count"`
	Discovered     int64   `json:"discovered"`
	NewStories     int64   `json:"new_stories"`
	ProcessedItems int64   `json:"processed_items"`
	FailedItems    int64   `json:"failed_items"`
	CandidatesNew  int64   `json:"candidates_new"`
	Linked         int64   `json:"linked"`
	Snapshots      int64   `json:"snapshots"`
	GithubRequests int64   `json:"github_requests"`
	GithubDeferred int64   `json:"github_deferred"`
	Notes          *string `json:"notes"` // 兼容字段，公开响应固定为 null。
}

type Freshness struct {
	FirstHNCollectedAt   *int64 `json:"first_hn_collected_at"`   // 最早 HN 帖子首次收录时间
	HNLastCollectedAt    *int64 `json:"hn_last_collected_at"`    // 最近一次已收录可见 HN 帖子的采集时间
	GithubLastObservedAt *int64 `json:"github_last_observed_at"` // 最近成功观测的 GitHub 仓库时间
	GithubCooldownUntil  *int64 `json:"github_cooldown_until"`   // 有效冷却截止（未来时刻才返回）
}

type RunsLatestResponse struct {
	Dataset   string     `json:"dataset"`
	Run       *RunInfo   `json:"run"` // 空库为 null
	Freshness *Freshness `json:"freshness"`
}

// runHistoryLimit 是 /api/v1/runs/history 单次返回的最大记录数，超出时 truncated=true。
const runHistoryLimit = 100

// RunHistoryItem 是 /api/v1/runs/history.items 的公开数据契约（大屏图与表共用）。
type RunHistoryItem struct {
	ID             int64  `json:"id"`
	StartedAt      int64  `json:"started_at"`
	FinishedAt     *int64 `json:"finished_at"`
	Status         string `json:"status"`
	Mode           string `json:"mode"`
	NewStories     int64  `json:"new_stories"`
	GithubRequests int64  `json:"github_requests"`
	GithubDeferred int64  `json:"github_deferred"`
}

type RunsHistoryResponse struct {
	Dataset   string           `json:"dataset"`
	Hours     int              `json:"hours"`
	AsOf      int64            `json:"as_of"`
	Truncated bool             `json:"truncated"`
	Items     []RunHistoryItem `json:"items"`
}

func utcDate(ts int64) string {
	return time.Unix(ts, 0).UTC().Format("2006-01-02")
}

func startOfUTCDay(t time.Time) int64 {
	u := t.UTC()
	u = time.Date(u.Year(), u.Month(), u.Day(), 0, 0, 0, 0, time.UTC)
	return u.Unix()
}

// ListRepos 返回榜单：全库搜索与语言筛选 → 计算提及与排序 → 分页。
// 所有查询在同一只读事务内完成，保证 total、语言选项与分页结果同快照。
func (s *Store) ListRepos(ctx context.Context, now time.Time, p ListParams) (ReposResponse, error) {
	resp := ReposResponse{
		Page:      p.Page,
		PageSize:  p.PageSize,
		Window:    p.Window,
		Sort:      p.Sort,
		Languages: []string{},
	}
	var err error
	resp.Dataset, err = s.Dataset(ctx)
	if err != nil {
		return resp, err
	}

	asOf := now.Unix()
	duration := windowDurations[p.Window]
	since := asOf - duration // 区间 [asOf-duration, asOf)
	since7d := asOf - observeWindowDays*day
	today := utcDate(asOf)
	weekAgo := utcDate(asOf - observeWindowDays*day)

	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return resp, err
	}
	defer func() { _ = tx.Rollback() }()

	// 全库语言选项（去空、去重、稳定排序），供前端筛选切换
	langRows, err := tx.QueryContext(ctx, `
		SELECT DISTINCT language FROM github_repo
		WHERE language IS NOT NULL AND language != ''`)
	if err != nil {
		return resp, err
	}
	seenLang := map[string]bool{}
	for langRows.Next() {
		var lang string
		if err := langRows.Scan(&lang); err != nil {
			langRows.Close()
			return resp, err
		}
		if !seenLang[lang] {
			seenLang[lang] = true
			resp.Languages = append(resp.Languages, lang)
		}
	}
	if err := langRows.Err(); err != nil {
		langRows.Close()
		return resp, err
	}
	langRows.Close()
	sort.SliceStable(resp.Languages, func(i, j int) bool {
		return strings.ToLower(resp.Languages[i]) < strings.ToLower(resp.Languages[j])
	})

	// 过滤条件（参数化；排序用固定映射，不拼接用户输入）
	var conds []string
	var args []any
	if p.Language != "" {
		conds = append(conds, "lower(r.language) = lower(?)")
		args = append(args, p.Language)
	}
	if p.Q != "" {
		// instr 匹配：% 和 _ 按普通文本处理，不作为 LIKE 通配符
		conds = append(conds,
			"instr(lower(r.canonical_name), lower(?)) > 0 OR instr(lower(r.display_name), lower(?)) > 0")
		args = append(args, p.Q, p.Q)
	}
	where := ""
	if len(conds) > 0 {
		where = "WHERE " + strings.Join(conds, " AND ")
	}

	if err := tx.QueryRowContext(ctx,
		"SELECT COUNT(*) FROM github_repo r "+where, args...).Scan(&resp.Total); err != nil {
		return resp, err
	}

	// 当前窗口提及数：只计可见且有发布时间的帖子，按 HN 帖子 ID 去重
	mRows, err := tx.QueryContext(ctx, `
		SELECT sr.repo_id, COUNT(DISTINCT sr.story_id)
		FROM story_repo sr
		JOIN hn_story s ON s.id = sr.story_id
		WHERE s.visible = 1 AND s.posted_at IS NOT NULL AND s.posted_at >= ? AND s.posted_at < ?
		GROUP BY sr.repo_id`, since, asOf)
	if err != nil {
		return resp, err
	}
	mentions := map[int64]int64{}
	for mRows.Next() {
		var repoID, m int64
		if err := mRows.Scan(&repoID, &m); err != nil {
			mRows.Close()
			return resp, err
		}
		mentions[repoID] = m
	}
	if err := mRows.Err(); err != nil {
		mRows.Close()
		return resp, err
	}
	mRows.Close()

	// 近 7 日提及数（与 v0.2 口径一致）
	m7Rows, err := tx.QueryContext(ctx, `
		SELECT sr.repo_id, COUNT(DISTINCT sr.story_id)
		FROM story_repo sr
		JOIN hn_story s ON s.id = sr.story_id
		WHERE s.visible = 1 AND s.posted_at IS NOT NULL AND s.posted_at >= ?
		GROUP BY sr.repo_id`, since7d)
	if err != nil {
		return resp, err
	}
	mentions7d := map[int64]int64{}
	for m7Rows.Next() {
		var repoID, m int64
		if err := m7Rows.Scan(&repoID, &m); err != nil {
			m7Rows.Close()
			return resp, err
		}
		mentions7d[repoID] = m
	}
	if err := m7Rows.Err(); err != nil {
		m7Rows.Close()
		return resp, err
	}
	m7Rows.Close()

	// 排序：mentions 按当前窗口提及降序；stars 按总 Star 降序、缺测置后；同值按 ID 升序
	orderBy := "COALESCE(m.mentions, 0) DESC, r.id ASC"
	if p.Sort == SortStars {
		orderBy = "(r.latest_stars IS NULL) ASC, r.latest_stars DESC, r.id ASC"
	}

	query := `
		WITH m AS (
			SELECT sr.repo_id, COUNT(DISTINCT sr.story_id) AS mentions
			FROM story_repo sr
			JOIN hn_story s ON s.id = sr.story_id
			WHERE s.visible = 1 AND s.posted_at IS NOT NULL AND s.posted_at >= ? AND s.posted_at < ?
			GROUP BY sr.repo_id
		)
		SELECT r.id, r.canonical_name, r.display_name, r.html_url,
		       COALESCE(r.language, ''), COALESCE(r.description, ''),
		       r.latest_stars, r.latest_forks, r.last_observed_at, r.available,
		       r.description_zh
		FROM github_repo r
		LEFT JOIN m ON m.repo_id = r.id
		` + where + `
		ORDER BY ` + orderBy + `
		LIMIT ? OFFSET ?`
	qArgs := append([]any{since, asOf}, args...)
	qArgs = append(qArgs, p.PageSize, (p.Page-1)*p.PageSize)
	rows, err := tx.QueryContext(ctx, query, qArgs...)
	if err != nil {
		return resp, err
	}
	resp.Items = []RepoItem{}
	for rows.Next() {
		var item RepoItem
		var latestStars, latestForks, lastObserved sql.NullInt64
		var available int64
		var descZh sql.NullString
		if err := rows.Scan(
			&item.ID, &item.CanonicalName, &item.DisplayName, &item.HTMLURL,
			&item.Language, &item.Description,
			&latestStars, &latestForks, &lastObserved, &available,
			&descZh,
		); err != nil {
			return resp, err
		}
		item.Available = available == 1
		if descZh.Valid && strings.TrimSpace(descZh.String) != "" {
			v := descZh.String
			item.DescriptionZh = &v
		}
		if latestStars.Valid {
			v := latestStars.Int64
			item.LatestStars = &v
		}
		if latestForks.Valid {
			v := latestForks.Int64
			item.LatestForks = &v
		}
		if lastObserved.Valid {
			v := lastObserved.Int64
			item.LastObservedAt = &v
			item.LastObservedDate = utcDate(v)
		}
		item.Mentions = mentions[item.ID]
		item.Mentions7d = mentions7d[item.ID]
		resp.Items = append(resp.Items, item)
	}
	if err := rows.Err(); err != nil {
		return resp, err
	}
	if err := rows.Close(); err != nil {
		return resp, err
	}

	// star_growth_7d = 当前 UTC 日快照 - 7 天前 UTC 日快照；任一缺失为 null
	gRows, err := tx.QueryContext(ctx, `
		SELECT repo_id, observed_date, stars
		FROM repo_snapshot_daily
		WHERE observed_date IN (?, ?)`, today, weekAgo)
	if err != nil {
		return resp, err
	}
	type pair struct{ today, weekAgo *int64 }
	growth := map[int64]pair{}
	for gRows.Next() {
		var repoID int64
		var date string
		var stars int64
		if err := gRows.Scan(&repoID, &date, &stars); err != nil {
			return resp, err
		}
		p := growth[repoID]
		switch date {
		case today:
			v := stars
			p.today = &v
		case weekAgo:
			v := stars
			p.weekAgo = &v
		}
		growth[repoID] = p
	}
	if err := gRows.Err(); err != nil {
		return resp, err
	}
	if err := gRows.Close(); err != nil {
		return resp, err
	}
	for i := range resp.Items {
		if p, ok := growth[resp.Items[i].ID]; ok && p.today != nil && p.weekAgo != nil {
			g := *p.today - *p.weekAgo
			resp.Items[i].StarGrowth7d = &g
			resp.Items[i].GrowthDates = &GrowthDates{Current: today, Previous: weekAgo}
		}
	}

	if err := tx.Commit(); err != nil {
		return resp, err
	}
	return resp, nil
}

// RepoDetail 仓库详情 + 可追溯 HN 原帖（≤20 条）+ 请求范围补齐日期的日趋势。
func (s *Store) RepoDetail(ctx context.Context, now time.Time, id int64, days int) (*RepoDetail, error) {
	detail := &RepoDetail{}
	var err error
	detail.Dataset, err = s.Dataset(ctx)
	if err != nil {
		return nil, err
	}
	since7d := now.Unix() - observeWindowDays*day

	var repo RepoItem
	var latestStars, latestForks, lastObserved sql.NullInt64
	var available int64
	var topicsRaw, descZh sql.NullString
	err = s.db.QueryRowContext(ctx, `
		SELECT id, canonical_name, display_name, html_url,
		       COALESCE(language, ''), COALESCE(description, ''),
		       latest_stars, latest_forks, last_observed_at,
		       available, topics, description_zh
		FROM github_repo WHERE id = ?`, id).Scan(
		&repo.ID, &repo.CanonicalName, &repo.DisplayName, &repo.HTMLURL,
		&repo.Language, &repo.Description,
		&latestStars, &latestForks, &lastObserved,
		&available, &topicsRaw, &descZh,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	repo.Topics = parseTopicsJSON(topicsRaw)
	if descZh.Valid && strings.TrimSpace(descZh.String) != "" {
		v := descZh.String
		repo.DescriptionZh = &v
	}
	repo.Available = available == 1
	if latestStars.Valid {
		v := latestStars.Int64
		repo.LatestStars = &v
	}
	if latestForks.Valid {
		v := latestForks.Int64
		repo.LatestForks = &v
	}
	if lastObserved.Valid {
		v := lastObserved.Int64
		repo.LastObservedAt = &v
		repo.LastObservedDate = utcDate(v)
	}

	if err := s.db.QueryRowContext(ctx, `
		SELECT COUNT(DISTINCT sr.story_id)
		FROM story_repo sr
		JOIN hn_story s ON s.id = sr.story_id
		WHERE sr.repo_id = ? AND s.visible = 1 AND s.posted_at IS NOT NULL AND s.posted_at >= ?`,
		id, since7d).Scan(&repo.Mentions7d); err != nil {
		return nil, err
	}

	today := startOfUTCDay(now)
	startDate := utcDate(today - int64(days-1)*day)
	endDate := utcDate(today)

	// 双端快照差值
	growth, dates, err := s.growthFor(ctx, id, endDate, utcDate(today-int64(observeWindowDays)*day))
	if err != nil {
		return nil, err
	}
	repo.StarGrowth7d = growth
	repo.GrowthDates = dates

	// 日趋势：按请求范围补齐日期，缺测 null
	snapRows, err := s.db.QueryContext(ctx, `
		SELECT observed_date, stars, forks, observed_at
		FROM repo_snapshot_daily
		WHERE repo_id = ? AND observed_date BETWEEN ? AND ?
		ORDER BY observed_date ASC`, id, startDate, endDate)
	if err != nil {
		return nil, err
	}
	defer snapRows.Close()
	byDate := map[string]SnapshotPoint{}
	for snapRows.Next() {
		var p SnapshotPoint
		var stars, forks, observed int64
		if err := snapRows.Scan(&p.Date, &stars, &forks, &observed); err != nil {
			return nil, err
		}
		p.Stars = &stars
		p.Forks = &forks
		p.ObservedAt = &observed
		byDate[p.Date] = p
	}
	if err := snapRows.Err(); err != nil {
		return nil, err
	}
	detail.Snapshots = []SnapshotPoint{}
	for i := 0; i < days; i++ {
		date := utcDate(today - int64(days-1-i)*day)
		if p, ok := byDate[date]; ok {
			detail.Snapshots = append(detail.Snapshots, p)
		} else {
			detail.Snapshots = append(detail.Snapshots, SnapshotPoint{Date: date})
		}
	}

	storyRows, err := s.db.QueryContext(ctx, `
		SELECT s.id, s.title, COALESCE(s.url, ''), s.hn_url, s.score, s.descendants, s.posted_at
		FROM story_repo sr
		JOIN hn_story s ON s.id = sr.story_id
		WHERE sr.repo_id = ? AND s.visible = 1
		ORDER BY s.posted_at DESC, s.id DESC
		LIMIT 20`, id)
	if err != nil {
		return nil, err
	}
	defer storyRows.Close()
	detail.Stories = []StoryItem{}
	for storyRows.Next() {
		var st StoryItem
		var score, descendants, posted sql.NullInt64
		if err := storyRows.Scan(&st.ID, &st.Title, &st.URL, &st.HNURL, &score, &descendants, &posted); err != nil {
			return nil, err
		}
		if score.Valid {
			v := score.Int64
			st.Score = &v
		}
		if descendants.Valid {
			v := descendants.Int64
			st.Descendants = &v
		}
		if posted.Valid {
			v := posted.Int64
			st.PostedAt = &v
		}
		detail.Stories = append(detail.Stories, st)
	}
	if err := storyRows.Err(); err != nil {
		return nil, err
	}

	detail.Repo = repo
	return detail, nil
}

func (s *Store) growthFor(ctx context.Context, repoID int64, today, weekAgo string) (*int64, *GrowthDates, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT observed_date, stars FROM repo_snapshot_daily
		WHERE repo_id = ? AND observed_date IN (?, ?)`, repoID, today, weekAgo)
	if err != nil {
		return nil, nil, err
	}
	defer rows.Close()
	var todayStars, weekAgoStars *int64
	for rows.Next() {
		var date string
		var stars int64
		if err := rows.Scan(&date, &stars); err != nil {
			return nil, nil, err
		}
		switch date {
		case today:
			v := stars
			todayStars = &v
		case weekAgo:
			v := stars
			weekAgoStars = &v
		}
	}
	if err := rows.Err(); err != nil {
		return nil, nil, err
	}
	if todayStars == nil || weekAgoStars == nil {
		return nil, nil, nil
	}
	g := *todayStars - *weekAgoStars
	return &g, &GrowthDates{Current: today, Previous: weekAgo}, nil
}

// LatestRun 最近一次运行 + 采集状态 freshness；空库返回 run=nil。
func (s *Store) LatestRun(ctx context.Context, now time.Time) (*RunInfo, *Freshness, string, error) {
	dataset, err := s.Dataset(ctx)
	if err != nil {
		return nil, nil, "", err
	}
	freshness := &Freshness{}

	// 首条 HN 帖子收录时间 / 最近一次 HN 采集时间
	var firstCollected, lastCollected sql.NullInt64
	err = s.db.QueryRowContext(ctx, `
		SELECT MIN(first_collected_at), MAX(last_collected_at) FROM hn_story`).
		Scan(&firstCollected, &lastCollected)
	if err != nil {
		return nil, nil, "", err
	}
	if firstCollected.Valid {
		v := firstCollected.Int64
		freshness.FirstHNCollectedAt = &v
	}
	if lastCollected.Valid {
		v := lastCollected.Int64
		freshness.HNLastCollectedAt = &v
	}

	// 最近一次成功 GitHub 观测
	var lastObserved sql.NullInt64
	err = s.db.QueryRowContext(ctx, `
		SELECT MAX(last_observed_at) FROM github_repo`).Scan(&lastObserved)
	if err != nil {
		return nil, nil, "", err
	}
	if lastObserved.Valid {
		v := lastObserved.Int64
		freshness.GithubLastObservedAt = &v
	}

	// 冷却截止：仅当 github_not_before 合法且仍在未来时返回
	var raw string
	err = s.db.QueryRowContext(ctx,
		"SELECT value FROM collector_state WHERE key='github_not_before'").Scan(&raw)
	if err == nil {
		if until, perr := parseUnixSeconds(raw); perr == nil && until > now.Unix() {
			freshness.GithubCooldownUntil = &until
		}
	} else if !errors.Is(err, sql.ErrNoRows) {
		return nil, nil, "", err
	}

	var run RunInfo
	var hnTop, hnNew, finished sql.NullInt64
	err = s.db.QueryRowContext(ctx, `
		SELECT id, status, mode, dataset, started_at, finished_at,
		       hn_top_count, hn_new_count, discovered, new_stories,
		       processed_items, failed_items, candidates_new, linked,
		       snapshots, github_requests, github_deferred
		FROM collection_run ORDER BY id DESC LIMIT 1`).Scan(
		&run.ID, &run.Status, &run.Mode, &run.Dataset, &run.StartedAt, &finished,
		&hnTop, &hnNew, &run.Discovered, &run.NewStories,
		&run.ProcessedItems, &run.FailedItems, &run.CandidatesNew, &run.Linked,
		&run.Snapshots, &run.GithubRequests, &run.GithubDeferred,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, freshness, dataset, nil
	}
	if err != nil {
		return nil, nil, "", err
	}
	if finished.Valid {
		v := finished.Int64
		run.FinishedAt = &v
	}
	if hnTop.Valid {
		v := hnTop.Int64
		run.HnTopCount = &v
	}
	if hnNew.Valid {
		v := hnNew.Int64
		run.HnNewCount = &v
	}
	return &run, freshness, dataset, nil
}

// ---- 运行详情（GET /api/v1/runs/{id}/details）----

// RunDetailsRun 详情接口的 run 摘要：编号、状态、起止时间、
// HN 详情失败数、GitHub 请求数与本轮延后数。
type RunDetailsRun struct {
	ID             int64   `json:"id"`
	Status         string  `json:"status"`
	Mode           string  `json:"mode"`
	StartedAt      int64   `json:"started_at"`
	FinishedAt     *int64  `json:"finished_at"`
	FailedItems    int64   `json:"failed_items"`
	GithubRequests int64   `json:"github_requests"`
	GithubDeferred int64   `json:"github_deferred"`
	Notes          *string `json:"notes"` // 兼容字段，公开响应固定为 null。
}

// ReasonGroup 是按 (source, stage, error_type) 分组的原因组：
// 只回传受控分类、固定可读文案与事件条数，不回传原始 message/resource。
type ReasonGroup struct {
	Source      string `json:"source"`
	Stage       string `json:"stage"`
	ErrorType   string `json:"error_type"`
	Category    string `json:"category"`
	Description string `json:"description"`
	Count       int64  `json:"count"`
}

// RunDetailsResponse 详情接口响应。GeneralNote 用于旧运行的可读兜底：
// 缺少逐项事件的失败/中断轮、未记录延后原因的轮次。
type RunDetailsResponse struct {
	Dataset     string        `json:"dataset"`
	Run         RunDetailsRun `json:"run"`
	Reasons     []ReasonGroup `json:"reasons"`
	GeneralNote string        `json:"general_note,omitempty"`
}

// 受控分类常量：区分真实采集异常、本地预算延后、上游限流或冷却、观察结果。
const (
	categoryError        = "采集异常"
	categoryLocalDefer   = "本地预算延后"
	categoryUpstreamCool = "上游限流或冷却"
	categoryObserved     = "观察结果"
)

// reasonCategory 把受控的 error_type 映射为分类与固定可读文案。
// 未知类型一律归入采集异常并给通用说明，避免回传未受控内容。
func reasonCategory(errorType string) (string, string) {
	switch errorType {
	case "budget_deferred":
		return categoryLocalDefer, "本地 GitHub 请求预算耗尽，剩余目标延后至下一轮"
	case "cooldown_deferred":
		return categoryUpstreamCool, "进入本轮时处于 GitHub 冷却期，到期目标延后至冷却结束"
	case "rate_limited":
		return categoryUpstreamCool, "上游 GitHub 触发限流，本轮停止请求并进入冷却"
	case "not_found":
		return categoryObserved, "仓库当前不可访问（404），已按计划延后复查"
	case "private":
		return categoryObserved, "仓库非公开，无法观测，已按计划延后复查"
	default:
		return categoryError, "采集请求失败，具体原因需通过服务日志与本机记录排查"
	}
}

// RunDetails 按运行编号取运行摘要与分组原因；运行不存在返回 nil。
// 事件按 collection_error 的 (source, stage, error_type) 分组计数。
func (s *Store) RunDetails(ctx context.Context, id int64) (*RunDetailsResponse, error) {
	resp := &RunDetailsResponse{Reasons: []ReasonGroup{}}
	var err error
	resp.Dataset, err = s.Dataset(ctx)
	if err != nil {
		return nil, err
	}

	var run RunDetailsRun
	var finished sql.NullInt64
	err = s.db.QueryRowContext(ctx, `
		SELECT id, status, mode, started_at, finished_at,
		       failed_items, github_requests, github_deferred
		FROM collection_run WHERE id = ?`, id).Scan(
		&run.ID, &run.Status, &run.Mode, &run.StartedAt, &finished,
		&run.FailedItems, &run.GithubRequests, &run.GithubDeferred,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if finished.Valid {
		v := finished.Int64
		run.FinishedAt = &v
	}
	resp.Run = run

	rows, err := s.db.QueryContext(ctx, `
		SELECT source, stage, error_type, COUNT(*)
		FROM collection_error
		WHERE run_id = ?
		GROUP BY source, stage, error_type
		ORDER BY COUNT(*) DESC, source, stage, error_type`, id)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	hasDeferralReason := false
	for rows.Next() {
		var g ReasonGroup
		if err := rows.Scan(&g.Source, &g.Stage, &g.ErrorType, &g.Count); err != nil {
			return nil, err
		}
		g.Category, g.Description = reasonCategory(g.ErrorType)
		if g.Category == categoryLocalDefer || g.Category == categoryUpstreamCool {
			hasDeferralReason = true
		}
		resp.Reasons = append(resp.Reasons, g)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}

	if len(resp.Reasons) == 0 && (run.Status == "failed" || run.Status == "interrupted") {
		resp.GeneralNote = fmt.Sprintf(
			"运行 #%d 以 %s 结束（%s UTC 开始），该轮缺少逐项事件记录；"+
				"可通过运行编号与时间在服务日志 techpulse-collect.service 中排查。",
			run.ID, run.Status, time.Unix(run.StartedAt, 0).UTC().Format("2006-01-02 15:04:05"),
		)
	}
	if run.GithubDeferred > 0 && !hasDeferralReason {
		resp.GeneralNote += fmt.Sprintf("本轮有 %d 个目标延后，延后原因未记录。", run.GithubDeferred)
	}
	return resp, nil
}

// RunHistory 返回 [asOf-hours×3600, asOf] 闭合区间内的运行记录（含两端），
// 按 started_at DESC, id DESC 排序，最多 runHistoryLimit 条；超出截断并标记。
// asOf 取注入时钟的一次读数，保证单次请求窗口一致。
func (s *Store) RunHistory(ctx context.Context, now time.Time, hours int) (RunsHistoryResponse, error) {
	resp := RunsHistoryResponse{Hours: hours, Items: []RunHistoryItem{}}
	dataset, err := s.Dataset(ctx)
	if err != nil {
		return resp, err
	}
	resp.Dataset = dataset
	asOf := now.Unix()
	resp.AsOf = asOf
	since := asOf - int64(hours)*3600

	rows, err := s.db.QueryContext(ctx, `
		SELECT id, started_at, finished_at, status, mode,
		       new_stories, github_requests, github_deferred
		FROM collection_run
		WHERE started_at >= ? AND started_at <= ?
		ORDER BY started_at DESC, id DESC
		LIMIT ?`, since, asOf, runHistoryLimit+1)
	if err != nil {
		return resp, err
	}
	defer rows.Close()
	for rows.Next() {
		var item RunHistoryItem
		var finished sql.NullInt64
		if err := rows.Scan(
			&item.ID, &item.StartedAt, &finished, &item.Status, &item.Mode,
			&item.NewStories, &item.GithubRequests, &item.GithubDeferred,
		); err != nil {
			return resp, err
		}
		if finished.Valid {
			v := finished.Int64
			item.FinishedAt = &v
		}
		resp.Items = append(resp.Items, item)
	}
	if err := rows.Err(); err != nil {
		return resp, err
	}
	if len(resp.Items) > runHistoryLimit {
		resp.Items = resp.Items[:runHistoryLimit]
		resp.Truncated = true
	}
	return resp, nil
}

// parseTopicsJSON 解析 github_repo.topics（JSON 字符串数组），空/非法一律返回 nil。
func parseTopicsJSON(raw sql.NullString) []string {
	if !raw.Valid || strings.TrimSpace(raw.String) == "" {
		return nil
	}
	var topics []string
	if err := json.Unmarshal([]byte(raw.String), &topics); err != nil {
		return nil
	}
	out := make([]string, 0, len(topics))
	for _, t := range topics {
		t = strings.TrimSpace(t)
		if t != "" {
			out = append(out, t)
		}
	}
	return out
}

// parseUnixSeconds 解析 Unix 秒字符串，非正整数视为无效。
func parseUnixSeconds(raw string) (int64, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, errors.New("empty")
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v <= 0 {
		return 0, errors.New("invalid")
	}
	return v, nil
}
