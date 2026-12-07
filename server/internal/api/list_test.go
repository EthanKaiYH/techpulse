// 本轮新契约验收：时间窗口、全库筛选与分页、排序、采集状态 freshness。
// 数据为固定时钟下的独立 SQLite 样本（Python Alembic 建库 + 受控插入）。
package api

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// fixedNow 固定时钟：所有窗口断言基于这一时刻。
var fixedNow = time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC)

func ptrI64(v int64) *int64 { return &v }

// mustRunPy 用受控 Python 脚本向样本库插入固定数据。
func mustRunPy(t *testing.T, env *testEnv, script string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, env.Py, "-c", script)
	cmd.Env = append(os.Environ(), "TECHPULSE_DB_PATH="+env.DBPath)
	cmd.Dir = repoRoot(t)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("样本数据写入失败: %v\n%s", err, out)
	}
}

func ts(hoursAgo float64) int64 {
	return fixedNow.Unix() - int64(hoursAgo*3600)
}

func withFixedClock(env *testEnv) *testEnv {
	env.Srv.now = func() time.Time { return fixedNow }
	return env
}

// openFixture：live 空库 + 固定时钟。
func openFixture(t *testing.T) *testEnv {
	env := buildDB(t, "live", false)
	return withFixedClock(env)
}

func pyConn(dbPath string, body string) string {
	return `import sqlite3
c = sqlite3.connect(r"` + dbPath + `")
c.execute("PRAGMA foreign_keys=ON")
` + body + `
c.commit()
c.close()
print("ok")`
}

func insertRepo(body string, id int64, name, lang string, stars *int64) string {
	starSQL := "NULL"
	if stars != nil {
		starSQL = fmt.Sprintf("%d", *stars)
	}
	langSQL := "NULL"
	if lang != "" {
		langSQL = "'" + lang + "'"
	}
	return body + fmt.Sprintf(
		"c.execute(\"INSERT INTO github_repo(id, canonical_name, display_name, html_url, language, latest_stars, available) VALUES(%d,'%s','%s','https://github.com/%s',%s,%s,1)\")\n",
		id, name, name, name, langSQL, starSQL)
}

func insertStory(body string, id int64, posted *int64, visible int) string {
	postedSQL := "NULL"
	if posted != nil {
		postedSQL = fmt.Sprintf("%d", *posted)
	}
	return body + fmt.Sprintf(
		"c.execute(\"INSERT INTO hn_story(id, title, hn_url, visible, posted_at, first_collected_at, last_collected_at) VALUES(%d,'story %d','https://news.ycombinator.com/item?id=%d',%d,%s,0,0)\")\n",
		id, id, id, visible, postedSQL)
}

func insertLink(body string, storyID, repoID int64) string {
	return body + fmt.Sprintf(
		"c.execute(\"INSERT INTO story_repo(story_id, repo_id, first_seen_at) VALUES(%d,%d,0)\")\n",
		storyID, repoID)
}

func repoIDs(t *testing.T, body map[string]any) []string {
	t.Helper()
	var out []string
	for _, r := range items(t, body) {
		out = append(out, fmtInt(r["id"].(float64)))
	}
	return out
}

// ---- 窗口确实改变排名 ----

// A：2 条 24h 内；B：3 条 24h 外 7 日内；C：4 条 7 日外 30 日内。
func insertWindowFixture(t *testing.T, env *testEnv) {
	t.Helper()
	b := ""
	b = insertRepo(b, 800001, "win/alpha", "Rust", nil)   // A
	b = insertRepo(b, 800002, "win/beta", "Go", nil)      // B
	b = insertRepo(b, 800003, "win/gamma", "Python", nil) // C
	for _, s := range []int64{81000001, 81000002} {       // A: 24h 内 2 条
		b = insertStory(b, s, ptrI64(ts(2)), 1)
		b = insertLink(b, s, 800001)
	}
	for _, s := range []int64{82000001, 82000002, 82000003} { // B: 1d-7d 3 条
		h := []float64{48, 72, 120}
		b = insertStory(b, s, ptrI64(ts(h[0]+float64(s-82000001)*24)), 1)
		b = insertLink(b, s, 800002)
	}
	for i, s := range []int64{83000001, 83000002, 83000003, 83000004} { // C: 7d-30d 4 条
		b = insertStory(b, s, ptrI64(ts(240+float64(i)*120)), 1)
		b = insertLink(b, s, 800003)
	}
	mustRunPy(t, env, pyConn(env.DBPath, b))
}

