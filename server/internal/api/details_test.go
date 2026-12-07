// GET /api/v1/runs/{id}/details 的验收测试：参数校验、404、分组原因、
// 旧运行兜底说明与公网字段安全（message/resource/notes 不出网）。
// 数据库沿用跨语言测试基建（Python Alembic 建库，sqlite3 直插运行与事件）。
package api

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// insertDetailRows 用独立 Python 进程直插运行记录与采集事件。
func insertDetailRows(t *testing.T, dbPath string, runs []string, events []string) {
	t.Helper()
	py := "import sqlite3\n"
	py += "c = sqlite3.connect(r'" + dbPath + "', timeout=10)\n"
	if len(runs) > 0 {
		py += "c.executemany(\n" +
			"    'INSERT INTO collection_run(status, mode, dataset, started_at, finished_at, failed_items, github_requests, github_deferred, notes) VALUES(?,?,?,?,?,?,?,?,?)',\n" +
			"    [\n" + strings.Join(runs, ",\n") + "\n])\n"
	}
	if len(events) > 0 {
		py += "c.executemany(\n" +
			"    'INSERT INTO collection_error(run_id, source, stage, resource, error_type, message, at) VALUES(?,?,?,?,?,?,?)',\n" +
			"    [\n" + strings.Join(events, ",\n") + "\n])\n"
	}
	py += "c.commit()\nc.close()\nprint('committed')\n"
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, pythonBin(t), "-c", py)
	cmd.Dir = repoRoot(t)
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "committed") {
		t.Fatalf("插入详情样本失败: %v %s", err, out)
	}
}

func detailRunRow(status string, started, finished int64, failedItems, requests, deferred int64, notes string) string {
	f := "None"
	if finished > 0 {
		f = fmt.Sprintf("%d", finished)
	}
	n := "None"
	if notes != "" {
		n = "'" + notes + "'"
	}
	return fmt.Sprintf("  ('%s', 'general', 'live', %d, %s, %d, %d, %d, %s)",
		status, started, f, failedItems, requests, deferred, n)
}

func detailEventRow(runID int64, source, stage, resource, errType, message string, at int64) string {
	return fmt.Sprintf("  (%d, '%s', '%s', '%s', '%s', '%s', %d)",
		runID, source, stage, resource, errType, message, at)
}

func reasonsOf(t *testing.T, body map[string]any) []map[string]any {
	t.Helper()
	raw, ok := body["reasons"].([]any)
	if !ok {
		t.Fatalf("reasons 缺失或类型错误：%v", body)
	}
	out := make([]map[string]any, 0, len(raw))
	for _, r := range raw {
		out = append(out, r.(map[string]any))
	}
	return out
}

// TestRunDetailsValidation：非法 ID 400、不存在 404、存在且无事件 200 + 空数组。
func TestRunDetailsValidation(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }

	// 非法 ID：非数字、0、负数
	for _, bad := range []string{"/api/v1/runs/abc/details", "/api/v1/runs/0/details", "/api/v1/runs/-3/details"} {
		code, errBody := doGet(t, srv, bad)
		if code != http.StatusBadRequest || errBody["code"] != "invalid_parameter" {
			t.Fatalf("%s 应 400 invalid_parameter，得到 %d %v", bad, code, errBody)
		}
	}

	// 不存在的 ID：404 not_found
	code, errBody := doGet(t, srv, "/api/v1/runs/999999/details")
	if code != http.StatusNotFound || errBody["code"] != "not_found" {
		t.Fatalf("未知运行编号应 404 not_found，得到 %d %v", code, errBody)
	}

	// 存在但无任何事件：200，reasons 为空数组
	insertDetailRows(t, env.DBPath,
		[]string{detailRunRow("success", asOf.Unix()-600, asOf.Unix()-540, 0, 3, 0, "")},
		nil)
	code, body := doGet(t, srv, "/api/v1/runs/1/details")
	if code != http.StatusOK {
		t.Fatalf("无事件运行应 200，得到 %d %v", code, body)
	}
	if got := reasonsOf(t, body); len(got) != 0 {
		t.Fatalf("无事件运行 reasons 应为空数组，得到 %v", got)
	}
	if body["dataset"] != "live" {
		t.Fatalf("dataset 应为 live，得到 %v", body["dataset"])
	}
	run := body["run"].(map[string]any)
	if run["id"].(float64) != 1 || run["status"] != "success" || run["github_requests"].(float64) != 3 {
		t.Fatalf("run 摘要字段不符：%v", run)
	}
	if body["general_note"] != nil {
		t.Fatalf("正常成功轮不应有 general_note，得到 %v", body["general_note"])
	}
}

