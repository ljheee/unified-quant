# Unified Quant 小白用户指南

本指南面向第一次接触这个仓库的人。读完你可以完成：安装项目、跑测试、尝试数据入库、运行一次安全的 dry-run，并知道结果在哪里看。

> 重要提醒：这是一个量化研究平台，不是投资建议系统，也不是实盘交易系统。请不要把输出直接当作“必买/必卖”信号。

## 1. 你将得到什么

完成后你会得到：

- 一个可运行的 Python 研究环境。
- 一个数据入库入口：`uq-ingest`。
- 一个研究链入口：`uq-research-run`。
- 一次安全的 dry-run 输出，用来确认请求和状态可以被平台接受。

你现在还不会得到：

- 自动加载模型并对你的自选股生成今日买卖信号的 Signal Layer。
- 接入真实券商的自动交易。
- 生产级全市场历史数据库。
- 稳赚不赔的策略。

## 2. 准备环境

需要：

- macOS 或 Linux。
- Python 3.11 或更高版本。
- Git。
- [uv](https://docs.astral.sh/uv/)。

如果没有安装 uv，可先按 uv 官方文档安装。macOS 上常见方式是：

```bash
brew install uv
```

获取代码：

```bash
git clone <你的仓库地址> unified-quant
cd unified-quant
```

安装依赖：

```bash
uv sync --locked --extra dev --extra real
```

如果你要使用 Qlib 相关能力，额外执行：

```bash
uv sync --locked --extra dev --extra real --extra qlib
```

安装后仓库里会有 `.venv`。后续命令建议使用 `.venv/bin/...`，避免误用系统 Python。

## 3. 先跑测试确认环境正常

在仓库根目录执行：

```bash
.venv/bin/python -m pytest
```

如果最后看到大量 `passed`，说明环境正常。当前主分支基线曾经是 `569 passed, 22 skipped`，你的数字可能因本机环境和已安装 extras 略有不同。重点是不要出现大量 `failed` 或 `error`。

## 4. 尝试数据入库

先准备一个数据目录。不要把它放进仓库目录，避免误提交生成数据：

```bash
DATA_ROOT=/tmp/unified-quant-data
mkdir -p "$DATA_ROOT"
```

采集一个交易日的默认白名单数据：

```bash
.venv/bin/uq-ingest daily \
  --date 2026-09-10 \
  --data-root "$DATA_ROOT"
```

说明：

- `--date` 必须是交易日，例如 `2026-09-10`。
- 默认股票范围来自 `config/universe/research-whitelist.txt`，当前只是很小的研究白名单。
- 这个命令会尝试访问外部数据源。网络不通、数据源限流、非交易日或数据不可用时可能失败。
- 成功后会在 `$DATA_ROOT/runs/` 下生成一个 JSON run report。

成功输出里重点关注：

- `status`
- `run_id`
- 数据源与覆盖情况

如果失败，先看 JSON 里的 `errors`。新手阶段不必强行修复数据源问题，可以先跳到下面的 dry-run。

## 5. 可用数据源

同一类数据往往有多个来源。下表列出当前**已实测**的取数路径、用途与限制，方便你在搭建真实数据链时选择，也方便判断某个来源能否作为另一个来源的交叉校验。

### 5.1 行情与参考数据

| 来源 | 取什么 | 访问方式 | 当前状态与限制 |
|---|---|---|---|
| Tushare（2000 积分账号） | `daily` 原始 OHLCV、`adj_factor`、`stk_limit`、`suspend_d`、`stock_basic`、`trade_cal`、`index_weight`（部分） | HTTP API，需 `TUSHARE_2K_TOKEN` | **本项目主力源**。CLI 不自动加载 `.env`，需把 token 注入进程环境。2000 积分档官方频次为约 200 次/分钟；端点另有单次行数和日请求上限。`income_vip` 类接口不可用。 |
| TDX / 通达信（`easy_tdx` MAC + `mootdx` 标准协议） | 日线 `bars`（MAC）、**除权除息事件**（标准协议 `xdxr`） | 原生 TCP，端口 7709 | `easy_tdx` 1.1.0 固定到 commit `4820b4a`。2026-11-02 用 MAC 客户端对 `121.37.207.165`、`121.36.248.138`、`123.60.47.136` 各取 `600000` 日线 800 根，均成功；默认探测须拿到真实 K 线才接受节点。MAC `vol` 单位是股，直接映射 `volume`。`xdxr` 仍走 mootdx 标准协议；2026-11-01 两台主机各返回 88 行。标准协议 mootdx 在 2026-11-01 对 38 台可返回证券数量的主机取 `bars` 均为空；该观察有日期和协议范围，不代表 TDX 全部不可用。 |
| EastMoney | 独立交易日历（指数日线推会话表） | HTTP | 实测可用，但**抖动明显**（约 1/6 概率掉连接），入库与就绪门都带重试。 |

除已有日线、日历和参考端点外，`Tushare2kAdapter.research_data()` 现在可按受限端点清单采集逐日复权因子、历史名称/ST 候选记录、每日指标、申万行业分类/历史成分、三张财报、财务指标、业绩预告/快报、卖方盈利预测、资金流、沪深股通持股和龙虎榜。原始响应进入只追加、带校验和的 `TushareDependencyStore`，默认根为 `data/trading-grade-history/source/`；该落地区不是 canonical 数据，不能直接作为 PIT 因子或回测输入。

使用时将 token 放入进程环境（不会把 token 放到命令参数或报告中）：

```bash
set -a
. ./.env
set +a
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint daily_basic --filter trade_date=20261030
```

日频端点可以按交易日范围回填，需显式给请求预算；重复执行会校验并跳过已有查询。申万 SW2021 历史成员使用专门入口：

```bash
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint daily --range-start 2023-12-28 --range-end 2023-12-29 \
  --max-requests 3
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint adj_factor --range-start 2023-12-28 --range-end 2023-12-29 \
  --max-requests 3
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint moneyflow --range-start 2025-01-01 --range-end 2025-12-31 \
  --max-requests 366
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint stk_limit --range-start 2025-08-07 --range-end 2026-09-14 \
  --max-requests 404 --summary-out data/trading-grade-history/reports/stk-limit-range.json
.venv/bin/python scripts/fetch_tushare_dependency.py \
  --endpoint namechange --announcement-start 1990-01-01 \
  --announcement-end 2026-09-14 --max-requests 37 \
  --summary-out data/trading-grade-history/reports/namechange-history.json
.venv/bin/python scripts/fetch_tushare_industry_history.py --max-requests 700
```

`daily` 范围入口逐日请求 `ts_code,trade_date,open,high,low,close,pre_close,vol,amount`，并拒绝空响应或错日期；它只存原始快照，不生成 canonical 日线。`stk_limit` 范围入口逐日强制请求 `ts_code,trade_date,pre_close,up_limit,down_limit`；单日查询也须用 `--filter fields=ts_code,trade_date,pre_close,up_limit,down_limit` 明确给出字段。原始快照可用 `scripts/audit_execution_reference.py --facts-root <诊断根> --facts-generation <代次> --snapshot-root <源根> --fetch-report <范围报告> --out <审计报告>` 与执行事实逐日对账。这个审计会保留每个来源代次和差异；加 `--canonical-source-root data/trading-grade-history/bars-csiall` 可逐日核对清单绑定的原始日线 `pre_close`，并把清单代次和原始文件摘要写入版本 2 诊断报告。回溯抓取本身不证明交易日 09:00 已见。

`daily_basic` 和 `moneyflow` 的逐日范围入口也会在新抓取和已有快照复用时拒绝空日或错日期；`top_list` 拒绝错日期，保留空日并在候选审计中标为不可用。已取得全年范围摘要后，可用 `scripts/audit_tushare_factor_source_coverage.py --help` 查看四份范围摘要、独立日历验证报告、源根和不可变输出文件的参数。该入口逐日核对 owning snapshots 与原始 `daily` 的证券集合并记录相对缺口；它只产生回溯诊断，不能证明历史供应商版本或 PIT 资格。2022–2023 年的实际覆盖数字见[交易级进度](trading-grade-progress.md#3-数据现状与可信边界)。

需要把早期 CSI-All 月度成员与这些原始日线逐日比较时，再传 `--membership-root <成员根> --universe-id csi-all`；审计会升级为版本 2，逐日列出经 owning reader 校验的成员中没有同日日线的代码。后续依次传 `--suspend-d-report`、`--delistings-report`、`--stk-limit-report`、`--adj-factor-report` 可分别纳入同日停牌、有效退市、执行参考和复权因子的原始源对账，报告版本递增且仍是诊断结果。`scripts/fetch_index_membership.py` 可采集月度成员，`scripts/publish_universe_snapshots.py` 将其变成研究链可读的 universe 制品。该成员源只有月度 `trade_date`，项目采用 5 个交易日可见性滞后并保留 `monthly_approximation` 声明，不能借回溯抓取把它当成严格日度 PIT。`suspend_d` 的空日可以是真实无停牌响应，非空响应必须与请求日一致；`stk_limit` 的空日或错日期会被拒绝。`adj_factor` 单日原始响应也拒绝空日或错日期；按[Tushare 官方说明](https://tushare.pro/document/2?doc_id=28)，当日因子约 9:15–9:20 入库，因此不能由其回溯值推断 09:00 决策时可见。

年度 v6 原始源审计完成后，可把其绑定的四类逐日快照发布为隔离诊断 canonical-v2。入口先核验全年所有会话，才逐日发布和 owning-read；既有同源分区可验证后复用。以 2022 年为例：

```bash
.venv/bin/python scripts/publish_historical_canonical_diagnostic.py \
  --source-root data/trading-grade-history/source \
  --source-audit-report data/trading-grade-history/reports/history-full-source-2022-audit-20261121.json \
  --output-root data/trading-grade-history/test-key-smoke/canonical-v2-2022-2023-diagnostic \
  --summary-output data/trading-grade-history/reports/history-canonical-v2-2022-publish-20261121.json
```

先检查而不发布时加 `--preflight-only`。输出保留缺失因子与价带为空值，机械质量报告明确标记历史版本、严格 PIT 和独立质量均未验证；不要把它作为已批准年度 OOS 行情。

在年度成员审计已覆盖目标窗口时，`scripts/build_label_sets.py` 可同时传 `--membership-root`、`--universe-id` 和每年度一份 `--membership-audit-report`，从已审计月度成员快照的并集中选取证券，再以 `--combined` 发布单份标签。标签发布和 `scripts/audit_label_design.py` 均使用 canonical 清单版本对应的 owning reader；v2 的质量报告缺失或变更会拒绝读取。2022–2023 年的隔离诊断标签和腿审计结果见[进度页](trading-grade-progress.md#3-数据现状与可信边界)。月度成员近似和历史版本未获正式 PIT 证明。

`namechange` 范围入口按公告年份切分，请求六个名称、生效区间与公告日期字段；未分段的全市场实测恰好返回 10,000 行，可能已截断，因此存储层在达到该行数时拒绝发布。`scripts/audit_namechange_st.py` 可把按年快照与执行事实逐日交叉，分开记录公告早于执行日、公告恰在执行日、缺名称记录和区间重叠。该报告只给出 ST 候选及缺口，不把回溯名称历史自动认定为当时已可见的事实。

`daily_basic`、`moneyflow`、`hk_hold` 和 `top_list` 的日数据在收盘后发布或更新，需按端点发布时间滞后一交易日使用；`index_member_all` 提供有效期字段，但没有历史发布版本时间，单靠它不能证明无修订的 transaction-time PIT。`report_rc` 在 2000 积分档官方仅列为每天 10 次的试用权限，不能据此承诺完整历史卖方预期数据。财报与预告必须以公告/报告发布时间截断；归档原始字段不会自动完成这类时点治理。

### 5.2 复权数据的两条链

复权价 = 原始价格 × 复权因子。复权因子可以从**公司行为事件**推导，本项目有两条已实现的路径，lineage 不同、语义相同（都是乘基、锚定最新交易日 1.0）：

| lineage | 事件来源 | 实现 | 说明 |
|---|---|---|---|
| `adj_factor.exchange_v2` | Tushare `dividend` 公告 | `src/uq/market/adjustment_chain.py::build_adjustment_chain` | 需把公告映射为交易所事件形状；只采用 `div_proc == 实施` 的记录，税前金额 |
| `adj_factor.derived_v1` | **TDX `xdxr`（交易所原始事件）** | `src/uq/market/adjustment_chain.py::build_tdx_adjustment_chain` | 无需映射公告，事件即交易所形状；适合作为上面那条链的交叉校验 |

快照 schema 版本与 lineage 绑定（`snapshot_version=3` ↔ `exchange_v2`，`5` ↔ `derived_v1`），两个版本都**可读**，读取侧只拒绝血缘不在 `CONSUMABLE_FORMULA_VERSIONS` 内的快照。

> 版本号注意：TDX 链是**全新的第 1 版**（`derived_v1`），不是 `derived_vN` 序列的延续——那个序列数的是**公告派生**的修订（v2→v3 修过现金分红量纲缺陷），TDX 派生没有这段历史可继承。

**实测吻合度**：83 个除权事件（6 只标的）上，TDX 事件重算的因子跳变与 Tushare `adj_factor` 的跳变最大差 0.109%、平均 0.023%，83/83 在 0.5% 以内。

**怎么校验复权对不对**：见 [`docs/corporate-action-validation.md`](corporate-action-validation.md)。
该文给出复权不变量（因子跳变是价格缺口的倒数）、业界三层校验法、国内厂商的事件表覆盖、
北交所的现实（TDX 不提供北交所事件）、以及本仓库的落地建议与证据等级声明。

> 一个容易踩的坑：`adj_factor` 全为 1.0 **不是**错误信号——实测全 A 一个会话里有
> 62/5059 只标的因子恒为 1.0（从未发生公司行为）。校验必须区分"本来就该平坦"
> 与"应该复权却没复权"。

### 5.3 新浪财经（仅调研，未接入）

| 来源 | 取什么 | 访问方式 | 状态 |
|---|---|---|---|
| 新浪财经 | 分红送股方案页 | 纯 HTTP：`https://vip.stock.finance.sina.com.cn/corp/go.php/vISSUE_ShareBonus/stockid/{代码}.phtml` | **可用但已知有分歧，尚未接入** |

实测（6 只标的、190 个匹配除权日）：**185 个完全一致**，2 个仅是送股/转增分类不同（总股本相同），**3 个存在真实数值分歧**。

**这 3 处分歧已用第三来源裁定**（2026-10-16）。裁据是 vendor `adj_factor` 在除权日两端的跳变——它是入库时真正要对账的权威口径，把跳变反推回每股派息即得"应有值"：

| 标的 / 除权日 | 反推应有派息 | 新浪 | TDX | Tushare `dividend` | 裁定 |
|---|---|---|---|---|---|
| 中国平安 2018-06-07 | ≈1.206 | 1.0 | **1.2** | 0.2 | **TDX 对**；新浪偏低 0.2，Tushare 公告字段也错 |
| 五粮液 1999-06-08 | ≈1.243 | **1.25** | 1.0 | 1.25（`cash_div_tax`） | **新浪对**；**TDX 低估 0.25** |
| 平安银行 2007-06-18 | —（送股主导） | 现金 0.009 + 送股 0.1 | 现金 0 + 送股 0.1 | 无记录 | 送股一致；现金差异 0.009，影响可忽略 |

**结论：没有一个来源是处处正确的。**

- **TDX 有真实缺陷**（五粮液 1999 事件低估派息），且该事件落在 2015 年以前，**不在**上文 83 事件吻合度验证的窗口内——所以"83/83 在 0.5% 以内"成立，但不能外推为"TDX 全历史都准"。
- **新浪有真实缺陷**（中国平安 2018 事件）。
- **Tushare 自己的 `dividend` 字段也有错**（中国平安该事件给 0.2）。这正是"复权链要用两个独立来源交叉校验"的意义：单一来源（含 Tushare 公告）都可能错。

**事件互校（已落地为常规门）**：`src/uq/market/corporate_action_reconcile.py` 把两份事件源**逐除权日、逐字段**直接对撞（不再各自只对自己的因子），区分三种结论：`agreed` / `amount_diverged`（同一事件金额不一致）/ `coverage_diverged`（一方缺该事件）。生产入口 `scripts/reconcile_corporate_actions.py` 从**已发布的公告 store** 取披露侧（与派生链同一份记录，不再打 API），TDX 侧取 `xdxr`，任一分歧即 **exit 1**（门而非日志）。`--window-start`/`--window-end` 可将两源同时限制在同一除权日窗口，`--as-of` 独立限制披露公告可见日期。真跑实测（6 只标的）复现了上述人工裁定——**601318 2018-06-07 自动报出 `amount_diverged`**（公告 2.0/10股 vs TDX 12.0/10股），无需人工仲裁即可发现；同时 **000858 1999-06-08** 也报 `amount_diverged`（公告 12.5 vs TDX 10.0），方向与上一条相反——**再次印证"没有来源处处正确"**。

**结构性缺口与精度规则**：Tushare 的 `dividend` 端点不含配股字段（`peigu`/`peigujia`）；这类差异会在报告中按披露侧缺项说明。对于两种现金字段都为空、但送股/转增比例明确且一致的纯送转披露，审计器只在互校映射中将现金视为 0 并比较送转金额，不改变因子生产链的缺现金拒绝规则。TDX XDXR 金额按其 binary32 数值精度比较，再应用 `1e-6`/十股的绝对容差，避免把 IEEE-754 解码差异当作金额分歧。当前六只标的、2024-01-01..2026-10-30 的 live pilot 有五只全项一致；300750 的精度差异消失，688766 的 2024-06-06 纯转增以 Tushare 0.4/股和 TDX 4.0/十股对齐。该 pilot 不代表全市场审计已完成。

**如果要接入新浪作为第三源**：

- 用**纯 `requests` + `pandas.read_html`**，**不要装 `akshare`**——它会连带升级 pandas 到 3.x，与仓库锁定的 pandas 2.3.3 冲突。
- 三个来源分歧时**以 vendor `adj_factor` 的跳变裁定**，并把裁定结果写进证据文件；不要默认某一个来源更可信。

### 5.4 取不到数据时先查什么

1. **先确认是"命令族被拦"还是"主机不可达"**：TDX 上换 `xdxr` 再试一次。
2. Tushare 报限流：增加 `scripts/ingest_window.py --session-interval-seconds`。默认 25 秒对低积分档保守；2000 积分档的 500+ 标的单日路径通常是 5 个 Tushare 请求（全市场 `daily` 加三类参考数据和交易日历），可从 3 秒间隔开始。
3. EastMoney 掉连接：加重试（`--calendar-attempts`）。
4. 某只股票日线中途消失时，先核对公司/交易所公告和停复牌记录。长停牌期间 `suspend_d` 可能缺少中间日期；有正式公告区间时，用 `validate_training_readiness.py --suspension-interval-evidence <json>` 追加带公告引用的停牌区间证据。确认股票实际应交易而供应商仍不返回 bars 后，才用 `--excluded-instruments` 显式登记供应商停发缺陷。

## 6. 运行一次安全的 Research Chain dry-run

dry-run 不会训练模型，不会生成因子，也不会做回测。它只校验 research request 并落一个 request manifest 和初始 state manifest。

复制仓库自带的合法示例请求：

```bash
REQUEST_PATH=/tmp/unified-quant-request.json
cp evidence/research-chain/phase-0/fixtures/research_run_request-valid.json "$REQUEST_PATH"
```

运行 dry-run：

```bash
DATA_ROOT=/tmp/unified-quant-data
mkdir -p "$DATA_ROOT"

.venv/bin/uq-research-run \
  --project-root "$PWD" \
  --data-root "$DATA_ROOT" \
  --mode dry-run \
  --request-json "$REQUEST_PATH"
```

如果成功，你会看到类似 JSON：

```json
{
  "status": "dry_run_published",
  "request_content_generation_id": "...",
  "run_id": "...",
  "manifest_path": "...",
  "manifest_digest_sha256": "..."
}
```

输出里的 `manifest_path` 指向本次 dry-run 的 `stage=00` 状态 manifest，类似：

```text
/tmp/unified-quant-data/research_runs/states/request=.../run=.../stage=00/manifest.json
```

同一个 run 的 request manifest 会另外保存在：

```text
/tmp/unified-quant-data/research_runs/requests/request=.../run=.../manifest.json
```

> 注意：当前 CLI 的 dry-run 使用的是 v1 示例请求。仓库里也有更严格的 v2/v3 契约，但不要把 v3 fixture 直接复制进这个 CLI dry-run；它目前不会被 CLI 的 dry-run 按 v3 路由。

## 7. execute 模式是什么？小白应该用吗？

`execute` 模式才是完整研究链：

```text
factor computation
  -> dataset preparation
  -> Qlib export
  -> model training
  -> prediction publication
  -> portfolio construction
  -> backtest execution
  -> result reconciliation
```

但它不是“随便给一个 JSON 就能跑”的模式。你必须准备：

1. 已存在的 governed upstream artifacts。
2. 合法且与 artifact 绑定的 research request。
3. 外部 quality decisions。
4. `research_scores.v1` 格式的分数输入。

所以小白建议：

- 先跑 dry-run，理解请求和产物结构。
- 不要手改 fixture 后直接 execute。
- 等你理解 universe、factor、label、dataset、quality decision 这些概念后，再让研究流程生成完整 artifacts。

execute 的命令形状如下，仅作结构说明：

```bash
.venv/bin/uq-research-run \
  --project-root "$PWD" \
  --data-root "$DATA_ROOT" \
  --mode execute \
  --request-json /path/to/request.json \
  --quality-decisions-json /path/to/quality-decisions.json \
  --scores-json /path/to/scores.json
```

如果评审由外部命令按制品主体动态签发，可用 `--decision-provider-json /path/to/provider.json` 代替 `--quality-decisions-json`；不需要再提供空的质量决定文件。两种方式都要求评审决定可被对应 owning store 验证。

`scores.json` 的最小结构类似：

```json
{
  "contract_version": 1,
  "schema_version": "1.0.0",
  "scores_by_decision_date": {
    "2025-12-01": [
      {"instrument": "600000.XSHG", "score": 0.92},
      {"instrument": "000001.XSHE", "score": 0.61}
    ]
  }
}
```

但这只是格式示例。真实 execute 还要求分数对应的 universe、factor、dataset、model artifact 和 quality decision 都能被解析。

### execute 前必须已发布的上游制品

请求里的这些绑定,必须在 execute 之前就已经作为受治理分区存在于 `--data-root`。研究链对它们**只读取并校验**,不会代为生成:

| 请求绑定 | 读取它的 store | 仓库内是否带生产者 |
| --- | --- | --- |
| `factor_binding` / `factor_partition_set_binding` | `uq.factors.store.FactorStore` | 是:`scripts/publish_factor_partitions.py`(读 canonical bars → 投影 → 算 → 发布,并输出 `factor_partition_set` 绑定) |
| `universe_snapshot_binding` | `uq.contracts.artifacts.UniverseSnapshotStore` | 是:`scripts/publish_universe_snapshots.py`(把 `scripts/fetch_index_membership.py` 的 PIT 成分快照铺成 `[visible_from, 下一 visible_from)` 区间) |
| 跨月窗口的 `universe_snapshot_binding` | 同上 | 是:`scripts/publish_universe_union.py`(窗口内可见月度快照的并集;只作身份锚点,逐日成员规则仍由 `index_membership_binding` 承担) |
| `adjusted_price_binding` | `src/uq/research_chain/owning_contracts.py:89` `AdjustedPriceDatasetStore` | 否:只读 |
| `sample_construction_binding` (v6) | 同文件 `SampleConstructionStore` | 是:`scripts/publish_sample_construction.py`(factor + label + universe + membership → 按 reviewed 行策略筛选；`--candidate-frame-out` 可先生成待审报告和确定性 Parquet，不发布；签核后再用外部质量决策发布) |
| `feature_preprocessing_binding` | 同文件 `FeatureSchemaStore` + `FeaturePreprocessingStore` | 是:`scripts/publish_feature_preprocessing.py`(读 factor 分区或已评审 sample_construction → 截面变换 → 绑定**外部签发**的评审 → 发布) |
| v2 中性化的暴露输入（写在预处理 manifest 内，不是额外 request 字段） | 同文件 `FactorExposureStore` | 是:`scripts/publish_factor_exposure_panel.py`(离线 Parquet → 15:00 上海时间 PIT 检查 → 绑定外部评审 → 发布)；passed-only 策略已加入活动 trust-anchor registry；真实 PIT 源和生产 reviewer key 仍须由维护者提供 |
| `label_binding` | 同文件 `LabelStore` | 是:`scripts/build_label_sets.py`(默认逐标的发布;`--combined` 发布**一份覆盖全部标的**的集合——研究请求只绑一份,所以跑 execute 要用这个开关;发布需传入受治理交易日历与 `stock_basic(D)` 退市快照,标签按精确日历 T+5 计算,缺 bars 的窗口输出 null) |
| `backtest_config_binding` | 同文件 `BacktestConfigStore` | 否:只读 |

v5–v8 请求额外要求的两类绑定**有**随仓库提供的生产者:

- `index_membership_binding`:`scripts/fetch_index_membership.py`。
- `paper_execution_template` 的市场数据四族:`scripts/publish_market_datasets.py`。已发布并核验过目标窗口日历时，可用 `--from-published-calendar --family bars --family suspension` 离线续建；脚本先检查全部日历日对应的 canonical 分区与质量报告，再发布行情和停牌快照，不会再次请求供应商日历。仅从 canonical `status` 推导的停牌快照把 `reconciliation_source` 记为 `not_checked`，不声称完成了 `suspend_d` 交叉验证。
- `backtest_config` 绑定的 calendar / suspension / corporate_action 三族(整窗口单一制品,**不是**上面那四族的布局):`scripts/publish_backtest_market_data.py`。v2/v3 发布粗粒度公司行为排除集；v4 发布完整 `corporate_action_events` 面板。旧评审文档通过 `--rights-issue-exclusions-json` 声明 dividend-source 完整性与配股全窗口排除；评审文档 v2 通过 `--corporate-action-review-json` 另声明特殊事件全窗口覆盖，并逐事件绑定公告日期、相对路径及来源文件 SHA-256，生成版本 3.0.0 事件面板。评审文档 v3 的 `same_day_resolutions` 对同一标的同一除息日多条最新实施记录逐键选择求和或等额去重，绑定精确记录 ID、预期总额及公告文件摘要，生成版本 4.0.0 事件面板；缺失或冲突的决定会拒绝发布。配股和特殊事件标的在整窗口排除。v4 对普通权益按登记日持仓计量，在除息日把应收计入 NAV，并分别按现金支付日/送股上市日结算；同日归并只计提一次现金应收。来源见 `docs/subsystems/portfolio-backtest-risk-execution.md`。
- 对境内个人普通 A 股账户，`--contract-version 5` 接受公司行为评审 v4 或 v5。v5 的 `cross_announcement_resolutions` 对同证券、同除权日但跨公告的不同方案期次列出**全部**实施记录 ID、实际纳入的 ID、发行人公告文件 SHA-256、公告日期和预期现金/股票合计；`sum_source_components` 逐来源求和，`issuer_total` 允许发行人原文金额纠正供应商记录。只有审核来源原文后才能填写该决定；缺失、过期或不匹配会在任何市场数据发布前拒绝。有此类决定时发布事件面板 7.0.0，v5 回测和 v3 税务模拟盘可读；旧事件面板继续按各自版本读取。该功能不替代独立税务输入评审或历史开盘前来源证明。
- `backtest_config_binding` 本身:`scripts/publish_backtest_config.py`。四个绑定全部从已发布制品显式读取,市场三族还会**逐个回读校验**,不会把报告里不一致的 checksum 烙进 config。
- 标签和评估所用的回测日历:`scripts/publish_backtest_calendar.py`。它只有在 Tushare `trade_cal` 与独立 Sina 指数日历逐 session 完全一致后才发布；标签输入绑定该日历的 generation、manifest digest 和 data checksum。
- v3 `backtest_config` 可通过 `scripts/publish_backtest_config.py` 显式配置 `--max-drawdown-stop 0.20`，或用 `--volatility-target-annualized 0.20 --volatility-lookback-sessions 20 --volatility-min-history-sessions 20` 开启目标波动率；这些参数进入受外部评审绑定的回测配置。回撤停止会在后续 session 持续尝试退出；波动率目标只降仓不加杠杆，历史不足时不缩放。它们是确定性回放控制，不代表真实成交或风险预算必然满足。
- `adjusted_price` 的按日分区写侧:`scripts/publish_adjusted_window.py`。它逐会话发布 `adjusted-v2`,并把样本选择排除项作为带原因的受治理 JSON 输入(`--excluded-instruments`),排除会同时作用于发布帧与交叉校验。

两点提醒:

- §6 的 dry-run 只校验请求本身并写 request/state manifest,**不会**去解析上面这些 store;绑定是到 execute 阶段才逐个读取校验的,所以 dry-run 通过不代表可以 execute。
- 因此"一条命令从零跑到回测"按现有代码还做不到:上面这些类要先产出并落到同一个 `--data-root`。已有生产入口的是:因子(`scripts/publish_factor_partitions.py`)、universe snapshot(`scripts/publish_universe_snapshots.py`)、label set(`scripts/build_label_sets.py`)、sample construction(`scripts/publish_sample_construction.py`,v6/v7)、feature preprocessing(`scripts/publish_feature_preprocessing.py`)、回测市场输入三族(`scripts/publish_backtest_market_data.py`)与 backtest_config 本身(`scripts/publish_backtest_config.py`,评审以 `--quality-decisions-json` 传入,脚本从不自己签);`adjusted_price` 的写侧虽已在 `src/uq/research_chain/owning_contracts.py` 提供,但回测需要的是**覆盖整个窗口**的复权帧,不是按日分区。

### 论文执行(v5–v12 请求)的治理输入

`contract_version: 5` 至 `12` 的请求(带 `paper_execution_template`)要求成员集和纸面市场根两个治理输入,必须成对提供，并要求 `--paper-risk-documents-json`。v7 固定选择 Qlib LightGBM 的 model-definition template v2，以及 portfolio-definition template v2；后者可配置 `top_n_equal_weight` 或温度 softmax `score_weighted`。v8 延续 v7 模型路由，并使用 portfolio-definition template v3，可选择风险平价或行业均衡/上限路由。v9 以测试 split 为纸面决策窗口，并将连续状态发布到 v2 纸面 stores。v10 延续 v9 纸面路径；v10-v12 都要求请求包含 `selection_credential_binding`，执行时另提供 `--selection-store`，并在训练和结果发布前核验签名选择结果与数据集、模型定义及实际模型运行清单一致。v11 使用 v4 纸面模板、v3 境内个人税务账户和 v5 回测配置。v12 延续这些治理输入，改用 paper template v5、四类 paper v4 stores 和共享执行内核，支持滑点、冲击、部分成交、手数/min-buy、参与率、现金裁剪及 projected-NAV 约束。v11/v12 执行时均需 `--paper-tax-review-json`，发行人税务评审必须与纸面及回测绑定完全一致。现有 `feature_preprocessing_binding` 也可以绑定 `feature_preprocessing.v2`，其 passed-only review family 已激活并锚定；生产运行仍需经 `UQ_RUNTIME_MODE=production` 接受的 reviewer key，且当前没有真实 PIT 暴露源:

```bash
.venv/bin/uq-research-run \
  --project-root "$PWD" \
  --data-root "$DATA_ROOT" \
  --mode execute \
  --request-json /path/to/request-v8.json \
  --quality-decisions-json /path/to/quality-decisions.json \
  --qlib-kernels 4 \
  --membership-root "$DATA_ROOT/a500-store" \
  --market-dataset-root "$DATA_ROOT/market-datasets" \
  --paper-risk-documents-json /path/to/paper-risk-documents.json
```

`--qlib-kernels` 设置 Qlib 训练时并行读取标的文件的 worker 数，默认 `4`，必须为正整数。降低它可以减少并行进程的内存占用；提高它不保证继续提速，建议在目标机器上先测量。

v10 执行把上例的请求改为已绑定 `selection_credential_binding` 的 v10 JSON，并增加 `--selection-store /path/to/signed-selection-store`。该 store 必须已有同一数据集代次的预算、通过结果及外部签名凭证；`dry-run` 不读该 store，`execute` 会在发布阶段前读回。

v11/v12 执行还要使用对应版本 JSON，并增加 `--paper-tax-review-json /path/to/issuer-tax-review.json`。v11 的静态质量决策按四类 `*_v3` 纸面类型提供；v12 使用四类 paper v4 类型。完整合成 CLI execute、真实 244 决策日 test-key 回放及 paper v4/v5 backtest 对账均已读回，但这不等于正式质量授权或真实成交证明。

年度诊断可运行 `scripts/run_annual_paper_replay.py`，把已发布的目标权重逐日送入 v3 paper owning stores。该入口的 `diagnostic-test-key` 只允许研究/诊断模式；`external-command` 仍调用独立 reviewer 命令。2026-11-29 使用的年度口径显式设置 `execution_open_replay`，从受治理执行 facts 取得买卖两侧当日限价，并在下一会话开盘成交；模板默认的 `decision_close_estimate` 是另一种模拟，不能拿来与次开盘 backtest 直接对账。年度脚本在单进程内缓存首次完整验证后的不可变记录；独立 `reconcile_paper_backtest.py` 入口需显式传 `--read-cache` 才启用同样优化。

开盘执行容量可用 TDX 历史分钟线做一个保守、可复现的回溯校准：

```bash
.venv/bin/python scripts/calibrate_execution_liquidity.py \
  --train-data-root "$TRAIN_CANONICAL_ROOT" \
  --validation-data-root "$VALIDATION_CANONICAL_ROOT" \
  --train-dates 2023-01-03 2023-03-01 2023-05-04 \
  --validation-dates 2025-02-05 2025-04-01 2025-06-03 \
  --samples-per-date 10 --seed 20261130 \
  --out "$DATA_ROOT/reports/execution-liquidity-calibration.json"
```

每份输出绑定 train/validation canonical 清单、每个 TDX 分钟响应摘要、服务器、代码 HEAD 和锁文件；默认把“开盘 5 分钟最多成交 5% 分钟量”的训练 5% 分位映射为日成交量参与上限。它不会校准因果冲击，也不会签发 `market_capacity_certified=true`。`run_annual_continuous_backtests.py` 现在必须显式传 `--target-report-sha256`；该输入防止目标发布报告在执行前被替换，不能再依赖脚本内固定哈希。

当扩充年度窗口遇到主 discovery/capture 报告生成后新增的单一发行人事件时，`scripts/build_annual_tax_review.py` 可接收成对的 `--additional-issuer-notices-json` 与 `--additional-issuer-notices-sha256`。输入必须是 `annual_tax_issuer_supplement` v1；每一项绑定来源 record ID、实施公告日/发行人公告日、税前现金、送股比例、巨潮公告 ID、HTTPS 静态文件 URL、相对 PDF 路径和 SHA-256。它只补原报告之外的单一事件，拒绝对特殊评审的覆盖或重复键，不把新事件回写到历史报告。

- `--membership-root`:已发布的指数成分快照 store(数据集阶段按"当日可见成员"过滤因子,缺它直接报错,不会静默退回原始因子分区)。
- `--market-dataset-root`:Phase 0.5 的 `MarketDatasetPublisher` store。研究窗口的交易日历由此处的 `trading_calendar_snapshot_v1` 家族导出;窗口没有覆盖到的日历快照会 fail-closed。

只提供其中一个会报 `--membership-root and --market-dataset-root must be provided together`。

日历快照的跨源核对口径:`--skip-independent-calendar` 会把 `independent_source` 记为 `not_checked`、`cross_check_result` 记为 `skipped`(而不是伪报 `agreement`);两家供应商会话列表不一致时直接 fail-closed。

### 线性基线与 LightGBM 对照

若要把 LightGBM 验证集候选限制为同一数据集代次的一次诊断预算，先运行：

```bash
.venv/bin/python scripts/run_lightgbm_selection_budget.py \
  --dataset-store "$DATA_ROOT" \
  --dataset-name <dataset-name> --dataset-version <dataset-version> \
  --generation-id <dataset-generation> \
  --selection-store "$DATA_ROOT"
```

默认冻结三个候选；可用 `--candidates-json` 指定一至三个候选。命令在训练前写入 reservation，中断后再次使用同一数据集代次会拒绝；成功和候选训练失败均写入可校验的诊断结果。独立审核者针对 passed 结果生成已签名的 `lightgbm_selection_v1` 决定后，可发布凭证：

```bash
.venv/bin/python scripts/publish_lightgbm_selection_credential.py \
  --selection-store "$DATA_ROOT" \
  --dataset-generation <dataset-generation> \
  --external-decision-json <reviewer-signed-decision.json>
```

发布入口只验证外部签名，不生成或持有审核者密钥。v10 研究请求已在解析、训练前和结果发布前核对所选参数、数据集及实际模型制品；测试密钥的合成整链已通过。真实历史输入的独立批准尚未取得，测试凭证不构成正式模型资格。

已有两份通过的研究结果后，可在相同训练数据、test split、组合模板和已评审 v3 回测成本下生成成对诊断：

```bash
.venv/bin/python scripts/compare_training_models.py \
  --data-root "$DATA_ROOT" \
  --baseline-result-generation <linear-result-generation> \
  --baseline-result-digest <linear-result-manifest-digest> \
  --candidate-result-generation <lightgbm-result-generation> \
  --candidate-result-digest <lightgbm-result-manifest-digest> \
  --start <test-start> --end <test-end> \
  --output-root "$DATA_ROOT/evaluations"
```

程序会通过 owning stores 回读 request、dataset 与回测制品；训练样本字节或 split 不一致、窗口不在 test
split、模型类型不符、回测成本/约束不一致时会拒绝发布。报告中的策略侧是 LightGBM，基准侧是线性模型，
所以超额收益和 IR 表示 LightGBM 减线性基线。短期结果仍只是诊断，`one_year_oos_met` 为 false 时不能作为年度
模型验收；没有经治理的市场状态标签时，也不会推断上涨、下跌或震荡状态。

需要市场状态分解时，先从一份已评审的等权基准结果发布不可变 mapping：

```bash
.venv/bin/python scripts/build_market_regime_map.py \
  --data-root "$DATA_ROOT" \
  --benchmark-weight-root "$BENCHMARK_ROOT" \
  --benchmark-weight-generation <equal-weight-panel-generation> \
  --benchmark-result-generation <equal-weight-result-generation> \
  --output-root "$DATA_ROOT/market-regimes" \
  --sideways-return-threshold 0.002 \
  --minimum-paired-instruments 1000
```

分类读取相邻 session 的全市场 `close × adj_factor` 横截面中位收益；阈值固定后才生成 `up/down/sideways` 标签，并要求每日配对证券数达到下限及三个状态全部出现。随后可给 `compare_training_models.py`、`evaluate_training.py` 和 `publish_annual_benchmark_comparison.py` 成对传入
`--market-regime-root` 与 `--market-regime-generation`。旧 `--regimes-json` 仍供合成调用方使用，报告会明确标记为 caller-supplied。分组会重置回撤起点且把非连续观测重新年化，只用于诊断解释，不能把某一市场状态的片段收益当作可单独执行的策略，也不能替代未观察 OOS。

对一份已评审的 v3/v4 回测可发布独立的 NAV 归因诊断报告：

```bash
.venv/bin/python scripts/publish_nav_attribution.py \
  --backtest-root "$DATA_ROOT" --backtest-generation <result-generation> \
  --report-root "$DATA_ROOT/attribution-reports" --project-root . \
  --factor-exposure-generation-id <industry-panel-generation> \
  --factor-exposure-root "$EXPOSURE_ROOT"
```

发布时按 owning stores 重建证券、费用及 v4 应收归因，并逐日与 NAV 对账。默认行业来自 execution facts；同时提供 exposure generation 与 root 时，改用已评审 industry exposure panel，并在 v3 source binding 中记录两者。两条参数必须成对提供。归档读者再次从已评审源计算时须完全一致。即使使用 exposure panel，报告仍标明 historical PIT/vendor vintage 未验证，不能由诊断发布推断正式质量通过。

## 8. 结果在哪里看

### 数据入库结果

主要看：

```text
$DATA_ROOT/runs/<run_id>.json
```

canonical 数据通常会出现在类似：

```text
$DATA_ROOT/canonical/bars_daily/research-v1/date=<YYYY-MM-DD>/
```

具体文件以 manifest 为准，不要手工修改数据文件。

### Research Chain dry-run 结果

主要看 CLI 输出的：

- `manifest_path`
- `manifest_digest_sha256`
- `request_content_generation_id`
- `run_id`

### Research Chain execute 结果

成功后 CLI 会返回：

```json
{
  "status": "published",
  "result_content_generation_id": "...",
  "manifest_path": "...",
  "final_status": "passed"
}
```

最终 result manifest 通常在：

```text
$DATA_ROOT/research_runs/results/request=<request_generation_id>/run=<run_id>/result=<result_generation_id>/manifest.json
```

研究链会记录每个阶段的 output bindings。你可以顺着 `stage_records` 找到：

- factor partition
- model dataset
- Qlib export/receipt
- model run/artifact
- prediction set
- portfolio definition
- target weights
- backtest config/result

### Target weights 是什么？

Target weights 是“某一天的组合目标权重”，不是买入/卖出命令。

例如：

| decision_date | instrument | weight |
|---|---:|---:|
| 2025-12-01 | 600000.XSHG | 0.25 |
| 2025-12-01 | 000001.XSHE | 0.25 |
| 2025-12-01 | 300750.XSHE | 0.25 |
| 2025-12-01 | 688981.XSHG | 0.25 |

它表示这四只股票各占目标组合 25%。至于今天应该买多少股、卖多少股、是否有现金、是否可卖、是否停牌，需要 Portfolio Execution/Paper Execution 和当前持仓状态共同决定。

## 9. 常见错误与处理

### `uv: command not found`

说明 uv 没装，或不在 `PATH`。先安装 uv，再重新打开终端。

### Python 版本不对

确认：

```bash
.venv/bin/python --version
```

必须至少是 3.11。

### 数据入库失败

常见原因：

- 非交易日。
- 外部数据源不可达。
- 数据源限流。
- Tushare 需要 token 但没有配置。
- 当前白名单股票当天没有数据。

可以先换一个最近的真实交易日，或先跳过数据入库，继续 dry-run。

### dry-run 返回 exit code 3

通常是请求契约校验失败。确认你使用的是：

```bash
evidence/research-chain/phase-0/fixtures/research_run_request-valid.json
```

不要使用 v3 fixture，也不要手工修改其中的 generation/checksum 字段。

### execute 提示缺少 quality decisions 或 scores

这是正常 fail-closed 行为。execute 模式必须有外部质量审批和分数输入，不能跳过。

### 想看某个 schema 的字段定义

契约文件在：

```text
config/schemas/contracts/
```

例如：

```text
config/schemas/contracts/target_weights.v1.json
config/schemas/contracts/backtest_result.v1.json
config/schemas/contracts/research_run_result.v1.json
```

## 10. 常用术语

| 术语 | 通俗解释 |
|---|---|
| Canonical | 统一后的内部标准数据格式。数据源可以换，但下游只依赖 canonical。 |
| PIT / Point-in-time | 只使用当时真实可知的数据，避免把未来信息偷偷用进训练或回测。 |
| Universe Snapshot | 某个研究范围内可用股票的快照。当前是固定白名单，还不是历史指数成分。 |
| Factor | 从原始行情中计算出的特征，例如量比、动量、波动率等。 |
| Manifest | 描述数据/模型产物的 JSON 文件，记录 schema、checksum、generation、lineage 等信息。 |
| Generation ID | 一份内容的稳定身份哈希，用来判断产物是否可复现、是否被篡改。 |
| Quality Decision | 对某类产物或动作的外部审批/质量判断，发布路径会校验它。 |
| Target Weights | 某日希望达到的组合权重，不等于下单指令。 |
| Backtest | 用历史数据模拟策略表现。结果受数据、成交假设和成本假设影响。 |
| Paper Execution | 确定性模拟撮合，用于研究执行规则，不连接真实券商。 |
| Risk Control Plane | 横切风控与治理层，负责 policy、event、decision、exception 和状态记录。 |
| Research Chain | 把数据、因子、数据集、训练、预测、组合、回测串起来的顶层编排器。 |

## 11. 新手推荐路线

1. 安装依赖并跑通 `pytest`。
2. 用 `uq-ingest daily` 尝试采集一个交易日。
3. 用仓库 fixture 跑一次 `uq-research-run --mode dry-run`。
4. 打开生成的 manifest，看懂 `run_id`、`generation_id`、`manifest_path`。
5. 阅读 `docs/layer-architecture.md`，确认你想用的层。
6. 等 Signal / Inference Layer 完成后，再进入“模型 artifact -> 每日分数 -> 目标持仓”的日常使用路径。
