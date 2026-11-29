# Agentic Sourcing 开发验收记录

## 当前：买家工作台与 DeepSeek 续开发

核验日期：**2026-11-30（UTC+8）**。唯一仓库 `magicy565-web/buyermcp`，既有主线 `feat/private-supply-network-agent-v2`，审阅入口 [PR #3](https://github.com/magicy565-web/buyermcp/pull/3)。本轮起点为 `1256760a15920f9ec56cd281c485da46fe847cb8`；没有另建仓库、采购数据库或独立前端工程。

范围：在原有 Web adapter 增加中文买家工作台、cookie/CSRF 浏览器适配；服务端 DeepSeek 严格提取与可见回退；新需求隔离、澄清刷新恢复；复用既有商家发现、预览/明确确认、追踪和报价发布。

首轮前端功能版本：[08890aad79743fdcdf33ab727b7dbdabc90602e5](https://github.com/magicy565-web/buyermcp/commit/08890aad79743fdcdf33ab727b7dbdabc90602e5)。其 Git tree 为 `592ece441b502a9789338734c6f37088ce99a39c`，与当时本地验收文件树精确一致。此后在同一分支补充显式模型代理及系统 TLS 信任库支持，以下记录对应最终源码和真实调用验证。

### 当前全量回归

```bash
.venv/bin/python -m pytest tests_pg -q --junitxml=/tmp/buyermcp-frontend-final-tests.xml
```

```text
245 passed, 1 warning, 89 subtests passed in 36.25s
```

包含原有统一采购核心、真实 stdio MCP、网络授权、商家协议与恢复回归，以及新增 24 项浏览器适配回归和 99 项模型提取/失败/精度/网络配置校验。数据库为独立、可销毁的真实 PostgreSQL 16.2；未触及生产数据。回归中的模型 HTTP 和商家 backend 均为明确 fixture；真实模型验证另外记录。唯一 warning 仍为 `RuntimeDirWarning`，不影响结果。

浏览器测试覆盖服务端密钥不进入 HTML/JSON、cookie/CSRF/Origin/Host 隔离、生产 `__Host-` cookie、JSON/32 KiB 限制、会话过期与显式重建、草稿/Case revision、幂等确认、清理新需求上下文、澄清刷新恢复，以及所有商家预览、确认、状态读取、跟踪和审核发布路径。

### 真实浏览器及 HTTP 流程

已使用 **Chromium 158.0.8127.0**，在同一隔离运行环境内启动 uvicorn、临时 PostgreSQL 和独立浏览器，执行实际表单和按钮操作。

- 桌面视口 `1440×1000`，手机视口 `390×844`。
- 需求对话 → 草稿数量从 200 米改为 240 米 → 保存 revision → 明确确认创建项目。
- 测试授权登记 → 页面发现商家 → 查看精确能力核实载荷 → 验证未勾选时不能确认 → 勾选并发送。
- 测试运营审批 → 手机端查看 RFQ 确认弹窗 → 明确确认 → pending → 手动查询原商家。
- 报价未审核时页面不可见金额；测试运营发布后显示 fixture `USD 34.25`。
- 新采购仅输入 500 件 → 刷新 → 产品名称和数量恢复 → 补充苏州 → 生成新草稿，原 Case 保留。
- 商家 RPC 恰好为 `qualify`、`request_quote`、`get_quote` 各一次；无自动重新发送。
- 最终检查：**0 页面 JavaScript 错误、0 console 错误、0 网络失败、0 API 错误响应、0 横向溢出**。

首轮发现装饰箭头字体缺失及按钮加载后图标丢失，改为 SVG 和保留 DOM 子节点；以上完整浏览器流程已针对最终 UI 重新运行通过。后端 Python 源码未因该显示修复变化。测试服务器、浏览器、临时数据库均已停止。

[实际工作台截图](assets/buyer-workspace.png) 为独立测试环境内，页面通过真实 DeepSeek 解析的示例需求。没有真实用户资料、商家凭据或商业报价。真实服务器 HTTP 路由也单独执行了同一 fixture 闭环；浏览器测试与 HTTP 测试均不代表实际商家接入验收。

### 构建及来源

最终 `python -m build --wheel` 成功。包包含 **5 个 migrations、10 个 HTML 模板、2 个 JS/CSS 资源、14 个 MCP 工具和 50 个唯一 OpenAPI 操作**。checkout 外安装验证了模块来源、Jinja 渲染、两个静态资源 HTTP 200 和 API schema；三个原命令入口保留。最终打包源码逐字节比对一致，未包含 `.env.local`、测试目录、第二套 MVP 或真实密钥。

最终 wheel：`buyermcp-2.0.0.dev0-py3-none-any.whl`，SHA-256：

```text
8d75b5b6235c512c2448ca35f7f8d0098b0728d5ceba6c438942f840788736cc
```

源码摘要按 `sourcing_mcp` 内 `.py/.sql/.html/.css/.js` 路径排序，逐文件 `path + NUL + SHA256 + newline`，最后附 `pyproject.toml`、`requirements.txt`。共 **71 个文件**，manifest SHA-256：

```text
1917fba46cffcebd4beba89c4d88192ebb8f3fc74af6106bd055c40e675d02d7
```

该摘要不包含 README、验收文档和文档截图，避免自引用。另通过 `node --check`、`compileall`、`git diff --check`、本地文档链接检查及待发布源码/wheel 的实际密钥内容扫描。

### DeepSeek 与部署边界

服务端支持 `DEEPSEEK_API_KEY`、默认 `https://api.deepseek.com` / `deepseek-flash`；本地私有配置位于 Git 忽略路径。最初直接连接在受控执行环境失败；核对实际出口后，补充服务端显式 `BUYERMCP_MODEL_PROXY`，并采用系统 TLS 信任库，保持 `check_hostname=True` 和 `CERT_REQUIRED`。默认不自动读取系统代理，也不关闭证书校验。

已经完成两层真实模型验证：

1. 官方 `POST /chat/completions` 返回 **HTTP 200**，`deepseek-flash`、`finish_reason=stop`；合成需求“两百米、送到上海”解析为 `quantity=200`、`unit=m`、`destination=上海`。该独立 smoke 的 usage 为 121 tokens。
2. 在临时 PostgreSQL 和 Chromium 中实际点击工作台提交同一类中文需求，应用自身调用 DeepSeek，响应为 **`provider=deepseek`、`mode=model`**；浏览器表单显示 **200 米、上海**，0 页面/console/网络错误。不是规则回退，也不是模型 HTTP mock。

执行环境的代理地址按每次运行动态注入，没有将临时出口地址写入仓库或固定在应用中。只发送了合成采购需求；没有联系人、真实订单或商家资料。模型原始错误体、密钥和代理认证信息不进入公开状态、前端、日志或 Git；私有 key 文件未提交。凭据本次调用有效不代表永久额度或未来可用性。

当前交付没有生产迁移、生产部署、真实商家调用、实际商业报价、下单、签约或付款。`main` 保持原状态。前端和本地全量测试完成不能替代远端 CI。

已核验功能提交 `08890aa` 的 [PR CI run 46318586688](https://github.com/magicy565-web/buyermcp/actions/runs/46318586688)：Python 3.11 / 3.12 两项 job 均 failure，没有执行测试步骤；check-runs `141521159338` 和 `141521159088` 的 GitHub 注释均为：

> The job was not started because your account is locked due to a billing issue.

因此本轮远端测试仍未执行，需要账户管理员解除 GitHub 账单锁定后重跑。没有修改账户支付设置，也没有将本地测试结果替换成远端通过。

---

## 历史：统一 V2 采购核心交付

### 本次交付

- 版本：`buyermcp 2.0.0.dev0`。
- 唯一仓库：`magicy565-web/buyermcp`。
- 唯一候选主线：`feat/private-supply-network-agent-v2`。
- 开发基线：`641ce959fa48385059f3784b510c7cbd7cb36546`。
- 本轮核验时间：**2026-11-30（UTC+8）**。
- 范围：PostgreSQL 统一核心、双方授权、商家资格确认与 RFQ/quote、现有 Site HTTP 合约、真实 stdio MCP 客户端、参考商家适配器、版本化报价及审核发布、安装包和统一文档。

实际功能提交：[c8fa8bce9f117e5cb4e921cfe2bb159ba0c3664b](https://github.com/magicy565-web/buyermcp/commit/c8fa8bce9f117e5cb4e921cfe2bb159ba0c3664b)，其 tree 与本地测试源码树一致。审阅入口：[PR #3](https://github.com/magicy565-web/buyermcp/pull/3)。本次后续提交只补充 README 和远端 CI 记录，没有修改经过测试的源码。

### 1. 实际全量回归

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

### 2. 覆盖的业务与失败路径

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

### 3. 构建与安装核验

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

### 4. CI 与发布状态

新增 `.github/workflows/agentic-sourcing.yml`，配置 Python 3.11 / 3.12、独立 PostgreSQL 16 service、全量测试、wheel 构建与 checkout 外安装检查。

已经核验本次功能提交的 [PR workflow run 46306786350](https://github.com/magicy565-web/buyermcp/actions/runs/46306786350)。Python 3.11 / 3.12 两个 job 都是 `failure`，`runner_id=0`、`steps=[]`，测试步骤没有启动。GitHub 检查注释原文：

> The job was not started because your account is locked due to a billing issue.

因此远端回归仍被账户账单状态阻塞，不能标记 CI 通过；本地全量结果仍为上文实际的 122 项通过。需要账户管理员解除账单锁定后，在该 PR 重新运行两项 CI gate。此处没有修改账单、支付设置或尝试绕过限制。

`main` 未在本轮合并；没有执行生产迁移或部署。当前开发版交付到既有 V2 分支供审阅。

### 5. 真实业务验收边界

以下事项没有以本次本地测试冒充完成：

- 实际 Buyer Site 已部署 UI 的按钮、cookie 生命周期和状态展示联调。本仓库验证了现有服务端合约、身份隔离和报价回读。
- 真实商家 backend、真实凭据、双方协议和买家委托的运营核验。
- 真实商家 HTTPS 联调、商业报价、真实采购订单、签约或付款。
- 生产 PostgreSQL 升级、外部 webhook、定时任务、发布托管或生产监控验收。

本版不实现自动谈判、采购付款、外部 KYC、签约验证或账号恢复；这些不属于此次直接询价与报价闭环。真实商业验收需在授权配置就绪后另行执行，不能使用 fixture 结果代替。
