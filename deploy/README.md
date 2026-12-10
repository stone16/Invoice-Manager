# NAS / Docker 免构建部署指南

面向普通用户与 NAS 用户的极简部署方案：**无需下载源码、无需手工建 `.env`、只需 2 个容器和 1 个端口**，同时支持 x86_64（`linux/amd64`）与 ARM64（`linux/arm64`）设备。

## 准备工作

- 一台已安装 Docker 的 NAS 或电脑（绿联、群晖、威联通、飞牛 fnOS、Linux、macOS、Windows 均可）
- 约 **3 GB** 可用磁盘空间（应用镜像 + 数据库 + OCR 模型缓存）

---

## 第一步：选择版本并启动

| 用途 | Compose 模板 | 应用镜像（`INVOICE_IMAGE`） |
| --- | --- | --- |
| 常规安装（支持本地登录和可选 OIDC） | [v0.6.0](https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.6.0/deploy/docker-compose.yml) | `ghcr.io/stone16/invoice-manager:0.6.0` |
| v0.5.0 回退（支持本地登录） | [v0.5.0](https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.5.0/deploy/docker-compose.yml) | `ghcr.io/stone16/invoice-manager:0.5.0` |
| v0.4.0 回退（无本地登录） | [v0.4.0](https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.4.0/deploy/docker-compose.yml) | `ghcr.io/stone16/invoice-manager:0.4.0` |

初始访问为匿名模式，仅在可信内网使用，勿将端口转发到公网。需要账号或曾启用登录的部署，请在完成下文的登录验收前关闭普通入口。v0.4.0 无本地登录，回退时保持维护隔离。

### 在 NAS 中粘贴 Compose 启动

复制 [v0.6.0 的 `deploy/docker-compose.yml`](https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.6.0/deploy/docker-compose.yml) 的全部内容，按以下步骤部署。模板默认使用 `0.6.0`，已有 `INVOICE_IMAGE` 时优先使用该值。已有项目请走下方升级流程。

### 绿联 UGOS Pro
1. 打开 **Docker** 应用，切换到左侧 **项目**。
2. 点击 **创建**，填写项目名称（如 `invoice-manager`）并选择存放路径。
3. 将 `deploy/docker-compose.yml` 的内容粘贴到 Compose 配置框中。
4. 点击 **立即部署**，等待镜像拉取并启动完成。

### 群晖 Synology（Container Manager）
1. 打开 **Container Manager**，进入 **项目** → 点击 **新增**。
2. 填写项目名称（如 `invoice-manager`）与路径，来源选择 **创建 docker-compose.yml**。
3. 粘贴 `deploy/docker-compose.yml` 的内容并点击 **下一步**。
4. 确认后点击 **完成**，等待两个容器均为运行且健康状态。

### 威联通 QNAP（Container Station）
1. 打开 **Container Station**，进入 **应用程序** → 点击 **创建**。
2. 输入应用程序名称（如 `invoice-manager`）。
3. 在 YAML 编辑器中粘贴 `deploy/docker-compose.yml` 的内容。
4. 点击 **创建**，等待拉取镜像并启动完成。

### 飞牛 fnOS
1. 打开 **Docker** 应用，进入 **Compose** → 点击 **新增项目**。
2. 填写项目名称与存放路径，选择 **创建 docker-compose.yml**。
3. 粘贴 `deploy/docker-compose.yml` 的内容，勾选 **创建项目后立即启动**。
4. 点击 **完成**，等待容器启动完成。

### 命令行一键启动（Linux / macOS / Windows）

```bash
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/stone16/Invoice-Manager/v0.6.0/deploy/docker-compose.yml &&
  docker compose up -d
```

在新目录执行以上命令。Windows PowerShell 使用 `curl.exe` 下载，确认成功后再启动。

---

## 第二步：访问界面与首次使用

- **Web 界面**：`http://<NAS的IP>:15173`（例如 `http://192.168.1.100:15173`）
- **API 文档（Swagger）**：`http://<NAS的IP>:15173/docs`
- **健康检查**：`http://<NAS的IP>:15173/api/health`

> ⚠️ **注意**：如果部署在 NAS 或远程服务器上，**请务必把地址中的 `<NAS的IP>` 换成 NAS 的局域网 IP 或域名，不要使用 `localhost`**（`localhost` 指的是你当前打开浏览器的电脑本身）。