// TestRunDetailsGroups：有事件的运行按 source+stage+error_type 分组，
// 返回受控分类与固定文案；原始 message/resource 不出现在响应里。
func TestRunDetailsGroups(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }
	start := asOf.Unix() - 3600
	fin := start + 600

	const markerMsg = "SECRET-MESSAGE-MARKER"
	const markerRes = "SECRET-RESOURCE-MARKER"
	insertDetailRows(t, env.DBPath,
		[]string{detailRunRow("partial", start, fin, 1, 4, 2, "")},
		[]string{
			// 同组三条：HN 详情失败
			detailEventRow(1, "hn", "detail", "101", "timeout", markerMsg+"-1", start+10),
			detailEventRow(1, "hn", "detail", "102", "timeout", markerMsg+"-2", start+20),
			detailEventRow(1, "hn", "detail", "103", "timeout", markerMsg+"-3", start+30),
			// 上游限流
			detailEventRow(1, "github", "resolve", markerRes, "rate_limited", markerMsg, start+40),
			// 本地预算延后
			detailEventRow(1, "github", "defer", "", "budget_deferred", markerMsg, fin-10),
			// 观察结果：404
			detailEventRow(1, "github", "resolve", "some/repo", "not_found", markerMsg, start+50),
			// 真实异常
			detailEventRow(1, "github", "resolve", "other/repo", "parse", markerMsg, start+60),
		})

	code, body := doGet(t, srv, "/api/v1/runs/1/details")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d %v", code, body)
	}
	// 公网字段安全：识别字符串不得出现在任何位置
	rawJSON, _ := json.Marshal(body)
	if strings.Contains(string(rawJSON), markerMsg) || strings.Contains(string(rawJSON), markerRes) {
		t.Fatalf("响应泄漏原始 message/resource：%s", rawJSON)
	}

	reasons := reasonsOf(t, body)
	if len(reasons) != 5 {
		t.Fatalf("应按 (source,stage,error_type) 分成 5 组，得到 %d：%v", len(reasons), reasons)
	}
	byType := map[string]map[string]any{}
	for _, g := range reasons {
		byType[g["error_type"].(string)] = g
	}
	// 计数：timeout 3 条；其余各 1 条
	if got := byType["timeout"]["count"].(float64); got != 3 {
		t.Fatalf("timeout 组应为 3 条，得到 %v", got)
	}
	checks := []struct{ typ, category string }{
		{"timeout", categoryError},
		{"rate_limited", categoryUpstreamCool},
		{"budget_deferred", categoryLocalDefer},
		{"not_found", categoryObserved},
		{"parse", categoryError},
	}
	for _, c := range checks {
		g := byType[c.typ]
		if g == nil {
			t.Fatalf("缺少 %s 组：%v", c.typ, reasons)
		}
		if g["category"] != c.category {
			t.Fatalf("%s 分类应为 %s，得到 %v", c.typ, c.category, g["category"])
		}
		if g["description"] == "" {
			t.Fatalf("%s 应有固定可读文案", c.typ)
		}
	}
	// 延后数按 run 字段单独返回，不混入事件条数
	run := body["run"].(map[string]any)
	if run["github_deferred"].(float64) != 2 || run["failed_items"].(float64) != 1 {
		t.Fatalf("run 延后数/失败数不符：%v", run)
	}
	if body["general_note"] != nil {
		t.Fatalf("已有延后原因时不应返回兜底说明：%v", body["general_note"])
	}
}

