# 散叶拼册

把一卷的散叶重新排回原卷顺序的网页工具。Flask + SQLite，Docker Compose 启动，拼册进度实时入库。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
# 端口可用环境变量覆盖：ASSEMBLY_PORT=9000 docker compose up --build
```

数据存在命名卷 `assembly-data` 的 `/data/assembly.db`，容器重启不丢。
删除数据：`docker compose down -v`。

不使用 Docker 时：

```bash
pip install -r requirements.txt
ASSEMBLY_DB=./data/assembly.db gunicorn --bind 0.0.0.0:8000 --workers 4 --threads 4 assembly.app:app
```

## 怎么用

1. 在卷目页建一卷，进入工作台。
2. **录入散叶**：填标识（册内唯一）和能辨认的原叶码（可空，须为正整数）。多个散叶可在同一笔里录入。
3. **接缝**：选前叶与后叶，点"加入接缝"。后叶的原叶码必须正好是前叶 + 1。
4. 页面按叶串显示：只要串里有一个原叶码，就沿接缝顺推、倒推整串叶码；
   完全没有原叶码依据的叶串只显示先后顺序，叶码显示为"—"。
5. **拆缝**：叶串里每道缝上都有"拆"按钮。拆错缝和补新缝可以一起放进待提交改动，
   同一笔提交，全册按改完后的结果校验。
6. **提交整笔**：服务端在事务里校验全册（分叉、环路、原叶码矛盾、撞号、非正整数叶码）。
   有问题则整笔退回，页面列出每条原因，册序保持已保存的版本不变。
7. 叶串旁的"改"可改标识/叶码，"删"可移除散叶（须先拆掉它的缝）。
8. **补配影印**：工作台右上角"补配影印 →"进入同卷的补配页。先设应有末叶码和
   总预算；第 1 叶到末叶之间，已排定原叶（含推定叶码）和已申请影印的叶码都从
   补配范围扣除。每批最多填 18 份报价，每份写明馆名、起止叶码和整段价，只能整段
   申请。服务端在余额内选能补缺叶最多的一组（重叠只算一次，补叶数相同取总价
   最低），列出报价、应付金额和能补区间；确认整套后在服务端记单。

## 补配影印

补配页：`/volumes/<id>/copies`。

- 核算按"区间 + 整数金额"进行：已排定叶码（直接录入与叶串推定）和已发申请
  的叶码区间合并后取补集得到缺叶区间；报价覆盖数 = 区间长度 − 区间内已占叶码数。
  不逐号扫描全卷，也不按预算金额逐元铺表，末叶码很大时核算量不变。
- 每批最多 18 份报价；同一份只能整段申请。挑选目标依次为：能补缺叶数最多、
  总价最低、份数最少、录入序号先后。
- 码域很大（如末叶码一亿）时，缺叶区间、余额和逐份报价覆盖都按区间与整数
  金额直接算出，不随叶码数或预算金额增长。
- 确认时带上试算凭据 `plan_token`。服务端在 `BEGIN IMMEDIATE` 事务里按入账时的
  册序、已发申请和余额重算；可补区间变了、余额不足或状态未通过校验，都整笔退回
  并附最新方案请重算，已发申请照旧。
- 幂等键按"同一卷 + 同一组被选报价"生成，重复确认同一套只返回原单，不再记账；
  申请存 SQLite，重启后仍可查。
- 已发申请占用的叶码区间不再计入补配范围，其整段价计入已用预算。

## 并发

每个窗口打开时记下当时的版本号（基线），提交时把基线和整笔改动一起发给服务端。
服务端在 `BEGIN IMMEDIATE` 事务里读最新状态，把改动重放到最新状态上：

- 两窗改的是不同叶、不同缝 → 都能保存，后提交的一笔自动并入（提交记录里标"已并入"）。
- 两窗要占同一个叶码 → 撞号，后提交的一笔整笔退回，说明原因，已保存的册序不变。
- 两窗改同一叶的同一字段 → 无法并存，后退回，说明"已被另一窗口修改"。
- 两窗补了同一道缝、或拆了同一道缝 → 视为同一意图，幂等，不报错。

## 结构

```
assembly/
  domain.py      叶串推导、全册校验（纯函数，无 IO）
  copies.py      补配区间、报价挑选与复核凭据（纯函数，无 IO）
  store.py       SQLite 事务、乐观锁、改动重放与合并、补配申请入账
  app.py         Flask 路由（页面 + JSON API）
  templates/     卷目、工作台、补配影印
  static/        前端：本地只存草稿，校验与叶码推断全部走服务端
tests/           领域规则与并发语义测试
scripts/         对运行中服务的端到端核对与并发压测
```

### API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/volumes/<id>` | 最新册序、校验结果、提交记录 |
| POST | `/api/volumes` | 建卷，可带 `state` 初始散叶 |
| POST | `/api/volumes/<id>/preview` | 只试算不落库 |
| POST | `/api/volumes/<id>/commit` | `{base_revision, ops}`，冲突返回 409 |
| GET | `/api/volumes/<id>/copies` | 补配参数、已发申请、按当前册序算出的缺叶区间 |
| POST | `/api/volumes/<id>/copy-settings` | `{last_code, budget}` 设应有末叶码与总预算 |
| POST | `/api/volumes/<id>/copies/plan` | `{quotes}` 试算最优一组，不落库 |
| POST | `/api/volumes/<id>/copies/confirm` | `{quotes, selected, plan_token}` 复核后记单；409 请重算 |

`ops` 类型：`add_leaf` / `update_leaf` / `remove_leaf` / `add_seam` / `remove_seam`。

## 测试

```bash
python3 -m pytest tests -q                               # 领域规则 + 存储/并发 + HTTP
python3 scripts/e2e_check.py http://127.0.0.1:8000       # 对运行中服务的端到端核对
python3 scripts/copies_check.py http://127.0.0.1:8000 /path/to/assembly.db
                                                          # 补配：重叠、最优组、先改册序后确认、重启复查
python3 scripts/concurrency_check.py http://127.0.0.1:8000
node scripts/ui_check.js http://127.0.0.1:8000           # 需 jsdom：npm i jsdom
node scripts/copies_ui_check.js http://127.0.0.1:8000
                                                          # 补配界面：设范围、试算、确认、区间扣除
```

`scripts/ui_check.js` 用 jsdom 加载真实页面、执行真实前端脚本，并开两个独立
窗口（各自独立的草稿与基线）请求真实服务，覆盖录入、换接、拆补同笔、并发撞号。

> 说明：本次开发环境没有 Docker CLI，也没有 Chromium 运行所需的系统库。
> Compose 文件按容器内路径做了静态与布局核对：把 `assembly/` 与
> `requirements.txt` 放进独立目录，用容器同款入口
> （gunicorn 4 worker + `/data/assembly.db` 写入点）实际启动并核对了页面、
> 补配 API 与静态资源；未在本机实际 `docker compose up`。
