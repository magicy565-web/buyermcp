# 买家工作台

工作台位于唯一开发仓库 `magicy565-web/buyermcp` 的 `sourcing_mcp/web`。它使用原有 FastAPI、Jinja、原生 JavaScript / CSS 和 BuyerAgent，不需要独立 Node 工程，也不建立第二套采购数据库。产品范围和当前验收状态以 [README](../README.md) 为准。

## 运行

先按根 README 安装 Python 包、配置独立开发 PostgreSQL、执行 migrations，并创建 Site。工作台使用现有 `BUYERMCP_SITE_SLUG` 和 `BUYERMCP_SITE_TOKEN`；不使用给 stdio MCP 配置的 `BUYERMCP_VISITOR_SESSION`。

| 服务端配置 | 含义 |
| --- | --- |
| `DATABASE_URL` | 现有 PostgreSQL 核心数据库 |
| `BUYERMCP_SITE_SLUG` | 工作台对应的唯一 Site slug |
| `BUYERMCP_SITE_TOKEN` | 该 Site 的服务令牌；仅服务端读取 |
| `PUBLIC_BASE_URL` | 实际访问来源，包括协议、主机和端口；不带路径 |
| `BUYERMCP_BROWSER_SECRET` | 至少 32 字符的稳定随机签名 secret；生产必填 |
| `DEEPSEEK_API_KEY` | 可选，服务端 DeepSeek 凭据 |
| `DEEPSEEK_BASE_URL` | 默认 `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | 默认 `deepseek-flash` |
| `BUYERMCP_MODEL_PROXY` | 可选，仅模型调用使用的显式可信 HTTP(S) / SOCKS 代理；默认直连 |

启动既有应用：

```bash
python -m uvicorn sourcing_mcp.web.app:create_app --factory --host 127.0.0.1 --port 8100
```

若 `PUBLIC_BASE_URL=http://127.0.0.1:8100` 且 slug 为 `material-notes`，访问 `http://127.0.0.1:8100/buyer/material-notes`。`localhost` 与 `127.0.0.1` 是不同来源，端口也必须匹配配置。生产需 HTTPS；反向代理应仅信任实际代理传递的协议信息，并保持正确 Host。配置缺失时接口返回明确的不可用状态，不会暴露服务 token。

应用不自动读取 `.env` 或 `.env.local`。通过进程管理器、部署平台或本机启动环境注入配置；切勿在 HTML、JS、URL、仓库或浏览器存储中填写真实 key。生成浏览器 secret 可使用 `python -c "import secrets; print(secrets.token_urlsafe(48))"`，将结果保存在服务端 secret 配置。旋转 secret 会使既有浏览器签名失效。

## 采购流程

1. 填写产品名称/规格和自然语言采购需求。模型可选；明确的数量、单位和目的地也能使用规则生成草稿。
2. 缺少字段时继续澄清；刷新后保留产品与已经回答的字段。
3. 修改草稿并保存，检查最新 revision，再明确确认创建项目。幂等键与数据库确认共同防止重复创建。
4. 运营方完成联系人核验、项目委托及商家授权后，使用“查看授权商家”。列表本身不会向商家发送需求。
5. 预览能力核实，核对商家、需求版本及实际载荷，勾选后确认发送。能力证据来自商家原始响应。
6. 能力通过并完成原有 `/ops` 审批后，预览 RFQ 并明确确认发送。
7. 普通“刷新状态”和“查看已保存状态”只读数据库。“向商家查询进度”才会联系原商家查询同一个请求，不会重发 RFQ。
8. 商家报价经运营审核发布后，显示精确金额字符串、币种、起订量、交期、贸易条款、有效期及版本。

“新建采购需求”保留已有 Case，只在提交下一条消息时开始新的草稿上下文。修改产品也会阻止旧产品的数量与地址自动进入新草稿。已创建项目的需求修订使用 `expected_version`，沿用原核心的未知送达核对、重新资格确认与审批规则。

## 会话和浏览器边界

