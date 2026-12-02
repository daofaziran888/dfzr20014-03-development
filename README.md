# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 发车核验 / 出场核验单（箱号级装货）

装货核查在批次级 `cargo_audit` 之外，新增箱号粒度的发车核验入口（`app/departure_feature.py` + `app/services/departure_verify.py`，独立 SQLite `runtime/departure.sqlite3`，可用 `DEPARTURE_DB` 覆盖）。核心规则：

- `GET /api/departure/verification`（别名 `/api/departure/exit-orders`）返回**发车核验视图**：出场核验单按车（车次）呈现本次实际可装的箱号、待复验余量，并按批次列出可派车箱件与复验结论；同时给出全局尚未占用的余货。
- `POST /api/departure/inspections`（别名 `/rechecks`）登记每只箱件的初检/复验结论；记录 append-only，重包与复验都沿用原箱号；复验不通过必须带原因。
- `GET /api/departure/boxes/{box_no}/reason` 凭原箱号查询破箱/复验失败原因。
- `POST /api/departure/loading-confirmations` 提交装货确认：`confirm_ref` 是幂等键，司机断线重投相同编号与名单返回原确认、原车次占用量不变；并发提交由 `BEGIN IMMEDIATE` 与 `occupancies.box_no UNIQUE` 保证箱号不会被两辆车重复占用，冲突整体回滚（HTTP 409，`code=BOX_OCCUPIED`）。每只准予装车的箱件都关联一次包装通过结果（`pass_inspection_id`）。
- `POST /api/departure/dispatch` 调度接口依据出场核验单下发车辆，登记本次实装箱件的电子运单，并在响应中返回下一辆车的尚未占用余货；`POST /api/departure/waybills` 单独登记运单，`POST /api/departure/waybills/supplement` 补录运单。运单冻结“运走时箱号名单 + 实际核查结果”快照，之后任何复验通过/失败都不改写该批历史。
- `POST /api/departure/bootstrap` 播种任务场景：原车 `沪D88001`（车次 `TRIP-20261202-YC01`）两批核查——`BX-0001`~`BX-0036` 共 36 箱包装合格，`BX-0037`~`BX-0040` 共 4 箱装卸工重包后待复验（含原始破箱原因）；另有 `BX-0041`~`BX-0060` 共 20 箱余货供第二辆车 `苏E66002` 申请。

一键核对完整演练（36 箱并发确认与重投幂等 → 四箱复验送入原车窗口 → 第二辆车申领余货 → 两车箱号与各自运单核对 → 快照不可变）：

```sh
cd backend && .venv/bin/python departure_check.py
```

HTTP 演练顺序：

```sh
curl -X POST http://127.0.0.1:8000/api/departure/bootstrap
curl http://127.0.0.1:8000/api/departure/verification
curl http://127.0.0.1:8000/api/departure/boxes/BX-0037/reason
# 原车确认 36 箱（confirm_ref 相同的重复/并发投递只生效一次）
curl -X POST http://127.0.0.1:8000/api/departure/loading-confirmations -H 'Content-Type: application/json' -d '{
  "confirm_ref":"CFM-T1-36","trip_no":"TRIP-20261202-YC01",
  "box_numbers":["BX-0001","BX-0002"]}'
# 四箱复验通过并追加进原车窗口
for b in BX-0037 BX-0038 BX-0039 BX-0040; do
  curl -X POST http://127.0.0.1:8000/api/departure/inspections -H 'Content-Type: application/json' \
    -d "{\"box_no\":\"$b\",\"conclusion\":\"通过\",\"kind\":\"复验\",\"packaging\":\"重包完好\"}"
done
curl -X POST http://127.0.0.1:8000/api/departure/loading-confirmations -H 'Content-Type: application/json' -d '{
  "confirm_ref":"CFM-T1-RECHECK4","trip_no":"TRIP-20261202-YC01",
  "box_numbers":["BX-0037","BX-0038","BX-0039","BX-0040"]}'
# 调度下发原车并生成运单，响应里带回 20 箱余货
curl -X POST http://127.0.0.1:8000/api/departure/dispatch -H 'Content-Type: application/json' \
  -d '{"trip_no":"TRIP-20261202-YC01","waybill_no":"WB-T1"}'
# 第二辆车申请剩余 20 箱并生成自己的运单
curl -X POST http://127.0.0.1:8000/api/departure/loading-confirmations -H 'Content-Type: application/json' -d '{
  "confirm_ref":"CFM-T2-20","vehicle_no":"苏E66002","box_numbers":[...BX-0041..BX-0060...]}'
curl -X POST http://127.0.0.1:8000/api/departure/dispatch -H 'Content-Type: application/json' \
  -d '{"vehicle_no":"苏E66002","waybill_no":"WB-T2"}'
curl http://127.0.0.1:8000/api/departure/waybills
```

请求字段同时接受英文键与中文别名（如 `箱号`、`确认编号`、`车辆编号`、`复验结论`）；领域冲突返回 HTTP 409，`detail.code` 取值包括 `BOX_OCCUPIED`、`CONFIRM_REF_CONFLICT`、`BOX_NOT_LOADABLE`、`TRIP_DEPARTED`、`WAYBILL_EXISTS` 等。新增测试见 `backend/tests/test_departure.py`（`make test` 一并执行）。
