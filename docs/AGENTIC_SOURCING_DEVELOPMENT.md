# Agentic Sourcing 开发与验证记录

日期：2026-11-29（Asia/Shanghai）

仓库：`magicy565-web/buyermcp`

分支：`feat/merchant-agent-procurement`

审阅入口：[PR #1](https://github.com/magicy565-web/buyermcp/pull/1)

## 本次完成范围

在原分支 `5e7616795634d2cddf83adac4266db84a4990a53` 的商家询价骨架上，完成独立 Buyer Site MCP、持久 Case 整合、可接入的 Site 后端接口、商家端参考适配器和回归验证。没有开发其他仓库，也没有复活旧 `sourcing_mcp/` 架构。

| 原缺口 | 本次实现 | 主要位置 |
| --- | --- | --- |
| 新旧采购 Case 分散 | 统一 `sourcing_case`，旧数据事务迁移、冲突回滚 | `procurement_store.py` |
| 无持续需求版本 | 创建、读取、乐观更新、清除过期候选、历史询价冻结 | `merchant_agents.py` |
| 混合 MCP 易选回旧路径 | 独立 stdio，仅六个 Agentic Sourcing 工具 | `buyer_site_mcp/` |
| Site 缺少可信身份入口 | 每个凭据映射固定买家；共享工具 schema 的认证 HTTP bridge | `buyer_site_mcp/api.py`、`auth.py` |
| 缺少商家端实现 | FastAPI 适配器、可注入真实 backend、持久接收去重 | `merchant_adapter/` |
| 只有最新报价 | 按 inquiry/revision 保存不可覆盖快照及采购事件 | `merchant_agents.py` |
| 生产端点边界依赖约定 | 公网地址检查、DNS pinning、TLS 验证、无重定向、体积及超时限制 | `merchant_transport.py` |
| 测试未执行 | 真实运行六个 unittest 模块，补充 GitHub Actions | `test_*.py`、工作流 |
| 安装仍指向旧架构 | 根包安装 active `sourcing_mvp`，提供 `buyer-site-mcp` CLI，补齐依赖范围 | 根 `pyproject.toml` |

此处路径除根配置和工作流外，均相对 `sourcing_mvp/`。

## 关键设计决定

### 一个 Case，多次需求版本

Case 的 `initial_query` 保留最初意图，当前 `product_description` 和 `requirements` 可通过 `expected_version` 乐观更新。真正发生内容变化才递增版本，并清空旧候选；相同内容更新不制造新版本。每次发现使用独立 run ID，返回时重新核对 Case 版本与当前 run ID，避免较晚到达的旧结果覆盖当前需求。

同一个 Case、商家和版本只产生一个 RFQ。更改规格后重新发现，得到不同版本的新询价。询价保存原始 payload、Case 版本、数量和端点绑定；超时重放、重启和需求修改都不能改变已发询价的内容。指定旧 `inquiry_id` 可以明确重试历史 RFQ。

### 确认与身份来自调用上下文

创建、编辑和查看不联系商家。分享需求与发出 RFQ 分别要求明确的 `confirm=true`，并记录调用方的授权声明。实际 Site 必须先展示需求、接收商家和数量，再由用户确认；工具参数本身不能证明 UI 中发生了这个动作。

stdio 使用必填 `BUYER_ID`；Site backend 使用服务端凭据映射身份。工具禁止传入 `buyer_id`，所有 Case 与 inquiry 操作核对持有者。HTTP bridge 是后端集成接口，不是公开浏览器凭据机制，也不声称实现 MCP Streamable HTTP。

### 真实状态与恢复

商家资格证据标识为 `merchant_self_reported`。没有响应、无匹配、缺少细节和已报价分别保存，不从失败推断成功，不生成生产价格。

买方先持久化询价再访问网络。商家先持久接收，再交给其 backend。商家 RFQ 去重键为 `(caller_id, request_id)`；重复或并发请求不会重新调用 provider。进程中断导致的未确定交接进入恢复队列，由商家核对原始键并发布实际状态。

报价只接受合法字段和递增 revision。同 revision 的冲突内容被拒绝，旧 revision 不覆盖新报价。历史报价与其原始需求一起保留；过期及 MOQ 状态在展示时计算。价格、付款、下单、谈判及邮件发送没有自动执行路径。

## 数据迁移与兼容

首次初始化在 `BEGIN IMMEDIATE` 事务内扩展 `sourcing_case`，搬迁旧商家 Case，重建 inquiry 外键，并保留询价 ID、数量、状态与已有最后快照。不同买家或不同内容的 ID 冲突会抛错并整体回滚。重复启动不会重复迁移事件或报价快照。

升级前应停止旧写入进程，使用 SQLite backup API 备份实际数据库，并核对生产注册表。旧记录没有存储过的同意事件、报价历史或端点信息不会伪造；旧询价第一次使用时绑定当时可信注册表的端点。迁移会移除旧 `merchant_agent_case` 表，回退旧代码需恢复升级前备份。

旧 `Database.update_case` 仍可处理纯 legacy Case，但不能绕过版本机制更新 agent-managed Case，也不能修改买家身份或任意列名。新独立入口不导入旧关键词/邮件工具。历史 quote portal 表和记录保留，未被伪装成商家 Agent 报价。

## 实际验证

执行环境：Python **3.12.14**、MCP **1.30.0**、Pydantic **2.14.4**、FastAPI **0.165.0**、httpx **0.29.0**。环境隔离于项目 `.venv`。

| 测试模块 | 项数 | 验证内容 |
| --- | ---: | --- |
| `test_merchant_agents` | 9 | 原商家路径、明确同意、注册表、重复请求、持久报价 |
| `test_agentic_regressions` | 16 | 迁移回滚、外键、并发幂等、需求版本、历史重放、买家隔离及旧接口保护 |
| `test_merchant_transport` | 5 | URL/DNS 过滤、TLS 主机身份、UTF-8 传输、重定向/大小/媒体类型、超时关闭 |
| `test_merchant_adapter` | 14 | 商家认证、持久和并发去重、revision、异常恢复、Unicode 限额、买商往返 |
| `test_buyer_site_mcp` | 2 | 真实 MCP 子进程握手/工具/错误/重启持久化、必填可信身份 |
| `test_buyer_site_api` | 5 | 认证及隔离、完整 HTTP 采购流程、请求限制、配置与错误脱敏 |
| **合计** | **51** | **离线测试通过；未联系真实商家** |

其中一个完整集成用例运行两个真实 FastAPI ASGI 应用：Site bridge → 核心服务 → 认证商家 adapter → 明确标为 fixture 的 provider → 发布报价 → 买方轮询 → 持久读取与重放。网络传输边界另有不联网的隔离测试；这些不能替代真实公网 TLS 或业务验收。

执行根 README 中的六模块 unittest 命令可复现。`pip install --no-deps -e .` 安装 active 包成功，`buyer-site-mcp --help` 正常，`pip check` 未发现依赖冲突，`git diff --check` 无空白错误。GitHub Actions 工作流覆盖 Python 3.11 和 3.12；远端运行结果以 PR Checks 为准，工作流定义本身不代表远端已经通过。

早期 `test_real_e2e.py` 与 `test_integration.py` 属于旧 quote portal 脚本，含导入时修改环境/目录的行为；它们不作为本次 Agentic Sourcing 完成的测试证据。新的 CI 明确枚举实际测试模块。

## 真实业务验收剩余条件

代码已提供可运行的两端服务和 Site 接口，但当前工作区没有实际 Buyer Site 前端/登录系统，也没有授权的真实商家 endpoint、backend 或凭据。因此尚未部署生产、联系真实商家、获得真实商业报价或合并 PR。

上线接线需要：

1. 在实际 Site 后端接入其现有用户会话，将会话映射至 buyer 凭据；页面展示待分享需求、商家、数量，并记录明确确认。
2. 商家实现 `MerchantBackend.qualify` 和 `request_quote`，读取其真实能力、目录或 Agent，保留证据并按请求键实现下游幂等。
3. 部署两端 HTTPS/代理、持久数据库与 secrets，登记并验证商家身份。
4. 使用授权测试买家完成真实意图、缺失细节、报价、超时恢复、重复询价与隔离的联调。

以上是生产环境接入与验收条件，不应把 fixture 测试成功描述为已上线或已找到真实供应商。