func TestWindowChangesRanking(t *testing.T) {
	env := openFixture(t)
	insertWindowFixture(t, env)

	wantTop := map[string]string{"24h": "800001", "7d": "800002", "30d": "800003"}
	for win, want := range wantTop {
		code, body := doGet(t, env.Srv, "/api/v1/repos?window="+win+"&page_size=20")
		if code != http.StatusOK {
			t.Fatalf("window=%s 应 200，得到 %d %v", win, code, body)
		}
		if body["window"] != win {
			t.Fatalf("响应 window 应为 %s，得到 %v", win, body["window"])
		}
		list := repoIDs(t, body)
		if len(list) == 0 || list[0] != want {
			t.Fatalf("window=%s 榜首应为 %s，得到 %v", win, want, list)
		}
	}

	// mentions 对应当前窗口；mentions_7d 始终为近 7 日口径
	code, body := doGet(t, env.Srv, "/api/v1/repos?window=24h")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", code)
	}
	list := items(t, body)
	byID := map[string]map[string]any{}
	for _, r := range list {
		byID[fmtInt(r["id"].(float64))] = r
	}
	if byID["800001"]["mentions"].(float64) != 2 {
		t.Fatalf("A 24h 提及应为 2，得到 %v", byID["800001"]["mentions"])
	}
	if byID["800002"]["mentions"].(float64) != 0 {
		t.Fatalf("B 24h 提及应为 0，得到 %v", byID["800002"]["mentions"])
	}
	if byID["800002"]["mentions_7d"].(float64) != 3 {
		t.Fatalf("B mentions_7d 应为 3，得到 %v", byID["800002"]["mentions_7d"])
	}

	// mentions_7d 与 window=7d 的 mentions 一致
	code, w7 := doGet(t, env.Srv, "/api/v1/repos?window=7d")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", code)
	}
	for _, r := range items(t, w7) {
		id := fmtInt(r["id"].(float64))
		if r["mentions"].(float64) != byID[id]["mentions_7d"].(float64) {
			t.Fatalf("仓库 %s：window=7d mentions(%v) 与默认 mentions_7d(%v) 不一致",
				id, r["mentions"], byID[id]["mentions_7d"])
		}
	}
}

// 边界与无效样本：D 承载 as_of 边界、不可见、缺时间。
func TestWindowBoundariesAndInvalidSamples(t *testing.T) {
	env := openFixture(t)
	b := ""
	b = insertRepo(b, 800010, "win/delta", "Go", nil)
	// exactly as_of → 排除（区间 [as_of-窗口, as_of)）
	b = insertStory(b, 84000001, ptrI64(fixedNow.Unix()), 1)
	b = insertLink(b, 84000001, 800010)
	// exactly as_of-24h → 计入 24h 窗口
	b = insertStory(b, 84000002, ptrI64(ts(24)), 1)
	b = insertLink(b, 84000002, 800010)
	// 不可见帖子 → 排除
	b = insertStory(b, 84000003, ptrI64(ts(1)), 0)
	b = insertLink(b, 84000003, 800010)
	// 缺发布时间 → 排除
	b = insertStory(b, 84000004, nil, 1)
	b = insertLink(b, 84000004, 800010)
	mustRunPy(t, env, pyConn(env.DBPath, b))

	code, body := doGet(t, env.Srv, "/api/v1/repos?window=24h")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", code)
	}
	list := items(t, body)
	if len(list) != 1 || list[0]["mentions"].(float64) != 1 {
		t.Fatalf("边界样本后 24h 窗口应只计 1 条（as_of-24h），得到 %v", list)
	}
}

