# BuyerMCP — Agentic Sourcing

**当前完整开发版：`2.0.0.dev0`，唯一开发主线：`feat/private-supply-network-agent-v2`。**

本轮继续在同一 V2 主线上开发：**中文买家工作台 + 服务端 DeepSeek 需求理解**，入口为 `/buyer/{site_slug}`。审阅：[PR #3](https://github.com/magicy565-web/buyermcp/pull/3)。当前测试、构建、浏览器及真实服务验证分别记录在 [开发验收记录](docs/ACCEPTANCE.md)。

本地全量验证：**245 tests + 89 subtests passed**；真实 Chromium 已走通桌面和手机端采购界面，0 JavaScript / 网络 / API 错误。DeepSeek 官方 API 和页面内的真实模型解析均已验证成功；中文“两百米、送到上海”正确形成 200 米、上海的草稿，返回 `mode=model`。尚无生产部署。

首轮前端功能提交：[08890aa](https://github.com/magicy565-web/buyermcp/commit/08890aad79743fdcdf33ab727b7dbdabc90602e5)。该提交的 [远端 CI](https://github.com/magicy565-web/buyermcp/actions/runs/46318586688) 仍因 GitHub 账户账单锁定未启动测试作业，不能标记远端验收通过；后续在同一分支补充模型网络兼容与真实调用验收。

![本地 Chromium 中的买家工作台，DeepSeek 真实解析示例需求](docs/assets/buyer-workspace.png)

BuyerMCP 将买家的采购意图变成可确认、可追踪的商家询价：在明确的买家委托和供应方授权范围内，让 Buyer Agent 直接向商家 Agent 核实能力、提出问题、提交 RFQ、读取真实商家返回的报价，再经运营审核向买家发布。

本版已经接通 PostgreSQL、现有 Buyer Site HTTP 合约、14 个 stdio MCP 工具和商家参考适配器，并在原有 FastAPI Web 服务中加入买家工作台。本文是产品、安装、架构、开发与验收的统一入口。**开发验证与真实商业验收分开记录：本版没有生产部署，也没有把测试报价当成商业报价。**

## 1. 一条完整的采购流程

1. 买家描述产品、数量和目的地；Agent 澄清缺失信息，生成可编辑草稿。
2. 买家确认草稿，创建唯一的 PostgreSQL Case（`project`）与 RFQ。
3. 运营方登记私域网络、商家协议和精确 API endpoint；核验买家联系人并登记项目级委托。
4. Agent 从当前授权的商家中发现候选，预览允许披露的需求，并用确认 hash 执行一次能力核实。
5. 商家的能力证据进入现有 RFQ 审批；运营人员选择已核实的商家。
6. 买家预览冻结的 RFQ，明确确认后发起 `request_quote`。发送记录先提交，网络调用在数据库事务之外执行。
7. Agent 使用同一 endpoint 和请求 ID 调用 `get_quote`。商家可返回待处理、澄清问题、拒绝或版本化报价。
8. 报价写入原有 `quote`／`quote_line`，经运营审核发布后，由同一个 Site Case 和 MCP 工具回读。

商家的响应属于外部证据，始终带有来源和版本。系统不会根据关键词推断最终供应能力，不会生成生产报价，也不会自动下单、签约或付款。

## 2. 已实现的能力

| 能力 | 当前行为 |
| --- | --- |
| 买家工作台 | 中文响应式页面、采购对话、草稿修改与确认、项目列表与需求修订、授权商家发现、精确载荷确认、手动跟进和已发布报价 |
| 浏览器身份 | 同源适配层隐藏 Site token；签名 HttpOnly cookie、CSRF、配置来源核对；生产要求 HTTPS 和稳定签名 secret；不接受浏览器伪造 session header |
| DeepSeek | 服务端 `DEEPSEEK_API_KEY`；当前默认 `deepseek-flash`；严格 JSON 字段校验、大小/时间限制；按请求显示模型成功或规则回退，不用模型生成商家报价 |
| 自然语言与草稿 | 规则提取、可选模型 refinement、多轮澄清、严格字段校验、草稿 revision 与幂等确认 |
| 连续采购 | 显式新需求清空未确认草稿的上下文；更换产品不继承旧数量；刷新后恢复澄清中的产品和已知字段，原 Case 历史保留 |
| 唯一采购核心 | PostgreSQL project / RFQ / RFQ revision / approval / dispatch / quote / event；Site 与 MCP 共用同一服务 |
| 私域商家发现 | 只返回 registry 和实际数据库授权共同允许的商家；发现不产生外发、不构成能力证据 |
| 双方授权 | Site、session、Agent、买家联系人、项目委托、网络主体、商家关系、供应方协议、scope、有效期和精确 API permission |
| 最小披露 | 产品描述、数量、单位、目的地；买家身份脱敏。预算、品牌文件、application 与 sample notes 不会自动对外发送 |
| 能力核实 | `qualify` 支持 match / no_match / needs_details；match 必须有证据，needs_details 必须有问题 |
| RFQ 执行 | 运营审批 + 买家精确确认；冻结身份、endpoint、版本和载荷；并发重复确认只保留一个发送尝试 |
| 未知送达 | 超时、进程中断、接收响应后的数据库失败都保留待核对状态；只读追踪原 ID，不自动换商家、换渠道或重发 |
| 版本化报价 | 精确十进制金额、多个替代报价、revision 单调性、同 revision 冲突隔离、过期判断、不可变历史 |
| 需求修改 | 乐观版本检查；已确认送达的 RFQ 可生成新需求版本，旧载荷与报价保留，重新资格核实和审批；未知送达先核对 |
| 过期预览 | 从未发送的资格预览，以及未发送或已明确 not_found 的询价预览，可原 ID 更新确认 nonce；旧 hash 失效 |
| 买家回读 | 会话隔离、服务 token 校验、仅展示审核发布的当前报价；提供委托 ID、资格记录、报价审核状态 |
| 运营配置 | 可信 CLI 登记网络、商家、核验联系人、委托及撤销；现有 ops 界面审批、审阅报价、发布和查看审计 |
| 可安装交付 | `pip install -e '.[dev]'`、wheel、三个明确入口；SQL migrations 和 HTML templates 随包安装 |

新采购会话有效期为 **30 天**，草稿有效期为一小时，默认 RFQ 窗口为七天。原有会话按已存储的到期时间执行。Site 后端需保留原会话 ID；不同会话不能接管原 Case。该机制不代替买家账户登录或账号恢复。

## 3. 架构与仓库边界

```mermaid
flowchart TB
  Browser["本仓库买家工作台"] --> BrowserAPI["同源 cookie / CSRF 适配层"]
  Site["现有 Buyer Site"] --> API["Site HTTP API"]
  Host["Buyer Agent 宿主"] --> MCP["14 个 stdio MCP 工具"]
  BrowserAPI --> Core["同一 BuyerAgent 服务与采购核心"]
  API --> Core["同一 BuyerAgent 服务与采购核心"]
  MCP --> Core
  Ops["运营配置、审批、报价发布"] --> Core
  Core --> PG["PostgreSQL：授权、Case、RFQ、报价、审计"]
  Core --> RPC["已确认的商家 RPC"]
  RPC --> Merchant["授权商家 Agent 与实际业务 backend"]
```

- 唯一仓库是 `magicy565-web/buyermcp`。买家工作台直接扩展现有 `sourcing_mcp/web`，不启用其他仓库、独立前端工程、第二套采购库或通用 Agent 宿主。
- 当前开发线继承 PostgreSQL core 与私域供给网络。PR #1 的 HTTPS transport、协议、商家 adapter 和测试已移植进 `sourcing_mcp`；没有合入另一套 SQLite 买方 Case 库。
- 参考商家 adapter 使用自己的 SQLite intake 日志，保存商家接收去重和回复 revision；它属于独立商家进程，不是 BuyerMCP 的第二个采购数据库。
- 历史 `sourcing_mvp/`、旧 `server.py` / `server_v2.py` / services / tools / `mcp-tools*.json` 不作为本开发版入口。保留历史实现供溯源。
- `main` 保持原状态，直到本候选经过审查和远端回归。原 PR #1、#2 与历史分支保留开发证据，不强推、不整支混合合并。

```text
buyermcp/
  README.md                         当前产品、运行与验收入口
  AGENTS.md                         仓库开发规则
  pyproject.toml                    2.0.0.dev0 包与三个命令入口
  requirements.txt                  安装同一个根包
  api/index.py                      现有部署入口 api.index:app
  sourcing_mcp/
    core/                           Case、授权、merchant sourcing、报价、审计
    buyer_agent/                    Site/MCP 共用 facade、严格模型、stdio server
    merchant_adapter/               商家参考接收器与 backend 接口
    migrations/                     0001–0005
    web/                            Site API、买家工作台、ops、报价门户
      buyer.py                      同源会话与 CSRF 适配层
      static/                       工作台原生 JS / CSS，随 wheel 安装
  tests_pg/                         PostgreSQL、协议、并发、真实 stdio MCP 回归
  docs/                             当前接入和验收说明
  .github/workflows/agentic-sourcing.yml
```

## 4. 安装与运行

### 开发环境

本次验证使用 Python 3.12 和真实 PostgreSQL 16.2。包声明 Python >= 3.11；CI 配置覆盖 Python 3.11 / 3.12 和 PostgreSQL 16。使用独立开发库，不将测试数据库指向业务数据。

```bash
git clone --branch feat/private-supply-network-agent-v2 https://github.com/magicy565-web/buyermcp.git
cd buyermcp
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
```

Windows 使用 `.venv\Scripts\Activate.ps1`。`.env.example` 列出当前有效配置；应用从进程环境读取配置，不会仅因复制 `.env` 自动加载它。

```bash
export DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:5432/buyermcp_dev'
export APP_ENV=development
export PUBLIC_BASE_URL=http://127.0.0.1:8100

buyermcp migrate
buyermcp create-site material-notes 'Material Notes'
buyermcp create-ops-user desk@example.test 'Local Desk'
python -m uvicorn sourcing_mcp.web.app:create_app --factory --host 127.0.0.1 --port 8100
```

从 checkout 运行 `python -m uvicorn api.index:app --host 127.0.0.1 --port 8100` 等价。数据库迁移只通过显式 CLI 执行；启动服务不会擅自升级 schema。`create-site` 显示一次 service token，保存在可信后端。ops 密码使用交互输入。

检查 `GET /health`、开发环境 `GET /docs` 和 `/ops/login`。生产模式关闭交互式文档。既有 Site Worker 使用服务端 `BUYERSITE_SOURCING_URL` / `BUYERSITE_SOURCING_TOKEN` 以及站点 slug；私有 API 需要 Bearer token、`X-Buyersite-Site` 和 `X-Visitor-Session`。

### 买家工作台与 DeepSeek

为上述同一个服务配置站点 token、浏览器签名 secret 和模型凭据，打开 `http://127.0.0.1:8100/buyer/material-notes`：

```bash
export BUYERMCP_SITE_SLUG=material-notes
export BUYERMCP_SITE_TOKEN='SITE_TOKEN_FROM_SECRET_MANAGER'
export BUYERMCP_BROWSER_SECRET='RANDOM_STABLE_SECRET_AT_LEAST_32_CHARACTERS'
export DEEPSEEK_API_KEY='DEEPSEEK_KEY_FROM_SECRET_MANAGER'
export DEEPSEEK_BASE_URL=https://api.deepseek.com
export DEEPSEEK_MODEL=deepseek-flash
python -m uvicorn sourcing_mcp.web.app:create_app --factory --host 127.0.0.1 --port 8100
```

这些配置只属于服务端，禁止放入浏览器脚本或公开环境变量。`.env.local` 被 Git 忽略，但应用仍需通过启动环境加载其中的配置；仅创建文件不会自动启用模型。`PUBLIC_BASE_URL` 的协议、主机和端口必须与浏览器实际访问地址一致。生产使用 HTTPS、稳定且至少 32 字符的 `BUYERMCP_BROWSER_SECRET`，以及 `__Host-` / Secure / HttpOnly / SameSite Strict cookie。开发未设稳定 secret 时，应用重启会使浏览器会话签名失效。

模型默认直接连接。组织网络要求代理时，可在启动环境显式设置 `BUYERMCP_MODEL_PROXY`，支持 HTTP(S) / SOCKS；不会自动使用系统代理或在失败后更换出口。TLS 使用系统信任库并保持证书和主机名校验。该设置只影响模型调用，商家 RPC 的网络规则不变。

工作台显示“已配置”只代表配置齐全；每次请求另外标识模型是否完成解析。超时、服务错误或不合法输出会回退到规则提取，可继续检查和修改草稿。默认模型及接口以 [DeepSeek 官方文档](https://api-docs.deepseek.com/) 为准，模型可以通过环境变量覆盖。模型仅帮助理解产品数量、单位、用途、目的地和样品需求，不能生成授权、商家、价格或执行采购动作。

浏览器会话为匿名采购会话，不代替买家账户登录或正式委托。没有有效委托时，页面显示等待运营确认；有授权后才可发现商家。预览与真正发送分开：先显示精确披露内容，买家勾选确认后才执行。普通刷新只读本地状态；“向商家查询进度”执行一次原商家的跟进。完整运行和恢复说明见 [买家工作台](docs/BUYER_WORKSPACE.md)。

### 授权与商家登记

按 [运营与授权配置](docs/OPERATOR_SETUP.md) 执行以下可信管理步骤：

```bash
buyermcp create-network network.json --actor desk@example.test
buyermcp enroll-merchant merchant.json --actor desk@example.test
buyermcp verify-buyer-contact buyer-contact.json --actor desk@example.test
buyermcp authorize-case mandate.json --actor desk@example.test
```

JSON 文件必须对应实际审阅过的关系、联系人和授权证据，放在私有运营目录。供应商导入、网页 supplier slug、访客会话或 registry 的 `verified: true` 都不能替代授权。

商家 registry 示例只引用 secret 环境变量：

```json
[
  {
    "agent_id": "reviewed-merchant-agent",
    "merchant_name": "Reviewed merchant",
    "supplier_id": "INTERNAL_SUPPLIER_UUID",
    "endpoint": "https://merchant.example.test/procurement",
    "token_env": "REVIEWED_MERCHANT_TOKEN",
    "enabled": true,
    "verified": true
  }
]
```

将此配置放入 `BUYER_MERCHANT_AGENTS_JSON`，令 `REVIEWED_MERCHANT_TOKEN` 引用实际 secret。默认 `BUYERMCP_MERCHANT_ENABLED=0`；准备好指定网络后显式设为 `1`。endpoint 必须是公网 HTTPS，DNS 的全部地址都必须允许，TLS 使用原 host 校验，禁止重定向及环境代理。真实发送仍逐次校验数据库授权。

### Buyer MCP

可信 Agent 宿主绑定身份，不让模型在工具参数中指定其他买家、token 或 endpoint：

```bash
export BUYERMCP_SITE_SLUG=material-notes
export BUYERMCP_SITE_TOKEN='SERVICE_TOKEN_FROM_SECRET_MANAGER'
export BUYERMCP_VISITOR_SESSION='EXISTING_SESSION_UUID'
buyermcp-agent
```

这是 **stdio MCP**。本版没有声称实现远程 OAuth MCP 服务。MCP 和 Site 使用同一 PostgreSQL 服务，重新启动 MCP 不创建新采购库。

### 商家进程

使用 [参考 adapter](sourcing_mcp/merchant_adapter/README.md) 接入实际 ERP、CRM 或报价后台。配置 `MERCHANT_AGENT_ID`、`MERCHANT_DATABASE_PATH`、`MERCHANT_CALLERS_JSON` 及受信任的 `MERCHANT_BACKEND_FACTORY=module:factory`，然后运行：

```bash
buyermcp-merchant
```

默认只监听本机；公网 HTTPS 由运营方的反向代理终止。没有 backend 或调用方认证时启动失败。适配器没有默认生产报价，`get_quote` 只读已保存结果，不再次执行询价。

## 5. 接口一览

所有 Site 路径前缀均为 `/v1/public-sites/{site_slug}`。详细请求、响应与错误语义见 [Buyer Agent API](docs/BUYER_AGENT_API.md)。

| Site HTTP 路径 | 用途 |
| --- | --- |
| `POST /sessions`、`POST /chat`、`GET /state` | 会话、澄清、草稿与恢复 |
| `PATCH /drafts/{id}`、`POST /drafts/{id}/confirm` | revision 编辑与幂等创建 Case |
| `GET /cases/{id}`、`PATCH /cases/{id}` | Case、委托、资格、已发布报价、显式修订 |
| `GET /cases/{id}/merchant-agents` | 授权的本地商家发现 |
| `POST /cases/{id}/merchant-qualifications/preview` | 最小披露预览 |
| `POST /cases/{id}/merchant-qualifications/{qid}/confirm` | 精确确认并执行能力核实 |
| `GET /cases/{id}/merchant-qualifications/{qid}` | 本地资格结果 |
| `POST /cases/{id}/merchant-quotes/preview` | 冻结 RFQ 预览 |
| `POST /cases/{id}/merchant-quotes/{did}/confirm` | 明确确认询价 |
| `GET /cases/{id}/merchant-quotes/{did}` | 只读持久化询价状态 |
| `POST /cases/{id}/merchant-quotes/{did}/track` | 原 ID / endpoint 的只读商家追踪 |

14 个 MCP 工具对应同一服务：`prepare_sourcing_draft`、`edit_sourcing_draft`、`create_sourcing_case`、`update_sourcing_case`、`get_sourcing_case`、`get_sourcing_state`、`discover_merchant_agents`、`preview_merchant_qualification`、`confirm_merchant_qualification`、`get_merchant_qualification`、`preview_merchant_quote`、`request_merchant_quote`、`get_merchant_quote`、`track_merchant_quote`。

运营界面保留 `/ops/...`。Merchant 模式的审批只批准候选，不在审批请求里发送 RFQ。未经发布的报价金额不会通过 MCP 或私有 Case 接口泄漏给买家；过期、旧版本、冲突和失效报价不能被错误发布。

## 6. 失败恢复与执行语义

- **重复确认**：返回同一资格或 dispatch 状态。并发调用不能创建第二份采购 Case 或重复派发。
- **未知送达**：保留 `sending` / `delivery_unknown`，不猜测“未发送”。询价可在授权仍有效时用 `get_quote` 核对。确认 `not_found` 后，才允许买家再次明确确认同一 ID。
- **能力核实未知**：该协议没有独立的资格结果查询操作；已经尝试发送的资格记录不自动重发，需要运营核对商家日志。不会由此生成匹配证据。
- **新报价版本**：只接受更高 revision；较旧版本忽略。同 revision 不同内容会隔离该 dispatch，保留原始记录并阻止对买家发布，直到后续有效 revision 解决。
- **新需求版本**：未知送达先核对；已知的历史请求保留冻结载荷，新版本重新资格核实、审批和明确确认。应用与数据库同时保护版本化报价条款。
- **撤销或失效**：下一次外发前再次检查，返回时再次检查。撤销期间到达的响应被隔离；已实际传输的请求无法被“撤回”。
- **恢复进程**：读取持久化状态即可继续。跟踪 lease 防止旧轮询结果覆盖新执行；不会在进程重启时自动批量发送采购请求。

旧邮件 outbox、门户和签名回调保留本地兼容测试路径。真实 Resend 发送明确关闭；邮件不会成为未授权或失败商家 RPC 的自动备用渠道。

## 7. 测试、构建与验收

```bash
python -m pytest tests_pg -q
python -m build --wheel
```

默认测试使用 `pgserver` 提供的真实 PostgreSQL 临时集群，仅监听 loopback TCP，结束后停止并清理。也可设置 `TEST_DATABASE_URL` 使用独立、可丢弃的测试库。**测试会 TRUNCATE CASCADE，不能指向生产或共享业务库。** CI 使用独立 PostgreSQL service。

回归覆盖既有 Site/运营流程、授权与撤销、精确 endpoint、并发与 quota、未知送达恢复、RFQ 修订、报价不可变性、多报价、版本冲突、审核发布、严格 MCP 参数以及真实 MCP 子进程的完整询价。商家 HTTP 测试使用明确的 fixture backend；HTTPS/DNS/TLS transport 单独测试。

实际执行环境、最终数量、打包检查和远端 CI 状态记录在 [开发验收记录](docs/ACCEPTANCE.md)。旧分支曾通过的测试不会被计入本版。新增 workflow 不代表远端已经执行成功。

### 真实接入前需要的运营材料

本版本的本地开发闭环可复现，已在真实 Chromium 验证本仓库工作台的桌面、手机、确认弹窗和完整 fixture 询价链路。真实上线仍需要运营方提供经过授权的商家 backend、实际凭据、合法有效的关系与买家委托，并在目标部署环境中验收。当前没有执行生产迁移、部署、真实商家联调、真实订单、付款或商业报价验收。既有外部 Buyer Site 的部署版本仍需单独验证；本仓库继续兼容其服务端 HTTP 合约。

## 8. 开发来源和文档

本开发线继承 `feat/public-site-agent-api` → `feat/postgres-core` → `feat/private-supply-network-agent-v2`，并选择性移植 [PR #1](https://github.com/magicy565-web/buyermcp/pull/1) 的商家协议资产。[PR #2](https://github.com/magicy565-web/buyermcp/pull/2) 保留 PostgreSQL 原始开发记录。

当前文档：

- [运营与双方授权配置](docs/OPERATOR_SETUP.md)
- [买家工作台与 DeepSeek 运行说明](docs/BUYER_WORKSPACE.md)
- [Buyer Site / MCP 接口](docs/BUYER_AGENT_API.md)
- [商家能力确认](docs/MERCHANT_QUALIFICATION.md)
- [商家 RPC 协议](docs/MERCHANT_AGENT_PROTOCOL.md)
- [商家适配器](sourcing_mcp/merchant_adapter/README.md)
- [开发验收记录](docs/ACCEPTANCE.md)
- [开发规则](AGENTS.md)

`PRODUCT_VISION.md`、`ROADMAP.md`、`LONGTERM_ROADMAP.md`、`ARCHITECTURE_*`、旧 `INSTALL.md` / `DEVELOPMENT.md` / `TESTING_GUIDE.md` 和旧交付报告保存历史背景，不覆盖本 README 的状态、启动命令或下一步。

License: Proprietary.
