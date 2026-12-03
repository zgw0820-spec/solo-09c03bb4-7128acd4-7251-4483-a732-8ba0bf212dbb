# pypilab — 内网 pip 插件包源

FastAPI 实现的私有 Python 包索引，兼容 pip 的 Simple API（PEP 503 HTML / PEP 691 JSON）
和撤回语义（PEP 592）。支持上传 wheel 时提交 SHA-256 校验、按版本撤回、重启后状态保留。

## 目录

```
app/
  main.py        FastAPI 应用（工厂函数 create_app），路由 / simple 索引 / 上传 / 撤回
  store.py       持久化存储：state.json + blobs/ 不可变文件，跨进程 flock + 状态重载
samples/
  demo-pkg/      样包源码（demo-pkg）
  dist/          两版样包 wheel：1.0.0、2.0.0
  build.sh       重新生成样包
scripts/e2e.sh                真实 uvicorn + 真实 pip 的单进程端到端演示
scripts/e2e-multiprocess.sh   双进程共享数据卷的并发/冲突/中断重试试跑
tests/test_api.py             单进程功能测试
tests/test_multiprocess.py    双 store 实例的跨进程并发测试
tests/test_stress_multiprocess.py  多 OS 进程 flock 压力测试
Dockerfile, docker-compose.yml, requirements.txt
```

## 启动

Docker Compose 会起**两个可分别调用的 API 进程**（`pypilab-a` 宿主端口 8080、
`pypilab-b` 宿主端口 8081），它们挂载同一个 named volume `pypilab-data`，
共用 `state.json`、`blobs/` 和文件锁 `locks/store.lock`：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8080/healthz          # 进程 A
curl -s http://127.0.0.1:8081/healthz          # 进程 B，同一份数据
docker compose down                            # 停止；-v 同时清空数据卷
```

两个进程的上传、撤回、索引和下载路径完全一致（同一个 FastAPI 应用），只是入口
不同，便于分别发请求验证。没有 Docker 时可用试跑脚本的本地模式起两个 uvicorn。

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PYPILAB_PORT` / `PYPILAB_PORT_A` | `8080` | 进程 A 宿主机端口 |
| `PYPILAB_PORT_B` | `8081` | 进程 B 宿主机端口 |
| `PYPILAB_TOKEN` | 空（关闭鉴权） | 设置后 `/api/*` 写操作需 `X-API-Token` 或 `Authorization: Bearer` |
| `PYPILAB_MAX_UPLOAD_BYTES` | `536870912` | 单包上限（512 MiB） |

