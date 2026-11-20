# 文印室双面打印队列

按页录入文档，操作两台模拟打印机逐面出纸；卡纸后原机确认停稳，再把续单派给另一台打印机，从首张未完整出纸处重印两面。奇数页文档末张背面留白。装订时发现成品破损可作废该张，装订清单标出缺张，在空闲机上按原页码逐面补印，出齐所需印面后才填回清单。所有出纸与作废记录写入 SQLite，网页可核对装订页序，重启容器后进度不丢。

## 启动

```bash
docker compose up --build
```

浏览器打开 <http://localhost:8000/>。

停止：`docker compose down`；数据在命名卷 `printroom-data` 中，`docker compose down -v` 会连同数据一起删除。

## 操作流程

1. **录入文档**：填标题新建 → 按顺序逐页添加内容（可留空表示空白页）→ “提交入队”。
   入队后页面锁定；同一文档重复提交只产生一个作业。
2. **开始打印**：在空闲打印机上选择排队作业 → 开始。
3. **逐面出纸**：每张纸先“出正面”，再“出背面”。双面都出完（或奇数页末张的正面出完）才算**完整出纸**，自动进入下一张。
4. **卡纸**：点“报告卡纸”。当前半张立即作废；原机停在“卡纸待停稳”，此时**不能**派续单，也不能继续出纸。
5. **确认停稳**：原机点“确认原机停稳”。停稳前已完整出纸的纸张全部保留，只有作废的半张需要重印。
6. **换机**：对已停稳的作业点“换机派续单”，系统派给另一台打印机，从首张未完整出纸的那张开始**重印两面**。重复点击不会重复派单。
7. **核对**：页面底部“出纸记录”按次列出每张纸的正/背面页码与状态；作业卡片里的“装订核对”只列完整出纸的纸张并按张号排序，按此顺序叠放即为原页序。
8. **装订作废与补印**（仅对已完工作业）：
   1. 在作业卡片选择张号点“作废这张成品”。原纸记录保留为“装订作废”，装订清单立即把该张标为**缺张**，原作业保持“已完成”。
   2. 对缺张选择一台空闲打印机点“在空闲机上补印这张”。补印单按原页码（正面 `2s-1`、背面 `2s`，末张背面仍留白）逐面出纸。
   3. 所需印面全部出齐后，补印纸才填回装订清单，缺张消失；出齐前清单一直保留缺张标记。
   4. 补印卡纸与普通卡纸同一套流程：报告卡纸 → 确认机台停稳（机台随即释放）→ “再派补印”，从该张起重印两面。
   - 同一缺张同时只允许一份在途补印；补印段与普通打印段共用机台独占约束，两类作业不能同时占用同一台机。
   - 原纸（`voided`）、卡纸失败尝试（`scrapped`）、补印成品（`complete`）三类记录都保留在“出纸记录”里。

页序规则：第 s 张纸正面印第 `2s-1` 页，背面印第 `2s` 页；`2s` 超过总页数时背面留白。

## 本地运行（不装 Docker）

只依赖 Python 3.11+ 标准库：

```bash
python3 -m printroom          # 默认 0.0.0.0:8000，数据库 data/printroom.db
```

环境变量：`PRINTROOM_HOST`、`PRINTROOM_PORT`、`PRINTROOM_DB`。

## 测试与自检

```bash
python3 -m unittest tests.test_printroom -v   # 34 个端到端用例
python3 scripts/check_ui.py                   # 静态页面与脚本引用一致性
python3 scripts/demo.py                       # 跑通“半张卡纸”“停稳前出纸”“作废补印”三条验收路径
```

测试使用临时 SQLite 数据库和随机端口，不会污染 `data/`。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 文档、作业、打印机、出纸记录全量快照 |
| GET | `/api/jobs/{id}` | 单个作业（含 `collation` 装订视图） |
| GET | `/api/documents/{id}` | 文档及页面 |
| POST | `/api/documents` | 新建文档 `{title}` |
| POST | `/api/documents/{id}/pages` | 追加一页 `{content}` |
| POST | `/api/documents/{id}/pages/last` | 删除末页 |
| POST | `/api/documents/{id}/finalize` | 提交入队（幂等） |
| POST | `/api/jobs/{id}/start` | 开始打印 `{printer_id}` |
| POST | `/api/jobs/{id}/print` | 出一面 `{side: front\|back, sheet_no?}` |
| POST | `/api/jobs/{id}/jam` | 报告卡纸（幂等） |
| POST | `/api/jobs/{id}/stop` | 原机确认停稳（幂等） |
| POST | `/api/jobs/{id}/switch` | 换机派续单 `{printer_id?}`（每个停稳段最多一份） |
| POST `/api/jobs/{id}/voids` | 装订作废成品张 `{sheet_no, reason?}`，清单标出缺张 |
| POST `/api/jobs/{id}/reprints` | 为缺张派补印 `{sheet_no, printer_id?}`（同一缺张一份在途） |
| GET `/api/reprints/{id}` | 单个补印单（含打印段与尝试记录） |
| POST `/api/reprints/{id}/print` | 补印出一面 `{side: front 或 back, sheet_no?}` |
| POST `/api/reprints/{id}/jam` | 补印报告卡纸（幂等） |
| POST `/api/reprints/{id}/stop` | 补印机台确认停稳并释放（幂等） |
| POST `/api/reprints/{id}/redispatch` | 停稳后再次派补印 `{printer_id?}`（重复请求不重复派） |

注：`/api/state` 与作业快照同时返回 `voids`、`reprints`、`missing_sheets` 等补印数据。

错误返回 `{error, code}`，常见 `code`：`printer_busy`、`not_stopped`、`sheet_mismatch`、`empty_document`、`void_open`、`reprint_in_flight`、`no_void`、`invalid_sheet`。

## 数据一致性

- 写操作走 `BEGIN IMMEDIATE` 事务，`print_segments` 上有“每台打印机最多一个活动/卡纸段”的部分唯一索引；补印段与普通段在同一张表，因此补印与普通作业不能同时占用同一台机。
- `sheet_attempts(job_id, sheet_no) WHERE status='complete'` 唯一，保证同一张纸不会被计为两次完整出纸。
- `print_segments.continued_from` 唯一，保证一个停稳段最多派生一份续单；并发重复请求返回同一份。
- `sheet_voids(job_id, sheet_no) WHERE status='open'` 唯一，一张纸同时只有一个未补齐缺张。
- `reprint_orders(job_id, sheet_no) WHERE status!='completed'` 部分唯一索引，保证同一缺张只有一份在途补印，并发重复派单只有一份成功。
- 作废只把原纸记录改成 `voided` 而不删除；卡纸半张保留 `scrapped`，补印成品与历次尝试都能在出纸记录中追溯。
- 进度全部落在 SQLite（`data/` 命名卷），服务重启后补印单与缺张状态从数据库恢复，可继续出纸或再派。
- 旧版 v1 数据库启动时自动迁移到 v2（重建 `print_segments`、`sheet_attempts` 并补全两张新表），历史出纸数据保留。
