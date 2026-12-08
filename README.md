> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 溢流染缸织物染色推荐特征版本兼容与浴比探头兜底引擎 (`dye_vat_feats`)

面向印染车间生产调度与在线推荐系统的纯 Python 3.11 标准库特征引擎，围绕溢流染缸（Jet Dyeing Vat）织物染色特征流构建：

- **时间点防穿越组装（`dyevat_stream_guard`）**：严格按请求时刻 `as_of_ts` 截断遥测与跨批次化验记录，阻断未来成品色牢度化验标签回流污染历史特征帧。
- **跨代浴比契约桥接（`liquor_schema_bridge`）**：将 `v1`、`v2`、`v3` 三代浴比、喷嘴压差与加盐曲线统一归一化为规范特征并执行分箱，内建 DAG 环检测与 `config_hash` 驱动的缓存失效。
- **在线稳健标准化（`shade_welford_stat`）**：单趟 Welford 算法与并行合并维护色差 $\Delta E$、染液 pH 与缸温均值方差，在大偏置与零方差退化流下保持数值稳定。
- **色差探头三级兜底（`colorprobe_outage_mux`）**：在线分光测色探头离线、超期或读数越界时，依次降级为实时探头、同缸滑动时间窗、织物克重（GSM）历史基线。
- **批不变性打包与 OOD 拒识（`jetdye_batch_packer`）**：对变长染色步长序列进行掩码隔离打包，确保单条推理与混长批处理得分严格一致，并结合温度缩放与自由能门限识别分布外异常缸次。
- **SQLite WAL 契约台账（`textile_contract_vault`）**：通过 `BEGIN IMMEDIATE` 事务与 `expected_version` 乐观锁执行契约升级与回滚，向桥接器、探头多路器与审计链广播 `config_hash` 失效事件。
- **哈希链特征溯源（`dyevat_feat_audit`）**：基于 SHA-256 链式摘要持久化每次特征帧生成记录，支持全链篡改检测与原子 JSON 快照导出。
- **离线防漏与漂移探针（`shade_leak_probe`）**：按机台与克重分桶统计 PR-AUC、ROC-AUC、ECE 与 PSI 漂移，隔离空桶与全负样本桶。

## 快速运行

```bash
# 运行单元测试（Python 3.11+ 纯标准库）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准演示与退化故障演练 CLI
PYTHONPATH=src python3 -m dye_vat_feats.cli demo
PYTHONPATH=src python3 -m dye_vat_feats.cli degraded

# 启动 HTTP JSON API 服务（默认端口 8000）
PYTHONPATH=src python3 -m dye_vat_feats.server --host 127.0.0.1 --port 8000
```

## Docker Compose 部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:22118/healthz
```

## 主要 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态与 SQLite WAL 存储模式 |
| `GET` | `/routes` | 全部接口清单 |
| `GET` | `/api/vat-contracts/active` | 当前生效浴比特征契约 |
| `POST` | `/api/vat-contracts/upgrade` | 乐观锁契约升级并触发缓存失效广播 |
| `POST` | `/api/vat-contracts/rollback` | 乐观锁契约回滚并刷新指纹 |
| `POST` | `/api/dyeframe/assemble` | 执行单批或多批染色特征帧组装与打包打分 |
| `POST` | `/api/colorprobe/outage-resolve` | 单独运行分光测色探头三级兜底解析 |
| `POST` | `/api/shade-probe/evaluate` | 运行离线分桶防穿越与漂移探针 |
| `GET` | `/api/provenance/verify` | 校验特征溯源 SHA-256 哈希链 |
| `POST` | `/api/provenance/snapshot` | 原子导出审计链 JSON 快照 |
