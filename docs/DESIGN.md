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

## 4. 核心一致性与工程不变式
- **因果时间单调性**：任意批号在 `as_of_ts` 时刻生成的特征帧，仅依赖 `event_ts <= as_of_ts` 且 `ingest_ts <= as_of_ts` 的遥测流及此前已完成的异批次化验历史；任何未来化验数据修改不改变历史特征值。
- **版本单调与失效传播一致性**：`textile_contract_vault` 每次升级或回滚均在 SQLite WAL 事务内递增版本号、重算 `config_hash` 并同步清空 `liquor_schema_bridge`、`colorprobe_outage_mux` 与 `dyevat_feat_audit` 的指纹缓存。
- **批不变性与可溯源性**：单条推理与混长填充拼批推理概率差严格低于 `1e-6`；每次特征帧生成均写入 SHA-256 哈希链并可随时导出原子快照。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖外部数据库、消息队列或第三方机器学习框架。
- 已知非目标范围：不包含硬件 PLC 现场串口驱动协议解析及多节点分布式共识复制。
