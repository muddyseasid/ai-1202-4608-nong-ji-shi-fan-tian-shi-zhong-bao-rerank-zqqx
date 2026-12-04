# 农技示范田试种包重排接口与数据契约规范

## 1. 服务定位

- **包名**：`seedpacket`
- **使用角色**：县域农技推广站站长
- **主业务对象**：春播试种农作物品种申领单
- **主业务结果**：兼顾抗逆品类覆盖与播期窗口的试种品种推荐单
- **核心指标字段**：`germination_rate`（标准单位 `ratio`，兼容辅助单位 `pct`，换算倍率 `0.01`）
- **业务分区字段**：`crop_family`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `sed_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (sed_domain_slot)` |
| `sed_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (sed_rule_id)` |
| `sed_active_varieties` | 在线主目录记录 | `PRIMARY KEY (seed_id)` |
| `sed_staged_varieties` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (sed_batch_id, seed_id)` |
| `sed_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (sed_generation)` |
| `sed_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (seed_id, sed_win_start)` |
| `sed_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(seed_id, sed_sampled_at)` |
| `sed_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (sed_receipt_id)` |
| `sed_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (sed_state_key)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/varieties` → `200 OK`：执行主查询，返回 `recommended_varieties`、词典解析、可见性决策、召回轨迹、遥测摘要及绑定世代的 `receipt`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `GET /api/v1/catalog/replay/<batch_id>` → `200 OK` / `400 Bad Request`：用同一组留样查询并行回放现行名录与待上线名录，输出发布判定证据（仅回放，不签发正式试种回执）。
- `GET /api/v1/replay/<evidence_id>` → `200 OK` / `404 Not Found`：回读某次留样回放判定证据。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：先过留样回放闸门，再校验 `expected_generation` 乐观锁后签发新世代；成功响应附 `release_decision` 判定理由，回放不通过返回 `409` 且不推进目录世代。请求体可带 `evidence_id` 复用已签发证据，或带 `holdout` 覆盖默认留样集。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧回执拦截）。

## 4. CLI 子命令约定

- `python3 -m seedpacket init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m seedpacket status`：打印当前数据库状态与四维世代。
- `python3 -m seedpacket rerank-varieties --query "..." [--at ...] [--zone ...]`：执行单次查询并输出结构化 JSON。
- `python3 -m seedpacket demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m seedpacket stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。
- `python3 -m seedpacket replay --batch-id ... [--holdout ...]`：发布前用留样回放暂存批次并输出判定证据；`publish` 默认先跑回放闸门，也可用 `--evidence-id` 复用已签发证据。

## 5. 发布前留样回放闸门

- **同组留样双名录回放**：默认留样集见 `sample_data/release_holdout.json`，同一查询在现行名录（`sed_active_varieties`）与待上线名录（现行目录叠加暂存批次的内存视图）上各跑一遍完整召回+重排，不改动在线目录。
- **拦截规则**（`release_gate/replay.py`）：
  - `SED_REPLAY_RECALL_COLLAPSE`（blocking）：现行能召回、待上线召回为空。
  - `SED_REPLAY_RESULT_COLLAPSE`（blocking）：原本有匹配品种的查询在待上线名录变成空单。
  - `SED_REPLAY_FAMILY_COLLAPSE`（blocking）：多科属结果退化到只剩一个科属，轮作选择不足。
  - `SED_REPLAY_FAMILY_DIVERSITY_DROP` / `SED_REPLAY_RESULT_COUNT_DROP`（warning）：品类或条数收窄但未塌陷。
  - `SED_REPLAY_EMPTY_QUERY_RECOVERED`（info）：空查询在待上线名录取回暖，不拦截。
- **证据绑定世代与内容**：证据记录四维世代、批次摘要与留样摘要；检疫/词典/目录/遥测任一更新后旧结论失效，`publish` 返回 `409 SED_REPLAY_EVIDENCE_STALE`，需重新回放。
- **不签发正式回执**：回放证据 `authority=replay_only`、`formal_receipt_issued=false`、`receipt_id=null`，不写入 `sed_issued_receipts`。
- **判定理由**：发布成功时 `release_decision` 给出 verdict、evidence_id、query_count、blocking/warning/info 理由列表；被拦截时 `409` 体返回完整 `replay` 证据。
