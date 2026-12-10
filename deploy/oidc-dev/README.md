# 本机 OIDC 开发环境

在仓库根目录的同一个终端执行以下步骤。需要 Docker Compose 2.24.4 或更新版本、`curl` 和 `jq`。这套配置使用 HTTP 回环地址和公开的合成测试口令，仅供本机源码开发。部署 OIDC 请使用[部署指南](../README.md#开启-oidc)，生产必须使用 HTTPS。

## 1. 检查端口和渲染配置

确认宿主机的 8180、5435、18080、15173 空闲，下面的两个 Compose 项目名与网络名也未被使用。可以给项目名和共享网络名换一个独立后缀。浏览器 URL 必须使用下面指定的 `localhost` 和固定端口，才能与 issuer 和回调 URI 匹配。

```sh
export OIDC_DEV_NETWORK=im-oidc-dev
export KC_BOOTSTRAP_ADMIN_PASSWORD=dev-only-bootstrap-123
export OIDC_CLIENT_SECRET=dev-only-client-secret

idp() { docker compose -p im-kc-dev -f deploy/oidc-dev/compose.yaml "$@"; }
app() { docker compose -p im-app-oidc-dev -f docker-compose.yml -f deploy/oidc-dev/compose.backend-overlay.yml "$@"; }

idp config --format json | jq -e '
  [.services[].ports[]? | [.host_ip, .published, .target]] ==
  [["127.0.0.1", "8180", 8080]]'
app config --format json | jq -e '
  [.services[].ports[]? | [.host_ip, .published, .target]] | sort ==
  ([["127.0.0.1", "5435", 5432], ["127.0.0.1", "18080", 18080],
    ["127.0.0.1", "15173", 15173]] | sort)'
```

两条检查都应输出 `true`。叠加文件清除基础配置的固定容器名，由 Compose 按项目命名容器。渲染结果含合成客户端 secret，以上命令只输出端口检查结果。

## 2. 启动 Keycloak 并验证两侧 discovery

```sh
docker network create "$OIDC_DEV_NETWORK"
idp up -d --wait
issuer=http://localhost:8180/realms/invoice-dev
discovery=/realms/invoice-dev/.well-known/openid-configuration

check_discovery() {
  jq -e --arg issuer "$issuer" --arg back "$1" '
    .issuer == $issuer and
    .authorization_endpoint == ($issuer + "/protocol/openid-connect/auth") and
    .token_endpoint == ($back + "/realms/invoice-dev/protocol/openid-connect/token") and
    .jwks_uri == ($back + "/realms/invoice-dev/protocol/openid-connect/certs")'
}

curl --noproxy '*' -fsS "http://localhost:8180$discovery" |
  check_discovery http://localhost:8180
docker run --rm --network "$OIDC_DEV_NETWORK" curlimages/curl:8.11.1 \
  -fsS "http://keycloak:8080$discovery" | check_discovery http://keycloak:8080
```

默认地址池耗尽时，创建网络可加 `--subnet <本机未使用的网段>`。若应用项目的默认网络也遇到同样问题，可在仓库外的临时 Compose 文件中为 `networks.default.ipam.config` 设置另一个未使用的网段，并把该文件作为 `app` 函数的最后一个 `-f` 参数。

## 3. 启动应用并开启登录

两侧 discovery 均检查通过后继续。Keycloak 和后端共享上一步创建的网络，数据库和前端留在应用项目的默认网络上。

```sh
app up -d --build --wait
idp port keycloak 8080
app port db 5432
app port backend 18080
app port frontend 15173
app exec backend python -m app.cli bootstrap-admin dev-local-admin
app restart backend
```

四个端口都应显示 `127.0.0.1`。为本地管理员输入单独的合成口令。等待 `curl --noproxy '*' -fsS http://localhost:15173/api/auth/state` 返回 `enabled: true`、`oidc: true`。

## 4. 用合成账号登录

在 Chrome 或 Firefox 打开 [http://localhost:15173](http://localhost:15173)，点击「用公司账号登录」。每个账号用独立浏览器会话，或先清除应用和 Keycloak 两个站点的会话再换账号。四个合成账号统一使用口令 `Dev-Only-Login-123!`。

| Keycloak 账号 | 预期结果 |
| --- | --- |
| `dev-admin` | 登录为管理员 |
| `dev-bookkeeper` | 登录为记账员 |
| `dev-viewer` | 登录为只读用户 |
| `dev-no-group` | 显示统一失败提示，无应用会话，也不新增用户。该账号无组，邮箱未验证 |

登录后可在同一浏览器打开 `http://localhost:15173/api/auth/state` 查看角色。用管理员查看用户管理可核对三个 OIDC 账号。

## 5. 清理

只对上述专用项目执行。以下命令会删除本次合成数据库、应用开发卷和 Keycloak 容器。

```sh
app down -v
idp down -v
docker network rm "$OIDC_DEV_NETWORK"
app ps -a
idp ps -a
docker network ls --filter "name=^$OIDC_DEV_NETWORK$"
unset OIDC_DEV_NETWORK KC_BOOTSTRAP_ADMIN_PASSWORD OIDC_CLIENT_SECRET
```

两个项目均应无容器，共享网络应消失。清除本次浏览器会话及使用过的临时 Compose 文件。
