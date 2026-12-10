# 多角色与本地登录实现方案（Issue #21 一期）

- **状态**：方案候选，尚未实现，本文不含功能代码
- **需求来源**：[Issue #21](https://github.com/stone16/Invoice-Manager/issues/21)，希望支持多角色登录和 OIDC 单点登录。本文只覆盖一期：本地账号登录 + 三个角色，可以单独交付。OIDC 单点登录另行立项，本文不依赖它；2.9 只说明一期给未来 SSO 留下的边界
- **冻结基线**：`main@3a590a681bdca4cfbb1ccd6f29bdeb5d80c7b3e8`。下文 `path:line` 都指这个提交，对应的永久链接是
  `https://github.com/stone16/Invoice-Manager/blob/3a590a681bdca4cfbb1ccd6f29bdeb5d80c7b3e8/<path>#L<line>`
- **验证日期**：2026-12-10。第 3 节把"已执行的验证"和"实现后才能做的验收"分开列出，并写明执行环境

## 0. 结论

| 做什么 | 不做什么 | 工作量 |
|--------|----------|--------|
| 本地账号 + 三个角色：管理员 `admin` / 记账员 `bookkeeper` / 只读 `viewer`；一个部署里所有人共用同一本账。用户表为空时保持今天的匿名行为；首任管理员**只能由有部署权限的人在宿主机上用 CLI 创建**，创建后全站需要登录，且只经 HTTPS 代理访问（仅端口只绑回环的本地开发例外） | 网页初始化、按人隔离数据、多租户、自定义角色、个人 API token、OIDC / SSO | 8–11 人日 |

关键取舍：

1. 会话用 **HttpOnly Cookie + 服务端会话表**，不用前端保存的 Bearer token。附件预览、下载和 CSV/Excel 导出走的是普通 URL（`<a>`、`<iframe>`、`<img>`、`window.open`），这类请求带不上 `Authorization` 头（见 1.3）。
2. 所有账号治理写操作只经过**一个锁点**：锁住单行的 `auth_state` 表，在锁内按调用方的权限依据重查，再检查"至少一名启用的本地管理员"。这条规则已在 PostgreSQL 16 上用真实并发验证过：不加锁时两名管理员互相降权会把管理员降到 0 个，加锁后不会（第 3 节）。
3. 不新增 Python 或 npm 依赖。

---

## 1. 现状盘点

### 1.1 认证、会话与访问控制

| 项 | 现状 | 证据 |
|----|------|------|
| 用户 / 登录 / 会话 | **不存在**。所有路由只依赖 `get_db`，没有任何身份依赖 | `backend/app/database.py:69`；`backend/app/main.py:41-48` 挂载路由时未带依赖 |
| 唯一的访问口令 | 可选的 `LLM_CONFIG_TOKEN`，只保护 3 个端点：`configure` / `disable` / `test-config`；`/llm/test` 不校验口令 | `backend/app/config.py:36-37`；`backend/app/routers/settings.py:117-135`、`304-315`、`379-389`、`553-564`、`403-404` |
| 口令传递方式 | 请求头 `X-LLM-Config-Token`，或 `Authorization: Bearer <token>`，或裸 `Authorization` 值；用普通 `!=` 比较 | `backend/app/routers/settings.py:126-134` |
| 前端口令输入 | 识别引擎设置弹窗里的可选输入框，存在组件 state 中，不落盘 | `frontend/src/components/LLMConfigModal.tsx:43`、`417-426`；`frontend/src/services/api.ts:242-276` |
| CORS | 允许 `localhost:3000` 与 `localhost:15173` 携带凭据。前端始终请求同源的 `/api`，应用本身用不到跨源 | `backend/app/main.py:31-38`；`frontend/src/services/api.ts:19-24` |
| API 文档 | FastAPI 框架默认开放 `/openapi.json`、`/docs`、`/docs/oauth2-redirect`、`/redoc`；创建应用时没有传 `openapi_url` / `docs_url` / `redoc_url`，所以沿用默认 | `backend/app/main.py:14-18` |
| 限流 | slowapi，按客户端 IP 计数，默认 100 次/分钟 | `backend/app/rate_limit.py:7` |
| 审计 | `audit_logs.user_id` 预留为 "For future auth integration"，所有调用点都没有传值；部分写操作没有审计（2.3） | `backend/app/models/audit_log.py:30` |
| 审计来源 IP | 无条件信任 `X-Forwarded-For` / `X-Real-IP`，可被伪造，只能作参考 | `backend/app/services/audit_service.py:105-111` |
| 前端登录态 | axios 实例没有拦截器，也没有 401 处理 | `frontend/src/services/api.ts:19-24` |

### 1.2 数据模型与单用户假设

- 业务表：`invoices`（原件以 `LargeBinary` 存库，`backend/app/models/invoice.py:34`）、`ocr_results`、`llm_results`、`parsing_diffs`、`reimbursement_sets`、`reimbursement_set_items`、`audit_logs`。**没有用户表**。
- `invoices.owner`（归属人）是自由文本标签（`backend/app/models/invoice.py:63`），只用于筛选（`backend/app/routers/invoices.py:318-319`）和批量修改（`backend/app/routers/invoices.py:1248-1251`），与登录身份无关。两期都继续把它当标签用，**不改成访问控制字段**。
- 迁移方式：不用 Alembic（`backend/requirements.txt:9` 装了 Alembic，但仓库里没有迁移目录）。启动时在**一个事务**里执行 `Base.metadata.create_all`，再用 `_ensure_invoice_columns_sync` 幂等补列（`backend/app/database.py:20-66`，`backend/app/main.py:51-54`）。`create_all` 只建缺失的表，**不会修改已存在的表**。两个 compose 文件用的都是 PostgreSQL；SQLite 分支只服务于后端单测（`backend/tests/test_m2b_apis.py:117`）。
- 识别引擎配置是全局唯一的一份，写入共享的 env 文件（单镜像部署为 `/data/.env`，权限 600）：`backend/app/routers/settings.py:47-114`、`Dockerfile:42-43`。

隐含的单用户假设：

1. 任何能访问端口的人都拥有全部读写和删除权限，包括演示数据的写入和清理（`backend/app/routers/invoices.py:498`、`748`）。
2. 识别引擎的 API Key 是部署级共享凭据，没有"谁改的"记录。
3. 后台解析任务（`backend/app/routers/invoices.py:158`，由 `153`、`1379` 处的 `add_task` 触发）没有发起人身份。
4. 列设置存浏览器 `localStorage`（`frontend/src/hooks/useColumnSettings.ts:61`、`73`），按浏览器区分，与账号无关，多用户后保持不变即可。

### 1.3 入口清单

"能力"列对应 2.2 节权限矩阵中的行。

**HTTP API**

| 方法与路径 | 位置 | UI 入口 | 能力 |
|-----------|------|---------|------|
| `GET /api/health` | `backend/app/routers/health.py:11` | Docker 健康检查 `Dockerfile:45-46`、`docker-compose.yml:42` | 匿名 |
| `GET /api/invoices` | `backend/app/routers/invoices.py:780` | 列表页 | 查询 |
| `GET /api/invoices/statistics` | `backend/app/routers/invoices.py:865` | 列表页 KPI | 查询 |
| `GET /api/invoices/{id}` | `backend/app/routers/invoices.py:1026` | 详情页 | 查询 |
| `GET /api/invoices/{id}/file` | `backend/app/routers/invoices.py:1096` | 详情页 `<a>` / `<iframe>` / `<img>`：`frontend/src/pages/InvoiceDetailPage.tsx:637-638`、`1286`、`1294`、`1325-1333` | 附件 |
| `GET /api/invoices/export/csv`、`/export/excel` | `backend/app/routers/invoices.py:1639`、`1726`（各 10 次/分钟） | `window.open`：`frontend/src/pages/InvoiceListPage.tsx:299` | 导出 |
| `POST /api/invoices/upload` | `backend/app/routers/invoices.py:68`（10 次/分钟） | `frontend/src/pages/InvoiceListPage.tsx:408`、`frontend/src/pages/UploadPage.tsx:225` | 导入 |
| `PUT` / `PATCH /api/invoices/{id}` | `backend/app/routers/invoices.py:1205`、`1216` | `frontend/src/pages/InvoiceDetailPage.tsx:266`、`308`；`frontend/src/pages/UploadPage.tsx:241` | 编辑 |
| `POST /api/invoices/{id}/diffs/{diff_id}/resolve` | `backend/app/routers/invoices.py:1442` | `frontend/src/pages/InvoiceDetailPage.tsx:358`、`391` | 编辑 |
| `POST /api/invoices/{id}/confirm` | `backend/app/routers/invoices.py:1550` | `frontend/src/pages/InvoiceDetailPage.tsx:437` | 编辑 |
| `POST /api/invoices/batch-update` | `backend/app/routers/invoices.py:1227` | `frontend/src/pages/InvoiceListPage.tsx:241` | 编辑 |
| `POST /api/invoices/{id}/process` | `backend/app/routers/invoices.py:1387` | `frontend/src/pages/InvoiceDetailPage.tsx:482` | 编辑（触发 OCR/LLM 调用，产生费用） |
| `POST /api/invoices/batch-reprocess` | `backend/app/routers/invoices.py:1317` | `frontend/src/pages/InvoiceListPage.tsx:259` | 编辑（同上） |
| `DELETE /api/invoices/{id}` | `backend/app/routers/invoices.py:1410` | `frontend/src/pages/InvoiceDetailPage.tsx:502` | 删除 |
| `POST /api/invoices/batch-delete` | `backend/app/routers/invoices.py:1274` | `frontend/src/pages/InvoiceListPage.tsx:280` | 删除 |
| `POST /api/invoices/demo-seed` | `backend/app/routers/invoices.py:498` | `frontend/src/pages/InvoiceListPage.tsx:364`、`frontend/src/pages/UploadPage.tsx:363` | 演示数据 |
| `DELETE /api/invoices/demo-seed` | `backend/app/routers/invoices.py:748` | 无 UI 入口，仅 API | 演示数据 |
| `GET /api/reimbursement-sets`、`/{id}` | `backend/app/routers/reimbursement_sets.py:234`、`334` | 报销集页 | 查询 |
| `POST /api/reimbursement-sets` | `backend/app/routers/reimbursement_sets.py:293` | `frontend/src/pages/ReimbursementSetsPage.tsx:199`、`frontend/src/pages/InvoiceListPage.tsx:312` | 编辑 |
| `PATCH /api/reimbursement-sets/{id}` | `backend/app/routers/reimbursement_sets.py:341` | `frontend/src/pages/ReimbursementSetsPage.tsx:188` | 编辑 |
| `POST /{id}/items`、`DELETE /{id}/items/{invoice_id}`、`PUT /{id}/items/order` | `backend/app/routers/reimbursement_sets.py:422`、`450`、`485` | `frontend/src/pages/InvoiceListPage.tsx:348`、`frontend/src/pages/UploadPage.tsx:263`、`frontend/src/pages/ReimbursementSetsPage.tsx:237`、`258` | 编辑 |
| `DELETE /api/reimbursement-sets/{id}` | `backend/app/routers/reimbursement_sets.py:394` | `frontend/src/pages/ReimbursementSetsPage.tsx:222` | 删除 |
| `GET /{id}/export/excel`、`/pdf`、`/zip` | `backend/app/routers/reimbursement_sets.py:526`、`548`、`570` | axios blob 下载：`frontend/src/services/api.ts:414-428`、`frontend/src/pages/ReimbursementSetsPage.tsx:272` | 导出 |
| `GET /api/settings/llm/status` | `backend/app/routers/settings.py:253` | 设置弹窗 | 引擎状态（没有单独的 API Key 字段，但当前会返回配置中的 URL，见 `backend/app/routers/settings.py:263-280`） |
| `GET /api/settings/models` | `backend/app/routers/settings.py:623` | 设置弹窗 | 引擎状态 |
| `POST /api/settings/llm/configure` | `backend/app/routers/settings.py:304` | `frontend/src/components/LLMConfigModal.tsx:240` | 引擎配置 |
| `POST /api/settings/llm/disable` | `backend/app/routers/settings.py:379` | `frontend/src/components/LLMConfigModal.tsx:216` | 引擎配置 |
| `POST /api/settings/llm/test-config` | `backend/app/routers/settings.py:553` | `frontend/src/components/LLMConfigModal.tsx:185` | 引擎配置（用请求中的 Key 发起外呼） |
| `POST /api/settings/llm/test` | `backend/app/routers/settings.py:403` | 无 UI 入口，仅 API | 引擎配置（用已保存的 Key 发起外呼） |
| `/openapi.json`、`/docs`、`/docs/oauth2-redirect`、`/redoc` | FastAPI 默认路由，`backend/app/main.py:14-18` | 浏览器 | 匿名（2.2 说明理由） |
| SPA 静态资源与回退路由 | `backend/app/main.py:57-85` | 浏览器 | 匿名（登录页要能加载） |

**非 HTTP 入口与凭据**

| 入口 | 位置 | 与应用内权限的关系 |
|------|------|--------------------|
| 后台解析任务 | `backend/app/routers/invoices.py:158` | 继承发起上传或重解析的用户；审计记录写发起人 |
| L3 冒烟脚本 | `scripts/smoke_local_e2e.py:346` 起，匿名调用 API | 新库（未开启登录）时不受影响，见 2.6 |
| 开发 compose 的 PostgreSQL | `docker-compose.yml:7-8`、`12-13`：映射到宿主 5435 端口，口令为默认值 | 绕过应用层 RBAC；单镜像部署的 `db` 服务整段没有 `ports`，不暴露数据库端口（`deploy/docker-compose.yml:4-19`） |
| `/data/.env` | `deploy/docker-compose.yml:35`，保存 API Key 和可选的 `LLM_CONFIG_TOKEN` | 宿主机或容器权限，在 RBAC 之外 |
| `docker compose exec` | 部署方式 | 等同超级管理员。一期把"创建首任管理员"和"找回管理员"都放在这条通道上 |

### 1.4 部署形态与平台差异

| 形态 | 访问方式 | 对设计的影响 |
|------|----------|--------------|
| A. NAS 单镜像 | SPA 与 API 同源，宿主 15173 → 容器 18080，常见为局域网 IP 上的纯 HTTP（`deploy/docker-compose.yml:33`，`README.md:130`） | 纯 HTTP 下会话 Cookie 可被同网段嗅探，**开启登录必须前置 HTTPS**（NAS 自带的反向代理与证书即可）；只想在局域网用 HTTP 的部署保持未开启登录的匿名模式。同一 IP 上不同端口的其他服务属于 same-site，`SameSite=Lax` 挡不住它们发起的写请求 |
| B. 开发 compose | Vite 15173 把 `/api` 代理到 `backend:18080`，`changeOrigin: true`（`frontend/vite.config.ts:20-24`）；db、backend、frontend 三个端口都发布在所有网卡（`docker-compose.yml:13`、`37`、`59`） | 后端看到的 Host 是 `backend:18080`，**不能从请求推导对外地址**；对外地址必须来自 `PUBLIC_BASE_URL`。开启登录做开发时，用下面的叠加文件把三个端口改绑 `127.0.0.1` |
| C. `scripts/dev.sh` | 后端 18081–18089、前端 15174–15182，端口自动挑选（`scripts/dev.sh:112-113`、`143`）；uvicorn 和 Vite 都监听 `0.0.0.0`（`scripts/dev.sh:222`，`frontend/vite.config.ts:18`） | 局域网可以直连。开启登录的本地开发不走这条路径，改用开发 compose + 叠加文件 |
| D. 反向代理 + HTTPS | uvicorn 启动参数没有配置代理头信任（`Dockerfile:38`）；单镜像默认把 15173 发布在所有网卡（`deploy/docker-compose.yml:33`） | 协议与对外地址只能来自配置；来源 IP 都是代理 IP，按 IP 的登录限流会退化为全局限流。正式环境的应用端口只对代理开放：代理在宿主机上时改成 `127.0.0.1:15173:18080`，代理和应用在同一个 compose 网络里时不发布端口。从其他机器直连应用端口必须失败（2.8 验收） |

结论：

1. **配置的地址和实际监听范围要分开看**。`PUBLIC_BASE_URL` 只决定 Cookie 的 `Secure` 属性、`Origin` 校验和对外地址，不决定谁能连上端口。监听范围由 Docker 端口发布和进程的 `--host` 决定，应用自己检查不到，只能靠部署配置和 2.8 的验收。
2. **开启登录 = 必须配置 `PUBLIC_BASE_URL`**，取值只能是 `https://…`（正式环境，只经 HTTPS 代理进入，应用端口不对外），或者显式的回环地址 `http://localhost|127.0.0.1|[::1]:端口`（仅本地开发，并且端口必须真的只绑回环，见下面的叠加文件）。CLI 初始化时检查；已开启登录的进程启动时再查一次，不满足就退出并打印原因（fail closed）。
3. 会话 Cookie 在 `https://` 下一律带 `Secure`；写请求同时校验自定义请求头和 `Origin`（2.3），覆盖 same-site 跨端口的 CSRF。
4. 附件和导出继续用普通 URL，依靠同源 Cookie 自动携带，前端下载逻辑不需要改。

**本地开发叠加文件** `compose.auth-dev.yml`（随一期实现提交到仓库根目录）：

```yaml
# 只用于本地开启登录的开发：docker compose -f docker-compose.yml -f compose.auth-dev.yml up
# !override 需要 Docker Compose 2.24.4+；更早的版本会把端口列表拼接，原来发布在 0.0.0.0 的端口仍然保留
services:
  db:
    ports: !override
      - "127.0.0.1:5435:5432"
  backend:
    ports: !override
      - "127.0.0.1:18080:18080"
    environment:
      PUBLIC_BASE_URL: http://localhost:15173
  frontend:
    ports: !override
      - "127.0.0.1:15173:15173"
```

启动前确认合并结果里没有任何非回环的端口发布：

```bash
docker compose version   # 需要 2.24.4 或更高
docker compose -f docker-compose.yml -f compose.auth-dev.yml config --format json | python3 -c 'import json,sys; d=json.load(sys.stdin); b=[(s, p.get("host_ip")) for s, v in d["services"].items() for p in v.get("ports", [])]; assert b and all(ip == "127.0.0.1" for _, ip in b), b; print("loopback OK:", b)'
```

---

## 2. 方案：多角色 + 本地登录

### 2.1 范围

- 一个部署 = 一本共享账本。登录后看到的数据完全相同，角色只决定能做什么操作。
- 三个固定角色，写死在代码里，不做角色编辑器。
- 开启登录的唯一方式是宿主机 CLI 创建首任管理员。网页上没有初始化入口，空库也不能通过任何 HTTP 请求进入"已开启"状态。

### 2.2 角色与权限矩阵

| 能力 | 管理员 | 记账员 | 只读 | 授权边界 |
|------|:---:|:---:|:---:|----------|
| 查询与统计 | ✅ | ✅ | ✅ | 登录后可见账本内全部记录；`owner` 只是标签，不按人过滤 |
| 附件预览与下载 | ✅ | ✅ | ✅ | 原件属于"读"。没有"能看字段、不能看原件"这一级，需要这种区分时已超出三角色模型 |
| 批量导出（CSV / Excel / 报销集三件套） | ✅ | ✅ | ✅ | 导出内容没有超出"读"本身能看到的信息；保留现有限制：发票 CSV / Excel 导出各 10 次/分钟（1.3），报销集三件套导出前检查条数和字节上限（`backend/app/config.py:98-100`，`backend/app/routers/reimbursement_sets.py:531`、`553`、`575`），字节上限只针对报销集。只读用户本来就能逐条查看全部字段和原件，禁止导出只增加摩擦，不增加保护 |
| 导入 / 上传 | ✅ | ✅ | ❌ | 上传会触发后台解析，可能调用 LLM 产生费用 |
| 编辑（字段、差异裁决、确认、批量改状态或归属人、重新解析、报销集增改排序） | ✅ | ✅ | ❌ | 记账员是日常操作者 |
| 删除（单张、批量、报销集） | ✅ | ✅ | ❌ | 编辑权已经能把任意字段改成任意值，单独收紧删除收益很低；兜底靠全量审计和备份 |
| 演示数据写入与清理 | ✅ | ❌ | ❌ | 演示数据写进共享账本会影响所有人 |
| 识别引擎配置与连通测试 | ✅ | ❌ | ❌ | 会写入共享 API Key，或用已存 Key 发起外呼。开启前后的差异见下表 |
| 引擎状态与模型列表 | ✅ | ✅ | ✅ | 开启登录后，只读和记账员只需看到引擎、模型与配置状态；状态响应省略 `active_base_url` 和每个提供商的 `base_url`，避免 URL 中夹带凭据 |
| 用户治理（建号、改角色、禁用与启用、重置本地密码） | ✅ | ❌ | ❌ | 经过 2.4 的治理事务，始终保留至少一名启用的本地管理员 |
| 自己的账号（登出、改本地密码） | ✅ | ✅ | ✅ | 改密码时吊销自己的其他会话 |
| 自动化与凭据 | 按账号角色 | 按账号角色 | 按账号角色 | 脚本用 `POST /api/auth/login` 换取会话 Cookie，权限等于该账号；一期**不提供**个人 API token。宿主机层（`docker exec`、数据库、`/data/.env`）不在应用 RBAC 之内 |
| 健康检查、API 文档、静态资源、`/api/auth/state`、`/api/auth/login` | 匿名 | 匿名 | 匿名 | API 文档只描述开源代码里已公开的接口，不含数据；这些路由写进显式的匿名白名单 |

**识别引擎端点在开启前后的行为**：

| 端点 | 开启登录前（与今天一致） | 开启登录后 |
|------|------------------------|-----------|
| `configure` / `disable` / `test-config` | 设置了 `LLM_CONFIG_TOKEN` 时必须带口令，否则匿名可用 | 管理员会话 + CSRF 校验；设置了口令时**仍然**必须带口令，现有校验 `backend/app/routers/settings.py:117-135` 不变 |
| `/llm/test` | 匿名，不校验口令 | 管理员会话 + CSRF 校验；不新增口令要求 |
| `/llm/status`、`/models` | 匿名 | 任意已登录角色 |

**路由策略声明**：每个路由用 `@requires("anonymous" | "viewer" | "bookkeeper" | "admin")` 标注，业务路由和认证路由在挂载时统一加一个 `enforce_policy` 依赖，从 `request.scope["endpoint"]` 读取标注。开启登录后，**没有标注的路由一律返回 403**（fail closed）。FastAPI 自带的文档路由和 SPA 静态路由不经过路由器，单独列入匿名白名单。路由全量测试会遍历 `app.routes`，任何既没有标注、也不在白名单里的路由都会让测试失败。在 FastAPI 0.109.0 上已验证：标注能从 `scope["endpoint"]` 读到，未标注的路由会返回 403（第 3 节）。

### 2.3 认证与会话设计

- **密码**：`hashlib.scrypt`，参数 N=2^14、r=8、p=5（约 16 MiB 内存），16 字节随机盐，存成自描述格式 `scrypt$N$r$p$salt$hash`，用 `hmac.compare_digest` 比较。这组参数是 OWASP Password Storage Cheat Sheet 给出的 scrypt 等强度组合之一，选它而不是 N=2^17（128 MiB）是为了照顾小内存 NAS。在开发机（Apple Silicon）上两次实测单次哈希约 120–160 ms，NAS 上需要实测。密码 12–128 位，不设字符类别规则。用户名 3–64 位，限 `[a-z0-9._-]`，统一转小写后唯一。
- **会话**：登录成功后生成 `secrets.token_urlsafe(32)`，数据库只存它的 SHA-256。Cookie 名 `im_session`，属性 `HttpOnly; SameSite=Lax; Path=/`，`PUBLIC_BASE_URL` 是 `https://` 时加 `Secure`。本地登录的会话固定 7 天，不滑动续期。每个请求都连表读取用户的角色和启用状态，所以改角色、禁用账号在下一次请求就生效。
- **登录与禁用的竞态**：登录在事务里先 `SELECT … FOR UPDATE` 锁住该用户行，重查启用状态和密码哈希，再写会话；禁用时更新同一行（拿到同一把行锁）并删除该用户的全部会话。两种先后顺序都不会留下有效会话。不加行锁时，禁用之后会残留一个会话（第 3 节的对照实验）。
- **CSRF**：开启登录后，所有非 `GET/HEAD/OPTIONS` 请求（**包括登录和登出**）必须同时满足：带 `X-Requested-With: invoice-manager` 请求头（axios 实例设为默认请求头）；如果带了 `Origin`，它必须等于 `PUBLIC_BASE_URL` 的 origin。命令行脚本不带 `Origin`，只要带请求头即可。开发代理的 `changeOrigin` 只改写 `Host`，不改 `Origin`，实现时在开发环境验收。所有 `GET` 端点都不改数据（见 1.3），所以导出和下载不需要这个头。
- **CORS**：未开启登录时保持现状（`backend/app/main.py:31-38`：两个开发 origin，允许凭据），行为与今天一致。进程启动时如果 `auth_state` 已存在，就改为不允许凭据（`allow_credentials=False`）：前端只请求同源的 `/api`，不受影响；跨源页面不能再带着 Cookie 读取接口。这个判断只在启动时做一次，所以 `bootstrap-admin` 成功后会提示必须重启 `app`。2.7 的升级流程包含这次重启；重启之前和重启期间，代理入口一直关闭。
- **401 的区分**：会话缺失或过期时返回的 401 带响应头 `X-Auth-Required: session`，前端拦截器只对这种 401 跳转登录页。识别引擎口令校验失败沿用现有的 401「未授权」（`backend/app/routers/settings.py:134-135`），不带这个头，继续由设置弹窗显示错误，管理员不会因为输错口令被带离当前页面。
- **防爆破**：登录接口用 `@limiter.limit("5/minute")`，沿用现有限流写法。用户名不存在时也做一次假哈希，统一返回"用户名或密码错误"。不做账号锁定，避免别人故意输错把正常用户锁死。
- **全量写审计**：所有写端点都记录发起人 `user_id`。现有审计点补上 `user_id`；以下目前**没有审计**的写操作在一期补齐：`POST /demo-seed`（`backend/app/routers/invoices.py:498`）、`/process`（`1387`）、`/batch-reprocess`（`1317`）、报销集条目的增加、移除和排序（`backend/app/routers/reimbursement_sets.py:422`、`450`、`485`）、引擎配置的 `configure` / `disable`（`backend/app/routers/settings.py:304`、`379`，只记录服务商、模型和地址，**不记录 Key**）。另外记录账号治理事件；CLI 操作的 `user_id` 写 `cli`。登录失败只写应用日志，不写 `audit_logs`，因为 `entity_id` 不能为空（`backend/app/models/audit_log.py:20`）。

### 2.4 开启登录与账号治理

**数据模型**（一期全部是新表，由 `create_all` 创建）：

| 表 | 字段 | 作用 |
|----|------|------|
| `auth_state` | `id`（主键，`CHECK (id = 1)`）、`enabled_at` | 有这一行 = 已开启登录。它同时是唯一性约束（首任管理员只能创建一次）和治理锁的锁对象 |
| `users` | `id`、`username`（非空、唯一）、`password_hash`（非空）、`role`（`CHECK` 限定三种）、`is_active`、`created_at`、`updated_at`、`last_login_at` | 一期只有本地账号 |
| `user_sessions` | `id`、`user_id`（外键，级联删除）、`token_hash`（唯一）、`created_at`、`expires_at` | 服务端会话 |

**首任管理员（只走 CLI）**：

```bash
# 单镜像部署；开发 compose 的服务名是 backend
docker compose exec app python -m app.cli bootstrap-admin <用户名>
```

- 交互式读两次密码；先检查 `PUBLIC_BASE_URL`（1.4 结论 2），不满足就退出。
- 在**一个事务**里先插入 `auth_state(id=1)`，再插入管理员账号。两个候选同时执行时，后到者在主键上冲突，整个事务回滚，只有一个管理员被创建（第 3 节已验证）。
- `auth_state` 已存在时直接拒绝，提示改用 `reset-admin`。
- 网页上没有任何初始化接口。未开启登录时，`/api/auth/login` 返回 409。所以空库不会因为 HTTP 请求被开启或锁死。

**治理事务（唯一锁点）**：开启登录之后，用户治理写操作（建号、改角色、禁用与启用、重置密码、CLI `reset-admin`）都在同一个 `governance_tx` 里执行。登录和用户改自己的密码只动自己这一行，用 2.3 的行锁，所以改密码与并发的旧密码登录也不会留下会话。治理事务的步骤：

1. `SELECT … FROM auth_state WHERE id = 1 FOR UPDATE`，没有这一行就返回 409（未开启登录）；
2. 按调用方的权限依据重查（见下表）。Web 调用在同一个 PostgreSQL `READ COMMITTED` 事务中依次执行两条独立语句：
   ```sql
   SELECT id FROM users WHERE id = :actor FOR UPDATE;
   SELECT u.role, u.is_active FROM users u JOIN user_sessions s ON s.user_id = u.id
   WHERE u.id = :actor AND s.token_hash = :session_hash AND s.expires_at > clock_timestamp();
   ```
   第一条只锁操作者行。拿到锁后才发出第二条，用新快照读取属于操作者的当前会话，按锁后的真实时间判断有效期。若第一条已开始等锁、改密事务随后删除旧会话并提交，第二条必须看到删除。若会话在等待期间过期，第二条也查不到它。
   操作者不存在或第二条无结果，回滚并返回 401（带 `X-Auth-Required: session`）；有结果但角色不是 `admin` 或账号未启用，回滚并返回 403。
3. 执行变更；
4. 提交前检查不变量：**至少一名启用的本地管理员**（`role = 'admin' AND is_active AND password_hash IS NOT NULL`）。不满足就回滚并返回 409。

第一条用户查询的 `FOR UPDATE` 锁的是 2.3 登录和改自己密码用的同一把用户行锁，不新增锁。加锁顺序固定为 `auth_state` → 操作者行 → 目标行；登录和改自己的密码只拿单个用户行，所以不会形成环。

两类调用共用这把锁，但权限依据不同，**不套用同一个 Web 操作者检查**：

| 调用 | 权限依据 | 锁内重查 |
|------|----------|----------|
| Web 用户治理接口（建号、改角色、禁用与启用、重置本地密码） | 管理员会话，按实时权限判断 | 第 2 步的语句：当前会话存在、属于操作者、未过期，且操作者仍是启用中的管理员。锁外的会话校验在排队等锁期间可能失效：两名管理员同时互相降权时，后到者拿到锁后发现自己已不是管理员，被拒；管理员 A 的请求在等锁时，A 在另一台设备改了密码（吊销其他会话）或被另一名管理员重置了密码，A 拿到锁后查不到这个会话，被拒。反过来，治理请求先在第 2 步锁住 A 的行时，A 的改密码要等这次治理提交后才执行。两种顺序都不会出现会话已吊销、排队的治理操作仍然执行的情况 |
| 宿主机 CLI `reset-admin` | 本机运维的信任边界：能执行 `docker compose exec` 的人本来就能直接读写数据库 | 不查 Web 操作者，只处理本地账号。审计的 `user_id` 写 `cli` |

以后加入的 SSO 登录会是第三类调用，按它自己的权限依据进入同一把锁（2.9）。

`bootstrap-admin` 也属于宿主机 CLI，但不经过 `governance_tx`：它在 `auth_state` 还不存在时运行，靠 `auth_state` 主键保证只成功一次。

**角色变更与会话**：会话不缓存角色，每个请求都连表实时读取 `role` 和 `is_active`。所以改角色（包括降级）对已有会话在下一次请求就生效，不需要另外吊销。只有禁用和重置本地密码会在同一事务里删除该用户的全部会话。

不变量只统计有密码的本地账号：以后加入其他账号类型时，部署始终保有能用密码登录、能用 `reset-admin` 找回的管理员（2.9）。

**复杂度约束**：只有这一个治理锁点，加上 2.3 的登录行锁，不允许再加别的锁。测试会替换 `governance_tx` 做计数，断言每个用户治理端点和 `reset-admin` 都恰好进入它一次，防止以后绕开它另写一条路径。

**找回管理员**：`docker compose exec app python -m app.cli reset-admin <用户名>` 走治理事务。目标不存在时新建一个本地管理员；目标存在时重设密码、设为启用的管理员，并吊销它的全部会话。能执行这条命令的人本来就能直接读写数据库，所以这条通道没有放大权限。不提供网页上的"忘记密码"流程，因为项目没有发信能力。

### 2.5 代码落点

| 类型 | 文件 | 内容 |
|------|------|------|
| 新增 | `backend/app/models/user.py` | `auth_state`、`users`、`user_sessions`（2.4） |
| 新增 | `backend/app/services/auth_service.py` | 密码哈希、会话签发与解析、`governance_tx`、`requires` 标注与 `enforce_policy`、CSRF 与 `Origin` 校验、`PUBLIC_BASE_URL` 校验 |
| 新增 | `backend/app/routers/auth.py` | `GET /api/auth/state`（匿名）、`POST /api/auth/login`、`POST /api/auth/logout`、`POST /api/auth/password` |
| 新增 | `backend/app/routers/users.py` | 仅管理员：列表、新建本地账号、修改角色和启用状态、重置本地密码。**不提供删除**，用禁用代替，保留审计关联 |
| 新增 | `backend/app/cli.py` | `bootstrap-admin`、`reset-admin` |
| 修改 | `backend/app/main.py:31-38`、`41-48` | CORS 按启动时是否已开启登录配置（2.3）；挂载路由时加 `enforce_policy`；新增 `auth`、`users` 路由 |
| 修改 | `backend/app/database.py:60-61` | `init_db` 导入新模型 |
| 修改 | `backend/app/routers/invoices.py`、`reimbursement_sets.py`、`settings.py`、`health.py` | 全部 36 个路由加 `@requires(...)`；补齐写审计 |
| 修改 | `frontend/src/services/api.ts` | 默认请求头 `X-Requested-With`；只对带 `X-Auth-Required: session` 的 401 跳转 `/login`；新增 auth 和 users 接口 |
| 新增 | `frontend/src/pages/LoginPage.tsx`、`frontend/src/pages/UsersPage.tsx` | 登录、用户管理；未开启登录时顶部提示"尚未开启登录，任何能访问本地址的人都拥有全部权限；开启方式见部署文档" |
| 修改 | `frontend/src/App.tsx:94-99`、`Sidebar`、四个页面、`LLMConfigModal` | 路由守卫（先调 `/api/auth/state`）；按角色隐藏或禁用按钮。界面隐藏只是方便，权限以服务端为准 |
| 测试 | `backend/tests/test_auth_*.py`；CI 新增一个带 PostgreSQL service 的 job | 并发用例必须跑在 PostgreSQL 上（现有 CI 只在镜像里跑 pytest，没有数据库：`.github/workflows/docker-publish.yml:64`） |
| 新增 | `compose.auth-dev.yml` | 1.4 的本地开发叠加文件 |
| 文档 | `README.md:302`、`deploy/README.md:101-107`、`backend/.env.example` | 开启登录、HTTPS 要求与应用端口只对代理开放、找回管理员、升级与回滚 |

一期不新增 Python 或 npm 依赖。

### 2.6 会话与老客户端兼容

| 客户端 | 开启登录前 | 开启登录后 |
|--------|-----------|-----------|
| 新版前端 | 与今天一致，顶部有未开启提示 | 跳转登录页 |
| 浏览器里缓存的旧版前端 | 与今天一致 | 接口返回 401，错误文案为"登录已开启，请刷新页面后登录"。旧版前端有 27 处错误提示会通过 `extractApiErrorMessage`（`frontend/src/services/api.ts:309`）显示这段文案，但列表加载等位置只显示固定提示（如 `frontend/src/pages/InvoiceListPage.tsx:175` 的"获取发票台账失败"）。所以升级说明里要写明：开启登录后先刷新页面 |
| 附件、导出等普通 URL | 与今天一致 | 同源 Cookie 自动携带，无需改动 |
| `curl` 和自写脚本 | 与今天一致 | 先 `POST /api/auth/login`（带 `X-Requested-With`）保存 Cookie，写请求同样带这个头，地址换成 HTTPS。**这是开启登录后唯一不兼容的地方**，会写进升级说明 |
| 用 `X-LLM-Config-Token` 改配置的脚本 | 与今天一致 | 口令仍然有效，但不再单独够用，还需要管理员会话 |
| `scripts/smoke_local_e2e.py` | 在新库上运行，未开启登录，行为不变 | 不适用 |
| Docker 健康检查 | 匿名 | 匿名 |

### 2.7 升级、回滚与恢复

旧镜像不认识认证表：**回滚到旧镜像 = 所有能连上应用的人重新获得匿名全权限**。新镜像在执行 `bootstrap-admin` 之前同样没有开启登录；刚从备份恢复的库里可能留着旧会话。这三个窗口里，应用都不能让正常用户连上。

**入口控制**：维护期间能不能进，由反向代理决定，不由应用端口决定。代理在宿主机上时，本来就是从 `127.0.0.1:15173` 转发，所以"端口只绑回环"挡不住经代理进来的正常用户。每次维护都按这个顺序控制入口：

1. **先关代理路由**：在反向代理上停用本应用的路由，或改成返回静态维护页（代理是只服务本应用的容器时，直接停掉它）。从另一台机器确认 `https://<域名>/api/health` 不再返回应用的响应。这一步完成之前，不执行 `docker compose stop app`。
2. **隔离 upstream**：维护期间应用只发布在代理不指向的回环端口 `127.0.0.1:15999:18080`，即使代理路由被误开，也转发不到维护中的进程。期间任何一次启动或 `docker compose restart app`，代理入口都保持关闭。只有受信运维能访问：在宿主机上直接访问，或经 SSH 隧道（`ssh -L 15999:127.0.0.1:15999 <宿主机>`）访问。
3. **最后才恢复代理**：新版本已开启登录、旧会话已清空、边界验证通过之后，才把端口改回代理指向的 `127.0.0.1:15173:18080`（代理在同一个 compose 网络里时保持不发布端口），然后重新打开代理路由。

维护期间需要登录时，受信运维在宿主机配置**独立的临时 HTTPS 监听**，只绑定空闲回环地址和端口（例如 `127.0.0.1:19443`），使用公开域名的有效证书，将请求转发到 `127.0.0.1:15999`。公开路由继续返回维护页或保持关闭。在宿主机用 `curl --noproxy '*' --connect-to '<公开域名>:443:127.0.0.1:19443'` 请求原来的 `https://<公开域名>/api/…`（示例假设标准 HTTPS 端口），保留原域名的证书校验、Origin 和 Secure Cookie 语义。登录及后续写请求带上 `X-Requested-With: invoice-manager`，Origin 使用配置的 HTTPS origin；管理员和只读账号分别使用独立的内存 Cookie 会话（例如在同一 curl 进程中使用内存 cookie engine）。维护验证结束即登出、清除客户端会话、撤下临时监听。

**升级并开启登录**：

1. 按入口控制第 1 步关闭代理路由并确认。
2. `docker compose stop app`。
3. 备份：`docker compose exec db pg_dump -U postgres -Fc invoice_db > invoice_db_before_auth.dump`，并复制 `/data` 卷（里面是 `.env`）。
4. 换新镜像，端口改为 `127.0.0.1:15999:18080`，配置好 `PUBLIC_BASE_URL` 后启动。此时还没开启登录，只有受信运维能连上。
5. 执行 `bootstrap-admin`，然后 `docker compose restart app`（让 2.3 的 CORS 设置生效）。
6. **边界验证**：在宿主机上通过 `http://localhost:15999` 匿名访问 `/api/invoices` 返回 401，`/api/health` 返回 200；通过维护 HTTPS 入口以管理员身份创建临时只读验收账号（恢复后可使用已核对角色的专用验收账号），以该账号独立登录，先读账本确认 200，再上传确认 403；管理员禁用本次新建的验收账号；在维护 HTTPS 入口验证 `Origin` 为同主机其他端口的写请求返回 403；从 `localhost:3000` 发起的预检响应没有 `Access-Control-Allow-Credentials`。同时从另一台机器确认代理入口仍拿不到应用的响应。
7. 按入口控制第 3 步：端口改回 `127.0.0.1:15173:18080`，执行 `docker compose up -d --no-deps --force-recreate app` 并用 `docker compose port app 18080` 确认发布在预期回环端口后，再打开代理路由。从另一台机器确认：直连 `http://<主机>:15173` 连接失败，`https://<域名>/api/health` 返回 200，匿名访问 `https://<域名>/api/invoices` 返回 401。

**回滚到旧镜像**：

1. 按入口控制第 1 步关闭代理路由并确认，再 `docker compose stop app`。
2. 把 `INVOICE_IMAGE` 改回旧标签（`deploy/docker-compose.yml:22`），端口改为 `127.0.0.1:15999:18080` 后启动。旧代码会忽略这几张新表，现有表结构没有变化，可以直接读写。
3. 旧版本只给**隔离的受信宿主操作者**使用（入口控制第 2 步）。代理路由保持关闭，不向正常用户开放。
4. 只有外置层能真正保持与三角色等效的权限时，才可以让代理指向旧版，例如前置的认证代理能区分用户，并把只读用户限制为 `GET`、把用户治理和识别引擎配置限制给管理员。VPN 只控制谁能连上，连上的人都拿到全部权限，**不算等效**。做不到就保持代理关闭，优先修复后回升。

**从回滚状态回升，或从备份恢复数据库之后启动**：

1. 确认代理路由是关闭的（从备份恢复的场景，先按入口控制第 1 步关闭），再 `docker compose stop app`。如需用备份覆盖现库，先将停写后的现库单独备份到全新的归档文件（沿用升级第 3 步的 `pg_dump -Fc`，另取唯一文件名）；确认导出成功并用 `pg_restore --list` 检查归档目录；保留该归档及原恢复源，再执行恢复。这样能找回回滚期间写入的数据。
2. 换新镜像，端口改为 `127.0.0.1:15999:18080` 后启动。
3. 备份：`docker compose exec db pg_dump -U postgres -Fc invoice_db > invoice_db_before_reopen.dump`。
4. `docker compose exec db psql -U postgres -d invoice_db -c 'DELETE FROM user_sessions;'`：回滚期间系统处于匿名状态，恢复出来的库里也可能留有旧会话，一律作废。会话只是登录凭据，不是业务数据。
5. 恢复出来的库如果没有 `auth_state`（例如开启登录之前的备份），先按升级第 5 步执行 `bootstrap-admin` 并重启。然后重做升级第 6 步的边界验证，并经维护 HTTPS 入口以管理员会话查询用户列表，核对账号、角色及启用状态。
6. 全部通过后，按升级第 7 步恢复代理。

**最大影响面**：认证错误可能导致所有人无法访问（用 CLI 或回滚恢复），或者权限判断错误导致越权写入（靠全量审计定位、靠备份恢复）。一期不改动任何现有数据。

**演练要求**：一期合并前，在合成数据上用生产式部署（单镜像 + PostgreSQL + 宿主机上的 HTTPS 反向代理）把"升级 → 回滚 → 回升 → 从备份恢复后启动"完整走一遍，记录每一步的边界验证输出，以及每次启动或重启 `app` 之后经代理访问的结果。

### 2.8 验收

正向：

- [ ] 新库（未开启登录）上，现有后端单测和 L3 冒烟全部通过，行为不变
- [ ] 用基线版本建好的库启动新版本后，自动建出新表，原有数据完整
- [ ] 三个角色分别走完一遍：管理员可以做全部操作；记账员可以上传、编辑、删除、导出；只读可以查询、预览、下载、导出
- [ ] 在 HTTPS 下的浏览器中，详情页的 `<iframe>` / `<img>` 预览、下载链接和列表页 CSV/Excel 导出在开启登录后仍然正常
- [ ] 按 2.7 完成一次生产式演练（升级 → 回滚 → 回升 → 从备份恢复后启动），记录每一步的边界验证输出
- [ ] 维护窗口的入口：在新镜像尚未执行 `bootstrap-admin`、旧镜像运行中、恢复出来的库刚启动这三个窗口里，每次启动或 `docker compose restart app` 之后，正常用户经既有代理访问 `https://<域名>/api/health` 都拿不到应用的响应（维护页或 5xx），宿主机上 `curl http://localhost:15999/api/health` 返回 200；代理只在 2.7 入口控制第 3 步之后恢复
- [ ] 正式部署：从另一台机器直连应用端口（如 `curl -m 5 http://<主机>:15173/api/health`）连接失败；经 HTTPS 代理的 `https://<域名>/api/health` 返回 200
- [ ] 开发叠加文件：1.4 的检查命令通过，所有发布端口都只绑 `127.0.0.1`

负向（写成后端测试；带 PostgreSQL 标记的用例在 PostgreSQL 上跑）：

- [ ] **路由全量测试**：遍历 `app.routes`，对"匿名 / 只读 / 记账员 / 管理员"逐一断言期望状态码；没有标注且不在匿名白名单的路由让测试失败；开启登录后未标注路由返回 403
- [ ] 开启登录后匿名访问业务路由返回 401；`/api/health`、文档路由和静态资源仍是 200
- [ ] 只读用户上传、修改、删除、批量操作、重新解析返回 403；记账员访问引擎配置、用户治理、演示数据返回 403
- [ ] 识别引擎四个端点在开启前后的行为与 2.2 的表格一致
- [ ] **PostgreSQL**：两个 `bootstrap-admin` 并发，只有一个成功，另一个整体回滚
- [ ] **PostgreSQL**：两名管理员并发互相降权或互相禁用，最终仍有一名启用的本地管理员
- [ ] **PostgreSQL**：禁用与登录并发，两种先后顺序下被禁用账号都没有有效会话；重新启用后旧会话不会复活
- [ ] 未开启登录时，`/api/auth/login` 返回 409，`users` 与 `auth_state` 表保持为空
- [ ] `PUBLIC_BASE_URL` 为非回环的 `http://` 时，`bootstrap-admin` 拒绝执行；已开启登录的进程启动失败并打印原因
- [ ] 登录和写请求的 CSRF：缺少 `X-Requested-With` 返回 403；`Origin` 为同主机其他端口（例如 `http://localhost:15174`，而 `PUBLIC_BASE_URL` 是 `:15173`）返回 403；`Origin` 为不受信任的来源返回 403；`Origin` 等于 `PUBLIC_BASE_URL` 时通过；不带 `Origin` 的脚本请求带上请求头即可通过
- [ ] CORS：未开启登录时，从 `localhost:3000` 发起的预检响应与基线一致（带 `Access-Control-Allow-Credentials: true`）；开启登录并重启后，预检响应里没有它
- [ ] 会话缺失或过期的 401 带 `X-Auth-Required: session`；识别引擎口令错误的 401 不带；前端只对前者跳转登录页
- [ ] `reset-admin` 在没有任何 Web 会话时也能完成；Web 治理接口在锁内重查操作者，操作者刚被降级或禁用时被拒
- [ ] **PostgreSQL**：用两个连接、独立事务，确认治理事务已持有治理锁且锁操作者行的语句已被阻塞，再让持锁的自行改密事务删除旧会话并提交；另测会话在等行锁时从有效变为过期后才释放锁。两例均须在获锁后的新查询拒绝治理，返回 401，目标账号不变。另测其他管理员先重置密码时旧会话被拒，以及治理先锁住操作者行时改密等它提交后才执行。
- [ ] `https://` 下签发的 Cookie 带 `Secure; HttpOnly; SameSite=Lax`
- [ ] 每个写端点都产生一条带 `user_id` 的审计记录；引擎配置的审计里没有 API Key
- [ ] 配置含合成凭据的引擎 URL 后，以记账员和只读会话读取引擎状态，验证响应没有配置 URL 字段或合成凭据，仍能显示引擎和模型
- [ ] 用户名不存在和密码错误返回相同的错误文案；超过限流返回 429
- [ ] 过期会话返回 401；数据库里查不到明文会话令牌；任何响应都不包含 `password_hash`
- [ ] 用户治理端点和 `reset-admin` 各进入 `governance_tx` 恰好一次

### 2.9 未来的 SSO

OIDC 单点登录另行立项，一期不写任何 SSO 代码。一期留给它可以复用的只有两处：`users` 表（SSO 账号作为另一类账号加入，本地账号的字段和登录方式不变）和 `user_sessions` 会话（SSO 登录成功后签发同样的 `im_session`，权限检查、CSRF 校验和会话吊销照用）。SSO 的建号和角色同步也要进入 2.4 的 `governance_tx`，权限依据由 SSO 方案自己定义；不变量只统计本地管理员，`reset-admin` 始终只处理本地账号，所以 SSO 配置出错不会让部署失去可恢复的管理员。

---

## 3. 已执行验证与实现后验收

执行环境：macOS arm64，OrbStack（Docker 29.8.2，Docker Compose v5.5.0）。验证脚本和容器都在仓库以外，没有提交。

**A. PostgreSQL 并发检查（已执行）**：在 PostgreSQL 16.16（`postgres:16-alpine`，与 compose 相同）上，用两个真实并发的 psql 会话执行本文草拟的表结构和 SQL。这些检查验证的是设计，**不是仓库里的测试**。19 项全部通过：

| 场景 | 结果 |
|------|------|
| 两个首任管理员候选并发 | 后到者在 `auth_state_pkey` 上冲突，整体回滚；只建出一个管理员 |
| 两名管理员并发互相降权 | 不加锁的对照组：管理员被降到 0 个；加锁：剩 1 个，后到者在锁内重查时因"已不是管理员"被拒 |
| 唯一的本地管理员降级自己 | 被拒 |
| 禁用与登录并发（两种先后顺序） | 被禁用账号的会话数都为 0；禁用先到时登录在重查后被拒；不加行锁的对照组残留 1 个会话 |
| 治理请求排队等锁时，操作者改了自己的密码 | 锁内重查会话：拿到锁后被拒，目标账号不变。对照组（只重查操作者行）：会话已吊销，排队的操作仍然执行 |
| 治理请求排队等锁时，操作者被另一名管理员重置密码 | 拿到锁后被拒，目标账号不变 |
| 治理请求先锁住操作者行，随后操作者改密码 | 治理变更成功；改密码在治理提交后（间隔 ≥ 1.4 秒）才拿到行锁，随后吊销旧会话 |
| 会话已过期的治理请求 | 锁内重查被拒 |

**B. 开发端口检查（已执行）**：1.4 的叠加文件和检查命令原样执行，db、backend、frontend 的发布端口只剩 `127.0.0.1`，原有环境变量保留。对照组：去掉 `!override` 后，原来的 `0.0.0.0` 发布和新的 `127.0.0.1` 发布同时存在，检查命令报错。这里只解析配置，没有启动应用。

**C. 其他已执行检查**：FastAPI 0.109.0 下，`@requires` 标注能从 `scope["endpoint"]` 读到，未标注的路由返回 403。stdlib scrypt（N=2^14、r=8、p=5）可用，开发机上单次约 120–160 ms。

**D. 实现后才能做的验收（没有执行）**：2.8 的全部单测与生产式演练（包括从其他机器直连应用端口失败、维护窗口里经代理不可达）；按叠加文件实际启动后的监听检查；开发代理是否保留 `Origin`；NAS 实机上的 scrypt 耗时；低于 2.24.4 的 Compose 版本上的表现。

---

## 4. 改动范围、工作量、风险与启动建议

### 4.1 改动范围与工作量

估算口径：一名熟悉本仓库的工程师，包含单测、文档和本地端到端验证；不包含评审等待和与试用方的沟通；按 0.5 天粒度。

| 部分 | 内容 | 工作量 |
|------|------|--------|
| 后端 | `auth_state` 与 CLI 初始化、治理事务、36 个路由的策略标注与 `enforce_policy`、CSRF 与 `Origin`、HTTPS 校验、按启动状态配置 CORS、401 标记头、补齐 8 个写审计点 | 3.5–5 天 |
| 前端 | 登录页、用户管理页、路由守卫、只对带标记的 401 跳转、按角色控制按钮、未开启提示 | 2–3 天 |
| 测试、文档与演练 | 路由全量测试、PostgreSQL 并发用例与 CI 数据库 job、`compose.auth-dev.yml`、README 与部署文档（含应用端口只对代理开放）、生产式"升级 → 回滚 → 回升"演练 | 2.5–3 天 |
| 合计 | | **8–11 人日** |

本轮新增的开发叠加文件、CORS 启动判断和 401 标记头约 0.5 天，落在原区间内。依赖变化：无。

### 4.2 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 开启登录必须前置 HTTPS | 只用局域网 HTTP 的 NAS 用户需要额外配置反向代理和证书 | 这是我们认了的代价；不开启登录时行为与今天一致（1.4） |
| 开启登录后脚本失效 | 自动化中断 | 登录需主动开启；升级说明写明需要改的地方（2.6） |
| 维护窗口（旧镜像、恢复库、尚未开启登录的新镜像）被正常用户连上 | 数据暴露 | 先关代理路由再停应用；维护期间应用只发布在代理不指向的回环端口，只给受信运维使用，VPN 不算等效保护；备份、清空会话、通过边界验证后才恢复代理（2.7） |
| 应用端口仍对外发布 | 绕过 HTTPS 直连，`PUBLIC_BASE_URL` 检查发现不了 | 应用端口只对代理开放，演练和验收里从其他机器直连必须失败（1.4、2.8） |
| Compose 低于 2.24.4 时 `!override` 不生效 | 开发叠加文件的端口被拼接，`0.0.0.0` 仍然发布 | 1.4 的检查命令在启动前断言只有回环发布 |
| 治理操作的并发竞态 | 失去全部管理员，或被禁用账号残留会话 | 单一治理锁 + 登录行锁 + 锁内重查；PostgreSQL 并发用例（2.4、第 3 节） |
| 并发用例需要 PostgreSQL | 现有 CI 没有数据库 | CI 新增带 PostgreSQL service 的 job，已计入工作量 |
| NAS 同 IP 不同端口属于 same-site | CSRF | 自定义请求头 + `Origin` 校验；开启登录后 CORS 不再允许凭据（2.3） |
| 反向代理后来源 IP 都相同 | 登录限流变成全局；审计 IP 不可信 | 在部署文档中说明；审计 IP 只作参考（1.1） |
| 团队期待"每人只看自己的票" | 需求不匹配 | 在文档和界面上明确"共享账本"；按人隔离不在本期范围内 |
| 只读用户能导出全部数据 | 数据外流面 | 这是设计取舍（2.2）；需要更细粒度的团队另提需求 |

### 4.3 明确不做

多租户或多账本；按 `owner` 隔离数据；自定义角色或策略引擎；网页初始化管理员；OIDC / SSO（另行立项，见 2.9）；个人 API token；网页端找回密码；把 Alembic 引入迁移流程。这些都不是一期最小闭环所必需，等有明确需求时再单独评估。

### 4.4 启动建议

- 等到有一个明确的团队试用方（两人以上共用一个部署），确认 2.2 的权限矩阵满足他们的需要，并且对方能提供 HTTPS 访问后启动。合并前完成 2.7 的生产式演练。
- 本文已经给出权限矩阵、升级回滚流程和并发设计的验证结果；**仍然缺少的是试用方**，在找到试用方之前维持"规划中"。

## 附：参考文档

- OWASP Password Storage Cheat Sheet（scrypt 参数组合）
- Docker Docs：Merge Compose files（`!override`，需要 Docker Compose 2.24.4+）
