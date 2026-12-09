# 溢流染缸织物染色推荐特征版本兼容与浴比探头兜底引擎 设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（线上特征版本兼容与传感兜底）
- **工程定位**：面向印染车间溢流染缸推荐特征流，采用纯 Python 3.11 标准库实现时间点防穿越组装、多代浴比契约桥接、分光测色探头三级兜底、Welford 稳健标准化、批不变性序列打包及 SQLite WAL 乐观锁版本传播。
- **目标场景**：印染车间主管与推荐特征调度系统在浴比契约升级/回滚及色差探头断流工况下，产出防未来成品色牢度化验穿越且带有织物克重历史基线兜底的染色特征帧。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `dyevat_stream_guard` | 时间点截断组装与未来化验隔离 | `CLI demo` / `POST /api/dyeframe/assemble` | `src/dye_vat_feats/dyevat_stream_guard/service.py` | `tests/test_dyevat_stream_guard.py` |
| `liquor_schema_bridge` | v1/v2/v3 浴比契约桥接、DAG 环检与指纹缓存 | `POST /api/dyeframe/assemble` | `src/dye_vat_feats/liquor_schema_bridge/service.py` | `tests/test_liquor_schema_bridge.py` |
| `shade_welford_stat` | 色差/pH/缸温单趟 Welford 在线标准化与并行合并 | `POST /api/dyeframe/assemble` | `src/dye_vat_feats/shade_welford_stat/service.py` | `tests/test_shade_welford_stat.py` |
| `colorprobe_outage_mux` | 分光探头离线/超期三级降级与克重基线缓存 | `POST /api/colorprobe/outage-resolve` | `src/dye_vat_feats/colorprobe_outage_mux/service.py` | `tests/test_colorprobe_outage_mux.py` |
| `jetdye_batch_packer` | 掩码隔离打包、温度缩放校准与 Helmholtz OOD 拒识 | `POST /api/dyeframe/assemble` | `src/dye_vat_feats/jetdye_batch_packer/service.py` | `tests/test_jetdye_batch_packer.py` |
| `textile_contract_vault` | SQLite WAL 乐观锁升级回滚与配置指纹失效广播 | `POST /api/vat-contracts/upgrade` / `rollback` | `src/dye_vat_feats/textile_contract_vault/service.py` | `tests/test_textile_contract_vault.py` |
| `dyevat_feat_audit` | SHA-256 哈希链特征溯源、篡改校验与原子快照 | `GET /api/provenance/verify` / `POST /api/provenance/snapshot` | `src/dye_vat_feats/dyevat_feat_audit/service.py` | `tests/test_dyevat_feat_audit.py` |
| `shade_leak_probe` | 离线分桶防漏校验、PSI 漂移与空桶隔离统计 | `CLI probe` / `POST /api/shade-probe/evaluate` | `src/dye_vat_feats/shade_leak_probe/service.py` | `tests/test_shade_leak_probe.py` |
| `vat_resume_guard` | 掉电续跑有界检查点、重连首帧跃变抑制、缸隔离与续跑预算门 | `POST /api/dyeframe/assemble` / `GET /api/resume/checkpoint` | `src/dye_vat_feats/vat_resume_guard/service.py` | `tests/test_vat_resume_guard.py` |
| `cadence_hue_arbiter` | 节拍兜底 vs 色相保真的系统裁定与硬安全门隔离 | `POST /api/cadence-hue/arbitrate` / `POST /api/dyeframe/assemble` | `src/dye_vat_feats/cadence_hue_arbiter/service.py` | `tests/test_cadence_hue_arbiter.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 未来成品色牢度化验提前入库 | 未来标签回流导致特征虚高与线上失真 | 强制按 `as_of_ts` 截断并屏蔽同批次成品化验 | `src/dye_vat_feats/dyevat_stream_guard/service.py` | `tests/test_dyevat_stream_guard.py::TestDyeVatStreamGuard::test_modifying_future_lab_assays_never_changes_historical_frame` |
| 浴比特征公式图存在循环引用 | 特征派生递归爆栈或死循环 | 三色 DFS 拓扑检测并立即抛出带环路径异常 | `src/dye_vat_feats/liquor_schema_bridge/service.py` | `tests/test_liquor_schema_bridge.py::TestLiquorSchemaBridge::test_dag_cycle_detection_rejects_self_and_multi_node_loops` |
| 高偏置缸温与零方差退化流 | 平方差相减出现负方差或常数列除零 | Welford 增量归约且 `eps` 置于 `sqrt(var + eps)` 内 | `src/dye_vat_feats/shade_welford_stat/service.py` | `tests/test_shade_welford_stat.py::TestShadeWelfordStat::test_large_offset_1e5_matches_decimal_reference_without_cancellation` |
| 分光探头断流或读数异常 | 缺失值或越界值污染在线推荐帧 | 实时探头→同缸衰减窗→织物克重历史基线三级降级 | `src/dye_vat_feats/colorprobe_outage_mux/service.py` | `tests/test_colorprobe_outage_mux.py::TestColorProbeOutageMux::test_tier3_gsm_baseline_fallback_when_no_vessel_history` |
| 变长序列拼批补零与 OOD 异常 | 拼批改写单条得分及线性头对离群样本高置信误判 | 掩码严格隔离归约，结合 RBF 距离衰减与自由能门限 | `src/dye_vat_feats/jetdye_batch_packer/service.py` | `tests/test_jetdye_batch_packer.py::TestJetDyeBatchPacker::test_batch_invariance_single_vs_mixed_padded_batch` |
| 并发换版覆盖与缓存陈旧复用 | 旧版本提交覆盖新版本或下游继续读取旧分箱 | `BEGIN IMMEDIATE` 校验 `expected_version` 并广播失效 | `src/dye_vat_feats/textile_contract_vault/service.py` | `tests/test_textile_contract_vault.py::TestTextileContractVault::test_stale_expected_version_upgrade_is_rejected` |
| 离线评测分桶样本空缺或全负 | 空分桶或无正样本查询导致 `0/0` 除零崩溃 | 显式划分 `EMPTY_BUCKET` 与 `ALL_NEGATIVE_BUCKET` 状态码 | `src/dye_vat_feats/shade_leak_probe/service.py` | `tests/test_shade_leak_probe.py::TestShadeLeakProbe::test_empty_bucket_isolated_without_zero_division` |
| 数据库或快照目录不可写 | 容器只读卷或文件阻塞父目录导致服务启动失败 | 捕获 `OSError` 自动降级至内存库或临时目录快照并标记原因 | `src/dye_vat_feats/dyehouse_wal_db.py` | `tests/test_end_to_end.py::TestEndToEndDyeVatFeats::test_unwritable_db_path_blocker_file_falls_back_gracefully` |
| 配电柜跳闸掉电后续跑 | 长流重放超单趟基线、内存随历史无限增长 | 环形缓冲+缸数上限的有界检查点，按单趟基线输出续跑预算门 | `src/dye_vat_feats/vat_resume_guard/service.py` | `tests/test_vat_resume_guard.py::TestVatResumeGuard::test_ring_buffer_and_vat_cap_keep_memory_bounded` |
| 探头重连首帧跃变 | 脏读数直接入模引发误停缸 | 稳健 MAD 三级裁定（接受/混合/保持），断连帧不入稳定历史 | `src/dye_vat_feats/vat_resume_guard/service.py` | `tests/test_vat_resume_guard.py::TestVatResumeGuard::test_reconnect_first_frame_hard_jump_is_held_not_tripping_stop` |
| 故障缸统计串扰邻缸 | 全局累加器使故障缸污染邻缸标准化 | Welford 按 `vat_id` 独立累加器，检查点校验跨缸状态拒绝载入 | `src/dye_vat_feats/shade_welford_stat/service.py` | `tests/test_welford_vat_isolation.py` |
| 车间均线顶替抹平真丝色相 | 节拍兜底与高定色相冲突 | 仲裁器按等级硬策略：CRITICAL 禁顶替转等待，可替代等级才均线兜底 | `src/dye_vat_feats/cadence_hue_arbiter/service.py` | `tests/test_cadence_hue_arbiter.py::TestCadenceHueArbiter::test_silk_haute_couture_never_uses_workshop_mean_even_under_cadence_pressure` |
| 单观测冷启动极端缸 | 零方差统计距离不足以识别 OOD | 物理安全包络门独立置 OOD，不借用邻缸统计 | `src/dye_vat_feats/jetdye_batch_packer/service.py` | `tests/test_end_to_end.py::TestEndToEndDyeVatFeats::test_degraded_demo_exercises_outages_ood_and_empty_buckets` |

## 4. 核心一致性与工程不变式
- **因果时间单调性**：任意批号在 `as_of_ts` 时刻生成的特征帧，仅依赖 `event_ts <= as_of_ts` 且 `ingest_ts <= as_of_ts` 的遥测流及此前已完成的异批次化验历史；任何未来化验数据修改不改变历史特征值。
- **版本单调与失效传播一致性**：`textile_contract_vault` 每次升级或回滚均在 SQLite WAL 事务内递增版本号、重算 `config_hash` 并同步清空 `liquor_schema_bridge`、`colorprobe_outage_mux` 与 `dyevat_feat_audit` 的指纹缓存。
- **批不变性与可溯源性**：单条推理与混长填充拼批推理概率差严格低于 `1e-6`；每次特征帧生成均写入 SHA-256 哈希链并可随时导出原子快照。
- **缸隔离不变式**：Welford 标准化、探头续跑检查点与仲裁输入均以 `vat_id` 为边界，任一故障缸的越界读数、断连/重连状态或统计累加都不得改变邻缸结果；特征单显式列出 `neighbor_vat_ids` 以便核对。
- **续跑有界不变式**：每缸稳定历史长度与全局跟踪缸数均有硬上限，内存占用不随流长度增长；续跑耗时受单趟基线预算门约束，超门限输出显式状态码而非静默拖期。
- **裁定确定性与色相优先**：节拍/色相裁定为无状态纯函数，同输入恒同输出；色相关键等级在任何节拍压力下都禁用车间均线顶替，安全/OOD 硬门始终优先于节拍兜底。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖外部数据库、消息队列或第三方机器学习框架。
- 已知非目标范围：不包含硬件 PLC 现场串口驱动协议解析及多节点分布式共识复制。