### 纯 OCR 与 LLM 双源验证
- **开箱即用（纯 OCR）**：不配置任何大模型 API Key 也可以直接上传发票。数电 PDF 发票会直接读取内嵌文字层，速度极快；图片或扫描件会自动下载中文 PaddleOCR 模型并识别。
- **配置 LLM（可选增强）**：点击左侧边栏 **设置** → 选择模型提供商并填入 API Key → 先点 **测试配置** → 通过后点 **保存配置**。配置会自动写入容器持久卷 `/data/.env`，**重启或升级容器后不会丢失**。

---

## 数据持久化与升级

所有重要数据均保存在 3 个 Docker 卷中，不会随容器更新丢失：
- `db_data`：PostgreSQL 数据库（发票记录与原始文件）
- `app_data`：挂载到 `/data`，保存通过界面配置的 LLM 密钥（`/data/.env`）
- `ocr_models`：挂载到 `/root/.paddleocr`，缓存 PaddleOCR 模型文件

### 升级到指定版本

请在 Bash 中执行下列维护步骤。Windows 用户可使用已配置 Docker CLI 的 WSL Bash，或 SSH 登录部署主机后使用 Bash。

1. 在原 Compose 项目目录操作，沿用项目名、原有覆盖文件、`.env`、端口和三个命名卷。按上表或目标版本的发布说明下载对应模板到单独文件，比较后合入现有配置。记录原 Compose 配置和当前容器的镜像标签、镜像 ID 与仓库 digest（先用 `docker compose ps -q app` 取容器 ID，再用 `docker inspect` 和 `docker image inspect` 查看）。保存原 digest，避免日后回退时拉到已变动的标签。
2. 按「接入 HTTPS 与维护隔离」关闭代理入口并阻断应用端口的直接访问，确认普通用户无法进入，再运行 `docker compose stop app`。从原项目目录运行 `docker compose exec -T db pg_dump -U postgres -Fc invoice_db > "$backup_dir/invoice_db_before_upgrade.dump"`，其中 `backup_dir` 指向预先准备的仅运维可读目录。检查导出成功，再用 `docker compose exec -T db pg_restore --list < "$backup_dir/invoice_db_before_upgrade.dump"` 核对归档包含发票数据。发票原件在数据库中，随备份一起保存。可在隔离的临时数据库恢复归档，核对记录数并抽查附件内容。另备份 `/data` 卷和项目 `.env`，确认可读取备份并限制访问，其中可能有密钥。
3. 把 `INVOICE_IMAGE` 设为目标版本的完整镜像名并保存在项目环境中。若原有项目已显式配置此变量，请更新原配置，也检查终端导出的同名变量和 NAS 环境有没有覆盖它。将 app 原有的端口映射替换为 `127.0.0.1:15999:18080`。运行 `docker compose config` 查看合并后的完整配置，确认 `services.app.image` 为目标镜像，`services.app.ports` 只有一项（`host_ip: 127.0.0.1`、`published: "15999"`、`target: 18080`），且 db 没有发布端口。确认后运行 `docker compose pull app` 和 `docker compose up -d --no-deps app`。
4. 在维护入口检查容器实际镜像及 OCI revision、`/api/health`、发票条目和原件下载。保持代理普通入口关闭，从另一台机器确认代理仍只提供维护响应或无法连接，且应用端口不可直连。已启用登录的实例还需经维护入口验证匿名读账本返回 401、各角色仍按原权限访问。验收后恢复应用原有的安全端口映射，用 `docker compose up -d --no-deps --force-recreate app` 重建容器。若使用宿主机代理，先用 `docker compose port app 18080` 核对实际绑定与代理配置的回环地址和端口一致，再恢复代理路由，并从另一台机器复核代理健康、直连受阻和已启用的登录边界。NAS 上也可在同一项目更新应用镜像并重建 app，沿用相同的备份与验证步骤。

