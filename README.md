# Panic Monitor — US & CN Dual-Market Sentiment & Risk Dashboard

美股 + A 股双市场客观恐慌与情绪监控看板（本地自托管，纯客观监测，零自动下单）。

> **Disclaimer / 免责声明**：本项目仅用于客观市场数据采集、历史分位统计与情绪/流动性监控，**不构成任何投资建议、不输出买卖/仓位指令、不自动下单**。所有交易决策与风险由使用者自行承担。

---

## 界面预览 (Screenshots)

### 美股七维恐慌与宏观流动性总览
![US Panic Monitor Dashboard](docs/screenshots/us-dashboard.png)

### 华尔街机构定价与融资管道雷达（VRP · COR3M · CCC−BB · SOFR−IORB · 动量踩踏 · 破低三票背离）
![US Wall Street Microstructure & Funding Radar](docs/screenshots/us-wall-street-radar.png)

### 美股核心 6 标的期权异动与资金重心（SPY · QQQ · SMH · SOXL · NVDA · AAPL）
![US Core 6 Options Flow & Vol/OI Radar](docs/screenshots/us-options-flow.png)

### A 股双引擎恐慌与地量磨底总览
![CN Dual-Engine Panic Monitor Dashboard](docs/screenshots/cn-dashboard.png)

### A 股双创 ETF 执行雷达（托底参照、净申赎、雪球微结构与抄底水温）
![CN STAR & ChiNext ETF Execution Radar](docs/screenshots/cn-execution-radar.png)

### SOXL 24 小时全时段分时与七维因子拆解
![SOXL 24h All-Session Chart](docs/screenshots/us-soxl-24h.png)

---

## 核心特性

### 1. 美股七维恐慌监控 (`/`)
- **7 维综合恐慌打分**（`config.yaml` 可调权重 + 5 分滞回防抖）：
  - `VIX` 绝对值、`VIX / VIX3M` 期限倒挂、`SPY` 52 周回撤、`SOXX` 半导体 52 周回撤、`VVIX`、高收益债 `HY OAS` 信用利差、CNN Fear & Greed。
- **右侧过热与阴跌监测**：同步追踪过热温度计、阴跌磨底探测器（Slow-Bear Grind）、企业回购静默期与月末/季末再平衡窗口。
- **可选 IBKR 只读深度行情接入**（严格 `readonly=True`，绝不下单）：
  - `src/ibkr_options.py`：OPRA 期权链实时隐波、Straddle 隐含波动幅度、SPY Gamma Flip 估算 + Nasdaq OCC 全天候期权持仓墙（Put/Call Wall & OI PCR）。
  - `src/ibkr_market.py`：24h 核心 ETF NBBO、CME `ES/NQ` 期货、IBKR 可融券余量（tick 236）、SMART L2 盘口深度、NYSE `TICK / TRIN` 与 CBOE `VIX`。
  - `src/soxl_tracker.py`：SOXL 24 小时全时段追踪（夜盘 / 盘前 / 正盘 / 盘后 5 分钟 K 线 + 3 秒实时报价条）。
- **四屏决策漏斗 UI**：`总览` · `确认与走势` · `人性与体检` · `历史与复盘`（含双市场信号事后复盘账本 `/api/ledger`）。

### 2. A 股双引擎恐慌与磨底监控 (`/cn/`)
- **引擎 A（急跌踩踏 7 维）**：中证 1000 52 周回撤、上交所 50/300ETF **Model-Free 30 日隐含波动率 (iVIX) 与期权偏度 Skew**、中证 1000 期指（IM）贴水、上交所期权 PCR、沪深 300 回撤、全 A 60 日新低占比、沪深 300 股债性价比（ERP）。
- **引擎 B（地量绝望 4 维）**：沪深 300 近 5 日均量 1 年分位（缩量地量）、深度回撤、ERP 估值垫、低波动压缩。
- **免费官方筹码与宏观数据**（`cn_panic/chips_macro.py`）：两融余额与净买入、上交所核心宽基 ETF 净申赎、涨跌停与连板情绪、`USD/CNH` 离岸汇率。

### 3. 全链路体检、回测与告警
- **Walk-Forward 稳健性审计**：`scripts/walk_forward_audit.py` 支持 ±10% 阈值灵敏度与历史样本外检验。
- **心跳看门狗**：`scripts/watchdog.py` 检查 Web 服务与盘中采集心跳，支持冷却防刷屏。
- **多渠道可选推送**：支持 macOS 桌面通知、Bark、Telegram、飞书 Webhook（通过本地忽略文件 `notify.local.yaml` 或环境变量配置）。

---

## 快速开始 (Quickstart)

### 1. 环境准备
需要 Python 3.11+：

```bash
git clone https://github.com/chrisjiskr/panic-monitor.git
cd panic-monitor
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 启动本地看板
```bash
.venv/bin/python scripts/web_server.py --host 127.0.0.1 --port 8788
```
浏览器打开：
- 美股看板：`http://127.0.0.1:8788/`
- A 股看板：`http://127.0.0.1:8788/cn/`

### 3. 手动跑一次采集（生成本地缓存数据）
```bash
# 美股单次扫描
.venv/bin/python scripts/run_daily.py

# A 股盘中 / 盘后扫描
.venv/bin/python cn_panic/run_intraday.py
.venv/bin/python cn_panic/run_eod.py
```

### 4. 可选 API 与推送配置（均被 `.gitignore` 忽略）
所有私密凭证均保存在本地 `*.local.yaml` 或环境变量中，仓库不含任何密钥：

```bash
# 1) FRED 宏观流动性 API（免费申请，不配也可优雅回退公开 CSV）
cp fred.local.yaml.example fred.local.yaml

# 2) 手机推送（Bark / Telegram / 飞书，按需填写）
cp notify.local.yaml.example notify.local.yaml

# 3) 可选：Gangtise MCP（A 股归因与备用源）
cp cn_panic/gangtise.local.yaml.example cn_panic/gangtise.local.yaml
```

### 5. 可选：接入 IBKR 只读行情
若本机运行 **IB Gateway**（端口 `4001`/`4002`）或 **TWS**（端口 `7496`/`7497`）并勾选 **Read-Only API**，系统会自动以只读模式接入 OPRA 期权、CME 期货、SOXL 24h 行情与 L2 深度；未运行 IB Gateway 时自动回退到免费公开数据源，不影响核心功能。

---

## 运行测试

```bash
.venv/bin/pytest -q
```

---

## 目录结构

```text
├── config.yaml                  # 美股恐慌权重、阈值与只读 Broker 配置
├── src/                         # 美股核心引擎、IBKR 只读行情、宏观看板、SOXL 24h 追踪
├── cn_panic/                    # A 股双引擎评分、iVIX/Skew、筹码宏观、轮次与看板后端
├── web/                         # 纯原生 HTML/CSS/JS 四屏双市场前端（零构建依赖）
├── scripts/                     # Web 服务、盘中/盘后任务、看门狗、回测与 Walk-Forward 审计
└── tests/                       # 单元测试与回归测试套件（300+ 测试，全离线 Mock）
```

## License

[MIT](./LICENSE)
