<div align="center">

# Invoice Manager

**开源自部署的中国数电发票 / 增值税电子发票识别、查重与报销单生成工作台**

*Self-hosted Chinese VAT / e-invoice workbench with local PaddleOCR + Vision LLM proofreading, deduplication, and reimbursement export for Docker & NAS.*

一款面向个人报销、小微企业财务与 NAS 玩家的开源发票管理工具：本地 PaddleOCR + AI 视觉大模型（Vision LLM）双引擎交叉核验，20 位全电票号防重，一键导出标准财务报销单 Excel、合并打印 PDF 与归档原件 ZIP。

[![Version](https://img.shields.io/badge/Release-v0.6.0-C2271D.svg)](https://github.com/stone16/Invoice-Manager/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-16A34A.svg)](LICENSE)
[![GHCR Multi-Arch](https://img.shields.io/badge/GHCR-amd64%20%7C%20arm64-2496ED.svg)](https://github.com/stone16/Invoice-Manager/pkgs/container/invoice-manager)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB.svg)](https://www.python.org/)
[![React 18](https://img.shields.io/badge/React-18-61DAFB.svg)](https://react.dev/)

[核心功能](#核心功能一览) · [NAS Docker 3 步部署](#nas-3-步免构建部署) · [模型与离线模式](#4-国内主流模型直连与纯离线模式) · [本地测试与开发](#本地测试与端到端试跑) · [路线图](#路线图)

</div>

<br/>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/workbench-light.png" alt="Invoice Manager 印鉴账本日间工作台" />
      <br/>
      <sub><b>暖纸日间 · 印鉴账本</b>（清晰票据台账与实时汇总）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/workbench-dark.png" alt="Invoice Manager 暗房审票夜间工作台" />
      <br/>
      <sub><b>暗房夜间 · 暗房审票</b>（低眩光夜间核对模式）</sub>
    </td>
  </tr>
</table>

---

## 为什么做 Invoice Manager？

月底整理报销最耗时的，从来不是存文件，而是**反复核对票号、金额、税额，排查重复报销，再手动做表贴票**。

- **不想把公司和个人发票传到陌生云端**：纯自部署（Self-Hosted），跑在自己的 NAS 或电脑上，所有票据和原件留在本地数据库。
- **不想被单一 OCR 错字坑到重做**：数电 PDF 直接无损读取矢量文字层；图片与扫描件支持本地 **PaddleOCR** + **AI 视觉大模型（Vision LLM）** 双引擎交叉校对，有差异直接标红定位。
- **不想为了整理几十张发票去买按张计费的商业软件**：MIT 开源协议，不填 API Key 也能纯离线运行。

---

## 核心功能一览

### 1. 印鉴账本 & 暗房审票双主题工作台

- **20 位全电发票号完整展示**：不省略、不截断，支持按票号、销方、项目快速检索，配合 `⌘K` / `Ctrl+K` 快捷命令面板直达常用操作。
- **单 / 多主体清晰切换**：按购买方抬头自动汇总，当前筛选范围内的票据数量、不含税金额、可抵扣税额、价税合计与费用科目 / 税率占比一目了然。
- **勾选即批量处理**：列表中勾选多张票据后，表头直接切换为批量操作栏，可一键修改状态、归入报销集、重新识别、导出或删除。
- **开箱即试**：首次打开空工作台时，可一键载入 **5 张合成演示发票**（覆盖双引擎差异、同票号重复、核定实报核减等典型场景），无需准备真实发票即可体验全流程。

---

### 2. 本地 OCR + AI 视觉双引擎空间对照校对

<p align="center">
  <img src="docs/assets/detail-proofread.png" alt="本地 OCR 与 AI 视觉双引擎空间对照校对" width="960" />
</p>

- **左右分栏原件直看**：右侧直接内联渲染高清 PDF / 图片原件，支持放大缩小、旋转、护眼反色与原件下载，告别切窗口对照。
- **字段 ↔ 票面双向联动**：鼠标悬停或点击左侧任意差异字段，右侧原件自动在对应位置高亮红框提示，一眼确认是 OCR 误认还是模型看偏。
- **一键裁决与手动兜底**：OCR 与 AI 识别不一致时自动标黄提醒，支持逐项点选采纳、整张「全部采纳 AI」，或直接手动输入正确值兜底。
- **票面金额与核定实报分开记**：保留发票原始价税合计的同时，单独记录「核定实报金额」与超标核减备注（如住宿超标自理部分），财务审核与个人对账都不混淆。

---

### 3. 报销集与全流程防重导出

<p align="center">
  <img src="docs/assets/reimbursement-sets.png" alt="报销集管理与财务单据一键导出" width="960" />
</p>

- **精确发票查重，防重复报销**：基于 20 位全电发票号精确查重——同一张发票把 PDF 和截图混在一起上传也能准确拦截；对同日同金额同销方给出疑似重复提醒。
- **红字 / 负数发票自动保留负号**：识别冲红发票时保留负数金额与税额，确保月度或批次汇总金额准确。
- **按批次组建报销集**：按月度或出差项目把发票归集整理，导出前统一检查重复与异常项。
- **财务可直接收单的三件套导出**：
  - **3-Sheet 标准财务报销单 Excel**：包含 **`汇总`**（按科目汇总、自动转换人民币大写金额 + 底部 **`填报人 / 财会审核 / 终审`** 三栏签字区）、**`明细`** 与 **`问题清单`**；
  - **多页合并打印 PDF**：自动按报销集顺序合成为一份连续 PDF，直接送打；
  - **规范命名原件 ZIP**：按统一命名规则打包所有原始发票文件，方便归档留存。

---

<!-- recommended-provider -->
### 4. 国内主流模型直连与纯离线模式

<p align="center">
  <img src="docs/assets/settings-providers.png" alt="国内主流大模型直连与纯本地 OCR 离线模式配置" width="960" />
</p>

在界面左侧「引擎与设置」中随时切换识别方案，配置保存在持久化卷 `/data/.env`，更新容器不丢失：

| 分组 | 支持的服务商 | 说明 |
|---|---|---|
| **国内直连常用** | **通义千问 DashScope**、**DeepSeek**、**智谱 GLM**、**Kimi / Moonshot**、**火山方舟豆包**、**硅基流动 SiliconFlow** | 人民币结算、直连低延迟，预填推荐视觉 / 文本模型 |
| **海外与 OpenAI 兼容聚合** | **OpenAI (GPT)**、**OpenRouter**、**Google Gemini**、**Anthropic Claude**、**自定义 OpenAI 兼容 / 聚合服务** | 原生与 OpenAI 兼容端点直连，同时兼容本地 **Ollama**、自建 vLLM 或企业内部网关 |
| **零成本离线方案** | **纯本地 OCR 模式（免费离线）** | 不填任何 API Key，数电 PDF 矢量提取 + 本地 PaddleOCR 识别，数据完全不出本机 |

> 配置后可先点击「测试连接」验证 Key 与模型可用性，再保存启用；如果部署在多人共享的局域网 NAS 上，可通过环境变量 `LLM_CONFIG_TOKEN` 为模型配置加一层访问口令。

---

## NAS 3 步免构建部署

标准部署固定使用 v0.6.0 模板和 `ghcr.io/stone16/invoice-manager:0.6.0`。**单镜像、2 个容器（`app` + `db`）、仅暴露 1 个端口 `15173`**，原生提供 `linux/amd64` 与 `linux/arm64` 双架构镜像，已适配 **群晖 Synology、绿联 UGOS Pro、威联通 QNAP、飞牛 fnOS**。

### 命令行 3 步启动（Linux / macOS / Windows / SSH 连 NAS）

```bash
# 下载固定版本的编排文件并启动
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.6.0/deploy/docker-compose.yml &&
  docker compose up -d

# 确认服务健康（返回 {"status":"ok",...} 即就绪）
curl -fsS http://127.0.0.1:15173/api/health
```

在新目录执行下载与启动。Windows PowerShell 使用 `curl.exe` 下载和检查健康，确认下载成功后再运行 `docker compose up -d`。已有实例请按[指定版本升级步骤](deploy/README.md#升级到指定版本)保留项目配置和数据。应用初始允许匿名访问，仅在可信内网使用。需要登录时，请先按[部署指南](deploy/README.md#启用本地登录)隔离入口，再初始化管理员。

### NAS 图形界面部署

复制 [v0.6.0 的 `deploy/docker-compose.yml`](https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.6.0/deploy/docker-compose.yml) 粘贴到 NAS 的 Docker Compose / 项目面板中点击部署即可。完整的群晖、绿联、威联通、飞牛图文步骤、数据卷升级与 FAQ 请查看 **[`deploy/README.md`](deploy/README.md)**。

> **访问提示**：浏览器打开 `http://<NAS的IP>:15173`（例如 `http://192.168.1.100:15173`）。部署在 NAS 或远程服务器上时，**请务必将 `<NAS的IP>` 替换为设备实际局域网 IP 或域名，不要使用 `localhost`**。

### 开发者源码启动

```bash
git clone https://github.com/stone16/Invoice-Manager.git
cd Invoice-Manager
docker compose up -d --build
```

| 服务 | NAS / 单镜像部署 | 开发者源码模式 |
|---|---|---|
| Web 界面 | `http://<NAS的IP>:15173` | `http://localhost:15173` |
| API 文档（Swagger） | `http://<NAS的IP>:15173/docs` | `http://localhost:18080/docs` |
| 健康检查 | `http://<NAS的IP>:15173/api/health` | `http://localhost:18080/api/health` |

---

部署管理员可以按[部署指南](deploy/README.md#启用本地登录)启用本地账号登录。管理员、记账员和只读账号共用一本账，原有部署在启用前仍保持匿名访问。

以下为本地登录验收截图，账号与发票均为合成资料。

![本地登录页](https://github.com/user-attachments/assets/a28c1124-0f5a-4214-a6cf-de55799d750f)

![用户管理中的管理员、记账员和只读账号](https://github.com/user-attachments/assets/d3d8d50e-1354-42c4-b2fe-403ba0916ba7)

### 本地开发登录

使用 Docker Compose 2.24.4 或更新版本。先确认叠加后的三个发布端口都只绑定回环地址。

```bash
docker compose -f docker-compose.yml -f compose.auth-dev.yml config --format json | python3 -c 'import json,sys; d=json.load(sys.stdin); b=[(s,p.get("host_ip")) for s,v in d["services"].items() for p in v.get("ports",[])]; assert len(b)==3 and all(ip=="127.0.0.1" for _,ip in b),b; print("loopback OK:",b)'
docker compose -f docker-compose.yml -f compose.auth-dev.yml up -d
docker compose -f docker-compose.yml -f compose.auth-dev.yml exec backend python -m app.cli bootstrap-admin <用户名>
docker compose -f docker-compose.yml -f compose.auth-dev.yml restart backend
```

打开 `http://localhost:15173` 登录。开启认证的开发环境应保持回环绑定。

如需在源码模式复现单点登录，按[本机 OIDC 开发指南](deploy/oidc-dev/README.md)启动 Keycloak 和应用，使用合成账号完成验证和清理。

## 本地测试与端到端试跑

仓库测试分为 **L1 / L2 / L3** 三层，以下命令均在**仓库根目录**执行；全部使用 **100% 合成占位发票数据**，不依赖任何真实发票或第三方大模型 API Key。

### 当前已可测范围

- **已覆盖**：`packages/invoice-core` 纯 Python 内核单测（L1）、`backend` 接口/配置/报销集/安全边界单测（L2）、以及合成数电发票的本地脚本与 Docker 全链路 HTTP 闭环（健康检查 → 上传 → 解析 → 查询 → CSV / Excel 导出，L3）。
- **命令行**：使用合成 PDF、OFD、XML 和 ZIP 验证安装、批内查重、归档、报销单和四种 A4 拼版。

### 本地批量整理

在仓库根目录执行。使用 Python 3.10–3.13，macOS 需要 13 或更高版本。首次安装下载依赖，批处理在本地运行。

```bash
python3 -m venv /tmp/im-cli-venv
/tmp/im-cli-venv/bin/python -m pip install ./packages/invoice-core
/tmp/im-cli-venv/bin/python scripts/smoke_invoice_cli.py
/tmp/im-cli-venv/bin/invoice-cli batch ./发票文件夹 --out ./本批整理 --summary-json
```

Windows 使用 `.venv\Scripts\python.exe` 和 `.venv\Scripts\invoice-cli.exe`，创建虚拟环境时将目标改为 `.venv`。合成试跑使用临时目录，可加 `--out-root` 保留试跑文件。

- 支持同批传入多个文件夹或 PDF、XML、OFD、ZIP 文件。文件夹读取第一层，ZIP 内可读取子目录和嵌套归档。支持数电 XML 和带可读取发票 XML 的 OFD。扫描 PDF 缺少可提取字段时，问题清单提示人工补录。
- 输出目录须是新目录，且位于输入文件夹之外。其中包含按科目和序号归档的原件、三页签报销单 `报销单.xlsx`、批次明细 `报告.json`，以及有可渲染 PDF 时的打印卷。默认用 200 DPI、2 合 1，每卷最多 100 页。用 `--layout 1up|2up|3up|4up|none`、`--dpi` 和 `--max-pages-per-file` 调整。仅含 XML 或 OFD 的票据保留原件并标记 `PRINT_UNAVAILABLE`。PDF 部分页面渲染失败时，保留已生成页并标记 `PRINT_RENDER_FAILED`。
- 20 位票号相同的不同格式共享序号，批次总额只计一次。内容完全相同或票号与格式都相同的原件进入问题清单。支持 `--buyer`、`--buyer-tax-id`、`--max-age-days` 和 `--max-amount` 校验。用 `--rules` 传入科目到关键词数组的 JSON 映射。用 `--name-template` 自定义归档名，模板须以序号占位符开头。用 `--no-rename` 在序号后保留原文件名。
- 终端输出只含批次汇总、问题码和输出目录。逐张字段和原件路径保存在该目录。退出码 `0` 表示完成，`2` 表示已生成报告且有错误项，`1` 表示命令运行失败。查重仅覆盖本批次。
- 每件原件或归档条目最多 10 MiB。批次最多计入 500 个输入及归档条目、500 MiB 展开数据和 3 层归档，OFD 自身计作一层。归档路径、文件类型或 XML 安全校验失败时，该归档整包拒绝。
- 网页上传支持 XML、OFD 和 ZIP。同一次上传请求内，同票不同格式复用第一份原件的入库记录。ZIP 上传可在队列中展开为多张票。XML 和 OFD 原件可从详情页下载，网页报销集的合并 PDF 和三件套导出需要 PDF 或图片原件。对隔离的本地 API 可运行 `scripts/smoke_invoice_cli.py --api-url http://127.0.0.1:18080` 验证真实上传和自动清理。

### L1：纯 Python 内核单测（零 Docker / 零 DB / 零 PaddleOCR）

仅需 Python 3.10–3.13，在仓库外创建干净虚拟环境即可验证 `packages/invoice-core`：

```bash
python3 -m venv /tmp/im-l1-venv
/tmp/im-l1-venv/bin/pip install -e ./packages/invoice-core pytest
/tmp/im-l1-venv/bin/pytest packages/invoice-core/tests -v
```

覆盖字段提取、红字负数票据解析、安全归档解析、双引擎对账、PDF 文本提取与并发渲染、查重与异常校验、CLI 子进程隐私边界、Excel / PDF 导出和核心包轻量依赖隔离。

### L2：后端单测与兼容层验证

#### 方式一：Docker 容器运行（推荐，与 GitHub Actions CI 一致）

无需在宿主机安装 `paddlepaddle`，跨 macOS / Linux / Windows 均可一键复现：

```bash
docker build --target backend -t invoice-manager:local-test .
docker run --rm invoice-manager:local-test python -m pytest -v
```

预期输出摘要：`67 passed`（覆盖配置持久化与密钥安全边界、11 个模型预设与连通性校验、工作台汇总与演示数据接口、报销集与三件套导出、SPA 路由与健康检查降级）。如需在同一镜像内复验内核单测，可追加：

```bash
docker run --rm invoice-manager:local-test python -m pytest /packages/invoice-core/tests -v
```

#### 方式二：本机 venv 直跑（备选）

若本机已使用 Python 3.11 并安装完 `backend/requirements.txt` 与 `-e ./packages/invoice-core`，可直接执行：

```bash
cd backend && pytest tests -v
```

### L3：全合成假发票端到端试跑

#### L3(a) 纯 Python 一行命令试跑（零 Docker）

复用 L1 干净虚拟环境，运行内置合成发票脚本 [`scripts/smoke_local_e2e.py`](scripts/smoke_local_e2e.py)：

```bash
/tmp/im-l1-venv/bin/python scripts/smoke_local_e2e.py
```

脚本会在内存中生成一份标准电子普通发票文字层样例（全部采用占位值，不含真实税号、发票号或抬头），自动校验文字层提取、全字段解析与首页 PNG 渲染。预期输出摘要：

```text
[L3-core] PASS | pdf=3260B | text=266 chars | render=1190x1684 PNG (68215B)
[L3-core] fields | invoice_number=00000000000000000001 | issue_date=2025-11-05 | buyer=示例买方科技有限公司 | seller=示例卖方服务有限公司 | amount=1000.00 | tax=60.00 | total=1060.00
```

如需将合成 PDF 或渲染 PNG 落盘检查，可附加 `--output-pdf /tmp/sample-invoice.pdf --output-png /tmp/sample-page1.png`。

#### L3(b) 本地 Docker 全链路 HTTP 闭环

使用独立 Compose 项目名隔离数据卷与网络，向真实 `db` + `backend` 服务跑通「健康检查 → 上传合成 PDF → 轮询解析结果 → 列表/详情查询 → CSV & Excel 内容校验 → 自动清理记录」（注意：`docker-compose.yml` 固定了 `container_name` `invoice_db` / `invoice_backend`，若本机已有正在运行的开发栈或同名容器，请先停止，或按下方排障提示通过 override 文件重置容器名与端口避免冲突）：

```bash
# 1. 启动后端与 PostgreSQL（独立数据卷与网络）
docker compose -p invoice-e2e-smoke up -d --build backend

# 2. 等待健康检查返回 200
curl --retry 15 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:18080/api/health

# 3. 跑通 HTTP 端到端闭环（验证后自动删除测试记录；如需保留可加 --keep-record）
/tmp/im-l1-venv/bin/python scripts/smoke_local_e2e.py --api-url http://127.0.0.1:18080

# 4. 清理测试容器、临时卷、本次构建镜像与临时 venv
docker compose -p invoice-e2e-smoke down -v --rmi local
rm -rf /tmp/im-l1-venv
# 可选：如已执行 L2，也可一并清理本地测试镜像
docker image rm invoice-manager:local-test
```

预期输出摘要（其中 `excel` 体积含时间戳元数据，约 5.5 KB，存在数个字节浮动属正常现象）：

```text
{"status":"ok","database":"healthy","service":"发票管理系统"}
[L3-core] PASS | pdf=3260B | text=266 chars | render=1190x1684 PNG (68215B)
[L3-core] fields | invoice_number=00000000000000000001 | issue_date=2025-11-05 | buyer=示例买方科技有限公司 | seller=示例卖方服务有限公司 | amount=1000.00 | tax=60.00 | total=1060.00
[L3-api ] PASS | url=http://127.0.0.1:18080 | id=1 | status=已确认 | list_total=1 | csv=460B | excel=5540B | cleaned_up=True
```

### 排障提示

- **Python 版本与 venv 隔离**：L1 支持 Python 3.10+，建议始终在仓库外临时目录（如 `/tmp/im-l1-venv`）建虚拟环境；L2 因 `backend/requirements.txt` 锁定了 `paddlepaddle==2.6.2`（macOS ARM64 / Python 3.12+ 宿主机通常无对应 wheel），建议优先使用 Docker 容器方式运行。
- **首次启动等待健康检查**：PostgreSQL 初始化与 `uvicorn` 建表需要数秒；若启动后立刻访问 `/api/health` 出现连接重置，等待 3–10 秒重试或运行 `docker compose -p invoice-e2e-smoke ps` 确认状态为 `healthy`。
- **端口或容器名冲突**：`docker-compose.yml` 默认占用 `5435`（DB）、`18080`（Backend）、`15173`（Frontend）并带有固定 `container_name`（`invoice_db` / `invoice_backend`）。若宿主机端口已被占用或已有开发栈运行，可先停止现有栈，或创建临时 override 文件覆盖容器名与端口后启动，并同步调整 `curl` 健康检查 URL 与 `--api-url`。
- **数电 PDF 与图片识别差异**：`smoke_local_e2e.py` 生成的合成数电 PDF 带完整文字层，后端直接通过 `pdfplumber` 快速解析，**不会触发 PaddleOCR 模型下载，也无需配置 LLM Key**；若上传扫描件 PDF 或 JPG/PNG 图片，首次会自动下载 PaddleOCR 中文模型（详见 [`deploy/README.md`](deploy/README.md)）。

---

## 目录结构

```text
Invoice-Manager/
├── packages/invoice-core/     # 纯 Python 发票内核（PDF 文本提取、解析、对账、风控查重、Excel/PDF 导出）
├── backend/                   # FastAPI 异步后端（PostgreSQL、PaddleOCR、多模型适配、报销集与 REST API）
├── frontend/                  # React 18 + TypeScript 前端（印鉴账本 / 暗房审票双主题工作台）
├── deploy/                    # NAS / 单镜像生产部署编排（docker-compose.yml 与中文部署指南）
├── docs/assets/               # 新版实跑截图与 GitHub Social Preview 名片图
├── scripts/                   # 合成发票本地端到端试跑脚本（smoke_local_e2e.py）
├── Dockerfile                 # 多阶段单镜像构建（web → backend → app）
└── docker-compose.yml         # 开发者本地源码编排
```

---

## 常见问题

<details>
<summary><b>Q：不配置大模型 API Key 能正常使用吗？</b></summary>

可以。默认就是**纯本地 OCR 模式**——数电 PDF 直接提取矢量文字层，图片和扫描件用本地 PaddleOCR 识别，无需联网调用任何外部大模型。需要更稳的模糊票面识别与双引擎交叉校验时，再在「引擎与设置」中填入国内或海外模型 Key 即可。
</details>

<details>
<summary><b>Q：支持哪些格式与发票类型？</b></summary>

支持 **PDF、JPG、PNG** 批量上传，重点针对中国**数电发票（全电发票）、增值税电子普通发票、增值税电子专用发票**优化，自动识别红字/负数发票并保留负号。
</details>

<details>
<summary><b>Q：数据存在哪里？隐私安全吗？</b></summary>

全部票据记录、原始文件和配置都保存在你自己的 Docker 卷（PostgreSQL 与本地持久卷 `/data`）中。纯离线模式下数据完全不出本机；开启 AI 视觉模型后，仅在识别时将对应发票发往你所选的模型服务商。
</details>

<details>
<summary><b>Q：老旧 x86 NAS（如 J4125 / N5105）可以运行吗？</b></summary>

可以部署并正常解析**数电 PDF 发票**（直接读取矢量文字层，不依赖 CPU AVX 指令集）。如果老旧无 AVX 的 x86 设备需要识别手机拍照或扫描件图片，详情与限制请参考 [`deploy/README.md`](deploy/README.md) 中的常见问题章节。ARM64 NAS（如群晖 / 绿联 ARM 机型、树莓派、Apple Silicon）不受此限制。
</details>

---

## 路线图

- [x] **v0.1 – v0.3**：PaddleOCR 识别、基础双源比对、Docker 化与早期界面迭代
- [x] **v0.4.0**：单镜像多架构 NAS 3 步部署、11 个国内外模型预设 + 纯离线模式、印鉴账本 / 暗房审票双主题工作台、原件 ↔ 字段空间联动校对、20 位票号精确防重、报销集与 3-Sheet Excel / 合并 PDF / 规范命名 ZIP 一键导出
- [x] **v0.5.0**：可选本地登录与三种账本角色，固定版本的 NAS 部署模板
- [x] **v0.6.0**：可选企业 OIDC 单点登录与 SSO 账号治理，默认关闭，启用前须通过完整部署验收（[部署说明](deploy/README.md#开启-oidc)）
- [ ] **下一阶段**：OFD / 数电 XML / ZIP 压缩包批量导入
- [ ] **下一阶段**：命令行批量工具（`invoice-cli`），支持整文件夹一键解析、查重与报销打包
- [ ] **规划中**：审批流与更多票据类型适配

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源，可自由使用、修改与商业部署，请保留原始版权声明。

欢迎通过 [Issues](../../issues) 反馈问题或提出需求；如果这个项目帮你在月底少加了一小时班，欢迎点一颗 ⭐ Star！
