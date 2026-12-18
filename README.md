# LCSC Auto Selector MCP（立创商城自动选型与领券 MCP Server）

基于 **Model Context Protocol (MCP)** 的立创商城（szlcsc.com）自动化元器件选型、样品券匹配、最优凑单与自动加购工具。

将立创商城的检索、优惠券拉取、凑单精算与浏览器加购能力封装为标准 MCP Tools，直接接入支持 MCP 的大语言模型客户端（如 Claude Desktop、Cursor、Gemini CLI 等）。你可以直接用自然语言提出工程需求，例如：

> “帮我找一批 60V 以上、30A、内阻尽量低、TO-252 或 PDFN5x6 封装的 N 沟道 MOS 管，对比各个有样品券的厂家，算好凑单数量后把划算的都加进购物车。”

详细产品规格、架构设计与参考资源请参阅 [`docs/PRD.md`](docs/PRD.md)。

## 架构分工

- **大语言模型（MCP Client）**：解析模糊的工程选型需求（电压、电流、内阻、封装、多目标权衡），对候选厂家的电气参数做横向对比与筛选，并支持多轮追问。
- **确定性计算层（Python / Pydantic）**：拉取公开样品券与商品阶梯价，精确计算每张满减券的最小凑单数量、券后总价与折合单价，杜绝 LLM 算数幻觉。
- **浏览器执行层（Playwright 持久化上下文）**：复用本地浏览器登录态，安全完成敏感写操作（领取样品券、批量加入购物车），遇到验证码时支持有头模式人工接管。

## MCP Tools 清单

| Tool 名称 | 类型 | 功能说明 |
| :--- | :--- | :--- |
| `list_sample_coupons` | 只读 | 拉取并过滤立创商城当前可用的品牌样品券与满减券 |
| `search_components` | 只读 | 按关键词、封装、现货与品牌条件检索候选元器件，并标注可用样品券 |
| `calculate_coupon_plan` | 计算 | 结合阶梯价与满减门槛，计算单/多厂家最优凑单数量与券后单颗成本 |
| `claim_coupons` | 写操作 | 复用 Playwright 登录态自动领取目标厂家的样品券 |
| `add_to_cart` | 写操作 | 将最终确认的多厂家 SKU 与凑单数量批量加入立创商城购物车 |

## 目录结构

```text
lcsc-auto-selector/
├── docs/
│   └── PRD.md                    # 产品需求文档、MCP 架构与开源参考资源
├── config/
│   └── rules.example.json        # 选型偏好与凑单策略示例配置
├── src/lcsc_mcp/
│   ├── __init__.py
│   ├── models.py                 # Pydantic 选型、优惠券与凑单数据模型
│   ├── optimizer.py              # 确定性凑单与券后成本精算引擎
│   ├── client.py                 # 立创商城只读接口与 Playwright 执行层骨架
│   └── server.py                 # FastMCP Server 入口与 Tool 注册
├── tests/
│   └── test_optimizer.py         # 凑单精算引擎单元测试
├── .env.example                  # 本地环境与浏览器目录配置模板
├── pyproject.toml                # Python 项目与依赖配置
├── LICENSE                       # MIT 开源协议
└── README.md
```

## 快速开始（开发环境）

```bash
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 2. 安装 Playwright Chromium 内核（后续用于领券与加购）
playwright install chromium

# 3. 复制环境变量模板
cp .env.example .env

# 4. 运行单元测试
pytest

# 5. 启动 MCP Server（stdio 模式）
lcsc-mcp
```

### MCP 客户端配置示例

```json
{
  "mcpServers": {
    "lcsc-auto-selector": {
      "command": "lcsc-mcp",
      "env": {
        "LCSC_BROWSER_DATA_DIR": "./.browser_data",
        "LCSC_HEADLESS": "false"
      }
    }
  }
}
```

## 开发路线图（Roadmap）

- [x] 完成核心需求对齐与仓库初始化
- [x] 确定 **Python MCP Server + Playwright** 技术架构
- [x] 初始化 FastMCP 工程脚手架、数据模型与凑单精算引擎（含单元测试）
- [ ] 对接立创商城公开样品券拉取与品牌映射接口
- [ ] 对接立创商城商品检索与参数/阶梯价解析
- [ ] 实现 Playwright 持久化登录态管理、自动领券与批量加购
- [ ] 端到端实测“自然语言采购多厂家优惠 MOS 管”场景

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
