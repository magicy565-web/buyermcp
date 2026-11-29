# Agentic Sourcing 开发验收记录

## 本次交付

- 版本：`buyermcp 2.0.0.dev0`。
- 唯一仓库：`magicy565-web/buyermcp`。
- 唯一候选主线：`feat/private-supply-network-agent-v2`。
- 开发基线：`641ce959fa48385059f3784b510c7cbd7cb36546`。
- 本轮核验时间：**2026-11-30（UTC+8）**。
- 范围：PostgreSQL 统一核心、双方授权、商家资格确认与 RFQ/quote、现有 Site HTTP 合约、真实 stdio MCP 客户端、参考商家适配器、版本化报价及审核发布、安装包和统一文档。

实际功能提交：[c8fa8bce9f117e5cb4e921cfe2bb159ba0c3664b](https://github.com/magicy565-web/buyermcp/commit/c8fa8bce9f117e5cb4e921cfe2bb159ba0c3664b)，其 tree 与本地测试源码树一致。审阅入口：[PR #3](https://github.com/magicy565-web/buyermcp/pull/3)。本次后续提交只补充 README 和远端 CI 记录，没有修改经过测试的源码。

## 1. 实际全量回归

仓库根目录执行：

```bash
.venv/bin/python -m pytest tests_pg -q --junitxml=/tmp/buyermcp-final-tests.xml
```

实际结果：

```text
122 passed, 1 warning, 89 subtests passed in 27.97s
```

唯一 warning 为 `platformdirs` 对 `XDG_RUNTIME_DIR` 权限的提示，测试运行目录回退到临时目录。测试没有失败或跳过。测试创建真实、隔离的 PostgreSQL 16.2 临时集群，通过允许的 loopback TCP 连接；没有使用 SQLite 或 mock 替代买方数据库。

环境：

| 组件 | 实际版本 |
| --- | --- |
| Python | 3.12.14 |
| PostgreSQL | 16.2 |
| psycopg | 3.3.9 |
| pgserver | 0.1.4 |
| pytest | 9.2.0 |
| MCP SDK | 1.30.0 |
| FastAPI | 0.165.0 |
| Pydantic | 2.14.4 |
| httpx | 0.29.0 |
| uvicorn | 0.55.0 |

可复核源码摘要：对 `sourcing_mcp` 下全部 `.py` / `.sql` / `.html` 文件按路径排序，逐文件生成 `path + NUL + SHA256 + newline`，再附加 `pyproject.toml`、`requirements.txt` 的同格式记录。共 67 个文件，manifest SHA-256：

```text
20a1351a681adb3d57073cbf8cbede677ea4cc2e2165549cf610beb0b59a5bc6
```

该摘要不包含 README 或验收记录本身，避免文档自引用。文档更新不代表重跑功能测试；任何功能变更需要重新执行相应验证。

## 2. 覆盖的业务与失败路径

| 测试组 | 验证内容 |
| --- | --- |
| 既有 Site / ops | 草稿提取、多轮澄清、幂等创建、会话隔离、运营 CSRF、历史本地邮件捕获流程和报价发布 |
| 网络与运营配置 | 主体绑定、商业关系、有限期授权、联系人核验、项目委托、撤销、配置幂等、禁止推断供应商授权角色 |
| 商家能力核实 | 精确身份、scope、endpoint 与字段策略；无证据匹配拒绝；预览无外发；并发确认一次执行；撤销与失效阻断 |
| 预览过期 | 未发送资格预览和 RFQ 预览更新 nonce；旧 hash 失效；包含 claim 等待锁时并发续期的回归 |
| 发送与恢复 | 先提交 claim 再执行 RPC；外部调用时不持有采购记录锁；超时、进程中断、接收响应后的数据库回滚均通过原 ID 只读核对 |
| 追踪并发 | 旧 lease、旧 not_found 响应不能覆盖较新的追踪或重新明确确认；未知送达不自动重发 |
| 报价 | 精确金额和数量、不可变数据库条款、多替代报价、旧 revision 忽略、同 revision 冲突隔离、过期和审核发布约束 |
| 需求修订 | 所有权与 expected_version；未知送达先核对；新版本重新审批，旧冻结载荷与 RFQ revision 历史保留 |
| 商家适配器 | 真实 ASGI 认证协议、调用方隔离、持久化去重、CAS 发布、后台结果防覆盖、重启读取，不虚构默认 backend |
| MCP | 实际 stdio 子进程初始化、14 工具发现和调用、参数严格校验、进程重启、身份隔离、与 Site 读取同一 Case |
| MCP 完整询价 | stdio → PostgreSQL → 经认证的商家 ASGI adapter → pending → get_quote → 版本化报价 → ops 发布 → Site/MCP 相同回读 |
| HTTPS transport | HTTPS、DNS 地址限制与固定连接、TLS host、禁止重定向和代理、响应大小、请求身份与超时 |

MCP 完整链路测试只替换外部网络 transport：买方数据库、身份校验、事务、商家 HTTP adapter、商家持久化、报价发布和 MCP 协议均真实执行。商家业务 backend 明确为 fixture；其金额没有商业意义。HTTPS transport 使用独立协议与边界测试，没有连接真实商家。

## 3. 构建与安装核验

已执行 editable install 与 wheel 构建：

```bash
python -m pip install -e '.[dev]'
python -m build --wheel
```

构建产物：`buyermcp-2.0.0.dev0-py3-none-any.whl`。

```text
SHA256 6c99701bf646084aac2ebcd4e69a8fe50e13bce28c7c57f771b6c3eca7023dfd
```

该 wheel 在 checkout 外的独立安装目录验证通过：版本 `2.0.0.dev0`；5 个 SQL migration；9 个 HTML template；14 个 MCP 工具；33 个唯一 OpenAPI operation ID；`buyermcp`、`buyermcp-agent`、`buyermcp-merchant` 三个可调用入口及 CLI help。wheel 不包含 `tests_pg` 或 `sourcing_mvp`。

上述 checksum 对应本次实际测试的构建产物。后续重新构建可能因包内 README 元数据或构建时间而产生不同 checksum，应分别记录，不宣称字节级可复现构建。

另已通过 `compileall`、`git diff --check` 和当前文档本地链接检查。

## 4. CI 与发布状态

新增 `.github/workflows/agentic-sourcing.yml`，配置 Python 3.11 / 3.12、独立 PostgreSQL 16 service、全量测试、wheel 构建与 checkout 外安装检查。

已经核验本次功能提交的 [PR workflow run 46306786350](https://github.com/magicy565-web/buyermcp/actions/runs/46306786350)。Python 3.11 / 3.12 两个 job 都是 `failure`，`runner_id=0`、`steps=[]`，测试步骤没有启动。GitHub 检查注释原文：

> The job was not started because your account is locked due to a billing issue.

因此远端回归仍被账户账单状态阻塞，不能标记 CI 通过；本地全量结果仍为上文实际的 122 项通过。需要账户管理员解除账单锁定后，在该 PR 重新运行两项 CI gate。此处没有修改账单、支付设置或尝试绕过限制。

`main` 未在本轮合并；没有执行生产迁移或部署。当前开发版交付到既有 V2 分支供审阅。

## 5. 真实业务验收边界

以下事项没有以本次本地测试冒充完成：

- 实际 Buyer Site 已部署 UI 的按钮、cookie 生命周期和状态展示联调。本仓库验证了现有服务端合约、身份隔离和报价回读。
- 真实商家 backend、真实凭据、双方协议和买家委托的运营核验。
- 真实商家 HTTPS 联调、商业报价、真实采购订单、签约或付款。
- 生产 PostgreSQL 升级、外部 webhook、定时任务、发布托管或生产监控验收。

本版不实现自动谈判、采购付款、外部 KYC、签约验证或账号恢复；这些不属于此次直接询价与报价闭环。真实商业验收需在授权配置就绪后另行执行，不能使用 fixture 结果代替。
