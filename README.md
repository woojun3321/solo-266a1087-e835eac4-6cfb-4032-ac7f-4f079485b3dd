# Env 归属演练 + 发布演练 API

同一个 Kubernetes Deployment 的 env 往往被多个工具（Helm、Kustomize、
Argo、CI 脚本……）分别管理。本服务是一个本地演练 API，覆盖两段流程：

1. **归属演练**：每个工具对每个容器提交**完整的 env 字面值声明**，服务记录
   "哪个值由哪些工具共同管理"，并在改变他人管理的值时要求显式接管。
2. **发布演练**：把演练中已生效的 env 通过**发布单**发布到本地
   Kubernetes API 替身。替身可查看/编辑 Deployment，并可模拟写入前中断、
   写入后丢失应答等故障；发布单支持幂等重送。

## 运行

```bash
docker compose up --build
# API: http://localhost:8000  (Swagger: /docs)
```

数据落在 Docker volume `env-data` 里：演练库 `env.db`、替身库
`k8s_stub.db`（两个 SQLite 文件，重启后都保留）。本地不用容器时：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

测试：`pip install pytest httpx && pytest`

## 一、归属演练

| 情况 | 结果 |
| --- | --- |
| 提交的值与现有值相同 | 提交方加入共同管理（`join`），值不变 |
| 省略了原本由自己管理的变量 | 该工具退出管理（`release`） |
| 退出后已无管理方 | 删除该变量（`delete`） |
| 修改**仅自己**管理的值 | 直接更新（`update`） |
| 修改**他方也参与管理**的值，且 `takeovers` 列出该变量 | 接管成功（`takeover`），提交方成为唯一管理方 |
| 修改他方管理的值但未逐项接管 | 冲突，**整次提交不生效**，返回冲突变量及其他方管理方 |

> 值的字面量即使相同，也可以在 `takeovers` 中显式列出以直接成为唯一管理方
> （之后其他工具不能再改它而不先接管）。

`takeovers` 必须逐项列出变量名，并且这些变量必须同时出现在 `env` 中。
只要还存在未接管的冲突，整次提交就完全不写入——不会出现"一部分生效"。

### 接口

所有提交都作用于一个容器：`deployment` 默认 `demo-app`，`container`
默认 `app`；不同容器互不影响。

* `POST /submissions` — 直接提交，原子生效；冲突时 409，数据库不变。
* `POST /previews` — 按当前状态预览，不写入、不锁定；返回 `preview_id`。
* `POST /previews/{id}/confirm` — 按确认**当时**的状态重新计算并应用；
  冲突时 409，预览保持 `pending` 可重试。
* `GET /previews/{id}`、`DELETE /previews/{id}` — 查看 / 取消预览。
* `GET /state?deployment=…&container=…` — 当前值与管理方。
* `GET /health`。

## 二、Kubernetes API 替身（`/k8s`）

一个简化的本地替身，独立存放在自己的 SQLite 文件里，行为尽量贴近真实
API：

* `GET /k8s/deployments` — 列出全部 Deployment。
* `GET /k8s/deployments/{name}` — 查看（不存在返回 404）。
* `PUT /k8s/deployments/{name}` — 新建或整体替换。文档是 K8s 风格：
  `spec.template.spec.containers[].env[]`；每次写入 `resourceVersion` 递增。
  在 `metadata.resourceVersion` 里带上读到的版本即为 compare-and-swap，
  版本不符返回 409 `resource_version_conflict`；不带则无条件覆盖。
* `GET /k8s/faults` / `PUT /k8s/faults` / `DELETE /k8s/faults` — 故障注入：

```json
{"mode": "fail_before_write", "times": 1}
{"mode": "drop_response_after_write", "times": 1}
```

  * `fail_before_write`：写入前中断——什么都不存，调用方看到 500。
  * `drop_response_after_write`：写入后丢失应答——写入**已提交**，
    但调用方只看到 500，无法得知结果。
  * `times` 控制影响接下来几次写入（默认 1 次，触发后自动解除）。

## 三、发布单（`/tickets`）

发布人提交发布单（单号为幂等键）：

```json
{
  "ticket_no": "REL-1001",
  "deployment": "demo-app",
  "container": "app",
  "variables": [
    {"name": "LOG_LEVEL", "live": {"value": "info"}},
    {"name": "NEW_FEATURE", "live": null}
  ]
}
```

`variables` 列出每个**待写变量**及其**审阅时看到的线上定义**（env 条目去掉
`name`，如 `{"value": "info"}` 或 `{"valueFrom": {...}}`）；线上不存在该变量
时 `live` 为 `null`。单子里不带要写入的值——**首次受理时**服务把该容器演练中
已生效的 env 字面值**固定**下来，之后每次（重）试都写这组固定值。

### 结果

* `200`：已生效。返回回执：写入的变量、逐项 `previous_live → written`、
  写入后的 `resource_version`、时间戳。
* `409 live_conflict`：某个待写变量的线上定义与审阅时不符——列出全部冲突
  变量（`reviewed_live` 与 `current_live`），**整单不写**。同期只改了其他
  变量或其他容器不影响发布，它们的线上定义原样保留。
* `409 deployment_blocked`：该 Deployment 有结果未明的单（见下），暂不受理
  新单；`blocking_ticket_no` 指明需要先重送解决的单。
* `409 no_effective_value`：待写变量在演练中没有已生效的值，单不被受理。
* `409 ticket_mismatch`：同一单号提交了不同的内容。
* `404 live_deployment_not_found` / `live_container_not_found`：线上目标不存在。
* `502 result_unknown`：替身未应答（故障注入），写入结果未明。

### 结果未明与重送

写入应答丢失时，该单状态变为 `unknown`，**同一 Deployment 暂不受理新单**
（其他 Deployment 不受影响）。重送原单（单号相同、内容相同）时：

* 线上已是固定值（说明当时的写入其实成功了）→ 直接生效，不再写入；
* 线上仍是审阅时的定义（写入没发生）→ 用首次固定的值重新写入；
* 线上被第三方改动 → 按冲突处理，整单不写，阻塞解除。

**已生效的单**即使遇到服务重启或后续线上改动，重送也只返回**原发布回执**，
线上不再写入。

### 其他接口

* `GET /tickets/{ticket_no}` — 单状态（`pending` / `unknown` / `applied`）、
  首次固定的 `pinned_env`、回执。
* `GET /tickets?deployment=…` — 列出发布单。

## 并发

演练写入使用 SQLite `BEGIN IMMEDIATE` 事务：读取归属快照与写入结果在同一把
写锁内完成。发布侧：单的受理在写事务内串行化；对替身的写入用
`resourceVersion` compare-and-swap，撞版本时重读重检重试。测试覆盖并发相同值
合并、并发改值只有一方成功、两单并发写不同变量互不丢失等情况。

## 结构

```
app/models.py   请求模型与校验（提交、发布单）
app/engine.py   纯归属/合并逻辑，无数据库依赖
app/db.py       演练库表结构与事务（env、预览、发布单）
app/stub.py     Kubernetes API 替身：存储、CAS、故障注入
app/publish.py  发布单受理、固定值、线上比对、回执
app/main.py     FastAPI 路由
tests/          归属演练、发布流程与并发测试
```