// ---- ≥25 个仓库：跨页可达（搜索 / 语言筛选 / 第二页详情）----

func insertPagingFixture(t *testing.T, env *testEnv) {
	t.Helper()
	b := ""
	// 810001..810025：7 日内各 1 条提及、Stars 递减（id 升序即榜单序）；语言 Go
	for i := int64(1); i <= 25; i++ {
		id := 810000 + i
		stars := int64(10000 - i*10)
		b = insertRepo(b, id, fmt.Sprintf("bulk/r%02d", i), "Go", &stars)
		sid := int64(85000000 + i)
		b = insertStory(b, sid, ptrI64(ts(24+float64(i))), 1)
		b = insertLink(b, sid, id)
	}
	// 目标仓库：零提及排最后（第 26 名），独有语言 Zig，名称含可搜索片段；带 topics 与中文简介
	b = insertRepo(b, 810026, "zig/zig-target", "Zig", ptrI64(500))
	b += "c.execute(\"UPDATE github_repo SET topics='[\\\"zig\\\", \\\"systems\\\", \\\" \\\"]' WHERE id=810026\")\n"
	b += "c.execute(\"UPDATE github_repo SET description_zh='一个用于系统编程的 Zig 示例仓库' WHERE id=810026\")\n"
	mustRunPy(t, env, pyConn(env.DBPath, b))
}

func TestPagingAndGlobalFilter(t *testing.T) {
	env := openFixture(t)
	insertPagingFixture(t, env)

	// 全量 26 个，默认第一页 20 条
	code, p1 := doGet(t, env.Srv, "/api/v1/repos?page_size=20")
	if code != http.StatusOK || p1["total"].(float64) != 26 {
		t.Fatalf("total 应 26，得到 %d %v", code, p1["total"])
	}
	ids1 := repoIDs(t, p1)
	if len(ids1) != 20 {
		t.Fatalf("第一页应 20 条，得到 %d", len(ids1))
	}

	// 第二页 6 条，无重复 ID，目标在第二页
	code, p2 := doGet(t, env.Srv, "/api/v1/repos?page=2&page_size=20")
	if code != http.StatusOK {
		t.Fatalf("第二页应 200，得到 %d %v", code, p2)
	}
	ids2 := repoIDs(t, p2)
	if len(ids2) != 6 {
		t.Fatalf("第二页应 6 条，得到 %d", len(ids2))
	}
	seen := map[string]bool{}
	for _, id := range append(append([]string{}, ids1...), ids2...) {
		if seen[id] {
			t.Fatalf("跨页出现重复 ID %s", id)
		}
		seen[id] = true
	}
	if !seen["810026"] {
		t.Fatalf("目标仓库应出现在第二页，得到 %v", ids2)
	}

	// 第二页目标仓库可打开详情；详情透出 topics（空项过滤），列表项不带 topics
	code, detail := doGet(t, env.Srv, "/api/v1/repos/810026?days=7")
	if code != http.StatusOK || detail["repo"].(map[string]any)["canonical_name"] != "zig/zig-target" {
		t.Fatalf("第二页目标详情应 200，得到 %d %v", code, detail)
	}
	topics, ok := detail["repo"].(map[string]any)["topics"].([]any)
	if !ok || len(topics) != 2 || topics[0] != "zig" || topics[1] != "systems" {
		t.Fatalf("详情 topics 应为 [zig systems]，得到 %v", detail["repo"].(map[string]any)["topics"])
	}
	if got := detail["repo"].(map[string]any)["description_zh"]; got != "一个用于系统编程的 Zig 示例仓库" {
		t.Fatalf("详情 description_zh 不符：%v", got)
	}
	for _, r := range p1["items"].([]any) {
		m := r.(map[string]any)
		if _, exists := m["topics"]; exists {
			t.Fatalf("列表项不应带 topics 字段：%v", m)
		}
		if _, exists := m["description_zh"]; exists {
			t.Fatalf("无中文简介的列表项不应带 description_zh 字段：%v", m)
		}
	}

	// 第一页直接搜索也能找到（大小写与首尾空白）
	code, hit := doGet(t, env.Srv, "/api/v1/repos?q=%20ZIG-Target%20&page_size=20")
	if code != http.StatusOK || hit["total"].(float64) != 1 {
		t.Fatalf("搜索应命中 1 条，得到 %d %v", code, hit["total"])
	}
	if got := repoIDs(t, hit); len(got) != 1 || got[0] != "810026" {
		t.Fatalf("搜索结果应为 810026，得到 %v", got)
	}

	// 独有语言筛选（大小写不敏感）也能找到
	code, hit = doGet(t, env.Srv, "/api/v1/repos?language=zig&page_size=20")
	if code != http.StatusOK || hit["total"].(float64) != 1 {
		t.Fatalf("语言筛选应命中 1 条，得到 %d %v", code, hit["total"])
	}

	// languages 来自全库（不只当前页）
	langs, ok := p1["languages"].([]any)
	if !ok {
		t.Fatalf("languages 缺失：%v", p1)
	}
	joined := fmt.Sprintf("%v", langs)
	if !strings.Contains(joined, "Go") || !strings.Contains(joined, "Zig") {
		t.Fatalf("languages 应含全库语言 Go/Zig，得到 %v", langs)
	}
	// 第一页无 Zig 仓库，但筛选依然可用
	for _, r := range items(t, p1) {
		if r["language"] == "Zig" {
			t.Fatalf("第一页不应有 Zig 仓库")
		}
	}
}

