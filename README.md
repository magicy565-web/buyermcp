# BuyerMCP V2 — Agentic Sourcing

> **唯一候选开发主线（development baseline）**：`feat/private-supply-network-agent-v2`。
> **状态：开发整合中，未发布、未部署、未完成真实商家验收。** 本文件是当前产品、架构、启动、开发和验收的统一入口；旧版 README、规划与交付报告仅保留历史证据。

## 1. 产品定义

BuyerMCP 是服务海外买家、进口商、经销商及品牌客户的私域智能采购执行层。买家用自然语言表达需求，Buyer Agent 在买家授权及供应方授权范围内联系自有工厂、战略合作商家、OEM/ODM 或品牌商，收集可信且可执行的报价并持续跟进同一采购 Case。

不做公共供应商黄页，不依赖固定关键词作为商家能力的最终判断，不重建通用 Agent 宿主、ERP、支付或贸易单证引擎。默认供给范围是有证据、有合作关系、有明确授权的私域网络；外部发现是独立扩展路径，发现不代表准入。

## 2. 单一开发版本与来源

本开发线继承 `feat/public-site-agent-api` (`64ae08e`) → `feat/postgres-core` (`d9998d4`, PR #2) → 私域供给网络 V2 (`0556d25`)。当前选定的 PostgreSQL 核心是唯一采购业务数据主线；`main` 尚未合并该候选，不作为下一轮功能开发基线。

| 历史资产（固定提交） | 处理方式 |
| --- | --- |
| [Public-site Agent API](https://github.com/magicy565-web/buyermcp/tree/64ae08ef01170cd6d07e0b455ff20d214208a878) | 已继承；其中 SQLite API 仅作旧实现参考 |
| [Postgres product core / PR #2](https://github.com/magicy565-web/buyermcp/pull/2) | 已继承；Case、RFQ、报价、审批、通知与 Site HTTP 合约 |
| [Private Supply Network V2](https://github.com/magicy565-web/buyermcp/tree/0556d25ac7f09d01736d9a6e176428ff079ee7e5) | 已继承；主体、关系、供应方授权、买家委托的领域基础 |
| [Merchant Agent procurement / PR #1](https://github.com/magicy565-web/buyermcp/pull/1)（`2efebe4`） | 独立 SQLite 分支；只提取 RPC 协议、HTTPS transport、商家端 adapter、幂等与报价版本测试，不合入第二套采购存储或 HTTP API |
| [Buyer Site PR #30](https://github.com/magicy565-web/buyersite/pull/30)（`e9e6b54`） | 复用既有右侧对话、草稿确认、Case 和报价回读；本仓库不重做前端 |
| [Buyer Site 内容 MCP PR #29](https://github.com/magicy565-web/buyersite/pull/29)（`6fb0543`） | 站点公开证据读取、未发送草稿与私有 Studio 操作，非采购执行主线 |
| [Buyer Site Merchant Support PR #23](https://github.com/magicy565-web/buyersite/pull/23)（`d3f67c7`） | 已有客服、Chatwoot、知识、OAuth/MCP 资产；不等于结构化采购 RPC，未证明真实互通 |

历史仓库 `sourceagent`、`workspace-agent`、`workspacenew`、`Dsh-new`、`openmausbot-worker` 及贸易工具仓库只作已有成果/接口参考；本轮不恢复其他仓库开发。禁止从旧 main 另起一套相同 Case 或 Agent。

## 3. 当前架构与最终完整版本

```text
Existing Buyer Site / Buyer Agent
        | existing server-to-server HTTP contract
        v
BuyerMCP — FastAPI + single PostgreSQL
  sessions / draft / project (Case) / RFQ / approval / dispatch / quote / event
  party / network relationship / authorization / agent mandate
        | authorized execution boundary (integration required)
        +--> Merchant Agent connector (PR #1 reference, NOT integrated here yet)
        +--> Existing email / quote portal (legacy compatibility path)
        v
Authorized merchant / human-approved quote / buyer readback
```

业务身份与授权必须从可信服务端获得；采购 `project` 是 Case 的唯一业务主记录。保留 `rfq`、`rfq_item`、`rfq_approval`、`rfq_dispatch`、`quote`、`quote_line` 与 `event`，新增能力应挂接原记录及原有事件链。不得在生产路径再建立独立 SQLite Case、报价库、任务执行宿主或绕过授权的第二入口。

### 现有代码与未完成整合

| 能力 | 当前候选分支中的事实 |
| --- | --- |
| Buyer Site visitor session、对话、需求提取 | 已实现规则提取与可选 AI refinement、草稿编辑与版本 |
| Case / RFQ | 已实现 PostgreSQL project/RFQ、版本确认、事务和幂等、运营审批 |
| 供应商发现 | 已实现 registry/category/MOQ/核验线索匹配；**仍非 Agent 实时能力判断** |
| 旧询价渠道 | 已实现运营审批、邮件 outbox、报价链接、签名回调、报价审核发布和站点通知；真实邮件服务未验收 |
| 私域供给网络 | 已有 `0003_private_supply_network.sql` 与 `core/network.py` 及专项测试源码 |
| 授权与委托 | 已有领域记录和部分校验函数；**尚未接入现有匹配、RFQ 派发和所有对外执行路径** |
| 直达商家 Agent | PR #1 有协议/transport/adapter/测试；本候选尚未整合 |
| 对话式采购 MCP | PR #1 有独立 stdio 工具；本候选目前使用 REST Site API，不应宣称已有统一采购 MCP 或远程 MCP |
| 真实采购 | 未取得本完整候选的真实授权商家联调、商业报价或生产验收证据 |

现有 email/portal 流程仅为兼容与测试路径；在网络授权与 Buyer Mandate 贯通执行门禁前，不进行生产外发。邮件不是目标采购链路的自动回退，未配置、未授权或能力不足必须返回明确状态。

## 4. 仓库结构与唯一启动入口

```text
buyermcp/
├── README.md                       # Current product and development contract
├── AGENTS.md                       # Development guardrails
├── api/index.py                    # Active ASGI entry: api.index:app
├── requirements.txt                # Active HTTP product dependencies
├── vercel.json                     # Existing deployment configuration (not deployed)
├── sourcing_mcp/
│   ├── cli.py                      # migrate / create-site / ops users / supplier import
│   ├── core/                       # cases, matching, network, outreach, portal, security, events
│   ├── migrations/                 # 0001_core, 0002_public_sites, 0003_private_supply_network
│   └── web/                        # Buyer Site API, ops, quote portal, hooks
├── tests_pg/                       # PostgreSQL product and network tests
├── docs/AGENT_CORE.md              # Existing PostgreSQL compatibility flow
├── docs/PRIVATE_SUPPLY_NETWORK_V2.md # Identity, authorization, mandate model
└── sourcing_mvp/                   # Archived SQLite prototype; never production entry
```

`sourcing_mcp/server.py`、`server_v2.py`、旧 services/tools、根目录 `mcp-tools*.json` 属于历史工具层，未被证明连接当前统一采购核心。保留代码和历史，不新增生产入口。`pyproject.toml` 仍是旧包元数据（0.1.0），V2 是产品开发线名称，不是已发布的软件版本号。

## 5. 本地开发与测试

使用 Python 3.12、隔离 PostgreSQL 数据库，从仓库根目录执行。不要将真实客户、凭据、供应商数据、报价或日志写入公开 Git 仓库。以下是与当前代码入口核对过的启动说明，不代表本次提交重新执行成功。

```bash
git clone https://github.com/magicy565-web/buyermcp.git
cd buyermcp
git switch feat/private-supply-network-agent-v2
git pull --ff-only
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt uvicorn pytest pgserver
```

Windows 使用 `.venv\Scripts\Activate.ps1`；嵌入式 PostgreSQL 的平台可用性需实测，不可用时设置独立测试库 `TEST_DATABASE_URL`。

```bash
# Tests: embedded PostgreSQL by default; use ONLY a disposable test database.
# TEST_DATABASE_URL must NEVER point to production or a shared business database.
python -m pytest tests_pg -q -c /dev/null --rootdir=.
```

Windows 可将 `-c /dev/null` 替换为 `-c NUL`。测试 fixture 会迁移数据库并执行 TRUNCATE CASCADE；不使用生产库或包含业务记录的库，不打开真实邮件或模型凭据。所有实际通过数量必须记录对应 commit、Python/Postgres 版本和执行输出。

```bash
# Use a separate local development database. Replace with your local credentials.
export DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:5432/buyermcp_dev'
export APP_ENV=development
export PUBLIC_BASE_URL=http://127.0.0.1:8100
python -m sourcing_mcp.cli migrate
python -m sourcing_mcp.cli create-site material-notes 'Material Notes'
python -m sourcing_mcp.cli create-ops-user desk@example.test 'Local Desk'
python -m uvicorn api.index:app --host 127.0.0.1 --port 8100
```

创建 ops 用户时交互设置至少 12 字符密码。Site token 只显示一次，存入可信服务端的 secret store。先保持邮件、第三方模型与真实商家凭据未配置；不要将测试服务暴露公网。CLI 供应商导入仅建立资料记录，不代表合作授权。数据库升级前备份，生产迁移须在专门受控进程中执行；不要从 SQLite 原型直接覆盖 PostgreSQL 数据。

检查 `GET /health`、开发环境 `GET /docs`、`/ops/login`。Buyer Site 的 Worker 用服务端变量 `BUYERSITE_SOURCING_URL`、`BUYERSITE_SOURCING_TOKEN`，配置站点 slug 及 `X-Buyersite-Site`；会话操作需 `X-Visitor-Session`。需要站点回推时才在 `create-site` 配置 `--webhook-url`，并安全保存对应 `BUYERSITE_AGENT_WEBHOOK_SECRET`。详见 [AGENT_CORE](docs/AGENT_CORE.md)。

### 当前 HTTP 合约

| Path | 用途 |
| --- | --- |
| `POST /v1/public-sites/{site_slug}/sessions` | 创建访客会话 |
| `POST /v1/public-sites/{site_slug}/chat` | 对话、需求草稿或缺失信息 |
| `GET /v1/public-sites/{site_slug}/state` | 读取会话状态 |
| `PATCH /v1/public-sites/{site_slug}/drafts/{draft_id}` | 按 revision 编辑草稿 |
| `POST /v1/public-sites/{site_slug}/drafts/{draft_id}/confirm` | revision + UUID Idempotency-Key 确认 Case |
| `GET /v1/public-sites/{site_slug}/cases/{case_id}` | 读取当前会话拥有的 Case 和已发布报价 |
| `/ops/...`, `/q/{token}`, `/webhooks/email`, `/cron/tick` | 现有运营、报价门户、签名回调及定时任务；仅兼容路径 |

## 6. 完整开发版本的剩余实现与验收门槛

不新增仓库、不另起基础平台、不重复已有 Case/RFQ/Quote。下面是同一候选分支的必要整合工作；不得把此清单写成已完成代码。

- [ ] **身份与授权接线**：复用 V2 `party`、`network_relationship`、`authorization_agreement`、`party_contact_permission`、`agent_mandate`；从可信会话映射 buyer_org/project，校验合作关系、渠道、精确 scope、有效期、撤销、数量/商家限制与数据分享约束。所有外发路径与重试均重新检查授权；明确绑定确认的 Case/RFQ 版本、规范化载荷、商家身份/endpoint 和数量。
- [ ] **唯一 Merchant Agent Connector**：从 [PR #1 的协议](https://github.com/magicy565-web/buyermcp/blob/2efebe400087e10ef4bb5f9b8eb9a380fc42ee43/sourcing_mvp/MERCHANT_AGENT_PROTOCOL.md) 及测试提取 `qualify`、`request_quote`、`get_quote`，保留 HTTPS/DNS/TLS 安全、无重定向、请求身份、超时与幂等。商家必须来自授权私域网络；实时能力证据决定资格；不使用无证据的关键词结果发起采购。
- [ ] **同一持久化与执行路径**：资格、固定 endpoint 绑定、授权快照、请求 ID、待核对送达、版本化报价、审计事件均关联原 project/RFQ/dispatch/quote；在事务内记录待执行动作，外部调用不得持有数据库锁；通过可恢复执行处理未知送达，旧版本报价或冲突不可覆盖；保持现有 Site 读取合约和报价审核边界。
- [ ] **统一接口**：在同一 PostgreSQL 服务上提供 Buyer Agent 所需的 Case、授权、发现、询价和追踪工具；只保留薄 MCP adapter，不另建 Case 库或 Agent 宿主；复用现有 Buyer Site PR #30，验证刷新、会话隔离、多轮澄清、错误提示和报价回读。
- [ ] **整合回归**：在隔离 PostgreSQL 运行现有 `tests_pg` 和新增授权/并发/版本/重试/失效/网络安全/商家协议测试；在真实 MCP 客户端和 Buyer Site 中通过测试商家完整走通，记录固定 commit、命令、原始输出；远端 CI 恢复后必须通过。核实任何旧 SQLite 数据迁移方案后才考虑存量迁移。
- [ ] **授权真实商家验收**：一个经授权的真实买家 Case、一个经授权且有实际业务 backend 的商家，至少一轮需求澄清、明确确认、同一 ID 的询价、真实有效报价、原面板回读及审计；模型或 fixture 报价不得作为商业证据。未完成前不可标记发布、上线或商业闭环。

买家授权不包含自动下单、签约、付款、泄露最大预算或未经许可分享品牌文件；不允许默认自动谈判。P0/P1 以一个真实采购闭环为目标，不增加开放网络或通用平台建设。

## 7. 验证历史与发布纪律

| 证据 | 已知范围 |
| --- | --- |
| [PR #2](https://github.com/magicy565-web/buyermcp/pull/2) | 报告其原提交在真实本地 PostgreSQL 上 21 项测试通过；与 Site PR #30 的 Chromium 联调为测试环境、邮件捕获；未验证真实 Resend/Neon/Vercel Cron |
| [PR #1](https://github.com/magicy565-web/buyermcp/pull/1) | 报告 51 项离线测试通过，属于独立 SQLite 分支；远端 CI 未启动测试，不能作为 V2 集成测试结果 |
| [V2 domain tests](tests_pg/test_private_network.py) | 专项测试源码存在；本次 README 整合没有重新运行整个候选版本 |
| [CI run 46237186676](https://github.com/magicy565-web/buyermcp/actions/runs/46237186676) | PR #1 记录账单锁定导致远端作业未启动；不能宣称 CI 已通过 |

本次更新统一文档与开发规则，不改变运行代码、数据库或线上状态。完整开发版须完成第 6 节的整合与离线验收；真实商家测试是独立商业验收门槛。保持 `main` 不变直至审查与测试通过；原分支和 PR 保留证据，不整体合并两条分叉路线，不强推或删除历史。

## 8. 文档与贡献入口

- 当前：[PostgreSQL core](docs/AGENT_CORE.md) · [Private supply network](docs/PRIVATE_SUPPLY_NETWORK_V2.md) · [Agent development rules](AGENTS.md)。
- 历史：`PRODUCT_VISION.md`、`ROADMAP.md`、`LONGTERM_ROADMAP.md`、`ARCHITECTURE_*`、`INSTALL.md`、`DEVELOPMENT.md`、`TESTING_GUIDE.md`、旧交付报告和 [SQLite prototype](sourcing_mvp/README.md) 保存历史；其中旧版本状态、启动命令或下一步不覆盖本 README。
- 每次开发先读取远端全部分支与现有 PR，核对当前基线和相同功能，更新本 README 的能力/验收状态与实际证据。只有整合版本进入主分支后再改变开发线，避免多条主线同时推进。

License: Proprietary.