// TestRunDetailsLegacy：旧运行可读——整轮失败无逐项事件给通用说明；
// 无延后原因时给「延后原因未记录」，即使该轮有其他观察事件。
func TestRunDetailsLegacy(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }
	start := asOf.Unix() - 7200

	insertDetailRows(t, env.DBPath, []string{
		// id 1：整轮失败，无逐项事件，有延后数字，notes 为 fatal 原文
		detailRunRow("failed", start, start+60, 0, 1, 3, "fatal: RuntimeError: SECRET-FATAL-MARKER"),
		// id 2：正常结束但只有延后数字（旧版本没写事件）
		detailRunRow("partial", start+3600, start+3660, 0, 0, 5, "old run"),
		// id 3：404 观察记录与本轮延后无关
		detailRunRow("partial", start+3670, start+3730, 0, 1, 5, ""),
	}, []string{
		detailEventRow(3, "github", "resolve", "sample/repo", "not_found", "sample observation", start+3700),
	})

	// 1) 失败旧轮：通用说明含运行编号与时间，且不泄漏 fatal 原文
	code, body := doGet(t, srv, "/api/v1/runs/1/details")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d %v", code, body)
	}
	if got := reasonsOf(t, body); len(got) != 0 {
		t.Fatalf("旧运行无事件 reasons 应为空，得到 %v", got)
	}
	note, _ := body["general_note"].(string)
	if !strings.Contains(note, "#1") || !strings.Contains(note, "failed") || !strings.Contains(note, "延后原因未记录") {
		t.Fatalf("失败旧轮 general_note 应含编号/状态/延后说明，得到 %q", note)
	}
	rawJSON, _ := json.Marshal(body)
	if strings.Contains(string(rawJSON), "SECRET-FATAL-MARKER") {
		t.Fatalf("响应泄漏 fatal 原文：%s", rawJSON)
	}
	if body["run"].(map[string]any)["notes"] != nil {
		t.Fatalf("fatal notes 公开响应应为 null，得到 %v", body["run"].(map[string]any)["notes"])
	}

	for _, id := range []int{2, 3} {
		code, body = doGet(t, srv, fmt.Sprintf("/api/v1/runs/%d/details", id))
		if code != http.StatusOK {
			t.Fatalf("运行 #%d 应 200，得到 %d %v", id, code, body)
		}
		note, _ = body["general_note"].(string)
		if !strings.Contains(note, "5") || !strings.Contains(note, "延后原因未记录") {
			t.Fatalf("运行 #%d 的兜底应含延后数与未记录说明，得到 %q", id, note)
		}
	}
	reasons := reasonsOf(t, body)
	if len(reasons) != 1 || reasons[0]["error_type"] != "not_found" {
		t.Fatalf("运行 #3 的 404 观察记录应正常显示，得到 %v", reasons)
	}
}

func TestPublicRunNotesAreNull(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	asOf := time.Unix(1800000000, 0).UTC()
	srv.now = func() time.Time { return asOf }

	const marker = "INTERNAL-SAMPLE-NOTE"
	for offset, note := range []string{
		"fatal: ValueError: " + marker,
		"翻译阶段异常：RuntimeError: " + marker,
	} {
		id := offset + 1
		insertDetailRows(t, env.DBPath,
			[]string{detailRunRow("failed", asOf.Unix()-600, asOf.Unix()-540, 0, 1, 0, note)},
			nil)
		for _, path := range []string{"/api/v1/runs/latest", fmt.Sprintf("/api/v1/runs/%d/details", id)} {
			code, body := doGet(t, srv, path)
			if code != http.StatusOK {
				t.Fatalf("%s 应 200，得到 %d %v", path, code, body)
			}
			run := body["run"].(map[string]any)
			notes, present := run["notes"]
			if run["id"] != float64(id) || !present || notes != nil {
				t.Fatalf("%s 的运行 #%d 应包含 notes: null，得到 %v", path, id, run)
			}
			rawJSON, _ := json.Marshal(body)
			if strings.Contains(string(rawJSON), marker) {
				t.Fatalf("%s 泄漏内部备注", path)
			}
		}
	}
}