// ---- 排序：stars 同分按 ID、缺测置后 ----

func insertSortFixture(t *testing.T, env *testEnv) {
	t.Helper()
	b := ""
	b = insertRepo(b, 860001, "sort/a", "Go", ptrI64(100))
	b = insertRepo(b, 860002, "sort/b", "Go", ptrI64(100))
	b = insertRepo(b, 860003, "sort/c", "Go", ptrI64(200))
	b = insertRepo(b, 860004, "sort/d", "Go", nil) // 缺测
	b = insertRepo(b, 860005, "sort/e", "Go", nil)
	mustRunPy(t, env, pyConn(env.DBPath, b))
}

func TestSortByStars(t *testing.T) {
	env := openFixture(t)
	insertSortFixture(t, env)

	code, body := doGet(t, env.Srv, "/api/v1/repos?sort=stars")
	if code != http.StatusOK || body["sort"] != "stars" {
		t.Fatalf("sort=stars 应 200 且回显，得到 %d %v", code, body)
	}
	want := []string{"860003", "860001", "860002", "860004", "860005"}
	if got := repoIDs(t, body); strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("stars 排序应为 %v，得到 %v", want, got)
	}
}

// ---- 搜索编码：C++、通配符字面、大小写 ----

func insertSearchFixture(t *testing.T, env *testEnv) {
	t.Helper()
	b := ""
	b = insertRepo(b, 870001, "cpp/tools", "C++", nil)
	b += "c.execute(\"UPDATE github_repo SET display_name='C++ Tools' WHERE id=870001\")\n"
	b = insertRepo(b, 870002, "wld/percent", "Go", nil)
	b += "c.execute(\"UPDATE github_repo SET display_name='100% check' WHERE id=870002\")\n"
	b = insertRepo(b, 870003, "wld/under_score", "Go", nil)
	mustRunPy(t, env, pyConn(env.DBPath, b))
}

