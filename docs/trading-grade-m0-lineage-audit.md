# 年度 OOS 诊断结果血缘与复用边界（M0）

> 2026-11-07，代码审查基线 `9f6397a74005965726b7d9b88d085f1efaeae21f` 的未提交工作树。以下检查读取本机 gitignored 制品；这些制品不随仓库发布。本文记录已观察结果和工程复用判定，不作独立质量批准。

## 已冻结的范围

计划 `12b84e7fb0856333ac6272d4bff2e38f4baaa74c501d0c40086ea916c53f5f8d` 位于 `data/trading-grade-history/derived/walk-forward-plan-20240102-20261030/`。`WalkForwardStore.read_plan` 和 `read_attempt` 验证了计划及下列两个 passed attempt 的身份、校验和、折次与日期：

| 模型 | attempt | attempt checksum | 两折 OOS | 资本语义 |
| --- | --- | --- | --- | --- |
| LightGBM | `0a80f9cb-e0ec-4bbc-84ac-3d41e8e680c1` | `7fd7e36c1f8e8acc36dfe64498b647965a95e2f9ee4a209ca0d1422c65a38b3f` | 2025-08-07–2026-02-26；2026-02-27–2026-09-07 | 各折独立重置 |
| 线性 | `e42373ba-3352-4c85-93e7-871e5a00fb84` | `b843f36673506b8503f0b37574b16a433e09e269f3d58e7c54d7aa540edeb26a` | 同上 | 同上 |

每折 132 个 OOS 决策日，共 264 个交易日、397 个日历日。计划为扩展训练窗，每折训练 252、验证 60、测试 132 个 session，另有 60 日预热、5 日标签 horizon、5 日 purge、2 日 embargo。两折训练/验证/测试日期依次为：

| 折 | 训练 | 验证 | 测试 |
| --- | --- | --- | --- |
| 0000 | 2024-04-03–2025-04-18 | 2025-04-30–2025-07-28 | 2025-08-07–2026-02-26 |
| 0001 | 2024-04-03–2025-11-04 | 2025-11-14–2026-02-09 | 2026-02-27–2026-09-07 |

本机研究根为 `data/trading-grade-history/test-key-smoke/annual-oos-diagnostic/`。四个折记录经 `FileResearchRunStore.read_request/read_result` 读回；每个结果的 10 个阶段均记录 passed，包含数据集、模型、预测、目标权重、回测、paper 与结果对账阶段。同折两模型使用相同的 dataset generation、157 个 Alpha158/2.0.0 特征、`return_5d` 标签和同一 v3 回测配置：折 0000 为 dataset `2b98c1755923febb1556312540b3b5f626eaf9b216e4c0acfe4d014c02250f2c` / config `38ac5704bd2bff766615f3cc40bc4e473690de28975d757e3097749683aa41ad`；折 0001 为 dataset `8a2ab825f8edf82cfba3db8d3b7e2d34279a20d64998c46d9ac8558534eeb78e` / config `91afdbcc75888d336b35ddd9d65713c8a1a618ccf10b8d375a535df2d1f15d74`。四个请求的 `environment.code_fingerprint` 同为 `7342e2f0b22a6460a328e135cc2358f812b00adf2ed0672ddc59d14753c3026e`，锁摘要同为 `399c2e87998584929a480e59af486f93fde33bb13fc58738b1cb089c74bc07f5`；四份模型运行清单另有非零的模型代码指纹。请求模板中的零指纹占位不能误读为这些已发布运行清单的最终指纹。

`BacktestConfigStore.read_manifest` 读回了上述两份配置。同折两模型共享初始资本 100 万元、单票 10% 上限、现金保留 5% 和同一费用模型（佣金 2.5 bps、卖出印花税 5 bps、滑点 1 bps、平方根冲击系数 15 bps、上限 25 bps）。这证明配置身份相同；不证明费用参数经市场校准。LightGBM 请求使用固定的 40 棵树、15 个叶子、学习率 0.05、最小叶样本 100；线性请求使用 `alpha=0.5`。两者请求写有“最大验证 IC”选择规则，但当前证据没有完整候选预算与签名选择凭证。

最后调用 `walk_forward_continuous._fold_targets(plan, attempt)` 对两个 attempt 分别做完整 owning-store 读回。每个模型都验证了 264 个不同决策日的目标权重、264 个来源绑定、两份 v3 折回测及其配置；读回还检查源研究结果、外部评审、权重摘要和日期覆盖。该调用会重新读取大规模执行事实，因而比上述元数据检查耗时明显更长。它证明本机旧目标权重仍可完整读取，不证明其源数据符合正式 PIT 要求。

## 复用判定与尚未闭合的证据

- 这 264 个 OOS 日已经被观察并比较，不能作为新模型的独立确认集。旧分数和权重只可在**保留其原有信号定义**的隔离工程诊断中复用，例如检查连续账户和新旧会计口径的差别；不能把此举解释为重新训练后的正式策略结果。若更正历史 ST、行业、标的资格、公司行为或因子时点导致信号输入改变，须重新生成分数及权重。
- 执行事实仍为诊断输入：两份表中的 `is_st` 均为 false、行业均为空，`prev_close=1.0` 各有 38 行；这些数值与来源限制见[进度文档](trading-grade-progress.md#4-连续比较前的实际阻断)。这些字段不能作为已证实的历史事实。v3 第一折目标与全窗口公司行为集合相交（线性 106 决策日/71 标的、LightGBM 115 决策日/101 标的）；按现有 v3 守卫不能直接完成真实连续回放。配股源覆盖与全窗口排除的 PIT 局限仍待核验。
- CSI-All 成分为月度近似，标签为五日 close-to-close 收益；后者不等同可在 T+1 开盘完整实现的收益。年度覆盖已满足计划中的数量门槛，但历史 PIT 完整性及市场状态证据在计划 qualification 中仍为 false。测试密钥和隔离数据不构成独立质量签名。
- 早期 11 日基线在 [`baseline-v1.json`](../evidence/trading-grade/baseline-v1.json) 中冻结为 `frozen_with_reproducibility_gaps`：请求环境及结果 runner 的代码/锁指纹为零，原 `stock_basic` 上市日期映射未归档，`all_upstream_payloads_reverified=false`、`retrained=false`。重新实时抓取映射不能补证原运行；它也不能凭后来四个非零指纹的年度折自动升级为可复现基线。
- 本轮 `read_request/read_result/read_plan/read_attempt` 和 `_fold_targets` 核对了制品身份、阶段记录、折次、逐日目标及其回测输入，但不能代替所有源分区与真实时点证明。M1 的来源与时点质量、M2 的 v4 连续账户、M3 的真实连续运行、M5 的选择治理和 M6 的独立确认仍未完成。

本轮只读检查没有修改这些本地制品。上述相对路径与代次可供维护者在同一数据根使用各 owning store 重验；数据根缺失时应将状态记为无法复核，而非视为通过。
