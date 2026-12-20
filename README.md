# LCSC Auto Selector MCP（立创商城自动选型与领券 MCP Server）

基于 **Model Context Protocol (MCP)** 的立创商城（szlcsc.com）自动化元器件选型、样品券匹配、最优凑单与自动加购工具。

将立创商城的品类参数发现、商品检索、优惠券拉取、跨厂家凑单精算与持久化浏览器领券加购能力封装为标准 MCP Tools，直接接入支持 MCP 的大语言模型客户端（如 Claude Desktop、Cursor、Gemini CLI 等）。你可以直接用自然语言提出工程需求，例如：

> “帮我找一批 60V 以上、30A、内阻尽量低、TO-252 或 PDFN5x6 封装的 N 沟道 MOS 管，对比各个有样品券的厂家，算好凑单数量后把划算的都加进购物车。”

详细产品规格、架构设计与参考资源请参阅 [`docs/PRD.md`](docs/PRD.md)。

## 架构分工

- **大语言模型（MCP Client）**：解析模糊的工程选型需求（电压、电流、内阻、封装、多目标权衡），对候选厂家的电气参数做横向对比与筛选，并支持多轮追问。
- **确定性检索与计算层（Python / HTTPX / Pydantic）**：
  - 高速拉取公开品牌样品券（自动过滤运费券、新人/身份限制券及不匹配指定类目券）；
  - 智能展开封装别名（如 `PDFN5x6` 自动覆盖 `DFN-8(5x6)`、`LFPAK56` 等）并构建带单位换算的参数范围筛选表达式（如 `<=15mΩ`、`>=60V`）；
  - 结合 `splitRatio`（最小包装倍数）与阶梯价拐点，精确计算每张满减券的最小合法凑单数量、券后总价、折合单颗成本与多厂家组合分单清单，杜绝 LLM 算数幻觉。
- **浏览器执行层（Playwright 持久化上下文 + 多账号隔离 + 自动 Xvfb 托管）**：内置 `default` 账号直接复用 `.browser_data` 登录态，新增账号自动分配 `.browser_data/accounts/<account_id>` 独立浏览器目录（互不干扰 Cookie/购物车/领券状态）；支持跨子域 CAS SSO 水合、在线/无桌面环境远程导入 Cookie（`import_account_cookies`）及安全滑块检测停机。

## MCP Tools 清单

| Tool 名称 | 类型 | 功能说明 |
| :--- | :--- | :--- |
| `list_sample_coupons` | 只读 | 拉取并按品牌、折扣率、最低实付额过滤立创商城当前可用的品牌样品券与满减券 |
| `get_catalog_parameters` | 只读 | 查询目标元器件品类的可筛选电气参数定义（含单位）、标准封装标签与有券品牌概览 |
| `search_components` | 只读 | 按关键词、封装白名单/排除名单（如排除 `5050`）、结构化电气参数范围检索现货元器件，跨有券品牌均衡采样并补全规格参数与无券低价对照 |
| `calculate_coupon_plan` | 计算 | 结合阶梯价、起订步长与满减门槛，计算各候选 SKU 的最优凑单数量与券后单颗成本 |
| `plan_multi_brand_order` | 计算 | 生成跨厂家分单凑券全局最优组合清单（每品牌限用 1 张样品券，绝不贵于无券直买），直接输出待领券列表与待加购列表 |
| `find_coupon_filler_bundle` | 只读/计算 | 针对单价略低于品牌样品券门槛的样品，跨分类检索同品牌极低价现货凑单品并精算跨 SKU 凑券方案 |
| `list_accounts` | 账号管理 | 列出所有已配置的立创商城账号、当前激活账号与登录状态（可选 `check_login=True` 实时巡检全部账号） |
| `add_account` | 账号管理 | 新增独立隔离浏览器目录的立创商城账号配置（支持设置显示名称、备注及是否立即激活） |
| `switch_account` | 账号管理 | 持久化切换当前默认激活的立创商城账号，后续未指定 `account` 的领券/加购均作用于该账号 |
| `update_account` | 账号管理 | 修改指定立创商城账号的显示名称或备注信息 |
| `remove_account` | 账号管理 | 移除账号配置（内置 `default` 账号受保护不可删除；可选清理独立浏览器目录） |
| `import_account_cookies` | 账号管理 | 为指定账号导入浏览器 Cookie（支持 JSON 数组 / `storage_state` / `Cookie` 请求头），便于在线/无桌面服务器远程登录多账号 |
| `check_browser_session` | 状态/引导 | 检查指定账号（默认当前激活账号）的立创商城登录态，桌面有头模式下支持打开登录页等待人工扫码 |
| `claim_coupons` | 写操作 | 复用指定账号（默认当前激活账号）的 Playwright 登录态自动领取目标优惠券（支持传入优惠券 ID、UUID 或品牌名称，自动幂等判重） |
| `add_to_cart` | 写操作 | 自动对齐起订步长并将确认的多厂家 SKU 与凑单数量批量加入指定账号（默认当前激活账号）的立创商城购物车（权限严格止步于加购） |