func TestSearchEncoding(t *testing.T) {
	env := openFixture(t)
	insertSearchFixture(t, env)

	cases := []struct {
		name string
		q    string
		want string
	}{
		{"C++ 字面", "C%2B%2B", "870001"},
		{"% 通配符字面", "%25", "870002"},
		{"_ 通配符字面", "_", "870003"},
		{"大小写", "TOOLS", "870001"},
	}
	for _, tc := range cases {
		code, body := doGet(t, env.Srv, "/api/v1/repos?q="+tc.q)
		if code != http.StatusOK {
			t.Fatalf("%s 应 200，得到 %d %v", tc.name, code, body)
		}
		got := repoIDs(t, body)
		if len(got) != 1 || got[0] != tc.want {
			t.Fatalf("%s 应只命中 %s，得到 %v", tc.name, tc.want, got)
		}
	}
}

// ---- 参数校验与空结果 ----

func TestReposValidationAndEmpty(t *testing.T) {
	env := openFixture(t)
	insertPagingFixture(t, env)

	for _, bad := range []string{
		"/api/v1/repos?window=48h",
		"/api/v1/repos?window=",
		"/api/v1/repos?sort=stars_desc",
		"/api/v1/repos?q=" + strings.Repeat("a", 81),
	} {
		code, errBody := doGet(t, env.Srv, bad)
		if code != http.StatusBadRequest || errBody["code"] != "invalid_parameter" {
			t.Fatalf("%s 应 400 invalid_parameter，得到 %d %v", bad, code, errBody)
		}
	}

	// 合法空结果：200 + 空数组 + total 0 + 语言选项仍在
	code, body := doGet(t, env.Srv, "/api/v1/repos?q=no-such-repo-xyz")
	if code != http.StatusOK || body["total"].(float64) != 0 {
		t.Fatalf("空结果应 200/total 0，得到 %d %v", code, body)
	}
	if got := items(t, body); len(got) != 0 {
		t.Fatalf("空结果 items 应为空，得到 %v", got)
	}
	if langs, ok := body["languages"].([]any); !ok || len(langs) == 0 {
		t.Fatalf("空结果仍应返回全库语言选项，得到 %v", body["languages"])
	}

	// 页码超出范围：200 + 空 items + total 正确
	code, body = doGet(t, env.Srv, "/api/v1/repos?page=99&page_size=20")
	if code != http.StatusOK || body["total"].(float64) != 26 || len(items(t, body)) != 0 {
		t.Fatalf("超范围页码应 200 空页，得到 %d %v", code, body)
	}
}

// ---- 默认请求回归（v0.2 兼容）----

func TestDefaultRequestRegression(t *testing.T) {
	env := openFixture(t)
	insertPagingFixture(t, env)

	code, body := doGet(t, env.Srv, "/api/v1/repos")
	if code != http.StatusOK {
		t.Fatalf("默认请求应 200，得到 %d", code)
	}
	if body["window"] != "7d" || body["sort"] != "mentions" {
		t.Fatalf("默认应为 window=7d sort=mentions，得到 %v %v", body["window"], body["sort"])
	}
	if body["total"].(float64) != 26 {
		t.Fatalf("total 应 26，得到 %v", body["total"])
	}
	ids := repoIDs(t, body)
	if len(ids) != 20 || ids[0] != "810001" || ids[19] != "810020" {
		t.Fatalf("默认排序应为 7 日提及降序 + ID 升序，得到 %v", ids)
	}
	if ids[len(ids)-1] == "810026" {
		t.Fatalf("零提及目标不应进入默认第一页前 20")
	}
}

// ---- 采集状态 freshness ----