工作台是匿名会话界面。签名 cookie 选择原有 PostgreSQL visitor session，默认有效期 30 天，不创建买家联系人、不授予采购权限，也不实现跨设备账号恢复。

- 浏览器适配前缀：`/buyer/{site_slug}/api`；所有业务操作复用 `BuyerAgent` 和严格参数模型。
- `GET /bootstrap` 创建首次会话或恢复有效会话，返回工作台信息、CSRF、模型配置摘要及原核心 state。
- 变更请求需要 JSON 和 session 绑定的 `X-CSRF-Token`。配置的来源必须与 Host/Origin 一致，跨站 Fetch Metadata 被拒绝。请求体上限 32 KiB。
- 客户端传入的 `X-Visitor-Session`、Site token 或买家身份不参与浏览器身份选择。产品输入视为买家提供的意图，浏览器声称的“已发布证据”和 supplier ID 会被剥离。
- cookie 为 HttpOnly / SameSite Strict；生产采用 `__Host-`、Secure、Path=/，不设置 Domain。页面有 CSP，无第三方 CDN、脚本或字体。
- 过期或签名错误返回 `SESSION_EXPIRED`，不会悄悄覆盖原工作区。页面明确提示后，可用带自定义同源 header 的 `POST /session/new` 开始独立会话；它无法接管原 Case。

该界面没有替代部署网关的访问控制或多实例限流。对外发布之前，应按实际站点的访问范围和模型预算配置网关策略，完成真实浏览器及授权环境验收。

## 模型状态

配置优先级为完整 `BUYERMCP_MODEL_BASE_URL` / `BUYERMCP_MODEL_API_KEY` / `BUYERMCP_MODEL_NAME` → DeepSeek → 已有 Vercel AI Gateway。指定兼容端点但凭据不完整时不会借用其他 provider 的 key。无模型配置时使用规则。

`model_status()` 只返回 `configured`、`provider` 和 `model`。每次 chat 的 `capabilities.model_status` 另外返回 `mode` 与 `fallback_reason`：

| 结果 | 含义 |
| --- | --- |
| `mode=model`, `fallback_reason=null` | 本次模型响应通过严格字段和 JSON 校验 |
| `mode=rules`, `fallback_reason=unconfigured` | 没有完整可用的模型配置 |
| `mode=rules`, `fallback_reason=unavailable` | 已配置，但本次网络、服务或输出校验未完成 |

任何模式下都要由买家核对草稿。JSON 响应拒绝额外字段、重复键、非有限数、错误类型、超过六位有效小数的数量、空地址、非法单位和截断输出。响应限制 64 KiB / 1024 输出 tokens；连接、读取与接收总时长有上限，不跟随重定向、不跨 provider 重试。默认直连，不隐式读取系统代理；需要组织批准的网络出口时，可在服务端显式配置 `BUYERMCP_MODEL_PROXY`。代理 URL 或认证信息不会进入公开状态，非法配置安全回退，不自动更换出口。TLS 使用系统信任库，始终校验证书和主机名。此配置仅作用于模型请求，不改变商家 RPC 的直接 HTTPS 规则。原始错误体和密钥不返回浏览器。

当前接口默认值参考 [DeepSeek 官方接口](https://api-docs.deepseek.com/)、[JSON 模式](https://api-docs.deepseek.com/guides/json_mode/) 和 [Chat Completion](https://api-docs.deepseek.com/api/create-chat-completion/)。独立 mock 测试可证明解析和回退行为；只有来自官方 API 的实际成功响应才能证明凭据与服务可用。

## 验证

`tests_pg/test_buyer_workspace.py` 验证真实 PostgreSQL 上的会话、草稿、幂等确认、项目版本、来源/CSRF/身份隔离与刷新恢复；`tests_pg/test_model_extract.py` 使用模拟 HTTP 验证模型响应边界。UI 已在 Chromium 158 的桌面 1440×1000、手机 390×844 视口完成真实点击、完整 fixture 询价、报价审核可见性、澄清刷新恢复及布局核验。完整结果记录在 [开发验收记录](ACCEPTANCE.md)；真实浏览器中的测试商家数据也不等于商业接入验收。
