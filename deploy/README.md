# NAS / Docker 免构建部署指南

面向普通用户与 NAS 用户的极简部署方案：**无需下载源码、无需手工建 `.env`、只需 2 个容器和 1 个端口**，同时支持 x86_64（`linux/amd64`）与 ARM64（`linux/arm64`）设备。

## 准备工作

- 一台已安装 Docker 的 NAS 或电脑（绿联、群晖、威联通、飞牛 fnOS、Linux、macOS、Windows 均可）
- 约 **3 GB** 可用磁盘空间（应用镜像 + 数据库 + OCR 模型缓存）

---

## 第一步：在 NAS 中粘贴 Compose 启动

复制 [`deploy/docker-compose.yml`](./docker-compose.yml) 的全部内容，按你所用 NAS 系统执行以下 3–4 步即可：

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
curl -fsSLO https://raw.githubusercontent.com/stone16/Invoice-Manager/main/deploy/docker-compose.yml
docker compose up -d
```

> 默认镜像标签为 `:latest`（随正式 Release 发布）。如果想体验 `main` 分支最新开发版，启动前设置 `INVOICE_IMAGE=ghcr.io/stone16/invoice-manager:edge` 即可。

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

**升级到新版本**：
- **NAS 图形界面**：在「项目 / Compose」中找到 `invoice-manager`，点击 **更新 / 重新拉取镜像并重建** 即可。
- **命令行**：
  ```bash
  docker compose pull && docker compose up -d
  ```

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
- 若维护者已开启 Docker Hub 同步，可将 `image:` 替换为对应的 Docker Hub 镜像地址（或设置环境变量 `INVOICE_IMAGE=<namespace>/invoice-manager:latest`）。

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
