# 溢流染缸特征引擎数据契约与算法规范 (`SPEC`)

## 1. 核心数据结构与输入输出契约

### 1.1 染缸遥测帧与化验单 (`dyevat_stream_guard`)
- `DyeTelemetryTick`:
  - `lot_id` (`str`), `vat_id` (`str`), `fabric_sku` (`str`), `fabric_gsm` (`float`, g/m²)
  - `event_ts` / `ingest_ts` (`ISO-8601 UTC` 或 `epoch float`)：统一归算至 UTC 秒级时间戳
  - `bath_temp_c` (`float | None`, 合法区间 `[15.0, 155.0]`), `bath_ph` (`float | None`, 合法区间 `[2.0, 13.5]`), `delta_e` (`float | None`, 合法区间 `[0.0, 35.0]`)
  - `probe_status`: `"LIVE" | "DEGRADED" | "OFFLINE"`
- `ColorfastnessAssay`:
  - `lot_id`, `assay_ts`, `wash_fastness_grade` (`1.0..5.0`), `rub_fastness_grade`, `finished_delta_e`, `pass_flag` (`bool`)
  - **因果过滤规则**：仅允许 `assay.lot_id != target_lot_id` 且 `assay_epoch < as_of_epoch`（当 `strict_assay_lt=True`）进入历史均值统计。

### 1.2 跨代浴比契约映射 (`liquor_schema_bridge`)
所有历史与现行结构统一收敛至 `v3` 规范输出 `CanonicalDyeFeatures`：
- `v1` → `v3`：
  - $\text{liquor\_ratio} = \frac{\text{bath\_volume\_l}}{\text{fabric\_dry\_kg}}$
  - $\text{nozzle\_pressure\_kpa} = \text{pump\_head\_bar} \times 100.0$
  - $\text{final\_conc\_g\_per\_l} = \frac{\text{salt\_dosage\_kg} \times 1000.0}{\text{bath\_volume\_l}}$，按 `salt_curve_knots` 插值为三段曲线并计算梯形积分 `salt_curve_auc`。
- `v2` → `v3`：
  - $\text{liquor\_ratio} = \frac{\text{lr\_ratio\_pct}}{100.0}$，`nozzle_pressure_kpa = jet_dp_kpa`，直接按 `(t_min, g_per_l)` 排序计算 `salt_curve_auc`。
- `v3`：原生规范字段校验后按 `BinningRule`（严格递增边界 `edges` 与 `len(labels) == len(edges) + 1`）完成分箱，并以 `(config_hash, payload_digest)` 键缓存。

## 2. 数值算法与精度容限

### 2.1 Welford 在线均值与方差 (`shade_welford_stat`)
对序列 $x_1, \dots, x_n$ 执行单趟增量更新：
$$\delta = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta}{n}, \quad M_{2,n} = M_{2,n-1} + \delta (x_n - \mu_n)$$
标准化分母采用 $\sigma_{\text{safe}} = \sqrt{\max(0, M_{2,n} / (n - \text{ddof})) + \varepsilon}$，默认 $\varepsilon = 10^{-8}$。
- **精度容限**：在 $10^5 + 10^{-4} \cdot i$ 偏置输入下，相对 `Decimal(prec=50)` 高精度参考方差绝对误差 $< 10^{-10}$；零方差常数输入返回 $z = 0.0$ 且无 `NaN/Inf`。

