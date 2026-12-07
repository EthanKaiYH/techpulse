// 跨语言集成测试：数据库由 Python Alembic（init-db / seed-demo）真实建立。
//
// 需要 Python 解释器：优先 TECHPULSE_TEST_PYTHON，其次仓库根 .venv；
// 都没有时跳过（本地验收会用项目 venv 显式运行）。
package api

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
)

func repoRoot(t *testing.T) string {
	_, thisFile, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("无法定位测试文件")
	}
	// server/internal/api/server_test.go → 项目根
	return filepath.Clean(filepath.Join(filepath.Dir(thisFile), "..", "..", ".."))
}

func pythonBin(t *testing.T) string {
	if p := os.Getenv("TECHPULSE_TEST_PYTHON"); p != "" {
		return p
	}
	candidates := []string{
		filepath.Join(repoRoot(t), ".venv", "Scripts", "python.exe"),
		filepath.Join(repoRoot(t), ".venv", "bin", "python"),
	}
	for _, c := range candidates {
		if _, err := os.Stat(c); err == nil {
			return c
		}
	}
	t.Skip("TECHPULSE_TEST_PYTHON 未设置且未找到 .venv；跳过跨语言集成测试")
	return ""
}

type testEnv struct {
	DBPath string
	Srv    *Server
	Py     string
}

func buildDB(t *testing.T, dataset string, seed bool) *testEnv {
	py := pythonBin(t)
	dbPath := filepath.Join(t.TempDir(), "tp go test.db")

	runPy := func(args ...string) {
		ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, py, args...)
		cmd.Env = append(os.Environ(), "TECHPULSE_DB_PATH="+dbPath)
		cmd.Dir = repoRoot(t)
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("python %v 失败: %v\n%s", args, err, out)
		}
	}
	runPy("-m", "techpulse_collector", "init-db", "--dataset", dataset)
	if seed {
		runPy("-m", "techpulse_collector", "seed-demo")
	}

	srv, err := New(dbPath)
	if err != nil {
		t.Fatalf("打开数据库失败: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	return &testEnv{DBPath: dbPath, Srv: srv, Py: py}
}

func doGet(t *testing.T, srv *Server, path string) (int, map[string]any) {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, path, nil)
	rec := httptest.NewRecorder()
	srv.Routes().ServeHTTP(rec, req)
	var body map[string]any
	if rec.Body.Len() > 0 {
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatalf("响应不是 JSON：%s", rec.Body.String())
		}
	}
	return rec.Code, body
}

func items(t *testing.T, body map[string]any) []map[string]any {
	t.Helper()
	raw, ok := body["items"].([]any)
	if !ok {
		t.Fatalf("items 缺失或类型错误")
	}
	out := make([]map[string]any, 0, len(raw))
	for _, r := range raw {
		out = append(out, r.(map[string]any))
	}
	return out
}

// ---- 空库（live，未采集）----

func TestEmptyLiveDB(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv

	code, health := doGet(t, srv, "/healthz")
	if code != http.StatusOK || health["status"] != "ok" {
		t.Fatalf("healthz 应 200 ok，得到 %d %v", code, health)
	}
	if health["dataset"] != "live" {
		t.Fatalf("dataset 应为 live，得到 %v", health["dataset"])
	}

	code, repos := doGet(t, srv, "/api/v1/repos")
	if code != http.StatusOK || repos["total"].(float64) != 0 {
		t.Fatalf("空库 repos 应 200/total 0，得到 %d %v", code, repos)
	}
	if got := items(t, repos); len(got) != 0 {
		t.Fatalf("空库 items 应为空，得到 %v", got)
	}

	code, runs := doGet(t, srv, "/api/v1/runs/latest")
	if code != http.StatusOK || runs["run"] != nil {
		t.Fatalf("空库 runs/latest 应 200 且 run=null，得到 %d %v", code, runs)
	}

	code, errBody := doGet(t, srv, "/api/v1/repos/12345")
	if code != http.StatusNotFound || errBody["code"] != "not_found" {
		t.Fatalf("未知 ID 应 404 not_found，得到 %d %v", code, errBody)
	}
}

// ---- 样例库（seed-demo 固定数据）----

