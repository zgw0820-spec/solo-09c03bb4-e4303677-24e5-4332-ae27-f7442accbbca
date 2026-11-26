# 账户排序规则预检 + 压测演练表

账户库准备把 `login_name` 的比较规则从 `utf8mb4_bin` 改为
`utf8mb4_0900_ai_ci`（大小写不敏感、重音不敏感，且为 `NO PAD`）。
本服务用 **FastAPI + MySQL 8** 提供两类能力：

1. **只读冲突预检**：枚举账户表上所有含登录名的普通唯一索引（含复合键、
   字符前缀），在 MySQL 内部按目标排序规则判定冲突，并按索引列出每个冲突组
   的账号整数主键。
2. **压测演练表刷新**：把 `account` 的当前已提交快照整体复制到固定表名
   `account_bench`，供压测脚本始终查询同一张表；刷新过程不锁账户行、不把
   全表读进 API 进程，读方只能看到完整旧版或完整新版。
   详见 [第 8 节](#8-账户查询压测演练表account_bench)。

---

## 1. 快速开始（Docker Compose）

```bash
cd <本仓库目录>
docker compose up --build
```

会启动：

- `mysql`：`mysql:8.0`，库名 `account_audit`，账号 `audit/auditpw`，
  自动执行 `docker/mysql/initdb/` 下的建表与示例数据；宿主机映射 `13306`。
- `api`：FastAPI/Uvicorn，宿主机访问 <http://127.0.0.1:8000>
  （交互式文档 <http://127.0.0.1:8000/docs>）。

健康检查：

```bash
curl -s http://127.0.0.1:8000/healthz
```

### 一条可直接试的预检请求

```bash
curl -sS -X POST http://127.0.0.1:8000/precheck \
  -H 'Content-Type: application/json' \
  --data @examples/precheck_request.json | python3 -m json.tool
```

`examples/precheck_request.json`：

```json
{
  "changes": [
    {"id": 1003, "login_name": "alice"},
    {"id": 1011, "login_name": "mallory"},
    {"id": 1012, "login_name": "MALLORY"}
  ]
}
```

真实返回节选（MySQL 8.0.43 实测）：

```json
{
  "status": "conflicts_found",
  "has_conflicts": true,
  "target_collation": "utf8mb4_0900_ai_ci",
  "total_accounts": 12,
  "submitted_changes": 3,
  "snapshot": {
    "isolation_level": "REPEATABLE-READ",
    "consistent_snapshot": true,
    "same_snapshot_for_all_indexes": true,
    "server_version": "8.0.43"
  },
  "index_names_checked": [
    "uk_login_name",
    "uk_login_prefix4",
    "uk_login_recovery",
    "uk_login_region",
    "uk_tenant_login"
  ],
  "conflicts_by_index": {
    "uk_login_name": [[1001, 1002, 1003], [1005, 1006], [1007, 1008], [1011, 1012]],
    "uk_login_prefix4": [[1001, 1002, 1003], [1005, 1006], [1007, 1008],
                         [1009, 1010], [1011, 1012]],
    "uk_login_recovery": [],
    "uk_login_region": [[1001, 1002], [1005, 1006], [1007, 1008], [1011, 1012]],
    "uk_tenant_login": [[1001, 1002, 1003], [1007, 1008], [1011, 1012]]
  },
  "total_conflict_groups": 16
}
```

`conflicts_by_index` 即“按索引 → 每个冲突组的账号主键数组”。
更详细的每组 `key_values`、是否涉及本次提交、NULL 跳过行数等见完整响应的
`indexes[]`。

### 未知主键：整批退回

```bash
curl -i -X POST http://127.0.0.1:8000/precheck \
  -H 'Content-Type: application/json' \
  --data @examples/precheck_unknown.json
```

```http
HTTP/1.1 404 Not Found
```

```json
{"code": "UNKNOWN_ACCOUNT_IDS", "unknown_ids": [999999], "submitted_count": 2}
```

只要有一个主键在快照中不存在，就返回 `404` 与全部 `unknown_ids`，
**不返回任何索引预检结果**（整批拒绝）。

### “只看整批改完后的最终值”：交换两个登录名不会误报

```bash
curl -s -X POST http://127.0.0.1:8000/precheck \
  -H 'Content-Type: application/json' \
  --data @examples/precheck_swap.json
```

把 `1011 dave → erin`、`1012 erin → dave` 整体交换，最终状态没有冲突，
因此不会出现 `[1011, 1012]` 组。实现上用
`COALESCE(临时表.new_login_name, 快照.login_name)` 直接构造“整批最终态”，
而不是逐行改写，避免了中间态误报。

空请求体 / `{}` / `{"changes": []}` 表示不改任何行，可用于纯存量数据的
迁移风险扫描。

---

## 2. 请求格式

主格式（整数主键 + 拟改登录名）：

```json
{"changes": [{"id": 1001, "login_name": "Alice"}]}
```

为方便值班员/脚本，还兼容：

```json
{"changes": {"1001": "Alice", "1002": "Bob"}}
[{"id": 1001, "login_name": "Alice"}]
{"1001": "Alice"}
{"account_ids": [1001], "login_names": ["Alice"]}
```

- `id` 必须是 JSON 整数（对象键允许数字字符串）；`true/false`、小数、
  非数字字符串一律 `422`。
- 同一批中 `id` 重复 → `422`。
- 登录名超过 `information_schema.COLUMNS.CHARACTER_MAXIMUM_LENGTH` → `422`。
- 请求体不是合法 JSON → `400`。

路径别名：`POST /precheck`、`POST /api/precheck`、
`POST /api/v1/collation-precheck`、`POST /accounts/collation-precheck`。
另有 `GET /indexes`（索引枚举结果）、`GET /healthz`（`/health`）。

---

## 3. 需求与实现要点对照

| 要求 | 实现 |
| --- | --- |
| 按整数主键提交拟改登录名，未知主键整批退回 | `parsing.py` 严格整数校验；同一快照内 `TEMPORARY TABLE LEFT JOIN account ... IS NULL` 找未知 id；有未知 id 即 `404 UNKNOWN_ACCOUNT_IDS`，不出报告 |
| 只使用整批改完后的值 | 每请求一个 UUID 临时表存放本批 `(id, new_login_name)`；候选关系为 `account a LEFT JOIN temp c`，登录名取 `COALESCE(c.new_login_name, a.login_name)`，只建模最终态 |
| 枚举所有含登录名的普通唯一索引 | 查 `information_schema.STATISTICS`，筛选 `NON_UNIQUE=0` 且任一列（忽略大小写）等于登录名列；自动包含复合索引与 `SUB_PART` 字符前缀 |
| 覆盖复合键、字符前缀 | 按 `SEQ_IN_INDEX` 还原全部键部分；前缀用 `LEFT(col, SUB_PART)`；复合键按全部键表达式 `GROUP BY` |
| 登录名按目标规则比较 | 仅对登录名表达式显式 `COLLATE utf8mb4_0900_ai_ci`（COALESCE 两侧都加，避免 collation mix） |
| 其余列沿用原规则 | 其他键部分直接用 `a.col` / `LEFT(a.col, n)`，继承列自身排序规则（如示例中 `region_code=utf8mb4_bin`，`US` 与 `us` 不冲突） |
| 含 NULL 的键跳过 | 外层 `WHERE k0 IS NOT NULL AND k1 IS NOT NULL ...` 后再分组；并返回每个索引的 `null_key_rows_skipped` |
| 在 MySQL 内判定冲突 | 冲突组、`COUNT(*)`、`JSON_ARRAYAGG(id)`、`JSON_ARRAY(键值)` 全部由 MySQL 的 `GROUP BY ... HAVING COUNT(*)>1` 完成，Python 只排序/整形 |
| 按索引列出每组冲突主键 | `conflicts_by_index[索引名] = [[id,...], ...]`；`indexes[].conflict_groups[]` 含完整明细 |
| 各索引用同一已提交快照 | 单连接内 `SET transaction_isolation='REPEATABLE-READ'` + `START TRANSACTION WITH CONSISTENT SNAPSHOT`，未知 id 校验、计数、所有索引查询都在同一读视图内，最后 `ROLLBACK` |
| 核查期间账户照常写入 | 全部为非锁定一致性读，不写账户表；自测中有并发写 `account` 的线程持续提交，预检始终成功且不被阻塞 |
| Docker Compose 启动 MySQL + API | 根目录 `docker-compose.yml`，含健康检查与依赖顺序；附 `examples/` 可试请求 |

> 排序规则的 `PAD` 属性也由 MySQL 负责：实测
> `utf8mb4_0900_ai_ci` 为 `NO PAD`（`'gina' <> 'gina '`），而
> `utf8mb4_bin` 为 `PAD SPACE`。在 SQL 中显式 `COLLATE` 目标规则后，
> 这些边界行为与真实建唯一索引时完全一致，无需在 Python 里重写比较规则。

### 生成的判定 SQL（示意）

对每个索引动态生成（标识符来自目录并做反引号转义，前缀长度强转整数，
排序规则名经白名单正则校验）：

```sql
SELECT JSON_ARRAYAGG(z.`id`) AS account_ids_json,
       COUNT(*)              AS group_size,
       JSON_ARRAY(z.`k0`, z.`k1`) AS group_key_json
FROM (
  SELECT a.`id` AS `id`,
         COALESCE(c.`new_login_name` COLLATE utf8mb4_0900_ai_ci,
                  a.`login_name`      COLLATE utf8mb4_0900_ai_ci) COLLATE utf8mb4_0900_ai_ci AS `k0`,
         a.`region_code` AS `k1`           -- 其他列保持原排序规则
  FROM `account_audit`.`account` a
  LEFT JOIN `_pc_changes_<uuid>` c ON c.`id` = a.`id`
) z
WHERE z.`k0` IS NOT NULL AND z.`k1` IS NOT NULL
GROUP BY z.`k0`, z.`k1`
HAVING COUNT(*) > 1;
```

---

## 4. 示例数据与基线预期

`docker/mysql/initdb/02_seed.sql` 的 12 个账号都满足当前 `utf8mb4_bin`
下的全部唯一索引，但在目标规则下基线（空批次）结果为：

| 索引 | 冲突组数 | 冲突主键组 | 专门验证点 |
| --- | ---: | --- | --- |
| `uk_login_name` | 4 | `[1001,1002]` `[1003,1004]` `[1005,1006]` `[1007,1008]` | 大小写、重音 |
| `uk_login_prefix4` | 5 | 上述 4 组 + `[1009,1010]` | `abcd1000/ABCD2000` 仅前 4 字符冲突，只有前缀索引报 |
| `uk_tenant_login` | 2 | `[1001,1002]` `[1007,1008]` | `1003/1004` 租户不同，不冲突 |
| `uk_login_region` | 3 | `[1001,1002]` `[1005,1006]` `[1007,1008]` | `region_code` 为 `utf8mb4_bin`，`us/US` 不合并 |
| `uk_login_recovery` | 0 | — | 4 行含 NULL 键部分，`null_key_rows_skipped=4` |
| `uk_recovery_email` | 不检查 | — | 不含 `login_name` |
| `idx_status` | 不检查 | — | 非唯一索引 |

---

## 5. 自测与验证结果

本环境没有 Docker/root，无法实际执行 `docker compose up`；因此用
**用户态 MySQL 8.0.46 通用二进制（Debian 包解包）+ 本地 Uvicorn** 跑了
同一套 `docker/mysql/initdb` 脚本和同一个 API 镜像内的代码，等价验证。
MySQL 以 `log-bin` + `binlog-format=ROW` 启动（与 Compose 配置一致）。

自动化用例 `tests/test_precheck.py`（13 项，全部通过）：

```text
13 passed in 2.43s
```

覆盖：健康检查/MySQL 8 版本；索引枚举（5 个目标索引、前缀长度 4、
复合键顺序、排除无关索引）；基线全部预期组；示例批次的“并入已有组 +
批内互撞 + 旧冲突消失”；交换改名的最终态语义；映射请求格式；未知主键
404 整批拒绝；重复 id / 布尔 id / 超长 / 非法 JSON；**并发写账户表期间
连续 8 次预检全部 200 且结果稳定**；直连 MySQL 验证
`START TRANSACTION WITH CONSISTENT SNAPSHOT` 后其他会话提交的新行在本
快照中不可见。另有 12 个并发 HTTP 预检请求全部 `200`。

额外做了“权威对照（oracle）”：把候选最终数据写入 scratch 库并把
`login_name` 直接改成 `utf8mb4_0900_ai_ci`，然后对每个索引执行真实的
`ALTER TABLE ... ADD UNIQUE KEY`。基线 / 示例批次 / 交换 三种场景下，
5 个索引“是否冲突”的结论与本预检**逐一完全一致**
（`REFERENCE_CHECK PASS`）。

在装有 Docker 的机器上可直接跑同一套测试：

```bash
docker compose up --build -d
# 宿主机：
API_BASE_URL=http://127.0.0.1:8000 DB_HOST=127.0.0.1 DB_PORT=13306 \
  DB_ROOT_USER=root DB_ROOT_PASSWORD=rootpw \
  pytest tests/
```

> `DB_ROOT_USER/DB_ROOT_PASSWORD` 仅供 `tests/test_bench.py` 做锁内省与故障
> 注入（`performance_schema.data_locks`）；不提供时相关用例自动 skip。
> 本轮自测用的本地 MySQL root 无密码，故示例中为空。

不用 Docker 的本地运行方式（自备 MySQL 8）：

```bash
mysql -uroot -p < docker/mysql/initdb/01_schema.sql
mysql -uroot -p account_audit < docker/mysql/initdb/02_seed.sql
python3 -m venv .venv && . .venv/bin/activate
pip install -r api/requirements.txt
DB_HOST=127.0.0.1 DB_PORT=3306 DB_USER=root DB_PASSWORD=... \
  DB_NAME=account_audit ACCOUNT_SCHEMA=account_audit \
  uvicorn app.main:app --app-dir api --host 127.0.0.1 --port 8000
```

> 测试在缺少 `httpx` 或连不上 MySQL 时会自动 skip，不会产生 collection error。

---

## 6. 配置（环境变量）

| 变量 | Compose 默认 | 说明 |
| --- | --- | --- |
| `DB_HOST/PORT/NAME/USER/PASSWORD` | `mysql/3306/account_audit/audit/auditpw` | MySQL 连接（该库级权限含建临时表） |
| `ACCOUNT_SCHEMA` / `ACCOUNT_TABLE` | `account_audit` / `account` | 账户库与表名 |
| `ID_COLUMN` / `LOGIN_COLUMN` | `id` / `login_name` | 整数主键列、登录名列 |
| `TARGET_COLLATION` | `utf8mb4_0900_ai_ci` | 拟迁移到的排序规则 |
| `BENCH_TABLE` | `account_bench` | 压测脚本查询的固定表名 |
| `BENCH_RETIRED_TABLE` | `_account_bench_old` | 切换后旧副本的名字前缀（追加 `_<8 位 hex>`） |
| `BENCH_LOCK_NAME` | `bench:<schema>.<bench>` | 跨进程刷新互斥锁名（≤64 字符） |
| `BENCH_PUBLISH_WAIT_SECONDS` | `2` | 发布时等待旧副本查询的最长秒数；超过 2 按 2 处理，最小 1（MySQL `lock_wait_timeout` 下限） |
| `BENCH_COPY_LOCK_WAIT_SECONDS` | `5` | 复制/清理阶段的元数据锁等待秒数 |
| `BENCH_COPY_TIMEOUT_SECONDS` | `600` | 复制语句的 socket 读/写超时 |

---

## 7. 已知边界 / 待完成

1. **未在本沙箱实际运行 Docker Compose**（环境无 docker daemon 且无
   root）；Compose 文件仅做了 YAML 解析与字段核对，实际
   `docker compose up --build` 待在有 Docker 的环境执行。本轮自测用
   用户态 **MySQL 8.0.46** 二进制 + 本地 Uvicorn 跑了同一套
   `docker/mysql/initdb` 脚本和同一份 API 代码（见第 5 节）。
2. **函数索引 / 表达式键、引用 `login_name` 的生成列**：不属于“普通
   列唯一索引”，服务会把这类含登录名的唯一索引放入 `skipped_indexes`
   并注明原因，而不是给出可能错误的结论；当前没有解析表达式/重算生成列。
3. 预检是全表候选关系 + 分组，超大账户表上会有相应扫描/临时表开销；
   目前语句级读超时 120s，尚未做分批/采样或增量优化（预检要求全量准确）。
4. 未知主键当前返回 `404`；若团队规范希望用 `400/422`，改
   `app/main.py` 中一处状态码即可。
5. 尚未实现真正的 `ALTER TABLE ... MODIFY ... COLLATE ...` 迁移执行与
   回滚，也未做鉴权/审计落库——本服务定位为迁移前只读预检。

---

## 8. 账户查询压测演练表（`account_bench`）

压测脚本始终查询同库的固定表名 `account_audit.account_bench`。刷新接口
`POST /bench/refresh` 把 `account` 的**同一个已提交快照**整体复制过去，
并一次原子切换；复制前后都不影响账户写入。

### 8.1 直接试

```bash
# 刷新一次（返回 200 / 409 / 503，见下表）
./examples/bench_refresh.sh
# 或：
curl -sS -X POST http://127.0.0.1:8000/bench/refresh \
  -H 'Content-Type: application/json' | python3 -m json.tool

# 查看当前发布版本
curl -sS http://127.0.0.1:8000/bench | python3 -m json.tool
```

刷新请求本身不需要请求体（`examples/bench_refresh_request.json` 为空对象，
仅为便于 `curl --data @...`）。压测侧执行的查表语句见
`examples/bench_queries.sql`，例如：

```sql
SELECT id, tenant_id, login_name, region_code, status
  FROM account_bench WHERE id = 1001;

SELECT COUNT(*) AS rows_now, COUNT(DISTINCT login_name) AS distinct_logins,
       MIN(id) AS min_id, MAX(id) AS max_id
  FROM account_bench;
```

固定表名在 API 启动时即以 `CREATE TABLE ... LIKE account` 建好（空表、列
定义/排序规则/索引与源表一致），因此**首次刷新之前**也可安全查询；首次
刷新结束时用一次 `RENAME` 换成完整副本，不存在“先建空表再灌数据”的窗口。

### 8.2 需求与实现要点对照

| 要求 | 实现 |
| --- | --- |
| 新增刷新 API | `POST /bench/refresh`（别名 `POST /api/bench/refresh`）；`GET /bench` 查当前版本 |
| 从 `account` 的同一个已提交快照复制全部行 | 单条 `INSERT INTO <stage> (列) SELECT 列 FROM account`；一条语句一个读视图，读到的是同一个已提交版本（`READ-COMMITTED` 下 `INSERT ... SELECT` 为一致性非锁定读） |
| 保留列定义、排序规则和索引 | 暂存表用 `CREATE TABLE ... LIKE account`；刷新时再用 `information_schema` 逐项比对列、排序规则、索引、表选项，不一致即失败（也不发布） |
| 不考虑并发改表 | 未做并发 DDL 的协调；仅复制阶段会短暂持有源表的共享元数据锁（正常查询不阻塞它） |
| 复制时不锁源表账户行 | 复制会话显式 `SET SESSION transaction_isolation='READ-COMMITTED'`；服务器须为 `binlog_format=ROW`（或不写 binlog），否则拒绝刷新而不是加锁。自测用 `performance_schema.data_locks` 确认复制期间源表上**没有**共享记录锁（写入方自己的 X 锁除外） |
| API 进程不把全表装进内存 | 复制是数据库端单语句；Python 只读取 `rowcount` 等标量。接口调用期间进程内存不随表增大 |
| 压测脚本始终查同库固定表名 | 固定 `account_bench`；脚本查询 `account` 会随版本变化，查询 `account_bench` 只会命中完整版本 |
| 只能读到完整旧版或新版 | 数据先写到私有暂存表，提交后一条 `RENAME TABLE 旧->retired, 暂存->account_bench` 原子切换；运行中的查询按 MySQL 元数据锁语义继续读旧表，新查询读新表 |
| 首次刷新不暴露半成品 | 启动时预建空壳（定义完整）；首次发布是把完整暂存表一次 `RENAME` 到固定名。若空壳被人为删除，首次发布退化为“暂存表直接改名”，也不会出现空表/半表 |
| 发布被旧副本查询挡住时最多等 2 秒 | 切换前 `SET SESSION lock_wait_timeout=2`；等待超时返回 `503 REFRESH_TIMEOUT`（`stage=publish`），实测从发起切换到放弃为 2.00s |
| 复制或切换失败（含超时）旧副本照常可查 | 只有切换成功才改变固定表名；失败分支删除暂存表、保留旧表并释放锁，接口返回 `503` 且 `previous_bench_preserved=true`。复制阶段失败（如源表被 `LOCK TABLES` 或超时）同样不动旧副本 |
| 本次刷新不能事后生效 | 失败即丢弃暂存表；不会排队重试。MySQL 多表 `RENAME` 原子执行，不会出现只改了一半的中间态。唯一例外是旧副本因仍被查询而暂时保留为 `_account_bench_old_<hex>`，它不再被任何固定名引用 |
| 已在刷新时，另一笔刷新直接返回忙 | 全流程持有 MySQL `GET_LOCK`（连接级、跨进程）；第二个请求立即得到 `409 REFRESH_IN_PROGRESS`。进程崩溃时连接断开自动释放锁 |
| Docker Compose 启动 | 根目录 `docker-compose.yml`；`mysql` 用 `mysql:8.0` 并开启 `log-bin` + `binlog-format=ROW`（这是“不锁源表”的前提） |
| 附刷新请求与查表语句 | `examples/bench_refresh.sh`、`examples/bench_refresh_request.json`、`examples/bench_queries.sql` |

### 8.3 刷新接口返回

| 状态码 | `code` | 含义 |
| ---: | --- | --- |
| `200` | — | 已发布。`rows_copied`、`copy_seconds`、`publish_seconds`、`bench_before/after`、`notes` |
| `409` | `REFRESH_IN_PROGRESS` | 另一次刷新正在进行，本次未执行任何操作 |
| `503` | `REFRESH_TIMEOUT` | 复制或发布等待锁超时；`stage` 为 `copy`/`publish`，旧副本未变 |
| `503` | `REFRESH_FAILED` | 复制/发布其他错误；旧副本未变 |
| `503` | `BENCH_UNAVAILABLE` | 配置非法或服务器 `binlog_format` 不是 `ROW`（会锁源表）等前置条件不满足 |

`200` 响应节选（MySQL 8.0.46 实测，12 行示例数据）：

```json
{
  "status": "refreshed",
  "source_table": "account_audit.account",
  "bench_table": "account_audit.account_bench",
  "rows_copied": 12,
  "duration_ms": 338,
  "copy_seconds": 0.006,
  "publish_seconds": 0.111,
  "publish_lock_wait_seconds": 2,
  "server": {"server_version": "8.0.46", "server_binlog_format": "ROW", "log_bin": true},
  "copy_mode": {"isolation": "READ-COMMITTED", "binlog_format": "ROW",
                "source_rows_locked": false, "streamed_in_python": false},
  "bench_before": {"estimated_rows": 0, "...": "..."},
  "bench_after":  {"estimated_rows": 12, "...": "..."},
  "retired_table_left": null,
  "notes": []
}
```

`GET /bench` 返回当前 `account_bench` 的列、排序规则、索引、大致行数，以及
`refresh_in_progress`。

### 8.4 压测演练表自测结果

自动化用例 `tests/test_bench.py`（7 项，全部通过，与本机 MySQL 8.0.46 联调）：

```text
7 passed in 4.81s
```

覆盖：刷新后行数、`CHECKSUM TABLE` 与源表一致；`SHOW CREATE TABLE`（归一化
表名后）与源表逐字一致、列排序规则与全部索引保留；并发写 `account` 时连续
3 次刷新成功且采样期间源表**无共享记录锁**、写入方无错误；4 个读线程跨 3
次刷新观察到的始终是完整表（行数、去重登录数恒定）；两个并发刷新一个
`200`、一个 `409`；旧副本被长查询挡住时发布 2 秒后放弃、返回
`503 REFRESH_TIMEOUT`，旧副本仍完整可查、暂存表已清理、随后刷新可恢复；
固定表被删除后首次刷新直接发布完整副本且不出现空表。

另外做了 50 万行的压力自测（同一套代码）：

| 场景 | 结果 |
| --- | --- |
| 首次刷新（`account_bench` 不存在） | 200，500000 行，复制 23.1s，发布 0.05s；一次 `RENAME` 完成 |
| 第二次刷新 + 6 个读线程持续全表 `COUNT(*)` | 200，500000 行，复制 127s（与并发读竞争的机器上），发布 1.11s；338 次采样全部为 `(500000 行, 500000 个不同登录名)`，无中间态 |
| 刷新后 `CHECKSUM TABLE account, account_bench` | 两者相同 |

> 复制耗时取决于表大小与机器；发布阶段（`RENAME`）在有读者时由 2 秒预算
> 约束，与表大小无关。

### 8.5 演练表的已知边界

1. **前提是 `binlog_format=ROW`（或关闭 binlog）**：`STATEMENT` 下
   `INSERT ... SELECT` 会锁源表，服务直接拒绝刷新（返回
   `BENCH_UNAVAILABLE`）。本仓库 Compose 已设好；接入其它实例时需确认。
2. **不复制外键**：`CREATE TABLE ... LIKE` 不带外键；演练表定位是只读压测
   目标，当前 `account` 也没有外键。若源表有外键，副本上不会有。
3. **`CHECK` 约束名会变**：MySQL 的 `LIKE` 会为副本重新生成约束名
   （`<表名>_chk_<n>`），约束表达式本身一致。服务的一致性校验比较的是列、
   索引、表选项，不比较约束名。
4. **生成列 / 不可见列**：副本按定义复制；不可见列会被显式列入复制清单，
   生成列不复制旧值而由 MySQL 按表达式重算（实测 STORED/VIRTUAL 生成列
   结果与源表一致）。
5. **复制期间的并发 DDL 不支持**：与任务约定一致，未做协调；复制期间对
   `account` 做 `ALTER` 可能让复制失败（回滚，不发布），但不会产出一张
   与源表定义不符的演练表。
6. **切换瞬间的语义**：`RENAME` 是原子 DDL，但跨切换的两条独立查询可能分
   别看到旧版和新版；每条查询内部（包括未提交事务）看到的是同一个完整版本，
   这正是“完整旧版或完整新版”的要求。它不是跨查询的持续事务快照。
7. **旧副本清理**：切换后旧表改名为 `_account_bench_old_<hex>` 并尽力删除；
   若仍有查询持有它，会保留并在下次刷新时再清，`notes` 中会说明。
8. **源表被 `LOCK TABLES ... WRITE` 或长 DDL 持有时复制会失败**：受
   `BENCH_COPY_LOCK_WAIT_SECONDS`（默认 5s）约束，返回
   `503 REFRESH_TIMEOUT`（`stage=copy`），旧副本不受影响；锁释放后再次刷新
   即可。
9. **未做鉴权/限流**：`POST /bench/refresh` 与预检接口一样对可达网络开放，
   上生产前应加鉴权，避免被误触发全表复制。

