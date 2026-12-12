# TechPulse V2.0

V2.0 支持按来源恢复采集、复用 AI 分析结果和按地址追踪投递。管理员使用 CLI 管理订阅和补发，网站保持只读。升级前请阅读[迁移和运维指南](docs/TechPulse-V2.md)。

TechPulse 从 Hacker News 提及的 GitHub 仓库中生成趋势榜，并采集公开仓库元数据和 Star 快照。看板展示榜单和采集运行状态。独立的 AI 日报流程负责筛选与摘要，配置 SMTP 后可发送邮件。 [English](README.md)

## 架构

```mermaid
flowchart LR
  HN[Hacker News] --> Collector[Python 采集器]
  GH[GitHub API] --> Collector
  Collector --> DB[(SQLite)]
  DB --> API[Go 只读 API]
  API --> UI[Vue 看板]
  Feeds[已配置的日报来源] --> Digest[Python 日报]
  DB --> Digest
  Digest --> DB
  Digest --> SMTP[可选 SMTP 投递]
```

## 使用样例数据启动

准备 Python 3.12+、Go 1.27+、Node.js 22+。以下命令将合成数据写入独立样例库，日报和定时任务保持未启动。

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -c collector/requirements-lock.txt -e 'collector[dev]'
npm --prefix frontend ci
export TECHPULSE_DB_PATH="$PWD/var/techpulse-demo.db"
python -m techpulse_collector init-db --dataset sample
python -m techpulse_collector seed-demo
go -C server run ./cmd/api
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1`，再用 `$env:TECHPULSE_DB_PATH = Join-Path (Get-Location).Path 'var/techpulse-demo.db'` 设置绝对路径。另开终端运行 `npm --prefix frontend run dev`，Windows 可用 `npm.cmd`。打开 `http://localhost:5173` 查看榜单，`/monitor` 查看采集运行。API 默认在 `127.0.0.1:8091` 监听，健康页为 `/healthz`。

## 配置与真实运行

- Python 和 Go 读取进程环境变量，请为两者使用同一个 SQLite 绝对路径。GitHub、模型、预算、SMTP 与收件人见 [配置模板](.env.example)。
- 真实采集使用独立数据库，通过 `init-db --dataset live` 建库。 `run-once --smoke` 会发出真实上游请求，只缩小 GitHub 请求预算。验证本地安装使用样例流程。
- 服务部署见 [通用部署说明](DEPLOYMENT.md)。启用真实任务前核对运行账号、环境、路径和时间。日报命令可能发信，本地演示保持 SMTP 变量为空，测试使用注入的发件器。

## 运行结果

日报在本地 `digest_run` 存储运行状态与来源诊断。 `success` 可以包含成功返回的空来源。 `partial` 表示投递成功，同时有来源失败或模型提取降级。网络来源全失败或邮件投递失败会记录 `failed`，另有跳过和中断状态。成功投递的部分日报仍返回退出码 0，便于区分投递状态与调度器重试。

来源限额、解析错误和网络失败会影响覆盖面。图表基于观测快照。转载、原始资讯、收件人、运行库和日志须单独核对公开范围。公开展示宜保留原文链接并使用合成数据。

## 测试

```sh
python -m pytest collector/tests -q
go -C server test ./...
npm --prefix frontend run build
```

Go 集成测试通过 `TECHPULSE_TEST_PYTHON` 选择上述 Python 环境的绝对路径。HTTP 和邮件行为由测试注入。CI 运行测试时不启用真实调度器或 SMTP。

## 许可与致谢

TechPulse v2.0.0 的原创项目内容采用 [MIT 许可证](LICENSE)。依赖和数据范围见 [第三方归属](THIRD_PARTY_NOTICES.md)。SMTP 接收和数据库记录无法原子提交。中断后手动补发前请核对是否已投递。本项目包含 AI 辅助开发。 [EthanKai（EthanKaiYH）](https://github.com/EthanKaiYH)