本地不用 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
PYPILAB_DATA_DIR=./data .venv/bin/uvicorn app.main:create_app --factory --port 8080
```

## API

### 上传 wheel

`POST /api/upload`（multipart/form-data）

| 字段 | 说明 |
|---|---|
| `project` | 项目名，如 `demo-pkg` |
| `version` | 版本号，如 `1.0.0` |
| `sha256` | 文件的 SHA-256（64 位小写 hex） |
| `file` | `.whl` 文件 |

处理顺序：流式写入临时文件 → 计算 SHA-256 与提交值比对 → 校验 wheel 文件名/METADATA
中的项目名与版本 → 与现有元数据比对（同名文件必须内容一致）→ 原子重命名进 `blobs/`
→ 持久化元数据后才进入索引。任一步失败都不会留下索引项。

成功返回 201（新文件）/ 200（同内容重传），响应含 `sha256`、`size`、`version_yanked`。

```bash
SHA=$(sha256sum samples/dist/demo_pkg-1.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=1.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-1.0.0-py3-none-any.whl

# 2.0.0
SHA=$(sha256sum samples/dist/demo_pkg-2.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=2.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-2.0.0-py3-none-any.whl
```

### 按版本撤回

`POST /api/projects/{project}/{version}/yank`，body 可选 `{"reason": "..."}`。

- 索引中对应文件带 `data-yanked="<reason>"`（HTML）/ `yanked` 字段（JSON）。
- 普通安装 `pip install demo-pkg` 会跳过撤回版本；`pip install demo-pkg==2.0.0` 仍能安装。
- 文件与旧链接不删除，撤回只影响选版。
- 对尚无文件的版本撤回会写入 tombstone：之后晚到的同版上传自动带撤回标记。

```bash
curl -X POST http://127.0.0.1:8080/api/projects/demo-pkg/2.0.0/yank \
  -H 'content-type: application/json' \
  -d '{"reason": "bad build, use 1.0.0"}'
```

### 只读查询

| 路径 | 说明 |
|---|---|
| `GET /simple/` | 项目列表（HTML / PEP 691 JSON） |
| `GET /simple/{project}/` | 项目文件列表，链接带 `#sha256=` |
| `GET /packages/{project}/{filename}` | 下载，响应头含 `X-Checksum-Sha256` |
| `GET /api/projects` | 项目与版本概览 |
| `GET /api/projects/{project}` | 版本、撤回状态、文件摘要与大小 |
| `GET /healthz` | 健康检查 |

## pip 使用

```bash
pip install --index-url http://127.0.0.1:8080/simple/ demo-pkg            # 选最新未撤回版本
pip install --index-url http://127.0.0.1:8080/simple/ 'demo-pkg==2.0.0'  # 精确指定，撤回版本也可装
```

索引只包含本服务，不会回落到公网 PyPI；依赖公网包时用 `--extra-index-url`。

## 端到端演示

单进程演示（真实 uvicorn + 真实 pip）：

```bash
PYTHON=/path/to/python-with-pip bash scripts/e2e.sh
```

脚本会启动真实 uvicorn，依次：上传两版 → 普通安装（得 2.0.0）→ 撤回 2.0.0 →
普通安装（回落到 1.0.0）→ 精确安装 `==2.0.0` → 重启进程验证撤回状态与旧链接 →
先撤回再上传（晚到包带标记）→ 慢速上传途并发撤回 → 同内容重传幂等。

双进程试跑（本任务交付的并发验证）：

```bash
# 有 Docker 时（默认自动选择 compose 模式）
bash scripts/e2e-multiprocess.sh
# 沙箱无 Docker 时：本地起两个 uvicorn 共享一个数据目录
MODE=local PYTHON=/path/to/venv/bin/python bash scripts/e2e-multiprocess.sh
```

脚本对 `127.0.0.1:8080`（A）和 `:8081`（B）分别发请求，覆盖：
A/B 并发提交不同文件名的合法 wheel（都发布）→ 跨进程索引与下载互相可见且字节一致 →
同名不同内容冲突（一份 201、一份 409，已发布链接始终返回原字节）→ 在 A 撤回、
在 B 验证撤回标记与下载 → 制造“blob 已落盘但未登记”的崩溃现场，验证未登记 wheel
不进索引/不可下载，并经另一进程重试后成功发布 → 两个入口各跑一次真实 pip 安装。

## 存储与一致性

- `state.json` 每次变更用临时文件 + `os.replace` 原子替换，并 fsync。
- wheel 文件落在 `blobs/<project>/<filename>`，落盘且校验通过后才登记。
- **跨进程锁**：所有进程对 `<data-dir>/locks/store.lock` 取 `flock(2)`——写操作
  （上传登记、撤回）取排他锁，读操作（索引、下载解析、概览）取共享锁；进程内再用
  一把可重入 `RLock` 串行化同进程线程（flock 按打开文件描述归属，不区分线程）。
  锁对同线程可重入，嵌套读/写会自动升级为排他锁。
- **跨进程可见性**：每次拿到锁后比对 `state.json` 的 mtime+size，发现其他进程已
  提交就重新装载内存状态。配合原子替换，任一进程随后的索引查询和下载都按最新已
  提交状态供数，读到的永远是一份完整的 state，不会出现半写文件。
- **并发提交**：不同文件名的合法 wheel 各自走自己的 blob 路径，锁只在登记的短
  临界区内竞争，因此一个进程还在接收/校验大 wheel（锁外流式落盘）时，另一进程
  可以正常发布其他包；同名 wheel 内容不同时，锁内比对 SHA-256，后到者收到 409，
  只有一份内容可发布，已发布链接因 blob 不可变而始终返回原字节。
- **崩溃窗口**：blob 先 `os.replace` 进 `blobs/`，随后才写 `state.json`。进程若
  在两者之间退出，留下的是**未登记** blob：索引遍历和下载都只经 `state.json`
  解析，因此它既不列入索引也不能下载；客户端向任一进程重试同内容上传时，校验后
  直接复用该 blob 路径并补登记（响应 `created=true`）。
- yank 与 upload 在同一把排他锁内串行：若撤回先到，正在上传的 wheel 提交时会看到
  tombstone 并带 `version_yanked=true`；若上传先提交、撤回后到，撤回仍覆盖该版本。

## 测试

```bash
.venv/bin/python -m pytest -q          # 21 个测试：功能 + 跨进程并发 + 多进程压力
```

## 未完成项

- 共享文件锁依赖 POSIX `flock(2)`，要求所有进程访问同一个本地/网络文件系统且
  支持 flock；跨主机或对象存储部署仍需换外部数据库/锁服务。
- 无删除（un-yank）接口；撤回不可逆。
- 只接受 `.whl`，不支持 sdist 上传；也不解析依赖，仅按文件分发。
- 鉴权是单个静态 token；没有按用户/项目的权限模型。
- 索引响应未做 ETag/304 优化；大列表每次都全量渲染。
- Compose 双进程已在本地用两个真实 uvicorn 进程实测通过；当前沙箱无 Docker，
  `docker compose up` 路径按 `python:3.12-slim` 编写但未在真实 Docker 守护进程上
  实跑（compose 模式的试跑脚本已就绪，有 Docker 的环境直接执行即可）。
