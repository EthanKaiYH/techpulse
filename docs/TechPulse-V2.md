# TechPulse V2.0 运维指南

Python 负责采集、编刊和投递。Go 只读查询 SQLite，Vue 展示结果。订阅管理只在本机 CLI 开放。以下命令使用已安装新版采集器的 Python 环境。执行前确认 TECHPULSE_DB_PATH 指向目标数据库，避免混用样例和生产数据。

## 从 0003 升级

1. 暂停两个 timer，确认采集、翻译、日报和补发任务都已结束。记录未决发送、已有收件人配置、旧代码和部署版本。停止旧 API，避免迁移期间健康检查版本不一致。
2. 使用 SQLite backup 接口保存一致性副本，验证副本的 PRAGMA integrity_check 与 foreign_key_check。不要只复制正在使用的主库文件。副本包含邮箱和正文，按生产数据管理。
3. 在副本上先试迁移。新版本需同时更新 Python 包及 migrations、Go 二进制和前端 dist。保留原环境配置。对 live 数据库运行以下命令，样例库改用 sample。

```sh
python -m techpulse_collector init-db --dataset live
```

4. 启动新版 API，确认 /healthz 报告 0004 和正确的 dataset。比对旧期数量、正文和发送状态，并验证 /digest、/monitor 及下方只读命令。新版没有历史指标时返回空，旧期不会自动推断抄送成功。
5. 确认订阅列表和未决任务再恢复 timer。Persistent 定时器可能立即补跑。不要同时启用旧版本发送任务。默认保持北京时间 06:00 生成前一日刊。

回退时先暂停任务和 API。若升级后尚未发生业务写入，可还原已验证副本和配套旧版本。若已发信或修改订阅，先保留新库并核对发送状态、退订和新增数据。直接还原旧库可能重复发信或丢失退订。迁移降级会删除三张新增表。

## 订阅和定向补发

命令读取进程环境。管理员需加载与日报服务相同的数据库、TECHPULSE_DIGEST_TO 和 TECHPULSE_DIGEST_CC 配置。主收件人由环境管理，作为跨日去重基准。已有抄送仍会互相看到 Cc。新 CLI 订阅者逐人单独投递，单期内容相同。输出包含邮箱，只在受控终端查看。

```sh
python -m techpulse_collector subscriptions list
python -m techpulse_collector subscriptions add new@example.org
python -m techpulse_collector subscriptions remove old@example.org
python -m techpulse_collector deliveries list 2026-12-11
```

退订覆盖环境中的同名抄送，并取消未尝试的待发任务。重新 add 可恢复后续订阅。生成期刊时冻结名单。新增订阅默认从下一期开始，以下命令会真实发信，仅在确认需要补发时运行。

```sh
python -m techpulse_collector digest --resend 2026-12-11 --target new@example.org
```

定向补发要求地址当前有效。已接受的地址会跳过。未指定 target 时只处理保存名单中待发和失败的有效地址。旧版已发送期次缺少抄送记录，向历史抄送定向补发前先核对邮件服务商记录。收件人不能通过公开网站修改订阅。

## 发送结果核对

| 状态 | 处理 |
| --- | --- |
| pending | 等待投递。明确的 SMTP 4xx 临时拒绝在本次任务内等待 60 秒重试一次 |
| sending | 发送中。若进程退出，恢复时转为 unknown |
| accepted | SMTP 服务器已接受，最终是否到达收件箱仍需查服务商 |
| failed | 永久拒绝或已用尽重试，排查后定向补发 |
| unknown | 中断或连接异常造成结果不明，禁止自动重发 |
| cancelled | 退订或已移出有效名单 |

核对服务商记录后，只对 unknown 或已退出任务遗留的 sending 执行一次人工确认。下列两条按实际结果二选一。标记 failed 后仍需明确补发。两条核对命令均不发信。

```sh
python -m techpulse_collector deliveries resolve 2026-12-11 new@example.org accepted
python -m techpulse_collector deliveries resolve 2026-12-11 new@example.org failed
```

期刊原有状态仍代表主收件人，抄送或独立订阅失败会使任务返回非零。看板展示当期各地址汇总。若服务商不提供足够证据，保留 unknown。

## 分阶段运行和监控

```sh
python -m techpulse_collector digest --collect-only
```

此命令会访问外部数据源并写入缓存，无需 SMTP，不调用 LLM、不生成期刊、不发信。适用于当次待生成的前一日刊。存在来源失败时返回非零。再次执行将复用成功来源，包括空结果，并重新请求失败或未缓存的来源。准备完成后，正常定时任务会复用这批数据。因此提前采集会固定成功来源在采集时看到的内容。已生成的期次保持原样。

- 新来源在 digest/adapters 下实现，注册到 registry.py。沿用原有请求预算、串行顺序和 HN 回退。每次运行独立计费和限流。
- digest_checkpoint 保存期号、来源候选和成功的 AI 分析。单条超过 8 MiB 跳过缓存。期刊与投递记录提交时清理检查点，后续采集清理超过 7 天的遗留记录。跨日后默认任务处理新的期号，未发布旧期不会自动跨日重建。
- 小时采集和日报各有互斥锁。维护需要两把锁。网络请求、LLM、排序和 SMTP 在数据库写事务外执行。SQLite 写竞争仍有 5 秒等待上限。启用 INFO 日志可查看 digest_write 的 wait_ms 和 held_ms。
- /monitor 显示最近有来源记录的采集，近 7 轮中复用与跳过不计入成功率。耗时包含重试与本地处理。Token 为供应商返回的本轮已报告用量，缺失时展示横线。补发更新该期投递汇总。更多历史按日期用 deliveries list 查询。
- CLI 订阅采用串行 SMTP。收件人较多时注意日报服务的 4800 秒上限。当前没有公开注册、逐人个性化内容或收件箱到达确认。