从 v0.5.0 升级到 v0.6.0 时，保留上面核验过的升级前备份和原镜像 digest，先以默认关闭 OIDC 的配置完成升级。已启用本地登录的实例应在维护入口验证本地管理员可登录。需要 SSO 时，再按[开启 OIDC](#开启-oidc)单独验收。

### 回退版本

从 v0.6.0 回退到 v0.5.0 或更早版本时，按[回滚 OIDC](#回滚-oidc)恢复升级前备份并清空会话。以下镜像切换步骤适用于其余回退场景。

先关闭普通入口并停写，应用仅发布到维护回环端口。恢复原 app 的其他配置，把 `INVOICE_IMAGE` 指向记录的原镜像（优先用实际记录的仓库 digest，例如 v0.4.0 为 `ghcr.io/stone16/invoice-manager@sha256:4a72763514b089edc3951e53629bc9bba3bf99900c45c5a320d4c54d1905a66b`），按升级步骤用 `docker compose config` 核对镜像和唯一的维护回环映射，再拉取并只重建 app。先用现有卷验证镜像版本、健康、票据和原件是否兼容。只有旧版无法读取当前数据或升级破坏数据时，才按后文恢复备份。覆盖前另存停写后的数据库和附件，评估并保留升级后新增的数据。

v0.4.0 历史模板自身仍默认 `latest`，使用它时务必显式设置上表中的 `INVOICE_IMAGE` 或对应 digest。若回退版本没有本地登录，保持代理普通入口关闭，应用仅发布到维护回环端口。恢复普通流量前，先回升到登录版并完成权限验收，或使用能强制执行等效角色权限的外置认证与授权层。

## 启用本地登录

使用上表的 `0.6.0` 镜像与对应模板，先运行 `docker compose config --images` 核对 app 镜像。初始化前应用仍允许匿名访问，须先按下文隔离。启用登录后，所有人共用一本账。管理员管理账号、识别引擎和演示数据。记账员可以上传、编辑和删除账本记录。只读账号可以查询、查看原件和导出完整账本。发票的「归属人」仍是筛选标签。

### 接入 HTTPS 与维护隔离

在 `app.environment` 配置外部访问源，例如 `PUBLIC_BASE_URL: https://invoice.example.com`。使用 HTTPS 反向代理，保留这些请求的 `Origin`。宿主机上的代理应指向 `127.0.0.1:15173`，应用的 Compose 映射改为 `127.0.0.1:15173:18080`。与代理同网络的应用可不发布宿主机端口。数据库端口应始终留在容器网络内。

每次初始化、升级、回滚、回升或恢复备份前，先停用代理上的应用路由或改为静态维护页。从另一台机器访问 `https://invoice.example.com/api/health`，确认只收到维护响应或连接失败，之后才能停止应用。维护期间应用仅映射到代理未配置的 `127.0.0.1:15999:18080`，代理入口在每次启动和重启时都保持关闭。受信运维可通过宿主机访问，或使用 SSH 隧道 `ssh -L 15999:127.0.0.1:15999 <部署主机>`。

维护时验证登录，在宿主机建立独立的临时 HTTPS 监听，例如 `127.0.0.1:19443`。使用原域名的有效证书并转发到 `127.0.0.1:15999`。代理的普通入口继续关闭。用 `curl --noproxy '*' --connect-to 'invoice.example.com:443:127.0.0.1:19443'` 访问原来的 `https://invoice.example.com/api/…`，保留域名校验、Origin 和 Secure Cookie 行为。为管理员和验收账号分别使用内存中的 Cookie 会话，结束后登出并撤下临时监听。

### 首次启用或从旧版升级

1. 关闭代理入口并从另一台机器验证，再运行 `docker compose stop app`。
2. 按「升级到指定版本」记录原镜像和配置，备份并验证数据库（含原件）及 `/data` 卷。全新部署若还没有任何数据，可跳过备份。
3. 选用登录版镜像，填写 `PUBLIC_BASE_URL`，应用仅发布到维护端口。全新项目运行 `docker compose up -d`。已有项目运行 `docker compose pull app` 和 `docker compose up -d --no-deps app`。检查维护端口健康和代理入口仍关闭。
4. 在部署终端运行 `docker compose exec app python -m app.cli bootstrap-admin <用户名>`，交互输入两次密码。命令成功后运行 `docker compose restart app`，让启动时的跨源访问设置生效。
5. 访问维护端口，确认 `/api/health` 返回 200，匿名读取 `/api/invoices` 返回 401。经临时 HTTPS 入口用管理员创建临时只读账号，再用独立会话登录此账号。先确认读取账本返回 200，再确认上传返回 403。用管理员禁用该账号。检查同一主机其他端口的 Origin 发起写请求返回 403，且来自 `http://localhost:3000` 的跨源预检不允许携带凭据。从另一台机器再次确认维护期间无法经代理进入应用。
6. 将应用恢复到正常代理 upstream，用 `docker compose up -d --no-deps --force-recreate app` 重新创建容器，用 `docker compose port app 18080` 核对预期回环端口，再启用代理路由。从另一台机器验证直连应用端口失败，经 HTTPS 访问健康检查返回 200，匿名读取账本返回 401。

启用后请刷新浏览器再登录。脚本向 `POST /api/auth/login` 提交 JSON 字段 `username`、`password`，在后续请求保留返回的 `im_session` Cookie。登录以及写请求都需发送 `X-Requested-With: invoice-manager`，脚本可省略 `Origin`。配置过 `LLM_CONFIG_TOKEN` 的部署在配置、停用或测试新识别配置时仍需提供该口令，并使用管理员会话。会话有效期为七天。若反向代理后的请求显示同一来源 IP，登录限流会由这些请求共享。审计记录的 IP 仅供参考。

### 恢复管理员、回滚与回升

忘记管理员密码时，在部署终端执行 `docker compose exec app python -m app.cli reset-admin <用户名>`。命令会恢复或创建启用的管理员，并吊销该账号原有会话。

回滚到旧镜像时按「回退版本」操作。v0.4.0 无本地登录，能访问该版本的人都拥有完整账本权限。普通 VPN 只限制网络接入。

回升或从备份恢复时，先关闭代理入口并验证，再停止应用。若要覆盖现库，先把停写后的现库另存为新归档，检查 `pg_dump` 执行成功并用 `pg_restore --list` 验证归档。保留现库归档与恢复源，再执行恢复。启动新镜像到维护端口，备份当前数据库，再执行 `docker compose exec db psql -U postgres -d invoice_db -c 'DELETE FROM user_sessions;'` 清空会话。如果恢复的库尚未启用登录，重新执行首次初始化流程。经临时 HTTPS 入口核对用户列表、账号角色、启用状态并验证访问边界，再恢复正常代理入口。

## 开启 OIDC

v0.6.0 支持可选的 OIDC 单点登录，默认关闭。仅在已完成本地登录初始化并通过 [生产门禁 K1–K12 与 N16](../docs/oidc-sso.md#52-keycloak-容器全链路) 后开启普通入口。保留一名可用的本地管理员。先按「接入 HTTPS 与维护隔离」关闭普通入口，通过有效证书接入 HTTPS，并限制应用端口为回环或代理私有网络。

1. 按 [厂商能力表与部署要求](../docs/oidc-sso.md#3-兼容性与适配点) 在单一 IdP 上创建机密 Web 客户端。允许 Authorization Code + PKCE S256 和 `client_secret_basic`，只登记 `https://invoice.example.com/api/auth/oidc/callback`（按实际域名及端口替换）。启用 ID Token 的组声明。生产 issuer、发现文档与授权、换票和 JWKS 端点均使用 HTTPS，发现地址由 issuer 推导。
2. 原始 Compose 模板只给容器注入 `app.environment` 中列出的变量。项目 `.env` 主要用于 Compose 插值，应用持久卷的 `/data/.env` 不能向进程注入 OIDC secret。可在部署目录保存以下叠加文件，或在 NAS 项目的 `app.environment` 配置同样的变量。由部署终端或 NAS 的受保护环境配置向容器提供 `OIDC_CLIENT_SECRET`。示例的空映射从 Compose 进程环境继承该变量。

   ```yaml
   # compose.oidc.yml
   services:
     app:
       environment:
         PUBLIC_BASE_URL: https://invoice.example.com
         OIDC_ENABLED: "true"
         OIDC_ISSUER: https://idp.example.com/realms/company
         OIDC_CLIENT_ID: invoice-manager
         OIDC_CLIENT_SECRET:
         OIDC_GROUPS_CLAIM: groups
         OIDC_ADMIN_GROUPS: /invoice-admins
         OIDC_BOOKKEEPER_GROUPS: /invoice-bookkeepers
         OIDC_VIEWER_GROUPS: /invoice-viewers
   ```

3. 在部署终端确认 secret 已注入 Compose 进程环境，然后只校验 Compose，避免打印解析后的完整配置。执行以下命令会重建 app 并应用容器环境，保留现有数据库和数据卷。

   ```sh
   test -n "${OIDC_CLIENT_SECRET:-}" &&
     docker compose -f docker-compose.yml -f compose.oidc.yml config -q &&
     docker compose -f docker-compose.yml -f compose.oidc.yml up -d --no-deps --force-recreate app
   docker compose -f docker-compose.yml -f compose.oidc.yml exec app python -m app.services.oidc_config --check
   ```

4. 在维护 HTTPS 入口验证 `GET /api/auth/state` 返回 `oidc: true` 并显示「用公司账号登录」。实际登录并检查会话 Cookie 的 Secure、HttpOnly、SameSite=Lax 和固定回调。组名区分大小写，多组用逗号分隔，匹配顺序为管理员、记账员、只读，无匹配组时拒绝登录。若配置缺项导致 app 启动失败，或发现失败后入口关闭，保持维护隔离，先按应急恢复处理。之后涉及 app 的 Compose 命令继续带上这两个 `-f` 参数。

### 应急恢复

把叠加文件的 `OIDC_ENABLED` 改为 `"false"`，带同一组 `-f` 参数执行 `docker compose up -d --no-deps --force-recreate app`。所有实例应先隔离再切换。确认 OIDC 路由 404、OIDC 旧会话 401、本地会话可用。如需恢复本地管理员，保持维护入口，从部署终端运行 `docker compose -f docker-compose.yml -f compose.oidc.yml exec app python -m app.cli reset-admin <本地用户名>`。`reset-admin` 只接受本地用户名。若输入恰好与 OIDC 显示名或 subject 相同且符合本地用户名格式，命令仍只恢复或创建同名本地账号。OIDC 身份及其会话不会被选作恢复目标。本地登录已初始化后由数据库状态控制。OIDC 管理员可启停 OIDC 账号，OIDC 角色来自公司组，本地凭证只能经本地管理员会话或宿主机应急入口管理。

本站登出只清除当前本站会话，IdP 登录态仍可能使下次登录免输密码。本站停用 OIDC 账号会立即吊销其本站会话。公司侧停用、移组和在途授权受 IdP 行为影响。有撤权时限要求的部署须实测 K8–K10。本站 OIDC 会话从签发起最多 12 小时，访问不会续期。

### 轮换 secret

在 IdP 生成新 secret，将部署进程的环境值换成新值并重建 app。通过临时 HTTPS 入口完成一次新登录，再在 IdP 作废旧值。若 IdP 只允许一个有效 secret，安排新登录的维护窗口。已有本站会话不依赖 IdP secret。疑似泄露时先在 IdP 作废旧值。部署配置和排查输出均应避免打印 secret 或回调查询串，HTTPS 代理的回调访问日志只记路径。

### 回滚 OIDC

仅停用 SSO 时按应急恢复保留同一镜像。从 v0.6.0 回退到 v0.5.0 等 OIDC 之前的版本时，按 [OIDC 备份恢复边界](../docs/oidc-sso.md#211-oidc-独有的安全风险) 先关 SSO、隔离应用到维护回环并停写，备份当前数据库和应用卷，再恢复已验证的升级前备份。恢复可能丢失升级后写入的数据，先评估影响。用记录的原镜像 digest 或上表中的固定版本选择回退镜像。使用登录版库时，在回退启动前和回升接流量前分别清空 `user_sessions`，沿用上节本地登录的恢复命令。经维护 HTTPS 验证匿名拒绝、本地角色和恢复状态后再开放。若旧版没有本地登录，普通入口保持关闭，直到回升并验证登录，或由外置层提供等效认证和权限。

---

## 常见问题（FAQ）

### 1. 端口 `15173` 已被占用怎么办？
在 Compose 文件的 `app.ports` 中把左侧宿主机端口改成其他空闲端口即可，例如改成 `8088`：
```yaml
ports:
  - "8088:18080"
```
保存后重建，改用 `http://<NAS的IP>:8088` 访问。

### 2. 拉取 `ghcr.io` 镜像慢或拉取失败？
- 可在 NAS 的 Docker 设置中配置网络代理或镜像加速源。
- 若维护者已开启 Docker Hub 同步，可将 `image:` 替换为对应的 Docker Hub 镜像地址（或设置环境变量 `INVOICE_IMAGE=<namespace>/invoice-manager:0.6.0`）。

### 3. PDF 电子发票能识别，但手机拍的图片 / 扫描件识别失败或进程崩溃？
这主要与 **x86 架构** 下部分老旧低功耗 NAS CPU（如 Intel J4125、N5105 等赛扬处理器）不支持 AVX 指令集有关，PaddlePaddle 预编译包在 x86 无 AVX 环境下执行图片 OCR 可能会报错或崩溃：
- **数电 PDF 发票不受 AVX 限制**：系统会优先通过 `pdfplumber` 直接读取 PDF 文字层，无需触发 PaddleOCR，在无 AVX 的 x86 设备上也可正常识别。
- **x86 无 AVX 设备的纯图片 / 扫描件识别受限**：当前版本图片 / 扫描件识别仍依赖本地 PaddleOCR，在 x86 平台上需要带 AVX 指令集的 CPU，后续版本将补齐无 AVX 降级方案。
- **ARM64 设备不受 AVX 限制**：ARM64 架构不存在 x86 AVX 概念，已实测可正常拉取运行镜像并执行数电 PDF 文本提取与图片 / 扫描件 OCR。

### 4. 忘记了设置的 `LLM_CONFIG_TOKEN` 管理员口令怎么重置？
- 如果口令写在 Compose 的 `environment` 中：直接修改或注释 `LLM_CONFIG_TOKEN` 一行，然后重建 `app` 容器。
- 如果口令写在持久卷 `/data/.env` 中：进入容器终端或执行以下命令清除该行后重启 `app`：
  ```bash
  docker compose exec app sh -c 'sed -i "/^LLM_CONFIG_TOKEN=/d" /data/.env'
  docker compose restart app
  ```

### 5. Docker 默认地址池用尽怎么办？

若新项目启动时报 `all predefined address pools have been fully subnetted`，先检查 `docker network ls`、`docker network inspect <网络名>` 和宿主机路由，选一个与现有 Docker 网络、局域网和 VPN 都不重叠的 CIDR。示例使用 `10.253.152.0/28`，请按现场检查结果替换为自己的可用 CIDR，再在本项目目录执行：

```sh
printf "%s\n" "networks:" "  default:" "    ipam:" "      config:" "        - subnet: 10.253.152.0/28" > compose.network.yml
docker compose -f docker-compose.yml -f compose.network.yml config
```

核对输出中的应用镜像和子网后启动项目。

```sh
docker compose -f docker-compose.yml -f compose.network.yml up -d
```

如果项目已有覆盖文件，请继续传入这些文件，再追加网络覆盖。后续命令沿用同一组 `-f`，并保持原项目名。

---

## 维护者说明：自动发布到 GHCR 与 Docker Hub

仓库已内置 [`.github/workflows/docker-publish.yml`](../.github/workflows/docker-publish.yml)，推送 `main` 分支会发布 `:edge` 与 `:sha-*`，推送 `v*` 标签会发布语义化版本与 `:latest` 多架构镜像（`linux/amd64` + `linux/arm64`）。

### GHCR（默认启用）
- 使用内置 `GITHUB_TOKEN` 自动推送至 `ghcr.io/stone16/invoice-manager`。
- **首次推送后务必检查**：在 GitHub Packages 中打开 `invoice-manager` → **Package settings** → 将可见性改为 **Public**，否则 NAS 用户匿名拉取会报权限错误。

### 开启 Docker Hub 自动推送（可选）
在 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中添加以下配置后，工作流会自动同步推送到 Docker Hub：

| 名称 | 类型 | 是否必填 | 说明 |
|---|---|---|---|
| `DOCKERHUB_ENABLED` | Variable | 启用时必填 | 设为 `true` 开启 Docker Hub 推送（默认关闭） |
| `DOCKERHUB_NAMESPACE` | Variable | 启用时必填 | Docker Hub 用户名或组织名（将推送至 `docker.io/<namespace>/invoice-manager`） |
| `DOCKERHUB_USERNAME` | Secret | 启用时必填 | Docker Hub 登录用户名 |
| `DOCKERHUB_TOKEN` | Secret | 启用时必填 | Docker Hub Access Token（Read/Write 权限，请勿使用登录密码） |