func insertFreshnessFixture(t *testing.T, env *testEnv, notBefore *int64) {
	t.Helper()
	b := ""
	b += fmt.Sprintf(
		"c.execute(\"INSERT INTO hn_story(id, title, hn_url, visible, posted_at, first_collected_at, last_collected_at) VALUES(88000001,'s1','https://news.ycombinator.com/item?id=1',1,%d,%d,%d)\")\n",
		ts(10), ts(100), ts(2))
	b += fmt.Sprintf(
		"c.execute(\"INSERT INTO hn_story(id, title, hn_url, visible, posted_at, first_collected_at, last_collected_at) VALUES(88000002,'s2','https://news.ycombinator.com/item?id=2',1,%d,%d,%d)\")\n",
		ts(30), ts(200), ts(1))
	b += fmt.Sprintf(
		"c.execute(\"INSERT INTO github_repo(id, canonical_name, display_name, html_url, available, last_observed_at) VALUES(880101,'fresh/a','fresh/a','https://github.com/fresh/a',1,%d)\")\n",
		ts(5))
	b += fmt.Sprintf(
		"c.execute(\"INSERT INTO github_repo(id, canonical_name, display_name, html_url, available, last_observed_at) VALUES(880102,'fresh/b','fresh/b','https://github.com/fresh/b',1,%d)\")\n",
		ts(50))
	if notBefore != nil {
		b += "c.execute(\"INSERT INTO collector_state(key, value) VALUES('github_not_before','" + fmt.Sprintf("%d", *notBefore) + "')\")\n"
	}
	b += fmt.Sprintf(
		"c.execute(\"INSERT INTO collection_run(id, status, mode, dataset, started_at, finished_at, github_requests, github_deferred) VALUES(1,'success','general','live',%d,%d,12,7)\")\n",
		ts(1), ts(0))
	mustRunPy(t, env, pyConn(env.DBPath, b))
}

func freshnessOf(t *testing.T, body map[string]any) map[string]any {
	t.Helper()
	f, ok := body["freshness"].(map[string]any)
	if !ok {
		t.Fatalf("freshness 缺失或类型错误：%v", body)
	}
	return f
}

func TestFreshness(t *testing.T) {
	env := openFixture(t)
	cooldown := fixedNow.Unix() + 3600
	insertFreshnessFixture(t, env, &cooldown)

	code, body := doGet(t, env.Srv, "/api/v1/runs/latest")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d %v", code, body)
	}
	f := freshnessOf(t, body)
	if f["first_hn_collected_at"].(float64) != float64(ts(200)) {
		t.Fatalf("首条收录应为最早 first_collected_at，得到 %v", f["first_hn_collected_at"])
	}
	if f["hn_last_collected_at"].(float64) != float64(ts(1)) {
		t.Fatalf("最近 HN 采集应为最大 last_collected_at，得到 %v", f["hn_last_collected_at"])
	}
	if f["github_last_observed_at"].(float64) != float64(ts(5)) {
		t.Fatalf("最近 GitHub 观测应为最大 last_observed_at，得到 %v", f["github_last_observed_at"])
	}
	if f["github_cooldown_until"].(float64) != float64(cooldown) {
		t.Fatalf("冷却截止应回显，得到 %v", f["github_cooldown_until"])
	}
	run := body["run"].(map[string]any)
	if run["github_requests"].(float64) != 12 || run["github_deferred"].(float64) != 7 {
		t.Fatalf("运行计数不符：%v", run)
	}
}

func TestFreshnessExpiredCooldown(t *testing.T) {
	env := openFixture(t)
	past := fixedNow.Unix() - 3600
	insertFreshnessFixture(t, env, &past)

	code, body := doGet(t, env.Srv, "/api/v1/runs/latest")
	if code != http.StatusOK {
		t.Fatalf("应 200，得到 %d", code)
	}
	f := freshnessOf(t, body)
	if f["github_cooldown_until"] != nil {
		t.Fatalf("过期冷却应为 null，得到 %v", f["github_cooldown_until"])
	}
}

func TestFreshnessEmptyDB(t *testing.T) {
	env := openFixture(t)
	code, body := doGet(t, env.Srv, "/api/v1/runs/latest")
	if code != http.StatusOK || body["run"] != nil {
		t.Fatalf("空库应 200 且 run=null，得到 %d %v", code, body)
	}
	f := freshnessOf(t, body)
	for _, k := range []string{
		"first_hn_collected_at", "hn_last_collected_at",
		"github_last_observed_at", "github_cooldown_until",
	} {
		if f[k] != nil {
			t.Fatalf("空库 %s 应为 null，得到 %v", k, f[k])
		}
	}
}
