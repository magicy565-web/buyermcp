# Buyer MCP · Agentic Sourcing

从采购意图建立持久 Case，经买家确认直达商家 Agent，取得可追踪的报价。

当前开发集中在 `sourcing_mvp/`。独立 **Buyer Site MCP**、带身份认证的 Site 后端接口、商家端参考适配器共用同一套采购协议与数据模型。商家根据实际收到的需求返回能力证据；买家侧不使用固定关键词匹配，也不自动回退到旧供应商目录。

## 当前实现

| 部分 | 已实现行为 |
| --- | --- |
| Buyer Site MCP | 独立 stdio 服务，六个采购工具，结构化结果及明确错误 |
| Site 后端接口 | Bearer 凭据映射可信 buyer 身份；拒绝客户端指定 `buyer_id` |
| Sourcing Case | 统一 SQLite 记录、乐观版本锁、幂等创建、旧数据事务迁移 |
| 商家发现 | 已登记 HTTPS 端点实时资格询问；保存证据、缺失信息和失败结果 |
| RFQ | 明确确认、持久请求 ID、冻结需求、跨版本历史重试、端点绑定 |
| 报价 | 严格字段校验、递增 revision、不可覆盖历史快照、有效期和 MOQ 提示 |
| 商家适配器 | 已认证接收、跨重启和并发去重、异步报价发布及异常交接恢复队列 |
| 验证 | 51 项离线测试，包含真实 MCP 子进程和两端 HTTP 应用的完整往返 |

这些实现提供可接线的采购基础设施。真实商家能力、价格和供应依赖商家自己的 backend；本仓库没有默认真实供应商或虚构生产报价。当前未连接或部署真实 Buyer Site / 商家生产环境。

## 安装与启动

Python 3.11 或更新版本，在仓库根目录运行：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
export BUYER_ID='buyer-account-123'
export DATABASE_PATH='/absolute/private/path/buyer.sqlite'
buyer-site-mcp
# 等价命令：python -m sourcing_mvp.buyer_site_mcp
```

先创建数据库的父目录。`BUYER_ID` 必填，一个 stdio 进程对应一个可信买家。未配置商家时，可创建、编辑和读取 Case；发现商家会明确返回配置错误。

商家登记使用 `BUYER_MERCHANT_AGENTS_JSON`，凭据通过环境变量或部署的 secret manager 注入；具体格式见 [采购协议](sourcing_mvp/MERCHANT_AGENT_PROTOCOL.md)。公开地址、示例账户和测试报价都只是说明或测试数据。

### 六个独立工具

1. `create_sourcing_case`：保存需求，可指定创建幂等键。
2. `update_sourcing_case`：使用 `expected_version` 更新需求，旧 RFQ 保持不变。
3. `get_sourcing_case`：读取需求、当前候选、所有询价与事件历史。
4. `discover_merchant_agents`：经买家确认后共享当前需求并获取商家证据。
5. `request_merchant_quote`：经买家确认商家和数量后发出 RFQ。
6. `track_merchant_quote`：读取并保存商家报价的最新有效 revision。

更改需求后需重新确认和发现商家。不同 Case 版本的报价分别显示；不会把旧需求的报价当作新需求的报价。整个流程不自动下单、支付或发送邮件。

## Buyer Site 和商家接入

- [Buyer Site MCP / HTTP 接入文档](sourcing_mvp/buyer_site_mcp/README.md)：客户端配置、认证、确认流程、接口和恢复。
- [Merchant Agent adapter](sourcing_mvp/merchant_adapter/README.md)：连接真实商家 backend、持久去重、异步报价发布、故障核对。
- [采购协议](sourcing_mvp/MERCHANT_AGENT_PROTOCOL.md)：`buyer-merchant.v1` 自定义 HTTPS JSON 协议，未声称 A2A 兼容。

Site 接口是供已有 Site **后端**使用的认证 REST bridge；MCP 入口是 stdio。Site 服务端负责把已登录用户映射到该用户的凭据，凭据不得放入浏览器代码。实际 Site 前端源码与登录系统未包含在本仓库。

## 测试与开发记录

```bash
python -m unittest \
  sourcing_mvp.test_merchant_agents \
  sourcing_mvp.test_agentic_regressions \
  sourcing_mvp.test_merchant_transport \
  sourcing_mvp.test_merchant_adapter \
  sourcing_mvp.test_buyer_site_mcp \
  sourcing_mvp.test_buyer_site_api -v
```

测试不会联系真实商家。GitHub Actions 的 `Agentic sourcing` 工作流使用同一测试范围，并检查安装及 CLI。测试通过表示协议、持久化、隔离和故障语义通过离线验证；真实业务验收需要经授权的商家 HTTPS 端点、真实 backend 和 Site 环境。

[完整开发与验证记录](docs/AGENTIC_SOURCING_DEVELOPMENT.md) 包含本次范围、设计决策、迁移方法、测试证据及真实接入的剩余条件。

## 历史代码

`sourcing_mvp.mcp_server` 是旧混合工具的单用户兼容入口，不适用于多租户托管。新入口不会加载这些关键词或邮件工具。`sourcing_mcp/`、早期产品愿景和交付报告保留供历史参考；其中的计划、示例和旧“完成”标签不能作为当前生产状态的证据。旧的五个供应商仍为停用的测试数据。
