# 农技示范田试种包重排运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m seedpacket init-db --force
PYTHONPATH=src python3 -m seedpacket status
PYTHONPATH=src python3 -m seedpacket rerank-varieties --query "耐旱春玉米包 示范田" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m seedpacket demo-dirty
```

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18247/healthz
curl -s http://127.0.0.1:18247/routes
docker compose restart
curl -s http://127.0.0.1:18247/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 发布前留样回放闸门

```bash
# 暂存批次后用留样回放出具判定证据（不签发正式回执）
PYTHONPATH=src python3 -m seedpacket replay --batch-id <batch_id> --at "2026-12-02T11:00:00Z"

# 复用已签发证据发布；成功响应含 release_decision，被拦截时返回 409 SED_REPLAY_BLOCKED
PYTHONPATH=src python3 -m seedpacket publish --batch-id <batch_id> --expected-gen <gen> --evidence-id <SRE-...>

# 换一组留样
PYTHONPATH=src python3 -m seedpacket publish --batch-id <batch_id> --expected-gen <gen> --holdout my_holdout.json
```

- **409 SED_REPLAY_BLOCKED**：留样回放判定不通过（召回/结果塌陷或科属退化到单一科属），先修名录批次再重新暂存回放。
- **409 SED_REPLAY_EVIDENCE_STALE**：回放后检疫/词典/目录/遥测有更新，旧结论失效；重新执行 `replay` 后再 `publish`。
- **409 SED_REPLAY_EVIDENCE_MISSING**：`evidence_id` 不存在或不属于该批次。

## 5. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/varieties` 获取新回执。
- **SQLite 路径覆盖**：通过环境变量 `SEEDPACKET_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。