### 2.2 批不变掩码打包与 Helmholtz 自由能 (`jetdye_batch_packer`)
- 输入张量形状：$[B, T_{\max}, D]$（$D=6$），伴随二值掩码 `attention_mask` $\in \{0, 1\}^{B \times T_{\max}}$。
- 每条样本仅在 `mask == 1` 位置计算平移 Softmax 注意力权重并加权池化，杜绝跨样本批归一化或尾块污染。
- **批不变性容限**：$\max_i |P_{\text{batch}}(x_i) - P_{\text{single}}(x_i)| < 10^{-6}$（实测 $< 10^{-9}$）。
- 温度缩放与 Helmholtz 自由能：
  $$E(x) = -T \cdot \text{LogSumExp}\left(\frac{z(x)}{T}\right), \quad \text{LogSumExp}(u) = m + \log \sum_k e^{u_k - m}$$
  结合特征空间距离 $d(x) = \|h(x)\|_2$ 的 RBF 衰减抑制离群样本过自信，当 $E(x) > \tau_E$ 或 $d(x) > \tau_d$ 时置 `ood_flagged = True`。

### 2.3 离线评价与漂移指标 (`shade_leak_probe`)
- **PR-AUC**：非空全负样本桶明确返回 `0.0` 与状态码 `ALL_NEGATIVE_BUCKET`；空桶返回 `None` 与 `EMPTY_BUCKET`。
- **PSI 漂移**：对直方图比例设置下限 $\varepsilon = 10^{-6}$，避免 $\log(0)$ 或 `0/0`。

### 2.4 掉电续跑、有界检查点与重连首帧跃变抑制 (`vat_resume_guard`)
- **严格缸隔离**：所有续跑状态以 `vat_id` 为键，故障缸的断连/重连与稳定历史不得写入任何邻缸；检查点载入时校验 `vat_id` 键与 `isolated` 标志，跨缸状态直接抛出 `ResumeGuardError`。
- **有界内存**：每缸稳定历史为容量 `max_checkpoint_per_vat` 的环形缓冲；在跟踪缸数达到 `max_tracked_vats` 时淘汰最久空闲缸，并累计 `eviction_count`，保证内存上界不随流长度增长。
- **重连首帧裁定**：以稳健 MAD（下限 `mad_floor`）将重连首帧与最近稳定读数比较，$\sigma_{\max} \ge$ `hard_jump_sigma` 或触发安全包络则 `HOLD_LAST_STABLE`，介于 `soft/hard` 之间则按 `blend_alpha` 执行 `BLEND_RECONNECT`，否则 `ACCEPT_LIVE`；断连帧只登记 outage，绝不进入稳定历史。
- **续跑预算**：`evaluate_budget` 比对累计耗时与单趟基线 `baseline_runtime_sec`，输出 `WITHIN_BUDGET / BUDGET_WARNING / BUDGET_EXCEEDED`，续跑总耗时不得超过原单趟基线。
- **检查点可核对**：`export_checkpoints` 经规范化 JSON 计算 `checkpoint_digest`（SHA-256），序列化统一数值类型，使导出→JSON→载入后摘要字节一致。

### 2.5 节拍兜底与色相保真系统裁定 (`cadence_hue_arbiter`)
- 仅依据单缸输入 `VatArbitrationInput` 决策，不读取任何邻缸运行态；输出节拍分 `cadence_score` 与色相风险分 `hue_risk_score` 及可解释原因码。
- **硬门优先**：`safety_breach`、`ood_flagged` 或 $\Delta E \ge$ `hard_halt_delta_e` 一律 `ISOLATE_AND_HALT_VAT`，禁止以车间均线顶替掩盖安全违例。
- **色相关键等级**：`SILK_HAUTE_COUTURE` 等 `CRITICAL` 等级 `allow_workshop_substitution=false`，退化时返回 `PRESERVE_HUE_WAIT_STABILIZE`，绝不使用会抹平定制色相的车间均线。
- **可替代等级**：仅在当前仍处于退化（最新帧非 TIER1 或低置信/重插补）且节拍分占优时 `HOLD_CADENCE_SUBSTITUTE`；已恢复 LIVE 且色相在容差内则 `PROCEED_NOMINAL`。

