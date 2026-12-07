// /api/v1/runs/history 的验收测试：固定时钟下的窗口边界、排序、空库、截断与参数校验。
// 数据库沿用跨语言测试基建（Python Alembic 建库，运行记录用 sqlite3 直插）。
package api

import (
	"context"
	"fmt"
	"net/http"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// insertRuns 用独立 Python 进程向 collection_run 直插运行记录（模拟采集端写入）。
func insertRuns(t *testing.T, dbPath string, rows []string) {
	t.Helper()
	writer := "import sqlite3\n" +
		"rows = [\n" + strings.Join(rows, ",\n") + "\n]\n" +
		"c = sqlite3.connect(r'" + dbPath + "', timeout=10)\n" +
		"c.executemany(\n" +
		"    'INSERT INTO collection_run(status, mode, dataset, started_at, finished_at, new_stories, github_requests, github_deferred) VALUES(?,?,?,?,?,?,?,?)',\n" +
		"    rows)\nc.commit()\nc.close()\nprint('committed')"
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, pythonBin(t), "-c", writer)
	cmd.Dir = repoRoot(t)
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "committed") {
		t.Fatalf("插入运行记录失败: %v %s", err, out)
	}
}

func runRow(status string, started int64, finished *int64, requests, deferred int64) string {
	f := "None"
	if finished != nil {
		f = fmt.Sprintf("%d", *finished)
	}
	return fmt.Sprintf("  ('%s', 'general', 'live', %d, %s, 12, %d, %d)", status, started, f, requests, deferred)
}

// TestRunsHistoryWindowAndSort：空库、窗口边界（含两端）、排序（DESC + id 破平局）、参数校验。
func TestRunsHistoryWindowAndSort(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv

	// 固定时钟：as_of 一次取定
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }

	// 1) 空库：200 + items: []
	code, body := doGet(t, srv, "/api/v1/runs/history")
	if code != http.StatusOK {
		t.Fatalf("空库应 200，得到 %d %v", code, body)
	}
	if got, ok := body["items"].([]any); !ok || len(got) != 0 {
		t.Fatalf("空库 items 应为 []，得到 %v", body["items"])
	}
	if body["dataset"] != "live" || body["hours"].(float64) != 24 {
		t.Fatalf("空库响应应含 dataset/hours，得到 %v", body)
	}

	// 2) 边界与排序样本（hours=24 → 窗口 [asOf-86400, asOf] 闭合）
	// 插入顺序即自增 id：1..7
	since := asOf.Unix() - 24*3600
	outsideOld := since - 1      // 窗口外（早 1 秒）→ id 1，应排除
	boundaryStart := since       // 左端点，应包含 → id 2
	tieAt := since + 3600        // 同一 started_at 两行，验证 id DESC → id 5、6
	partialStart := since + 7200 // partial 样本 → id 7
	fin := partialStart + 600
	boundaryNow := asOf.Unix() // 右端点（运行中），应包含 → id 3
	future := asOf.Unix() + 60 // 窗口外（未来）→ id 4，应排除
	rows := []string{
		runRow("success", outsideOld, &outsideOld, 30, 0),  // id 1
		runRow("success", boundaryStart, &boundaryStart, 5, 2), // id 2
		runRow("running", boundaryNow, nil, 3, 1),          // id 3
		runRow("failed", future, &future, 7, 0),            // id 4
		runRow("partial", tieAt, &tieAt, 9, 4),             // id 5
		runRow("success", tieAt, &tieAt, 10, 0),            // id 6
		runRow("partial", partialStart, &fin, 8, 3),        // id 7
	}
	insertRuns(t, env.DBPath, rows)

	code, body = doGet(t, srv, "/api/v1/runs/history")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d %v", code, body)
	}
	if body["as_of"].(float64) != float64(asOf.Unix()) {
		t.Fatalf("as_of 应为 %d，得到 %v", asOf.Unix(), body["as_of"])
	}
	if body["truncated"] != false {
		t.Fatalf("未超限 truncated 应为 false，得到 %v", body["truncated"])
	}
	got := items(t, body)
	// 期望排序：boundaryNow(id3) > partialStart(7) > tieAt 高 id(6) > tieAt 低 id(5) > boundaryStart(2)
	wantOrder := []string{"3", "7", "6", "5", "2"}
	var gotOrder []string
	for _, it := range got {
		gotOrder = append(gotOrder, fmtInt(it["id"].(float64)))
	}
	if strings.Join(gotOrder, ",") != strings.Join(wantOrder, ",") {
		t.Fatalf("排序应为 %v，得到 %v", wantOrder, gotOrder)
	}

	// 字段契约：partial 样本（数据库 id 7，位置 1）
	partial := got[1]
	for k, want := range map[string]any{
		"status": "partial", "mode": "general", "new_stories": float64(12),
		"github_requests": float64(8), "github_deferred": float64(3),
	} {
		if partial[k] != want {
			t.Fatalf("partial 项 %s 应为 %v，得到 %v", k, want, partial[k])
		}
	}
	if partial["finished_at"] == nil {
		t.Fatalf("partial 项应有 finished_at")
	}
	// 运行中样本：finished_at 为 null
	running := got[0]
	if running["finished_at"] != nil || running["status"] != "running" {
		t.Fatalf("最新记录应为运行中且 finished_at=null，得到 %v", running)
	}

	// 3) hours 缩窗：hours=1 只含 [asOf-3600, asOf]（id 3；partialStart 在 2 小时前被排除；
	//    boundaryStart 在 24h 前也被排除；tieAt 在 23h 前同样被排除）
	code, body = doGet(t, srv, "/api/v1/runs/history?hours=1")
	if code != http.StatusOK {
		t.Fatalf("hours=1 应 200，得到 %d", code)
	}
	got = items(t, body)
	if len(got) != 1 || fmtInt(got[0]["id"].(float64)) != "3" {
		t.Fatalf("hours=1 应只剩 id 3，得到 %v", got)
	}

	// 4) 非法参数：400 invalid_parameter
	for _, bad := range []string{
		"/api/v1/runs/history?hours=0",
		"/api/v1/runs/history?hours=25",
		"/api/v1/runs/history?hours=-1",
		"/api/v1/runs/history?hours=abc",
		"/api/v1/runs/history?hours=1.5",
	} {
		code, errBody := doGet(t, srv, bad)
		if code != http.StatusBadRequest || errBody["code"] != "invalid_parameter" {
			t.Fatalf("%s 应 400 invalid_parameter，得到 %d %v", bad, code, errBody)
		}
	}
}

// TestRunsHistoryTruncated：窗口内超过 100 条时返回最近 100 条并标记 truncated。
func TestRunsHistoryTruncated(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }

	// 102 条全部落在窗口内，started_at 递增
	var rows []string
	for i := 0; i < 102; i++ {
		st := asOf.Unix() - 80000 + int64(i)*60
		rows = append(rows, runRow("success", st, &st, 1, 0))
	}
	insertRuns(t, env.DBPath, rows)

	code, body := doGet(t, srv, "/api/v1/runs/history?hours=24")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d %v", code, body)
	}
	if body["truncated"] != true {
		t.Fatalf("102 条应 truncated=true，得到 %v", body["truncated"])
	}
	got := items(t, body)
	if len(got) != 100 {
		t.Fatalf("应只返回 100 条，得到 %d", len(got))
	}
	// 首条是最新（started_at 最大）
	first := got[0]["started_at"].(float64)
	if first != float64(asOf.Unix()-80000+101*60) {
		t.Fatalf("首条应为最新记录，得到 %v", first)
	}
}
