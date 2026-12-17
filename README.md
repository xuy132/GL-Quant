# 观澜量化 · A股自动化选股与早盘排雷看板

针对 **10 万级资金** 的高胜率稳健复利策略看板。  
双时段自动化流水线 + 虚拟实盘引擎 + 纯静态前端，零成本跑在 GitHub Actions + Cloudflare Pages。

## 功能一览

| 模块 | 脚本 | 触发时间（北京） | 输出 |
|------|------|------------------|------|
| 盘后选股计划 | `scripts/after_market.py` | 每个交易日 16:00 | `data/plan.json` |
| 早盘竞价排雷 | `scripts/morning_check.py` | 每个交易日 09:26 | `data/morning_check.json` |
| 虚拟实盘清算 | `scripts/sim_trader.py` | 每个交易日 15:05 | `data/portfolio.json` |
| 历史回测 | `scripts/backtest.py` | 本地手动运行 | 终端报告 |

### 风控红线（写死在引擎里）

- 最多同时持仓 **3 只**，单票 ≤ **35%**
- 以损定仓：单笔最大亏损 ≤ 总资金 **2%**
- 硬止损 **-5%**；浮盈 ≥ **+8%** 后从高点回撤 **3%** 移动止盈
- 持仓满 **3 个交易日** 且收益 &lt; **+2%** → 时间止损
- 流动性：日均成交额 ≥ **8000 万**
- 竞价排雷：低开 ≤ **-3%** 或 高开 ≥ **+7%** 剔除

## 目录结构

```
a-share-quant/
├── requirements.txt
├── index.html                 # Cloudflare Pages 前端
├── data/
│   ├── plan.json
│   ├── morning_check.json
│   └── portfolio.json
├── scripts/
│   ├── after_market.py
│   ├── morning_check.py
│   ├── sim_trader.py
│   └── backtest.py
└── .github/workflows/
    └── quant_pipeline.yml
```

## 一、GitHub 仓库配置（让 Actions 能自动 commit）

1. 在 GitHub 新建仓库（例如 `a-share-quant`），把本目录全部推上去。
2. 仓库 **Settings → Actions → General**：
   - **Workflow permissions** 选 **Read and write permissions**
   - 勾选 **Allow GitHub Actions to create and approve pull requests**（可选）
3. 无需额外 Token：工作流已使用 `permissions: contents: write` + 默认 `GITHUB_TOKEN`，足以 push 回同一仓库。
4. 若 push 失败，可改用 Personal Access Token：
   - 生成 PAT（repo 权限）→ 仓库 Secrets 新增 `GH_PAT`
   - 工作流 checkout 步骤改为 `token: ${{ secrets.GH_PAT }}`

### 定时说明（UTC）

| 北京时间 | UTC | cron |
|----------|-----|------|
| 09:26 早盘排雷 | 01:26 | `26 1 * * 1-5` |
| 15:05 虚拟清算 | 07:05 | `5 7 * * 1-5` |
| 16:00 盘后选股 | 08:00 | `0 8 * * 1-5` |

也可在 Actions 页面手动 **Run workflow**，选择 `after_market` / `morning_check` / `sim_trader` / `all`。

## 二、Cloudflare Pages 绑定

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Workers & Pages** → **Create** → **Pages** → **Connect to Git**。
2. 授权并选择刚创建的 GitHub 仓库。
3. 构建设置：
   - **Framework preset**: None
   - **Build command**: 留空（纯静态）
   - **Build output directory**: `/`（或 `.`）
4. 环境变量无需配置。保存后首次部署。
5. 之后每次 GitHub Actions 把 `data/*.json` push 上来，Cloudflare 会自动重新部署（或几分钟内刷新）。
6. 自定义域名（可选）：Pages 项目 → Custom domains。

前端通过相对路径 `fetch('data/plan.json')` 读同仓库数据，无需 CORS 或后端。

## 三、本地开发 / 回测

```bash
# 安装依赖
pip install -r requirements.txt

# 手动跑一次盘后选股（需网络，akshare）
python scripts/after_market.py

# 早盘排雷
python scripts/morning_check.py

# 虚拟实盘清算
python scripts/sim_trader.py

# 过去约 6 个月快速回测（终端输出胜率、盈亏比等）
python scripts/backtest.py
```

只有回测 **胜率 > 55%** 且 **盈亏比 > 1.5** 时，才建议把参数用于实盘观察。

## 四、注意事项

1. **akshare 限流**：脚本已加 `tenacity` 重试 + sleep，Actions 里仍可能偶发失败；`continue-on-error: true` 保证至少能 commit 已有数据。
2. **非交易日 / 节假日**：脚本只做周一至周五判断，节假日可能空跑，可后续接入交易日历。
3. **集合竞价真实数据**：09:26 的开盘价在部分接口有延迟，生产环境建议再对接更实时源。
4. **本项目仅供学习研究，不构成任何投资建议。** 实盘有亏本风险，请自行负责。

## 五、后续可扩展

- 把沪深300真实净值写入 `data/benchmark.json`，前端替换示意曲线
- 公告风险升级为巨潮/东方财富公告关键词扫描
- 增加「锦囊实盘日历」模块与微信/邮件推送（需额外 Secrets）