func TestSampleDBMetrics(t *testing.T) {
	env := buildDB(t, "sample", true)
	srv := env.Srv

	code, repos := doGet(t, srv, "/api/v1/repos?page=1&page_size=20")
	if code != http.StatusOK {
		t.Fatalf("repos 应 200，得到 %d", code)
	}
	if repos["dataset"] != "sample" {
		t.Fatalf("dataset 应为 sample，得到 %v", repos["dataset"])
	}
	if repos["total"].(float64) != 5 {
		t.Fatalf("total 应为 5，得到 %v", repos["total"])
	}
	list := items(t, repos)
	if len(list) != 5 {
		t.Fatalf("应有 5 个仓库")
	}

	// 排序：alpha(2 提及) > beta(2) > gamma/delta/epsilon(1)，ID 升序破平局
	byID := map[string]map[string]any{}
	var order []string
	for _, r := range list {
		id := fmtInt(r["id"].(float64))
		order = append(order, id)
		byID[id] = r
	}
	wantOrder := []string{"900001", "900002", "900003", "900004", "900005"}
	if strings.Join(order, ",") != strings.Join(wantOrder, ",") {
		t.Fatalf("排序应为 %v，得到 %v", wantOrder, order)
	}

	alpha := byID["900001"]
	if alpha["mentions_7d"].(float64) != 2 {
		t.Fatalf("alpha 7 日提及应为 2（20 天前的提及不计入），得到 %v", alpha["mentions_7d"])
	}
	if alpha["star_growth_7d"].(float64) != 120 {
		t.Fatalf("alpha 7 日增长应为 +120，得到 %v", alpha["star_growth_7d"])
	}
	beta := byID["900002"]
	if v := beta["star_growth_7d"]; v != nil {
		// JSON null 解码后为 nil；非 nil 即错误
		t.Fatalf("beta 增长缺端应为 null，得到 %v", v)
	}
	delta := byID["900004"]
	if delta["star_growth_7d"].(float64) != -20 {
		t.Fatalf("delta 应为真实负增长 -20，得到 %v", delta["star_growth_7d"])
	}

	// 详情：gamma 中间缺测断点
	code, detail := doGet(t, srv, "/api/v1/repos/900003?days=30")
	if code != http.StatusOK {
		t.Fatalf("详情应 200，得到 %d", code)
	}
	snaps, ok := detail["snapshots"].([]any)
	if !ok || len(snaps) != 30 {
		t.Fatalf("30 天范围应补齐 30 个点，得到 %d", len(snaps))
	}
	nonNull := 0
	for _, s := range snaps {
		m := s.(map[string]any)
		if v, exists := m["stars"]; exists && v != nil {
			nonNull++
		}
	}
	if nonNull != 3 {
		t.Fatalf("gamma 应只有 3 个真实观测点（其余 null），得到 %d", nonNull)
	}
	stories, ok := detail["stories"].([]any)
	if !ok || len(stories) != 1 {
		t.Fatalf("gamma 应有 1 条可见原帖，得到 %v", stories)
	}

	// runs/latest
	code, runs := doGet(t, srv, "/api/v1/runs/latest")
	if code != http.StatusOK || runs["run"] == nil {
		t.Fatalf("样例库应有成功运行记录，得到 %d %v", code, runs)
	}
	run := runs["run"].(map[string]any)
	if run["status"] != "success" {
		t.Fatalf("运行状态应为 success，得到 %v", run["status"])
	}

	// 参数校验
	for _, bad := range []string{
		"/api/v1/repos?page=0",
		"/api/v1/repos?page_size=51",
		"/api/v1/repos?page=abc",
		"/api/v1/repos/900003?days=0",
		"/api/v1/repos/900003?days=31",
		"/api/v1/repos/abc",
	} {
		code, errBody := doGet(t, srv, bad)
		if code != http.StatusBadRequest || errBody["code"] != "invalid_parameter" {
			t.Fatalf("%s 应 400 invalid_parameter，得到 %d %v", bad, code, errBody)
		}
	}
}

// ---- Python 写入期间 Go 读已提交数据（A5 一部分）----

func TestGoReadsPythonCommittedData(t *testing.T) {
	env := buildDB(t, "live", false)
	srv := env.Srv
	py := env.Py

	code, repos := doGet(t, srv, "/api/v1/repos")
	if code != http.StatusOK || repos["total"].(float64) != 0 {
		t.Fatalf("写入前 total 应 0，得到 %d %v", code, repos)
	}

	// Python 作为独立写进程提交一行仓库数据（模拟采集提交）
	writer := `import sqlite3, time` + `
c = sqlite3.connect(r"` + env.DBPath + `", timeout=10)
c.execute("PRAGMA foreign_keys=ON")
c.execute("INSERT INTO github_repo(id, canonical_name, display_name, html_url, available) VALUES(700001,'go/test','go/test','https://github.com/go/test',1)")
c.commit()
c.close()
print("committed")`
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, py, "-c", writer)
	cmd.Dir = repoRoot(t)
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), "committed") {
		t.Fatalf("python 写入失败: %v %s", err, out)
	}

	code, repos2 := doGet(t, srv, "/api/v1/repos")
	if code != http.StatusOK || repos2["total"].(float64) != 1 {
		t.Fatalf("提交后应看到新增数据 total=1，得到 %d %v", code, repos2)
	}
	got := items(t, repos2)
	if len(got) != 1 || got[0]["canonical_name"] != "go/test" {
		t.Fatalf("新仓库数据不符：%v", got)
	}
}

func fmtInt(f float64) string {
	return strconv.FormatFloat(f, 'f', -1, 64)
}