## 目录结构

```text
lcsc-auto-selector/
├── docs/
│   └── PRD.md                      # 产品需求文档、MCP 架构与关键技术实现说明
├── config/
│   └── rules.example.json          # 选型偏好与凑单策略示例配置
├── src/lcsc_mcp/
│   ├── __init__.py
│   ├── config.py                   # 环境变量（.env）与规则配置（rules.json）加载器
│   ├── models.py                   # Pydantic 选型、优惠券、分类参数与组合方案数据模型
│   ├── coupons.py                  # 公开样品券解析、身份/类目过滤与品牌映射索引
│   ├── search.py                   # 封装别名展开、带单位参数范围构建、阶梯价换算与多品牌均衡采样
│   ├── optimizer.py                # 确定性跨阶梯凑单与多厂家分单组合精算引擎
│   ├── accounts.py                 # 多账号注册表、独立浏览器目录隔离与 Cookie 导入解析
│   ├── browser.py                  # Playwright 持久化上下文、CAS 水合、自动 Xvfb 与领券/加购执行器
│   ├── client.py                   # 立创商城 HTTPX 只读层与 Playwright 多账号写操作统一客户端
│   ├── oauth.py                    # 在线 MCP 标准 OAuth 2.1 + PKCE + DCR 授权服务
│   └── server.py                   # FastMCP Server 入口、Tool 注册与在线 HTTP/SSE 托管
├── tests/
│   ├── test_accounts.py            # 多账号隔离、持久化、Cookie 导入与客户端编排单元测试
│   ├── test_optimizer.py           # 凑单与多厂家组合精算引擎单元测试
│   ├── test_coupons_and_search.py  # 优惠券过滤、类目校验、封装展开与参数换算单元测试
│   ├── test_client_and_server.py   # 客户端 Mock 编排与真实 MCP stdio 协议握手联调测试
│   └── test_http_server.py         # 在线 HTTP/SSE、OAuth 2.1 与多账号 MCP 工具端到端测试
├── .env.example                    # 本地环境与浏览器目录配置模板
├── pyproject.toml                  # Python 项目与依赖配置
├── LICENSE                         # MIT 开源协议
└── README.md
```

## 快速开始

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 2. 安装 Playwright Chromium 内核（用于领券与加购）
playwright install chromium

# 3. 复制环境变量模板（Linux 无 GUI 服务器若已安装 Xvfb，保持 LCSC_HEADLESS=false 即可自动托管虚拟显示器）
cp .env.example .env

# 4. 运行测试与代码检查
pytest
ruff check src tests

# 5. 启动 MCP Server（默认 stdio 模式）
lcsc-mcp

# 6. 或启动在线 HTTP/SSE 双协议 MCP Server（传入 --public-url 后自动启用标准 MCP OAuth 2.1 + PKCE + DCR，适配 Gemini/Claude）
lcsc-mcp --transport http --host 127.0.0.1 --port 8765 --public-url "https://lcsc-mcp.example.com" --token "your-strong-random-token"
```

### MCP 客户端配置示例

**本地 stdio 模式：**

```json
{
  "mcpServers": {
    "lcsc-auto-selector": {
      "command": "/path/to/lcsc-auto-selector/.venv/bin/lcsc-mcp",
      "env": {
        "LCSC_BROWSER_DATA_DIR": "/path/to/lcsc-auto-selector/.browser_data",
        "LCSC_HEADLESS": "false"
      }
    }
  }
}
```

**在线 Streamable HTTP / SSE 模式：**

```json
{
  "mcpServers": {
    "lcsc-auto-selector": {
      "url": "http://<server-ip>:8765/mcp",
      "headers": {
        "Authorization": "Bearer your-strong-random-token"
      }
    }
  }
}
```

> 兼容旧版 SSE 客户端时，可将 `url` 改为 `http://<server-ip>:8765/sse`（或不支持自定义 Header 时使用 `http://<server-ip>:8765/sse?token=your-strong-random-token`）。

## 开发路线图（Roadmap）

- [x] 完成核心需求对齐与仓库初始化
- [x] 确定 **Python MCP Server + Playwright** 技术架构
- [x] 初始化 FastMCP 工程脚手架、数据模型与凑单精算引擎（含单元测试）
- [x] 对接立创商城公开样品券拉取与品牌映射接口（支持指定类目与身份标签过滤）
- [x] 对接立创商城商品检索与参数/阶梯价解析（支持封装别名展开、工程单位参数范围筛选与跨品牌采样）
- [x] 实现 Playwright 持久化登录态管理（含 CAS SSO 水合等待与自动 `Xvfb`）、自动领券与批量加购
- [x] 端到端实测“自然语言采购多厂家优惠 MOS 管”场景

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