### 2.6 可核对染缸特征单
- 每缸帧附加 `feature_sheet`，含规范特征、探头兜底、续跑裁定、Welford 标准化、批打分与仲裁结果的 `sheet_digest`（SHA-256），并锚定审计链 `audit_entry_hash` / `audit_seq_no` 与 `neighbor_vat_ids`，可逐缸离线复核且证明邻缸隔离。

## 3. 退化状态与原因码表

| 原因码 | 触发模块 | 含义与处理策略 |
|---|---|---|
| `FUTURE_TELEMETRY_DROPPED` | `dyevat_stream_guard` | 剔除事件或入库时间晚于 `as_of_ts` 的遥测帧 |
| `FUTURE_ASSAY_LEAKAGE_BLOCKED` | `dyevat_stream_guard` | 屏蔽晚于截止时刻的其他批次成品色牢度化验 |
| `TARGET_LOT_ASSAY_BLOCKED` | `dyevat_stream_guard` | 屏蔽同批次目标成品色牢度化验标签 |
| `ZERO_VARIANCE_CLAMPED` | `shade_welford_stat` | 常数特征方差为零时安全归零并触发 `eps` 保护 |
| `FALLBACK_TIER2_VESSEL_WINDOW` | `colorprobe_outage_mux` | 探头故障或超时时退回同缸指数衰减滑动窗 |
| `FALLBACK_TIER3_GSM_BASELINE` | `colorprobe_outage_mux` | 缸内窗口不可用时退回织物克重（GSM）历史基线 |
| `HELMHOLTZ_OOD_REJECTED` | `jetdye_batch_packer` | 自由能或特征距离超限，标记为分布外异常缸次 |
| `EMPTY_BUCKET_ISOLATED` | `shade_leak_probe` | 评测分桶样本数为零，跳过除零计算并隔离标记 |
| `ALL_NEGATIVE_BUCKET_ISOLATED` | `shade_leak_probe` | 评测分桶全为负样本，返回约定 PR-AUC 与状态码 |
| `SNAPSHOT_PATH_UNWRITABLE_FALLBACK` | `dyevat_feat_audit` | 目标路径不可写时降级写至系统临时目录 |
| `PROBE_OFFLINE_HOLD_LAST_STABLE` | `vat_resume_guard` | 断连帧被拒绝入稳，保持最近稳定读数 |
| `PROBE_RECONNECT_FIRST_FRAME` | `vat_resume_guard` | 断连后首个 LIVE 帧，进入跃变审查 |
| `RECONNECT_JUMP_HELD` / `RECONNECT_JUMP_BLENDED` | `vat_resume_guard` | 重连首帧硬跃变保持 / 中跃变混合抑制，防止误停缸 |
| `SAFETY_ENVELOPE_HOLD` | `vat_resume_guard` | 重连读数突破物理安全包络，强制保持稳定值 |
| `RESUME_RUNTIME_BUDGET_WARNING/EXCEEDED` | `vat_resume_guard` | 续跑耗时接近/突破单趟基线 |
| `BOUNDED_MEMORY_EVICTION` | `vat_resume_guard` | 达跟踪缸上限，淘汰最久空闲缸以维持内存有界 |
| `SAFETY_ENVELOPE_OOD_GATE` | `jetdye_batch_packer` | 物理安全门先验置 OOD，弥补单观测冷启动统计距离不足 |
| `HUE_CRITICAL_SUBSTITUTION_FORBIDDEN` | `cadence_hue_arbiter` | 真丝高定等关键等级禁止车间均线顶替 |
| `CADENCE_DOMINATES_APPLY_WORKSHOP_MEAN` | `cadence_hue_arbiter` | 可替代等级节拍占优，启用均线兜底守住出缸节拍 |
| `HUE_RISK_DOMINATES_CADENCE` | `cadence_hue_arbiter` | 色相风险占优，等待探头回稳以防染花 |
| `HARD_SAFETY_OR_OOD_ISOLATION` | `cadence_hue_arbiter` | 安全/OOD 硬门触发，隔离故障缸不波及邻缸 |
