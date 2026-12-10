# OIDC 单点登录：说明与上线设计（Issue #21）

- **状态**：设计候选，等维护者拍板。本文只写设计，不含功能代码，也不改一期（本地登录 + 三角色）的方案、代码和配置。
- **需求来源**：[Issue #21](https://github.com/stone16/Invoice-Manager/issues/21)：「希望能支持多角色登录和 OIDC 单点登录」。
- **冻结基线**：`main@3a590a681bdca4cfbb1ccd6f29bdeb5d80c7b3e8`。文中 `path:line` 都指这个提交，永久链接为 `https://github.com/stone16/Invoice-Manager/blob/3a590a681bdca4cfbb1ccd6f29bdeb5d80c7b3e8/<path>#L<line>`。
- **与一期的关系**：一期（本地账号、管理员 / 记账员 / 只读三角色、所有人共用一本账）独立推进，不依赖本文。本文反过来依赖一期提供的接口，这些接口目前**还没有落地**，文中一律标成「一期接口（依赖）」，不写行号。
- **核对日期**：2026-12-10。证据分五级，文中就近标注：
  - **已实跑**：原设计作者在本机执行并记录过，第 6 节有环境和输出摘要；
  - **源码核对**：读了库的源码，没有跑应用；
  - **官方文档**：只读了厂商或标准的官方资料，附链接；
  - **未核实**：没有找到官方证据，不能当事实用；
  - **拟实现**：实现时才写的测试或代码，现在不存在。

## 0. 结论（请维护者拍板）

**一句话**：在一期本地登录的基础上，加一个「用公司账号登录」按钮。它走标准 OIDC 授权码流程加 PKCE（S256），只对接一个公司 IdP；用 `(iss, sub)` 认人，用 IdP 的组决定角色；登录成功后签发和一期相同的服务端会话。本地应急管理员保持独立，SSO 永远拿不到它。

| # | 待拍板 | 建议 | 理由 |
|---|--------|------|------|
| 1 | 角色从哪来 | **IdP 组正向映射**，未命中即拒绝；应用里不能改 OIDC 账号的角色 | 人员进出由公司 IdP 统一管，应用不再维护第二份名单；缺组默认拒绝（2.6） |
| 2 | IdP 侧停用多久生效 | 首发**不做**定期复查，OIDC 会话**绝对 12 小时**不续期，直接对接的 IdP 若在停用后立即拒发新授权且没有在途授权，这就是撤权上限；应用内停用立即生效 | OIDC 标准里没有通用的「账号已停用」推送信号。Keycloak 实测停用账号时不发登出通知（2.8） |
| 3 | 是否首发做 IdP 登出通知（Back-Channel Logout）和「一起退出公司账号」 | 首发不做，作为第 4 步里默认关闭的可选开关 | 要求 IdP 能主动访问到应用，NAS 部署常常做不到；而且它是否覆盖账号停用取决于供应商（2.8） |
| 4 | 同邮箱的旧本地用户 | **不自动合并**，首发也不提供升级：SSO 首次登录建一个新的独立 OIDC 账号 | 邮箱不是稳定身份，按邮箱合并等于让 IdP 接管本地账号（1.3） |
| 5 | 国内平台（飞书、钉钉、企业微信） | 首发**不适配**。没有经核实的桥接之前，继续用一期本地登录 | 读到的官方文档只有专有 OAuth 2.0 登录，没有标准 OIDC 证据（3.3） |
| 6 | 生产入口何时打开 | 第 1–4 步只允许回环地址（`localhost`）使用 OIDC，第 5 步合并后才解除 | 账号治理和撤销路径没合并前，不能对外暴露登录入口（4.1） |

**不包含**：多租户或多账本、多个 IdP 或 IdP 选择页、SAML、LDAP、SCIM（IdP 自动推送账号增删的标准协议）、按邮箱绑定或合并账号、保存 IdP 的 access token 或 refresh token、用 IdP 令牌调用 IdP 或第三方的其他 API、本地账号与 OIDC 账号的自动互转、前通道登出（front-channel logout）。

**依赖变化**：只新增 `authlib==1.9.11`。在 repo 固定栈上做完整依赖解析（已实跑，linux/arm64），只多出 `authlib 1.9.11` 和 `joserfc 1.8.0`，其他包版本不变（2.13）。

**本文实际跑过的**：Keycloak 26.8.2 的浏览器侧和容器侧 discovery、四个合成账号的真实授权码登录、停用 / 移出组 / 管理员登出 / 删除用户四种情况下是否发登出通知；PostgreSQL 16 上带浏览器绑定的原子消费，以及停用与建会话的并发；Compose 叠加文件的端口合并行为；依赖解析和 Authlib 源码。**没跑过的**：应用本身的 OIDC 端到端（功能还没写），以及 Keycloak 以外的任何 IdP。详见第 6 节。

---

## 1. 产品与逻辑

### 1.1 先用熟悉的话说清楚几个词

- **IdP（身份提供方）**：公司的统一登录系统，比如 Keycloak、Okta、Microsoft Entra ID。员工的账号、密码、多因素验证、所属部门或组都在它那里。
- **RP（依赖方）**：信任 IdP 登录结果的应用。这里就是 Invoice Manager。
- **OAuth 2.0**：一套「授权」协议，回答的是「这个应用能不能代表用户访问某个 API」。它本身**不规定**怎么告诉应用「登录的是谁」，各家只能自己补一个「查用户信息」接口，格式各不相同。
- **OIDC（OpenID Connect）**：建在 OAuth 2.0 之上的「登录」标准。它多给一张 **ID Token**（IdP 签名的身份凭证，JWT 格式），里面写着谁登录了、由谁签发、发给哪个应用、何时过期。应用用 IdP 公开的公钥验签就能确认身份，不需要信任中间的浏览器。
- **SAML**：更早的企业单点登录标准，用 XML 断言，不在本期范围内。
- **本地密码**：一期的用户名加密码，账号存在应用自己的库里。

| | OIDC（本文） | 纯 OAuth 2.0 登录 | SAML | 本地密码（一期） |
|---|---|---|---|---|
| 谁验证密码 | IdP | IdP | IdP | 应用自己 |
| 应用怎么知道是谁 | 验签 ID Token，读 `iss` + `sub` | 拿 access token 调各家专有的用户信息接口 | 验签 XML 断言 | 比对密码哈希 |
| 标准化程度 | discovery、令牌格式和校验规则都有标准 | 用户信息接口各家不同 | 有标准，但 XML 签名实现复杂 | 不涉及 |
| 本项目首发 | 支持，单 IdP | 不支持（3.3） | 不支持 | 一期提供 |

几个后文常用的词：

- **claim（声明）**：ID Token 里的一个字段，比如 `sub`、`email`、`groups`。
- **issuer / `iss`**：IdP 的唯一标识，是一个 URL。**`sub`**：IdP 内部给这个人的稳定编号。两者合起来才唯一。
- **`aud` / `azp`**：这张 ID Token 发给哪个应用（client ID）。
- **discovery（发现文档）**：IdP 在 `{issuer}/.well-known/openid-configuration` 公开的一份 JSON，列出登录、换 token、公钥等地址。
- **JWKS（公钥集）**：IdP 用来验签的公钥列表。
- **授权码（code）**：IdP 登录成功后通过浏览器带回来的一次性票据，应用拿它去后台换 token。
- **PKCE**：应用在发起登录时先保存一个随机值，只把它的 SHA-256 摘要交给 IdP；换 token 时再出示原值。截获授权码的人没有原值，换不出 token。
- **state / nonce**：两个一次性随机值。state 防止别人把他的登录结果塞进你的浏览器；nonce 写进 ID Token，防止旧 token 被重放。

### 1.2 一次 SSO 登录实际发生了什么

```mermaid
sequenceDiagram
    autonumber
    actor U as 用户浏览器
    participant A as Invoice Manager 后端
    participant D as 数据库
    participant I as 公司 IdP
    U->>A: 点击「用公司账号登录」GET /api/auth/oidc/login
    A->>D: 写一次性登录尝试 state_hash、browser_hash、nonce、code_verifier，10 分钟过期
    A-->>U: 302 到 IdP 授权页，Set-Cookie im_oidc（HttpOnly）
    U->>I: 授权请求 response_type=code、S256 摘要、state、nonce
    I-->>U: 公司登录页（密码和多因素验证由 IdP 负责）
    U->>I: 输入公司账号
    I-->>U: 302 回到 /api/auth/oidc/callback，带 code 和 state
    U->>A: 回调请求，浏览器自动带上 im_oidc
    A->>D: 原子消费 DELETE ... WHERE state_hash 与 browser_hash 都匹配且未过期 RETURNING
    alt 消费不到（重放、过期、换了浏览器）
        A-->>U: 统一失败页，不读写任何账号
    else 消费成功
        A->>I: 后端直连换 token，出示 code、code_verifier、client secret
        I-->>A: id_token（同时给的 access_token 用完即弃）
        A->>A: 校验签名与算法、iss、aud、azp、exp、nonce、sub
        A->>D: 治理事务内按 (iss, sub) 查账号，按 groups 映射角色
        alt 组缺失、格式错或未命中
            A->>D: 吊销这个身份已有的会话，不建号
            A-->>U: 统一失败页
        else 准入
            A->>D: 首次则建 OIDC 账号，已绑定则同步角色，再检查是否被人工停用
            A->>D: 写服务端会话（只存哈希，绝对 12 小时）
            A-->>U: 302 回首页，Set-Cookie im_session（HttpOnly、Secure、SameSite=Lax），清除 im_oidc
        end
    end
    Note over U,A: 之后每个请求只带 im_session，后端每次实时读取角色和停用状态
    U->>A: 点击「退出」POST /api/auth/logout
    A->>D: 删除本会话
    opt 可选：一起退出公司账号（RP-initiated logout）
        A-->>U: 302 到 IdP 的 end_session_endpoint
        U->>I: IdP 结束自己的登录状态
    end
    opt 可选：IdP 主动通知（Back-Channel Logout）
        I->>A: POST logout_token 到 /api/auth/oidc/backchannel-logout
        A->>D: 验签后删除对应 (iss, sid) 或 (iss, sub) 的会话
    end
```

| 步骤 | 实际发生什么 |
|------|-------------|
| 1–3 | 后端生成 state、nonce、PKCE 原值（`code_verifier`）和一个浏览器绑定值。库里只存 state 和绑定值的 **SHA-256**，以及 nonce 和 `code_verifier`，10 分钟后过期。绑定值原文只放进 `im_oidc` Cookie（HttpOnly，`Path=/api/auth/oidc`）。然后 302 跳到 IdP，查询串里带 `code_challenge=<摘要>&code_challenge_method=S256`。 |
| 4–7 | 全在 IdP 上发生：输密码、多因素验证、IdP 自己的会话。应用看不到用户的公司密码。 |
| 8–10 | 回调先做一条 SQL：state 和浏览器绑定值都对上、且没过期，才删掉并取回这一行。别的浏览器、过期请求、重放的旧回调都消费不到，**也删不掉**合法用户正在进行的那次尝试（2.2）。 |
| 11–13 | 后端直接请求 IdP 的 token 接口（不经过浏览器），出示 `code_verifier` 和 client secret。拿到 ID Token 后用 JWKS 验签，并逐项校验声明（2.3）。access token 用完即丢，不落库。 |
| 14–16 | 进入一期的治理事务：只按 `(iss, sub)` 找账号，再看 `groups`。组缺失、格式不对或一个都没命中，就删掉这个身份已有的全部会话，然后拒绝。这一步只有在 ID Token 已经验证通过时才会走到，伪造的回调吊销不了任何人（2.11）。 |
| 17–19 | 首次准入就建号；已有绑定就把角色同步成这次的映射结果。再检查管理员有没有在应用里停用他，停用了就不写会话。最后签发和一期同形的 `im_session` Cookie，有效期绝对 12 小时。 |
| 20–21 | 本地退出：删除应用自己的会话。IdP 的登录状态还在，所以再点 SSO 可能不用输密码就进来了，这是正常的。 |
| 22–23 | 可选，默认关：退出时顺带把浏览器送到 IdP 的退出地址，结束公司账号的登录状态（2.8）。 |
| 24–25 | 可选，默认关：IdP 结束会话时主动 POST 一张签名的登出令牌给应用，应用删掉对应会话。**这不等于账号停用通知**（2.8）。 |

### 1.3 首次登录、已有绑定和同邮箱的旧本地用户

- **首次登录 = 准入加建号**。应用里没有这个 `(iss, sub)` 时，先看组：命中任一授权组，就新建一个 OIDC 账号，按组定角色；没命中就拒绝，**不留任何记录**。没有「先建号再审批」的中间态，也不支持管理员预先创建 OIDC 账号（预建号流程不在范围内）。
- **已有绑定**只指一种情况：应用里已经有一个 OIDC 账号，它的 `(oidc_issuer, oidc_subject)` 和这次 ID Token 的 `(iss, sub)` 完全相同。
- **同邮箱的旧本地用户不是既有绑定**。哪怕本地账号 `alice` 的主人和 IdP 里 `alice@corp.example` 是同一个人，SSO 首次登录也会建一个**新的、独立的** OIDC 账号。本地账号的密码、角色、会话都不受影响。两个账号的审计各记各的，管理员可以手动停用不再需要的本地账号。
- **首发不支持「把本地账号升级成 OIDC 账号」**。如果以后确实需要，只考虑下面两种做法，每种都要**单独写设计、单独验收**，不进首发：
  1. **显式双重身份确认**：用户先用本地密码登录，并在几分钟内重新输一次密码；然后在同一会话里主动发起一次 SSO。回调拿到的 `(iss, sub)` 还没绑定任何账号时，才在治理事务里把两者合并。两段证明缺一段就不合并。
  2. **管理员绑定**：管理员在用户管理里把某个本地账号标成「待绑定」，生成一次性绑定码，线下交给本人；本人 SSO 登录时出示绑定码才完成绑定。

  两种做法都必须遵守：**本地管理员账号永远不能被转换**；任何能让「至少一名启用的本地管理员」不变量失效的转换一律拒绝；`reset-admin` 等宿主机命令遇到 OIDC 账号也一律拒绝。转换永远不会自动发生。
- **重名怎么办**：OIDC 账号**没有用户名**，只有一个 `display_name`（取 `preferred_username`，没有就取 `name`）用来认人，允许重复。本地用户名的唯一性只在本地账号之间成立，SSO 不参与。用户列表把 OIDC 账号显示成「显示名 · SSO · issuer 主机名 · `sub` 末 6 位」，审计记录用数字 `user_id`，所以重名不会让人分不清，也不会混用权限。

### 1.4 退出与撤权，用户能感知到什么

| 动作 | 对应用会话的影响 | 对公司账号登录状态的影响 |
|------|-----------------|------------------------|
| 用户在应用里点「退出」 | 删除当前会话 | 不变（除非开了可选的 RP 登出） |
| 管理员在应用里停用某个 OIDC 账号 | 同一事务里删除它的全部会话，下一次请求即 401 | 不变 |
| IdP 把用户移出全部授权组 | 已有会话在 12 小时内自然过期；他下次 SSO 时被拒，同时删除他残余的会话 | 不变 |
| IdP 停用或删除账号 | 已有会话最迟 12 小时后失效；他无法再次登录 | IdP 自己处理 |
| IdP 管理员把用户「登出」（开了 Back-Channel 时） | 收到登出令牌后删除对应会话 | IdP 自己处理 |

### 1.5 边界

- **包含**：单部署、单 IdP；授权码 + PKCE（S256）；首次准入建号；组映射三角色；服务端会话；本地退出；可选的 RP 登出和 Back-Channel Logout（默认关）。
- **不包含**：见第 0 节「不包含」。特别说明三点：不做多租户；不做 SCIM，所以 IdP 的离职不会主动推给应用；不用 IdP 给的令牌访问任何额外 API，所以拿不到 ID Token 以外的组信息（Entra 组溢出、Google 组都受这一条限制，见 3.2）。

---

## 2. 每条实践和它的理由

### 2.1 授权码 + PKCE（S256）

- **做法**：只用 `response_type=code`；每次登录生成新的 `code_verifier`，只发 `code_challenge_method=S256`。discovery 的 `code_challenge_methods_supported` 不含 `S256` 时，不开启 OIDC。
- **为什么**：隐式流程把令牌放在浏览器地址里，容易泄漏。RFC 9700 §2.1.1 要求授权服务器支持 PKCE，建议机密客户端也用，并且只该用不暴露原值的方法，「Currently, `S256` is the only such method」。即使授权码从日志或浏览器历史里漏出去，没有 `code_verifier` 也换不出 token。
- **注意**：Keycloak 26.8.2 的 discovery 同时声明了 `plain` 和 `S256`（已实跑）。所以客户端必须自己坚持 S256，不能把 IdP 支持什么当成我们会发什么。Keycloak 客户端属性 `pkce.code.challenge.method=S256` 会拒绝不带 PKCE 的请求（已实跑：返回 `error=invalid_request`）。

### 2.2 state 与 nonce：绑浏览器、一次性、服务端原子消费

- **做法**：
  - state、nonce、`code_verifier` 和浏览器绑定值都在服务端生成，存在短期表 `oidc_login_attempts`（`state_hash` 主键、`browser_hash`、`nonce`、`code_verifier`、`expires_at`），10 分钟过期。
  - 回调的第一步是：
    ```sql
    DELETE FROM oidc_login_attempts
     WHERE state_hash = :state_hash AND browser_hash = :browser_hash AND expires_at > now()
    RETURNING nonce, code_verifier;
    ```
    浏览器绑定**写在谓词里**。绑定不对的请求删不到这一行，合法浏览器随后还能完成登录。
  - 拿不到行就直接失败，不去换 token。不用 Authlib 的 `authorize_redirect` / `authorize_access_token`：它们把 state 存在 `request.session` 里（源码核对：`authlib/integrations/starlette_client/apps.py:17`、`46`、`52`），需要 `SessionMiddleware`，读和删也是两步，做不到原子消费。
- **为什么**：RFC 9700 §2.1 要求 CSRF 令牌「one-time use」且「securely bound to the user agent」，§4.2.4 要求 state 首次使用后失效。如果先按 state 删、再比对 Cookie，攻击者拿到别人的 state 后用自己的浏览器先请求一次，就能把合法尝试删掉，让用户永远登不上。
- **证据**（已实跑，PostgreSQL 16.16）：绑定值错误时删除 0 行，原记录仍在；过期记录删除 0 行；两个连接并发消费同一合法记录，一个拿到 1 行，另一个拿到 0 行。

### 2.3 discovery、JWKS 与 ID Token 校验

- **discovery**：discovery 返回的 `issuer` 必须与配置的 `OIDC_ISSUER` **逐字符相等**（OIDC Discovery 1.0 §4.3）。`authorization_endpoint`、`token_endpoint`、`jwks_uri` 必须齐全。
- **ID Token 逐项检查**（OIDC Core 1.0 §3.1.3.7）：
  | 项 | 规则 | 为什么 |
  |----|------|--------|
  | 有没有 | token 响应必须含 `id_token` | Authlib 1.9.11 在没有 `id_token` 时**直接返回 `None`**（源码核对：`authlib/integrations/base_client/async_openid.py:46-47`），应用必须把 `None` 当失败 |
  | 签名算法 | 先检查 JWT 头的 `alg` 在应用自己的允许列表里（默认只允许 `RS256`；可配置的范围只限非对称算法 `RS*`、`PS*`、`ES*`、`EdDSA`），再交给 Authlib 验签 | Authlib 用 discovery 里的 `id_token_signing_alg_values_supported` 作为算法表（源码核对：`async_openid.py:64-75`）。Keycloak 26.8.2 这一项里就有 `HS256`、`HS384`、`HS512`（已实跑）；joserfc 默认算法表里还有 `none`（源码核对）。算法范围不能交给 IdP 一侧的配置决定 |
  | `iss` | 等于 `OIDC_ISSUER` | 防止别的 IdP 签发的令牌被接受 |
  | `aud` | 包含 `OIDC_CLIENT_ID` | Authlib 只有在 `claims_options` 里给了 `aud` 时才检查 `aud`（源码核对：`authlib/jose/rfc7519/claims.py:143-146`）。不传的话，`aud` 是别的应用、`azp` 是本应用的令牌会通过 `validate_azp`（源码核对：`authlib/oidc/core/claims.py:102-125`）。所以必须显式传 `claims_options = {"iss": …, "aud": …, "sub": {"essential": True}}`；传了以后默认的 `iss` 选项会被覆盖（源码核对：`async_openid.py:61-62`），所以 `iss` 也要写上 |
  | `azp` | `aud` 有多个值时必须存在；只要出现就必须等于本应用。首发仅接受本客户端为唯一受众 | OIDC Core §3.1.3.7；Authlib 的 `validate_azp` 已实现 |
  | `exp` / `iat` | 未过期；Authlib 默认 120 秒宽限 | 时钟偏差要靠宿主机 NTP |
  | `nonce` | 等于服务端保存的那个非空值 | Authlib 只有在传入非空 nonce 时才校验（源码核对：`oidc/core/claims.py:81-86`），应用要先断言它非空 |
  | `sub` | 非空字符串 | 它是账号主键的一半 |
  | `iss` 回调参数 | 如果回调查询串带了 `iss`（RFC 9207），必须等于 `OIDC_ISSUER` | 单 IdP 时 RFC 9700 §4.4.2 不强制防混淆，但多查一次几乎没有成本 |
- **JWKS 轮换**：Authlib 遇到未知 `kid` 会强制重新拉一次 JWKS（源码核对：`async_openid.py:76-82`），IdP 换钥时不需要重启。

### 2.4 全程 HTTPS，开发例外只限回环

- **做法**：`PUBLIC_BASE_URL`（一期接口，依赖）是 `https://` 时，`OIDC_ISSUER` 以及 discovery 里的三个端点都必须是 `https://`，否则拒绝开启 OIDC。证书校验不能关，不提供 `verify=False` 一类配置。请求不跟随重定向，所以降级到 `http` 的 30x 会直接失败。只有 `PUBLIC_BASE_URL` 是回环地址的 `http://`（`localhost`、`127.0.0.1`、`[::1]`）时，才允许 `http` 的 IdP，且须显式选择本机开发。浏览器侧仅允许回环地址；容器内部仅允许开发配置指定的共网 Keycloak 服务及端口。生产校验覆盖发现地址、所有使用的端点（含可选退出端点）、回调和退出回跳，均须 HTTPS。
- **为什么**：RFC 9700 §2.6 规定授权响应不得经未加密连接传输。授权码、Cookie 和 client secret 一旦在明文链路上出现，PKCE 和签名都救不回来。
- **依据**（源码核对）：Authlib 只把调用方显式给出的 `verify`、`follow_redirects` 等参数透传给 httpx（`authlib/integrations/httpx_client/utils.py` 的 `HTTPX_CLIENT_KWARGS`）；httpx 0.26.0 的默认值是 `verify=True`、`follow_redirects=False`。实现时不传这两个参数，并用测试锁住。

### 2.5 身份只认 `(iss, sub)`，邮箱只作参考

- **做法**：`users` 表（一期接口，依赖）增加 `oidc_issuer`、`oidc_subject`，在这两列上建唯一索引。只用它们查找 OIDC 账号。邮箱**只在** `email_verified` 是 JSON 布尔值 `true` 时，作为 `email_ref` 存下来供管理员认人，每次登录刷新；否则存空。邮箱永远不参与查找、绑定和授权。
- **为什么**：OIDC Core §5.7 说 `iss` + `sub` 是 RP「can rely upon as a stable identifier」的唯一组合，`email`、`preferred_username` 等「MUST NOT be used as unique identifiers」。Entra 的文档也说 `email` 声明「isn't guaranteed to be correct and is mutable over time」。存 `iss` 是为了换 IdP 时，新 IdP 恰好复用的 `sub` 不会落到旧账号上。
- **并发首登**（双击、两个标签页）：`INSERT … ON CONFLICT (oidc_issuer, oidc_subject) DO NOTHING RETURNING id`，没返回行就重新查询。

### 2.6 角色来源：组映射还是手动指定

| 方案 | 优点 | 缺点 | 结论 |
|------|------|------|------|
| A. IdP 组正向映射 | 入职、调岗、离职都只在 IdP 操作；首次登录即可准入；不需要审批界面 | 依赖 IdP 能把组放进 ID Token；IdP 组改错会直接影响应用 | **默认，首发唯一模式** |
| B. 准入组加应用内手动指定角色 | 适合发不出细粒度组的 IdP | 需要「已准入、未定角色」的中间态和审批界面；人员变动要在两处同步 | 不进首发；确有试用方需要时单独设计 |
| C. 任何能登录 IdP 的人都给只读 | 最省事 | 公司 IdP 里的所有人都能看到全部发票和原件 | **不采用** |

**默认规则**：

- 配置三组变量 `OIDC_ADMIN_GROUPS`、`OIDC_BOOKKEEPER_GROUPS`、`OIDC_VIEWER_GROUPS`，各自是逗号分隔的**完整组值**列表（Keycloak 用完整路径如 `/invoice-admins`，Entra 用组的对象 ID，见第 3 节）。三组都为空时不开启 OIDC。
- 组声明的名字由 `OIDC_GROUPS_CLAIM` 指定，默认 `groups`。
- 值必须是**字符串数组**，与配置做逐字比较。多组命中取最高角色（管理员 > 记账员 > 只读）。
- **错**（类型不是字符串数组，比如字符串、对象、混合数组）、**缺**（没有这个声明，比如 Entra 组溢出时只给 `_claim_names`）、**未命中**：一律算失去准入。拒绝登录；如果这个身份已有账号，在同一事务里删除它的全部会话；`is_active` 不变。
- **变化**：应用只在登录时看到组。降级、移出组、换组都在下一次 SSO 登录时生效，最长等到当前会话过期（12 小时）。需要立刻生效时，管理员在应用里停用该账号。
- **应用内不能改 OIDC 账号的角色**：接口返回 409，界面置灰并说明「角色由公司 IdP 的组决定」。否则下一次登录又会被组映射覆盖，管理员会以为改成功了。

### 2.7 服务端会话，浏览器只拿 HttpOnly Cookie

- **做法**：沿用一期的 `user_sessions` 表和 `im_session` Cookie（一期接口，依赖）：`HttpOnly; SameSite=Lax; Path=/`，`https` 下加 `Secure`；库里只存令牌的 SHA-256。OIDC 会话绝对 12 小时，不滑动续期。前端不碰任何令牌，`localStorage` 和 `sessionStorage` 里不放令牌。
- **为什么**：附件预览、下载和导出走普通 URL，带不上 `Authorization` 头；放在 `localStorage` 的令牌会被页面上的任意脚本读走。服务端会话还能一条 `DELETE` 立即吊销，JWT 做不到。
- **`im_oidc` 不能用 `SameSite=Strict`**：IdP 回跳是跨站的顶层导航，Strict 会让回调拿不到这个 Cookie。

### 2.8 撤权：本地停用、IdP 停用和登出通知要分开说

**本地停用即时生效**：管理员停用和回调写会话走同一个一期 `governance_tx`（一期接口，依赖），在同一把锁上串行。停用先到，回调重查时看到 `is_active=false`，不写会话；回调先到，它刚写的会话会被随后的停用删掉。

已实跑（PostgreSQL 16.16）：用行锁串行化后，两种先后顺序下被停用账号的会话数都是 0；不加锁的对照组残留 1 个会话。

**IdP 侧要区分两件事**：

| | 标准 Back-Channel Logout | 账号停用 / 删除 |
|---|---|---|
| 是什么 | OIDC Back-Channel Logout 1.0：IdP 在**会话结束**时向 RP POST 一张签名的 `logout_token` | IdP 管理员改账号状态 |
| 标准有没有规定 | 有，§2.6 规定校验步骤 | 规范**没有**提到停用或删除账号时要发登出令牌 |
| Keycloak 26.8.2 实测 | 管理员「登出」该用户：**发了**，含 `sub`、`sid`、`events`，没有 `nonce` | 停用：**没发**，IdP 会话还在，refresh token 被拒（`User disabled`）。删除：**没发**。移出组：**没发**，refresh 仍成功 |
| authentik | 官方文档写着 2025.8.0 起支持，并说账号停用时会自动发 back-channel 登出（官方文档，未实跑） | 同左 |

结论：**不能声称「支持登出通知就覆盖了停用」**。

**有没有通用的定期复查信号**：没有。

- 用 refresh token 定期刷新：需要保存 IdP 令牌（我们不保存），而且停用后 refresh 会不会被拒是各家自己的行为。Keycloak 会拒（已实跑），Okta 文档说停用会撤销其签发的令牌（官方文档），Entra 停用账号的行为在读到的文档里没写（未核实）。
- `prompt=none` 静默重登：需要浏览器跳转，各家对已停用账号的返回也不统一（未核实）。
- SCIM、OpenID Shared Signals / RISC：是另外的协议，不在范围内。Google 的 RISC 也明确不给 Workspace 用户发事件（官方文档）。

**所以首发的有效选择是**：

1. 应用内停用：立即；
2. 失去组准入：下次 SSO 登录时立即，最长 12 小时；
3. IdP 停用或删除：已发本站会话最多剩余 12 小时。端到端上限还须计入供应商停用传播和在途授权的有效窗口；部署前用已有公司登录态验收，无法测定时只承诺本站会话上限；
4. 可选 Back-Channel Logout（第 4 步，默认关）：只覆盖「IdP 会话被结束」。对 Keycloak，管理员需要「停用 + 登出该用户」两步才能让应用立即失效。

**两套验收**：

| 场景 | 不开 Back-Channel（首发默认） | 开 Back-Channel |
|------|------------------------------|----------------|
| IdP 停用账号 | 已有会话在到期前仍可用（这是约定行为，写进运维文档）；到期后或再次登录时被拒。用改会话 `expires_at` 的方式验收，不靠干等 12 小时 | 同左。Keycloak 不发通知，**不能**要求「停用后立即 401」 |
| IdP 管理员登出该用户 | 同上，等到期 | 数秒内收到 `logout_token`，对应会话被删，下一次请求 401 |
| IdP 把用户移出组 | 下次 SSO 被拒，并删除残余会话 | 同左（移出组不触发通知，已实跑） |
| 应用内停用 | 下一次请求即 401 | 同左 |

**Back-Channel 的前提**：IdP 必须能主动访问应用的 `https://…/api/auth/oidc/backchannel-logout`。家里或内网 NAS 配云端 IdP 时通常做不到，这也是它默认关闭的原因之一。

### 2.9 管理员应急入口独立

- 本地管理员（一期）是唯一的应急入口。OIDC 管理员组只给 OIDC 账号「管理员」角色，**不产生、不转换、不恢复任何本地账号**。
- 一期不变量「至少一名启用的本地管理员」只统计本地账号，所以 IdP 配错、宕机、组被清空都不会让部署失去可恢复的管理员。
- **建议加一条**：本地管理员账号的建号、改密、启停，只能由本地管理员会话或宿主机 CLI 执行，OIDC 管理员不能动。否则 IdP 组被人改了，就能间接拿到一个本地应急账号。
- 应急恢复全在宿主机上做：设 `LOCAL_LOGIN_ENABLED=true`（一期方案里的开关）→ 重启 → `reset-admin`（一期接口，依赖）→ 本地登录修复 OIDC 配置。应用里不留隐藏后门。

### 2.10 client secret：只走部署环境变量，有启停和轮换步骤

- **注入**：部署进程通过环境变量提供 OIDC_CLIENT_SECRET；单独从进程环境读取这个值，避免现有配置文件读取机制将其落盘。界面、日志、响应和审计均不展示。
- **开启**：配置齐全后重启；启动时做静态校验，不通过就退出并打印原因。
- **关闭**：`OIDC_ENABLED=false` 后重启。OIDC 路由返回 404；已签发的 OIDC 会话在**请求时**被拒（会话校验发现账号类型是 OIDC、而 OIDC 已关），启动时在接流量前清理所有 OIDC 会话和未完成登录尝试，避免重新开启后旧会话复活；多实例须先隔离旧实例再切换。本地账号不受影响。
- **轮换**：在 IdP 生成新 secret → 更新环境变量并重启 → 在 IdP 作废旧 secret。IdP 支持新旧并存时没有中断；不支持时，切换期间新登录失败，已有会话不受影响（应用会话不依赖 IdP）。各家是否支持并存：未核实。
- **泄露**：立即在 IdP 作废旧 secret，再按上面轮换。怀疑会话被滥用时，删除全部 OIDC 账号的会话。

### 2.11 OIDC 独有的安全风险

| 风险 | 后果 | 对策 | 验收 |
|------|------|------|------|
| 身份已验证但缺组，旧会话没撤 | 离职或被移出组的人在会话到期前继续访问 | 回调在治理事务里先删这个身份的全部会话再拒绝；只有 ID Token 校验通过后才走到这一步，伪造回调撤不了别人 | 5.3 N9、N10 |
| 停用和建会话不在同一个可靠事务 | 刚停用的人还拿到新会话 | 回调第 ③ 步和停用共用 `governance_tx`，重查 `is_active` 后再写会话 | 5.1 U13（PostgreSQL） |
| 反向迁移或回滚后访问没隔离 | 旧版本不认识 OIDC 账号行；回滚期间的旧会话在回升后复活 | 不提供降级迁移，**禁止直接把镜像降到不含 OIDC 的版本**。回滚走：关入口 → 只绑回环 → 备份 → 恢复升级前的备份（会丢失之后的业务改动，需评估）→ `DELETE FROM user_sessions` → 边界验证 → 开放。回升同样先清空会话。只想停用 SSO 时，用同版本的 `OIDC_ENABLED=false`（2.10） | 5.2 K11 |
| 容器端口没有只绑回环 | 开发用的 `http` 实例和数据库暴露到局域网，Cookie 和授权码可被嗅探 | 开发 compose 的 `backend` `18080`、`db` `5435`、`frontend` `15173` 默认发布在全部网卡上（`docker-compose.yml:12-13`、`36-37`、`58-59`）。**叠加文件直接写 `ports` 只会追加，原来的全网卡映射还在**（已实跑）；必须用 `ports: !override [...]` 替换。`scripts/dev.sh:222` 的 uvicorn 和 `frontend/vite.config.ts:18` 的 Vite 也监听 `0.0.0.0`，用这种方式复现时要另外限制 | 4.2 的 `docker compose config` 检查；5.2 K1 |
| 前端显示和后端实际行为不一致 | 界面藏了按钮，接口却开着；或者反过来 | 后端是唯一的门：OIDC 关闭时路由 404。前端只根据 `/api/auth/state`（一期接口，依赖）显示按钮。上线检查同时核对接口状态码、Cookie 属性和 IdP 登记的回调地址 | 5.2 K12 |
| 回调查询串进访问日志 | 授权码和 state 落盘 | uvicorn 0.27.0 访问日志记录「路径 + 查询串」（源码核对：`uvicorn/protocols/utils.py:53`，在 `h11_impl.py:478` 使用）。给 `uvicorn.access` 加过滤器，把 `/api/auth/oidc/callback` 的查询串替换掉；反向代理对这个路径只记路径 | 5.3 N15 |
| Authlib 调试日志写出 `code_verifier` | 凭据进日志 | `authlib` 日志器固定在 WARNING 以上（源码核对：`authlib/integrations/base_client/sync_app.py:285` 的 `log.debug`） | 5.1 U10 |
| 登录后跳转被篡改成外站 | 开放重定向，钓鱼 | 回调只跳 `/` 或 `/login?error=oidc`，不接受任何 `next`、`return_to` 参数；IdP 侧登记的回调地址精确匹配 | 5.3 N14 |

### 2.12 同类产品怎么做：观察和本项目建议分开写

只引用官方文档写明的内容，不从配置项名字推测产品内部实现。

| 产品 | 官方文档里的观察 | 本项目建议 |
|------|-----------------|-----------|
| [GitLab](https://docs.gitlab.com/administration/auth/oidc/) | `uid_field` 不填时「`uid` uses the `sub` field」；提供 `pkce` 选项；`required_groups`、`admin_groups` 等用 `groups_attribute` 指定的声明，「GitLab checks these groups on each sign in」；用户离开管理员组后「they lose administrator access」。[OmniAuth 通用设置](https://docs.gitlab.com/integration/omniauth/)里的 `auto_link_user` 按邮箱自动关联已有账号，GitLab 自己说引导式关联「is more secure than `auto_link_user`, which links accounts on email match alone」 | 同样只按 `sub`（加 `iss`）认人；同样每次登录按组重算；**不提供**按邮箱自动关联。GitLab 文档没写组缺失时怎么处理、已有会话怎么办，我们不据此推断，自己定为「拒绝并删会话」 |
| [Grafana](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/generic-oauth/) | 角色来自 `role_attribute_path`；找不到角色时默认给 `auto_assign_org_role`，`role_attribute_strict = true` 时拒绝；「By default, Grafana extracts user information from ID tokens without validating their cryptographic signatures」，要开 `validate_id_token` 并配 `jwk_set_url`；「Email is required for successful sign-up and login」 | 相当于固定 strict：没映射到角色就拒绝，没有默认角色；**永远验签**，没有关闭开关；不要求邮箱 |
| [Outline](https://docs.getoutline.com/s/hosting/doc/oidc-8CPBm6uC0I) | 设了 `OIDC_ISSUER_URL` 就从 `/.well-known/openid-configuration` 自动配置；`OIDC_USERNAME_CLAIM` 默认 `preferred_username`；默认 scope 是 `openid profile email`；建议设 `OIDC_DISABLE_REDIRECT` 或 `OIDC_LOGOUT_URI`，否则用户「very difficult … to logout correctly」。文档没写怎么匹配用户、怎么映射组 | 同样只配 issuer、走 discovery；**不自动跳转 IdP**，登录页始终保留本地登录，方便应急；Outline 的账号匹配方式没有公开写明，我们不拿它作对照 |

### 2.13 当前库版本与 repo 固定栈

| 组件 | repo 固定 | 2026-12-10 PyPI 最新 | 适配结论 |
|------|-----------|--------------------|---------|
| Python | 3.11（`Dockerfile:10`） | — | `joserfc 1.8.0` 要求 Python ≥ 3.11，正好满足 |
| FastAPI / Starlette | `fastapi==0.109.0`（`backend/requirements.txt:2`），解析出 Starlette 0.35.1 | 0.166.0 / 1.10.0 | **不升级**。在 0.109.0 / 0.35.1 上 `authlib.integrations.starlette_client` 可以正常导入（已实跑）。Starlette 0.35.1 的 `set_cookie` 支持 `httponly`、`secure`、`samesite`（已实跑签名检查） |
| httpx | `0.26.0`（`backend/requirements.txt:36`） | 0.29.0 | 不升级。Authlib 1.9.11 导入时提示 `The httpx module is deprecated; please use httpx2 instead.`，目前仍可用（已实跑）。`httpx2` 迁移单独排期 |
| Authlib | 无 | **1.9.11**（2026-12-02） | 新增 `authlib==1.9.11`，和其他直接依赖一样用 `==` 固定。2.1–2.4 依赖这个版本的具体行为，升级时必须重跑 5.1 |
| joserfc / cryptography | 无 / 由现有依赖间接引入 | 1.8.0 / 51.0.1 | 完整 requirements 加上 Authlib 后，只新增 `authlib`、`joserfc`，`cryptography 51.0.1` 原本就在解析结果里，其他包版本不变（已实跑 `pip install --dry-run --report`，linux/arm64；x86_64 未重跑） |
| PyJWT | 无 | 2.15.1 | **不引入**。验签交给 Authlib + joserfc，避免两套 JWT 库 |
| PostgreSQL | `postgres:16-alpine`（`docker-compose.yml:3`、`deploy/docker-compose.yml:5`） | — | 用到的 `DELETE … RETURNING`、`ON CONFLICT`、`SELECT … FOR UPDATE` 在 16.16 上已实跑 |
| 测试 | `pytest==7.4.4`、`pytest-asyncio==0.23.3`（`backend/requirements.txt:34-35`）；`fastapi.testclient.TestClient` + SQLite（`backend/tests/test_m2b_apis.py:117-147`） | — | 沿用。并发用例需要 PostgreSQL，现有 CI 只在镜像里跑 pytest、没有数据库（`.github/workflows/docker-publish.yml:63-64`），依赖一期新增的 PostgreSQL CI job |
| Keycloak | 无 | 26.8.2（2026-11-05 发布，GitHub releases） | 本地复现用 26.8.2（已实跑） |

---

## 3. 兼容性与适配点

### 3.1 本站能配什么，不能降低什么

| 变量 | 默认 | 说明 |
|------|------|------|
| `OIDC_ENABLED` | `false` | 总开关 |
| `OIDC_ISSUER` | 无 | 必须和 discovery 的 `issuer` 逐字相等 |
| `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | 无 | 机密客户端；secret 只走环境变量 |
| `OIDC_SCOPES` | `openid profile email` | 必须含 `openid`；有的 IdP 要靠 scope 才会给出组声明，比如 authentik 的组在 `profile` 里 |
| `OIDC_GROUPS_CLAIM` | `groups` | 组或角色所在的声明名，比如 Entra 用应用角色时写 `roles` |
| `OIDC_ADMIN_GROUPS` / `OIDC_BOOKKEEPER_GROUPS` / `OIDC_VIEWER_GROUPS` | 空 | 完整的「组值 → 角色」映射，逗号分隔，逐字匹配；三组都空则不开启 |
| `OIDC_ID_TOKEN_ALGS` | `RS256` | 只能从 `RS256/384/512`、`PS256/384/512`、`ES256/384/512`、`EdDSA` 中选；出现 `none` 或 `HS*` 时启动失败 |
| `OIDC_DISCOVERY_URL` | 由 issuer 推出 | **仅限开发**：`PUBLIC_BASE_URL` 是回环 `http` 时才允许（4.2） |
| `OIDC_RP_LOGOUT` / `OIDC_BACKCHANNEL_LOGOUT` | `false` / `false` | 第 4 步的可选能力 |

**无论哪家 IdP 都不放宽的规则**：签名、`iss`、`aud`、`exp`、`nonce` 都要校验；组声明缺失、类型不对、溢出或未命中时默认拒绝；不按邮箱绑定；不调用 IdP 的其他 API 去补组信息。

### 3.2 八家 IdP 逐项核对

只有 **Keycloak 26.8.2 做了实跑**。其余各家全部是**官方文档核对**，没有实际登录过；没有官方证据的格子写「未核实」。各家产品版本和租户类型不同，表里写到的版本或类型以单元格为准，不要混用。

**表 A：标准 OIDC 三件套和 `email_verified`**

| IdP | discovery | ID Token | UserInfo | `email_verified` | 来源 |
|-----|-----------|----------|----------|------------------|------|
| Keycloak 26.8.2 | 标准：`{issuer}/.well-known/openid-configuration`（已实跑，浏览器侧和容器侧都核对过） | 有；`iss`、`aud`、`azp`、`sub`、`sid`、`groups` 都在（已实跑） | discovery 里声明了；本文没有实际调用 | 有。按账号的「邮箱已验证」标志输出：合成账号设为 `false` 的那个拿到 `false`，其余拿到 `true`（已实跑） | [hostname 文档](https://www.keycloak.org/server/hostname)；实跑见第 6 节 |
| authentik（文档版本 2026.11） | 每个应用一份：`/application/o/<slug>/.well-known/openid-configuration`。issuer 默认按应用区分，也可选全局一个 | 有（OAuth2/OpenID provider） | 本文未逐项核对：未核实 | 2025.10 之前 `email` scope 总是返回 `True`；2025.10 起默认 `False`，而且「does not itself deny access」 | [OAuth2 provider](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/)、[邮箱验证](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/verify-email-address/) |
| Okta | 组织授权服务器：`https://{域名}/.well-known/openid-configuration`，issuer 是 `https://{域名}`；自定义授权服务器：`/oauth2/{id}/.well-known/openid-configuration`，生产环境需要 API Access Management 附加项 | 有 | `/userinfo` 返回所申请 scope 的全部声明 | 有，`email` scope 下：Okta 主邮箱已验证为 `true` | [授权服务器](https://developer.okta.com/docs/concepts/auth-servers/)、[OAuth/OIDC 概览](https://developer.okta.com/docs/api/openapi/okta-oauth/guides/overview/) |
| Microsoft Entra ID | `https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration`。本站只接受一个逐字相等的 issuer，所以**要用租户专属地址**；用 `common` / `organizations` 时 issuer 能否逐字匹配：未核实，按设计会因不一致被拒 | 有；`sub` 按应用成对生成（pairwise），`oid` 跨应用唯一。用 `(iss, sub)` 即可 | 在 `graph.microsoft.com/oidc/userinfo`，要用 Graph 的 access token；微软建议直接读 ID Token | 读到的文档里**没有** `email_verified`；可选声明 `xms_edov` 表示「邮箱域名所有者已验证」，不是同一个意思。按本站规则不会存邮箱参考 | [OIDC 协议](https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc)、[ID Token 声明](https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference)、[可选声明](https://learn.microsoft.com/en-us/entra/identity-platform/optional-claims-reference)、[UserInfo](https://learn.microsoft.com/en-us/entra/identity-platform/userinfo) |
| Google（含 Workspace） | `https://accounts.google.com/.well-known/openid-configuration`，discovery 里的 `issuer` 是 `https://accounts.google.com`；但文档说 ID Token 的 `iss`「Always `https://accounts.google.com` or `accounts.google.com`」。拿到不带 `https://` 的形式时，本站逐字比较会拒绝：未实跑，未核实是否会出现 | 有；文档要求用 `sub` 当唯一标识，「Don't use the `email` field」 | 有 | 有。限定 Workspace 域时必须检查 ID Token 的 `hd` 声明；请求里的 `hd` 参数只是界面提示 | [Google OIDC](https://developers.google.com/identity/openid-connect/openid-connect)、[discovery](https://accounts.google.com/.well-known/openid-configuration) |
| 飞书（开放平台「网页应用登录」） | 读到的页面里**没有** discovery。文档原话是「基于 OAuth 2.0 标准协议实现」，不是 OIDC | 读到的 token 接口返回字段里**没有** `id_token` | 专有接口 `GET /open-apis/authen/v1/user_info`（Bearer），用户标识嵌在 `data.open_id` / `union_id` / `user_id` | 未核实 | [登录流程概述](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/authen-v1/login-overview?lang=zh-CN)、[获取 user_access_token](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/get-user-access-token)、[第三方网站免登](https://open.feishu.cn/document/ukTMukTMukTM/uETOwYjLxkDM24SM5AjN?lang=zh-CN) |
| 钉钉（「登录第三方网站」） | 读到的页面里**没有** discovery。授权请求里的 scope 虽然叫 `openid`，但文档描述的是 authCode → 用户 token → 通讯录个人信息，没有 ID Token | 用户 token 接口返回 `accessToken`、`refreshToken`、`expireIn`、`corpId`，没有 `id_token` | 专有「获取用户通讯录个人信息」接口，返回 `openId`、`unionId` 等；令牌放在哪个请求头：未核实（页面正文没能抓取到） | 未核实 | [网页方式登录应用](https://open.dingtalk.com/document/development/tutorial-obtaining-user-personal-information)、[获取用户 token](https://open.dingtalk.com/document/orgapp-server/obtain-user-token) |
| 企业微信（「网页授权登录」） | 读到的页面里**没有** discovery | 没有。code 要配合**应用级** access token 调 `GET /cgi-bin/auth/getuserinfo?access_token=…&code=…` 换取 `userid` | 专有接口 | 未核实 | [构造网页授权链接](https://developer.work.weixin.qq.com/document/path/91022)、[获取访问用户身份](https://developer.work.weixin.qq.com/document/path/91023) |

飞书的说明：读到的飞书文档只能证明「网页应用登录」这一条专有 OAuth 2.0 流程，**不足以**证明或否定飞书其他产品（比如管理后台的单点登录配置）对 OIDC 的支持。那部分是未核实，不能写成「飞书不支持 OIDC」。另外，读到的 token 接口页标着「本接口已成为历史版本」，指向一个 v3 地址，本文没有读 v3：未核实。

**表 B：组或角色放在哪里**

| IdP | 组或角色所在声明 | 管理后台怎么配 | 边界 |
|-----|-----------------|---------------|------|
| Keycloak | `groups`（由客户端上的 Group Membership 协议映射器输出）；打开 full path 后是 `/invoice-admins` 这样的完整路径（已实跑） | Clients → 本客户端 → Client scopes → 专属 scope → Add mapper → Group Membership，打开 Full group path 和 Add to ID token | 映射器的官方文档段落本文没有读到，以上步骤以实跑为准 |
| authentik | 默认 `profile` scope 映射在 `groups` 里放组**名**（不是路径） | Customization → Property Mappings 新建 Scope Mapping。要去掉组只能整体替换默认的 `profile` 映射 | 组名是否全局唯一：未核实。所以映射配置建议用不会重名的组 |
| Okta | `groups` | 组织授权服务器：Applications → 应用 → Sign On → OpenID Connect ID Token → groups claim filter（Matches regex），**只能放进 ID Token**。自定义授权服务器：Security → API → 服务器 → Claims → Add Claim，类型 Groups | 匹配超过 100 个组时「the request fails」，所以过滤条件要收窄，比如只匹配 `^invoice-`。自定义授权服务器在生产环境要附加项 |
| Microsoft Entra ID | `groups`，值是组的**对象 ID**；或用应用角色，放在 `roles` | App registrations → Token configuration → 编辑 groups claim；应用角色在 App roles 里定义，再把用户或组分配给应用 | **组溢出**：JWT 里超过 200 个组时不再给 `groups`，只给 `hasgroups` 或带 `groups` 的 `_claim_names`，需要调 Microsoft Graph 才能拿到。本站不调额外 API，溢出按「组声明缺失」拒绝。建议改用应用角色：`OIDC_GROUPS_CLAIM=roles`，三个角色变量填应用角色的值 |
| Google | **没有**组声明（ID Token 声明表和 discovery 的 `claims_supported` 里都没有） | Workspace 的组要通过 Admin SDK Directory API 或 Cloud Identity Groups API 读取（专有 API；所需权限：未核实） | 首发不能直接用组映射。可以让 Keycloak 作中转：Google 只负责认证，组由 Keycloak 管（3.3） |
| 飞书 / 钉钉 / 企业微信 | 这些网页登录流程的官方资料未证明能向本站提供 OIDC 组声明，管理后台的声明配置也未核实 | — | 要用必须调专有 API，超出「不访问额外 API」的范围 |

**表 C：退出、通知、停用对本站会话的影响**

| IdP | RP 登出（一起退出公司账号） | 服务端通知 | 账号停用对本站已有会话 |
|-----|---------------------------|-----------|----------------------|
| Keycloak 26.8.2 | 有 `end_session_endpoint`（已实跑可见） | 支持 Back-Channel Logout。管理员「登出」该用户时发（已实跑） | 停用和删除都**不发**通知（已实跑），会话最长保留到 12 小时到期；要立即失效，需要在应用里停用，或开 Back-Channel 并在 Keycloak 里同时登出该用户 |
| authentik | `/application/o/<slug>/end-session/` | 前通道和后通道登出：页面标为 2025.8.0+ Preview，单点登出页标为 2025.10.0+ | 文档说停用账号会自动向所有 provider 发 back-channel 登出（官方文档，未实跑）。开了 Back-Channel 且 IdP 访问得到本站时，会话会被删；否则等 12 小时 |
| Okta | `/v1/logout`，`id_token_hint` 必填，`post_logout_redirect_uri` 要预先登记 | 读到的文档里没有 OIDC Back-Channel Logout：未核实。Global Token Revocation 是外部 IdP 通知 **Okta** 撤销，方向相反 | 文档说停用或删除用户会撤销 Okta 签发的令牌，但本站不持有这些令牌，所以本站会话仍最长 12 小时 |
| Microsoft Entra ID | 有 `end_session_endpoint`；IdP 会对已登记的**前通道**登出地址发 GET | 读到的文档只写了前通道，后通道：未核实。本站不实现前通道 | 停用账号的行为在读到的文档里没写：未核实。本站会话最长 12 小时 |
| Google | discovery 里**没有** `end_session_endpoint` | discovery 里没有 back-channel 字段；RISC 事件流「does not currently send security events for Google Workspace」 | 本站会话最长 12 小时 |
| 飞书 | 未核实 | 未核实（读到的页面里没有离职事件；用户信息接口有错误码 20021「User resigned」，这是调用时的报错，不是推送） | 本站不接，无影响 |
| 钉钉 | 未核实 | 未核实 | 本站不接，无影响 |
| 企业微信 | 未核实 | 通讯录回调有 `change_contact` / `delete_user`；停用通过 `update_user` 的 `Status=2` 表示，但页面说 2022-08-15 之后配置的回调只在部门或 UserId 变化时才推 `update_user`，而且推给通讯录同步助手、代开发应用等，自建应用能否收到：未核实。来源：[成员变更通知](https://developer.work.weixin.qq.com/document/path/90970) | 本站不接，无影响 |

### 3.3 国内平台：中转建议

**判断标准**（按顺序，任一不满足就不推荐）：

1. **版本**：桥接用 Keycloak 时，版本要不低于 26.3.0。Keycloak 26.7.5 版的发布说明收录了 26.3.0 引入的通用 OAuth 2.0 broker：「The new OAuth 2.0 broker now closes the gap to federate with any OAuth 2.0 provider」，需要配置用户信息端点和各个声明（[发布说明](https://www.keycloak.org/docs/26.7.5/release_notes/index.html#brokering-with-oauth-v2-compliant-authorization-servers)、[管理指南](https://www.keycloak.org/docs/latest/server_admin/index.html#_identity_broker_oauth)）。所以**不能**说「没有 id_token 就一定要自己写桥接」。
2. **token 交换和用户信息的协议形态**：该 broker 可配的是授权、token、用户信息三个地址，客户端认证方式，以及 ID、用户名、邮箱等声明名（ID 默认取 `sub`）。上游必须提供标准形态的 token 接口，以及「Bearer 令牌 → JSON」的用户信息接口：
   - 飞书：token 请求字段是标准名（`grant_type`、`client_id`、`client_secret`、`code`），但文档写的是 JSON 请求体，RFC 6749 用的是表单编码，Keycloak 发哪种：未核实。用户 ID 嵌在 `data.open_id` 里，broker 的 ID 声明支不支持嵌套路径：未核实。**结论：未经验证不可推荐**。
   - 钉钉：token 请求字段是驼峰命名（`clientId`、`clientSecret`、`grantType`），返回 `accessToken`、`expireIn`，不是 RFC 6749 的字段名。按 broker 文档列出的配置项，无法改写这些字段名。**结论：需要专门的适配器，broker 不能直接接**。
   - 企业微信：code 要用应用级 access token 通过 GET 交换，不是 OAuth 2.0 token 接口。**结论：需要专门的适配器**。
3. **稳定账号 ID 能否保留**：中转后本站看到的 `sub` 是 Keycloak 里的用户 ID，它和上游哪个 ID 一一对应，必须验证。飞书 `open_id` 按应用区分、`union_id` 按开发者区分、`user_id` 按租户区分，选哪个以及它是否稳定：未核实。Keycloak 首次经 broker 登录时，**必须关掉按邮箱自动关联已有用户**（具体流程名：未核实），否则又回到按邮箱合并账号。
4. **组语义**：上游的部门或角色进不来（除非调专有 API），组只能由 Keycloak 管理员手动维护。这在小团队可以接受，但要写明：**组的权威来源从此是 Keycloak，不是飞书 / 钉钉 / 企业微信**。
5. **退出和停用**：上游停用是否传到 Keycloak 未核实。须实测已有中转会话何时停止签发新授权，计入在途授权的有效窗口，再加本站会话最长 12 小时。无法证明前一段有界时，不能承诺上游停用的总时限；紧急撤权由本站管理员停用账号。

**建议**：

- 首发**不做全厂商适配**，也不写任何专有适配器。
- 飞书、钉钉、企业微信的团队先用一期本地登录。
- 有具体试用方时，只针对那一家，用 Keycloak（≥ 26.3.0）的 OAuth 2.0 broker 或专门适配器做一次**单独验收**：稳定 ID 是否保留、组怎么维护、上游停用后本站多久失效。三项都通过并写进部署文档，才推荐。
- Google Workspace 想用组映射时，也走同样的 Keycloak 中转：Keycloak 用自带的 Google 或 OIDC broker 认证，本站只对接 Keycloak。是否需要限定 `hd` 由 Keycloak 一侧配置（具体做法：未核实）。

---

## 4. 拆成可以分别合并的步骤

### 4.1 总门槛

- **默认关**：`OIDC_ENABLED` 默认 `false`。没开时，所有 OIDC 路由返回 404，行为和今天一致。
- **生产门**：第 1 步加入一个就绪检查：`OIDC_ENABLED=true` 且 `PUBLIC_BASE_URL` 不是回环地址时，启动失败并提示「OIDC 尚未完成上线步骤」。这个检查到**第 5 步**才删除。所以账号治理（第 3 步）和撤销路径（第 4 步）合并之前，任何非本机部署都开不了 SSO。
- **一期前提**：所有 OIDC 端点只在一期「已开启登录」时存在，否则 404。依赖的一期接口：`PUBLIC_BASE_URL` 校验、`auth_state`、`users`、`user_sessions`、`governance_tx`、`@requires` / `enforce_policy` 匿名白名单、CSRF 与 `Origin` 校验、`/api/auth/state`、`/api/auth/logout`、登录页、用户管理页、CLI `reset-admin`、PostgreSQL CI job。这些都还没落地，以下表格不给它们写行号。

| 步骤 | 合并后对外可见的变化 | 可单独合并的理由 | 依赖一期 |
|------|-------------------|----------------|---------|
| 1 声明式配置与 discovery | 无（默认关）；多一个离线配置检查命令 | 只有配置和校验函数，没有路由 | `PUBLIC_BASE_URL` |
| 2 登录、回调与 token 校验 | 仅本机：能跳到 IdP 再回来，回调在 token 校验后**停住**，跳 `/login?error=oidc_not_ready`，**不签发会话** | 没有会话就没有登录入口 | 已开启登录、匿名白名单、`auth_state` |
| 3 账号与组 / 角色 | 仅本机：能真正登录，签发 12 小时会话 | 生产门仍在 | `users`、`user_sessions`、`governance_tx` |
| 4 退出与撤销 | 仅本机：关闭 OIDC 时 OIDC 会话即刻失效；可选 RP 登出和 Back-Channel（默认关） | 生产门仍在 | `/api/auth/logout` |
| 5 管理界面和文档 | **删除生产门**；登录页出现 SSO 按钮；用户管理能看见和停用 OIDC 账号 | 前 4 步和第 6 步的验收全部通过才合并 | 登录页、用户管理页 |
| 6 Keycloak Compose | 新增仅供开发的复现文件，生产 compose 和 CI 都不引用 | 与应用代码无关，可以最先合并，供 2–5 步逐步验收 | 无 |

### 4.2 每步的落点、依赖和验收

**第 1 步：声明式配置与 discovery**

| 类型 | 位置 | 内容 |
|------|------|------|
| 修改 | `backend/app/config.py:23-112` | `Settings` 增加 3.1 的变量；读取方式沿用 `config.py:15-20`、`112`、`212-214` |
| 修改 | `backend/requirements.txt:1-4` | 在「FastAPI and server」段加 `authlib==1.9.11` |
| 新增（拟） | `backend/app/services/oidc_config.py` | 静态校验：HTTPS 规则、算法允许列表、组映射非空、`OIDC_DISCOVERY_URL` 只限开发、生产门；discovery 校验：issuer 逐字相等、三个端点齐全且同协议、含 `S256`。提供 `python -m app.services.oidc_config --check` 离线自检，不打印 secret |
| 新增（拟） | `backend/tests/test_oidc_config.py` | 5.1 U1–U4 |

- **理由**：先把「什么配置能开」做成一个纯函数，后面每一步都复用；配置错误在启动时就暴露，不等到用户点登录。
- **可观察验收**：`OIDC_ENABLED=false` 时现有 67 个后端单测（`README.md:180`）不变；非法配置启动失败，错误信息指出具体变量；`--check` 对 Keycloak 开发环境输出 issuer 和三个端点。

**第 2 步：登录、回调与 token 校验**

| 类型 | 位置 | 内容 |
|------|------|------|
| 修改 | `backend/app/main.py:9`、`40-48` | 导入并挂载 `oidc` 路由，列入一期匿名白名单（依赖） |
| 修改 | `backend/app/main.py:51-54` | 启动时给 `uvicorn.access` 加回调查询串过滤器；`authlib` 日志器设为 WARNING |
| 修改 | `backend/app/database.py:60-61` | `init_db` 导入新模型，`create_all` 建 `oidc_login_attempts` |
| 新增（拟） | `backend/app/models/oidc.py` | `OidcLoginAttempt` |
| 新增（拟） | `backend/app/routers/oidc.py` | `GET /api/auth/oidc/login`、`GET /api/auth/oidc/callback`：2.2 的原子消费、2.3 的校验；校验通过后跳 `/login?error=oidc_not_ready` |
| 新增（拟） | `backend/tests/test_oidc_callback.py` | 5.1 U5–U10，5.3 N1–N8、N13–N15 |

- **理由**：把最容易出错的协议部分单独评审，而这一步本身发不出会话。
- **可观察验收**：Keycloak 登录后回到 `oidc_not_ready`，响应里没有 `im_session`；访问日志里回调查询串显示为已脱敏；`oidc_login_attempts` 里对应行已被删除。

**第 3 步：账号与组 / 角色**

| 类型 | 位置 | 内容 |
|------|------|------|
| 修改 | 一期 `users` 模型（依赖） | 加 `oidc_issuer`、`oidc_subject`、`display_name`、`email_ref`；`(oidc_issuer, oidc_subject)` 唯一索引；`CHECK` 约束保证一行要么是本地账号、要么是 OIDC 账号 |
| 修改 | `backend/app/database.py:58-66` | 在 `_ensure_invoice_columns_sync`（`database.py:28`、`66`）之后、同一个启动事务里，执行新的幂等函数 `_ensure_users_oidc_sync`；约束失败时整个事务回滚，不留半迁移状态 |
| 修改 | `backend/app/routers/oidc.py`（第 2 步新增） | 回调第 ③ 段：在 `governance_tx` 里完成准入、建号或同步、重查停用、签发 12 小时会话 |
| 修改 | 一期会话校验、用户治理接口（依赖） | OIDC 账号的角色只读（409）；本地管理员账号只能由本地管理员或 CLI 管理（2.9） |
| 新增（拟） | `backend/tests/test_oidc_accounts.py` | 5.1 U11–U14，5.3 N9–N12 |

- **理由**：账号治理是撤权的基础，必须先于任何生产入口。
- **可观察验收**：三个合成账号各得到对应角色；不在组里的账号登录后 `users` 表没有新增行；与本地账号同名的 IdP 用户得到一个新的 OIDC 账号，本地账号不变。

**第 4 步：退出与撤销**

| 类型 | 位置 | 内容 |
|------|------|------|
| 修改 | 一期会话校验（依赖） | `OIDC_ENABLED=false` 时拒绝 OIDC 账号的会话 |
| 修改 | 一期 `user_sessions`（依赖），迁移写在 `_ensure_users_oidc_sync` | 加 `oidc_sid`；加 `id_token_hint`，**只有** `OIDC_RP_LOGOUT=true` 时才写，随会话一起删除，永远不返回前端（这是「不保存 IdP 令牌」的唯一例外，只为 RP 登出时出示，Okta 等要求必填） |
| 修改 | 一期 `/api/auth/logout`（依赖） | `OIDC_RP_LOGOUT=true` 且会话来自 OIDC 时，返回 IdP 的 `end_session_endpoint`；`post_logout_redirect_uri` 固定为 `{PUBLIC_BASE_URL}/login` |
| 修改 | `backend/app/routers/oidc.py` | `POST /api/auth/oidc/backchannel-logout`：`OIDC_BACKCHANNEL_LOGOUT=false` 时 404；校验按 Back-Channel Logout 1.0 §2.6（签名与算法允许列表、`iss`、`aud`、`iat`、`exp`、含 `sub` 或 `sid`、`events` 含规定成员、**不得**含 `nonce`），失败返回 400，成功删会话后返回 200。删除是幂等的，同一张令牌重放只会再删一次，所以不单独存 `jti` |
| 新增（拟） | `backend/tests/test_oidc_logout.py` | 5.1 U15–U16，5.3 N16–N17 |

- **理由**：把「谁能让会话失效」集中在一步里评审，并把 2.8 的两套验收落成测试。
- **可观察验收**：关闭 OIDC 后 OIDC 会话的下一次请求是 401，本地会话不受影响；开 Back-Channel 时，Keycloak 管理员登出该用户后，应用会话数秒内消失。

**第 5 步：管理界面和文档**

| 类型 | 位置 | 内容 |
|------|------|------|
| 修改 | `backend/app/services/oidc_config.py` | 删除生产门 |
| 修改 | `frontend/src/services/api.ts:19-24` 及一期新增的 auth 接口（依赖） | 读取 `/api/auth/state` 里的 `oidc` 字段 |
| 修改 | 一期登录页、用户管理页（依赖） | 「用公司账号登录」按钮；OIDC 账号行：显示名、SSO 标记、issuer 主机名、`sub` 末 6 位、只读角色、停用 / 启用 |
| 修改 | `deploy/README.md:101-107` 之后 | 新增「开启 OIDC」「应急恢复」「轮换 secret」「回滚」四节，引用第 3 节的厂商表 |
| 修改 | `backend/.env.example:8-11` | 加注释掉的 OIDC 示例块，只放占位值 |
| 修改 | `README.md:302` | 路线图条目 |

- **理由**：界面只是方便，安全边界都在后端，所以界面放在最后；生产门和文档一起解除，运维拿到的是完整说明。
- **可观察验收**：`npm run build`（`frontend/package.json:8`，含 `tsc`）通过；前端目前没有测试框架（`frontend/package.json:6-10`），不为此新增，界面行为由 5.2 的 Keycloak 全链路覆盖；5.2 全部通过。

**第 6 步：Keycloak Compose（仅开发）**

| 类型 | 位置 | 内容 |
|------|------|------|
| 新增（拟） | `deploy/oidc-dev/compose.yaml` | Keycloak，端口只绑 `127.0.0.1` |
| 新增（拟） | `deploy/oidc-dev/realm/invoice-dev-realm.json` | 合成 realm：三个组、四个合成账号（三个角色各一个，另一个不在任何组、邮箱未验证） |
| 新增（拟） | `deploy/oidc-dev/compose.backend-overlay.yml` | 叠加到 `docker-compose.yml`：后端加入共享网络；`db`、`backend`、`frontend` 端口用 `!override` 改成只绑回环 |
| 新增（拟） | `deploy/oidc-dev/README.md` | 启动、两侧检查、清理 |

**网络设计**：Keycloak 和容器里的后端加入同一个具名网络。后端在容器内用服务名 `keycloak:8080` 访问 discovery、token 和 JWKS；浏览器始终访问 `http://localhost:8180`，issuer 固定为这个地址。靠的是 Keycloak 的 `hostname` 写成完整 URL，再打开 `hostname-backchannel-dynamic`（[官方说明](https://www.keycloak.org/server/hostname)：「If set to true, `hostname` option needs to be specified as a full URL」）。不用 `host.docker.internal`：Linux 上它指向网桥网关，而 Keycloak 端口只发布在宿主机回环地址上，容器访问不到。

以下是本文实际用来跑探针的配置（口令都是**仅限开发的占位值**）：

```yaml
# deploy/oidc-dev/compose.yaml（拟新增；仅本机开发，占位口令）
services:
  keycloak:
    image: quay.io/keycloak/keycloak:26.8.2
    command: ["start-dev", "--import-realm"]
    environment:
      KC_BOOTSTRAP_ADMIN_USERNAME: dev-kc-admin
      KC_BOOTSTRAP_ADMIN_PASSWORD: ${KC_BOOTSTRAP_ADMIN_PASSWORD:?required}
      KC_HOSTNAME: http://localhost:8180       # 浏览器侧地址，决定 issuer
      KC_HOSTNAME_BACKCHANNEL_DYNAMIC: "true"  # 容器内经 keycloak:8080 访问时，token / jwks 跟随该地址
      KC_HTTP_ENABLED: "true"
      KC_HEALTH_ENABLED: "true"
    ports:
      - "127.0.0.1:8180:8080"
    volumes:
      - ./realm:/opt/keycloak/data/import:ro
    networks: [oidc]
    healthcheck:
      test: ["CMD-SHELL", "exec 3<>/dev/tcp/127.0.0.1/9000 && printf 'GET /health/ready HTTP/1.0\\r\\n\\r\\n' >&3 && grep -q UP <&3"]
      interval: 5s
      timeout: 5s
      retries: 60
networks:
  oidc:
    name: im-oidc-dev
    external: true
```

realm 里客户端的关键设置（节选，secret 是示意占位符；部署时在 IdP 设置与后端环境变量匹配的值）：

```json
{
  "clientId": "invoice-manager",
  "publicClient": false,
  "secret": "dev-only-client-secret",
  "standardFlowEnabled": true,
  "implicitFlowEnabled": false,
  "directAccessGrantsEnabled": false,
  "redirectUris": ["http://localhost:15173/api/auth/oidc/callback"],
  "attributes": {
    "pkce.code.challenge.method": "S256",
    "backchannel.logout.url": "http://backend:18080/api/auth/oidc/backchannel-logout",
    "backchannel.logout.session.required": "true",
    "post.logout.redirect.uris": "http://localhost:15173/login"
  },
  "protocolMappers": [{
    "name": "groups", "protocol": "openid-connect",
    "protocolMapper": "oidc-group-membership-mapper",
    "config": {"claim.name": "groups", "full.path": "true",
               "id.token.claim": "true", "access.token.claim": "false", "userinfo.token.claim": "true"}
  }]
}
```

探针里 `backchannel.logout.url` 指向的是一个只记录请求的临时接收容器；这里换成了应用将来的地址。

后端叠加文件（第 3 步以后才生效）：

```yaml
# deploy/oidc-dev/compose.backend-overlay.yml（拟新增）
# 用法：docker compose -f docker-compose.yml -f deploy/oidc-dev/compose.backend-overlay.yml up
services:
  db:
    ports: !override ["127.0.0.1:5435:5432"]
  backend:
    ports: !override ["127.0.0.1:18080:18080"]
    networks: [default, oidc]
    environment:
      PUBLIC_BASE_URL: http://localhost:15173
      OIDC_ENABLED: "true"
      OIDC_ISSUER: http://localhost:8180/realms/invoice-dev
      OIDC_DISCOVERY_URL: http://keycloak:8080/realms/invoice-dev/.well-known/openid-configuration
      OIDC_CLIENT_ID: invoice-manager
      OIDC_CLIENT_SECRET: ${OIDC_CLIENT_SECRET:?required}
      OIDC_ADMIN_GROUPS: /invoice-admins
      OIDC_BOOKKEEPER_GROUPS: /invoice-bookkeepers
      OIDC_VIEWER_GROUPS: /invoice-viewers
  frontend:
    ports: !override ["127.0.0.1:15173:15173"]
networks:
  oidc:
    name: im-oidc-dev
    external: true
```

`OIDC_DISCOVERY_URL` 让拉取地址和 issuer 前缀不一致，偏离了 Discovery §4.3 的字面要求。应用仍然断言文档里的 `issuer` 等于 `OIDC_ISSUER`，所以对 issuer 的信任不变；这个变量只在回环 `http` 下允许（3.1）。

**两侧检查**（已实跑，见第 6 节）：

```bash
docker network create im-oidc-dev   # 本机地址池用尽时加 --subnet <不冲突的网段>
docker compose -p im-kc-dev -f deploy/oidc-dev/compose.yaml up -d --wait
# 浏览器一侧：issuer 和授权端点都在 localhost:8180
curl -sf http://localhost:8180/realms/invoice-dev/.well-known/openid-configuration
# 容器一侧：issuer 不变，token_endpoint / jwks_uri 变成 keycloak:8080
docker run --rm --network im-oidc-dev curlimages/curl:8.11.1 -sf \
  http://keycloak:8080/realms/invoice-dev/.well-known/openid-configuration
# 叠加后端口只绑回环
docker compose -f docker-compose.yml -f deploy/oidc-dev/compose.backend-overlay.yml config --format json
```

- **理由**：可复现的 IdP 是第 2–5 步每一步验收的前提，而且不碰应用代码。
- **可观察验收**：两侧 discovery 断言通过；`docker compose config` 里三个服务的端口都只有 `127.0.0.1`；`deploy/docker-compose.yml` 和 CI 都不引用这些文件。
- **实跑程度**：本文只跑了 Keycloak 和不经过应用的探针（第 6 节），**不是**应用端到端。叠加文件只做了 `docker compose config` 解析，没有启动后端。

---

## 5. 测试

框架沿用 repo 现有的：`pytest 7.4.4` + `pytest-asyncio 0.23.3` + `fastapi.testclient.TestClient`（Starlette 0.35.1，底层 httpx 0.26.0）+ `monkeypatch`，数据库夹具照 `backend/tests/test_m2b_apis.py:117-147` 的 SQLite `StaticPool` + `dependency_overrides` 写法。要测 `Secure` Cookie 时用 `TestClient(app, base_url="https://testserver")`，因为 httpx 只在 https 下回传 `Secure` Cookie。IdP 一律用桩：`httpx.MockTransport` 通过 Authlib 透传的 `transport` 参数注入（源码核对：`HTTPX_CLIENT_KWARGS` 含 `transport`）；JWKS 和 ID Token 用测试里现场生成的 RSA 密钥签发**合成**数据。并发用例标 `@pytest.mark.postgres`，只在设置了测试数据库地址时运行，依赖一期的 PostgreSQL CI job。

下面所有用例都是**拟实现**，当前一条都不存在。

### 5.1 单元

| 编号 | 输入 | 预期 | 写法 |
|------|------|------|------|
| U1 | `PUBLIC_BASE_URL=https://…`，`OIDC_ISSUER=http://…` | 启动校验失败，原因为 issuer 非 HTTPS | `validate_oidc_settings` 参数化，`pytest.raises` |
| U2 | `OIDC_ID_TOKEN_ALGS` 含 `none` 或 `HS256` | 失败，原因为算法不允许 | 同上 |
| U3 | 三个角色组都为空；`OIDC_DISCOVERY_URL` 配在 https 部署上；非回环地址 + 生产门未解除 | 各自失败，原因不同 | 同上 |
| U4 | 桩 discovery：issuer 多一个结尾斜杠；缺 `jwks_uri`；不含 `S256`；端点是 `http` | 各自失败 | `check_discovery(metadata_dict, …)`，纯函数不联网 |
| U5 | 发起登录 | 302 的 `Location` 含 `response_type=code`、`code_challenge_method=S256`、`nonce`、`state`；库里存的是哈希，Cookie `im_oidc` 带 `HttpOnly`、`Path=/api/auth/oidc` | TestClient，`follow_redirects=False`，查库 |
| U6 | token 响应没有 `id_token` | 失败页，不建号 | `MockTransport` 返回只有 `access_token` 的 JSON |
| U7 | 合成 ID Token 的 `aud` 是别的应用、`azp` 是本应用 | 拒绝 | 桩签发，断言 `claims_options` 里有 `aud`。这条专门防 2.3 说的 Authlib 默认行为 |
| U8 | 组声明是字符串、对象、混合数组；完全缺失 | 都按失去准入处理 | 参数化 |
| U9 | 同时命中管理员组和只读组 | 角色为管理员 | 纯函数 `map_role(groups, config)` |
| U10 | `authlib` 日志器级别 | 应用启动后不低于 WARNING；登录全流程的 `caplog` 里没有 `code_verifier`、`state`、`code` 原值和 secret | `caplog` |
| U11 | 本地账号 `alice` 已存在，IdP 的 `preferred_username` 和邮箱都对应 `alice` | 新建一个 OIDC 账号，本地账号字段和会话不变 | 查库前后对比 |
| U12 | `email_verified` 为 `false`、字符串 `"true"`、缺失、`true` | 只有布尔 `true` 时写 `email_ref` | 参数化 |
| U13 | 停用和回调签发会话并发，两种先后顺序 | 被停用账号的有效会话数都是 0 | `@pytest.mark.postgres`，两个连接，事务中插入 `pg_sleep` 控制顺序（与第 6 节实跑的写法相同） |
| U14 | 同一 `(iss, sub)` 两个首登并发 | 只有一行账号 | `@pytest.mark.postgres` |
| U15 | `OIDC_ENABLED=false` 后，持有 OIDC 会话的请求 | 401；本地会话 200 | monkeypatch 设置后重建 app |
| U16 | 合成 logout token：缺 `events`、含 `nonce`、`aud` 不对、既无 `sub` 也无 `sid` | 400，会话不变；合法令牌返回 200 并删除会话，重放再次 200 | 桩签发 |

### 5.2 Keycloak 容器全链路

环境用第 6 步的文件。不进 CI，每步合并前手动或脚本执行，并在 PR 里贴输出。脚本化登录要注意：Keycloak 在 `http://localhost` 下签发的登录 Cookie 也带 `Secure`，浏览器把 `localhost` 当安全上下文会照常发送，但 Python 的 Cookie 处理不会（本文探针为此改写了 Cookie 策略）。所以界面相关的条目用 Chrome 或 Firefox 手动走；Safari 在 `http://localhost` 下的表现未核实。

| 编号 | 输入 | 预期 | 写法 |
|------|------|------|------|
| K1 | 启动 Keycloak 和叠加后的开发栈 | 两侧 discovery 断言通过；`docker compose config` 里只有 `127.0.0.1` 端口；从局域网另一台机器访问 `http://<本机IP>:18080/api/health` 失败 | 4.2 的命令 |
| K2 | 一期 `bootstrap-admin` 开启登录后，点 SSO | 跳到 `localhost:8180` 的登录页 | 浏览器 |
| K3 | 记账员账号登录 | 能上传、编辑；`POST /api/settings/llm/configure` 返回 403 | 浏览器 + curl 带会话 Cookie |
| K4 | 只读账号登录 | 能查询、预览、导出；`POST /api/invoices/upload` 返回 403 | 同上 |
| K5 | 管理员账号登录 | 用户管理里能看到三个 OIDC 账号，角色只读 | 浏览器 |
| K6 | 不在任何组的账号登录 | 统一失败页；`users` 表没有新增行 | 浏览器 + `psql` |
| K7 | 先建本地账号 `dev-bookkeeper`，再让 IdP 的同名账号 SSO | 得到新的 OIDC 账号，本地账号不变 | 同上 |
| K8 | Keycloak 管理台把记账员移出组 | 已有会话到期前仍可用；再次 SSO 被拒，残余会话被删，`is_active` 不变；加回组后可以登录 | 改会话 `expires_at` 模拟到期 |
| K9 | Keycloak 停用只读账号 | 不开 Back-Channel：会话到期前仍可用，到期后不能再登录。开 Back-Channel：**仍然**没有通知（与第 6 节一致） | 同上 |
| K10 | 开 Back-Channel，在 Keycloak 管理台登出管理员账号 | 数秒内应用会话被删，下一次请求 401 | 浏览器 + `psql` |
| K11 | 回滚演练：同版本 `OIDC_ENABLED=false`；再按 2.11 走一遍「恢复备份 → 清空会话 → 回升」 | 关闭后 OIDC 会话 401，本地会话正常；回升后旧会话全部失效 | 按步骤记录 |
| K12 | 前后端实效核对 | `/api/auth/state` 的 `oidc` 与按钮是否显示一致；`im_session` 的属性在浏览器开发者工具里可见；IdP 登记的回调地址等于 `{PUBLIC_BASE_URL}/api/auth/oidc/callback` | 浏览器 + curl `-I` |

### 5.3 负面安全验收

| 编号 | 场景 | 输入 | 预期 | 写法 |
|------|------|------|------|------|
| N1 | 篡改 state | 回调 `state` 改一个字符 | 失败页；不请求 token 接口；合法尝试仍可消费 | TestClient + 计数型桩 IdP |
| N2 | 复用 state | 同一回调 URL 请求两次 | 第二次失败，不签发会话 | 同上 |
| N3 | 错误浏览器 | 合法 `state`，`im_oidc` 是别的值 | 失败；随后合法浏览器仍能完成（示例 B） | 同上 |
| N4 | 并发回调 | 同一合法回调两个并发请求 | 恰好一个进入换 token | `@pytest.mark.postgres` |
| N5 | 篡改或复用 nonce | 合成 ID Token 的 `nonce` 与服务端保存的不同；或是上一次登录的 ID Token | 拒绝 | 桩签发 |
| N6 | 过期、签名错、`aud` 错 | `exp` 已过且超出宽限；用另一把密钥签名；`aud` 为别的客户端 | 都拒绝 | 桩签发，参数化 |
| N7 | `alg=none` | 头部 `alg` 为 `none` 的未签名合成样本 | 在交给 Authlib 之前就被允许列表拒绝 | 桩数据 |
| N8 | issuer 变化 | discovery 的 `issuer` 变了，或 ID Token 的 `iss` 与配置不同，或回调带的 `iss` 参数不同 | 拒绝；discovery 不一致时 OIDC 不可用，本地登录不受影响 | 桩 discovery |
| N9 | 未验证邮箱 | `email_verified=false`，邮箱与某本地账号相同 | 按 `(iss, sub)` 建新账号；不存邮箱；不关联本地账号 | 查库 |
| N10 | 邮箱撞已有用户 | `email_verified=true`，邮箱与本地管理员相同 | 同上；本地管理员的会话和角色不变 | 查库 |
| N11 | 授权组变化 | 已登录用户的组从管理员改为只读，再次 SSO | 角色变为只读；改为无组时拒绝并删除其全部会话 | 桩 IdP 换返回值 |
| N12 | IdP 停用后在承诺时限内失效 | 停用后会话 `expires_at` 推到过去 | 下一次请求 401；再次 SSO 被拒（K9 实测部分） | 单元改时间 + K9 |
| N13 | HTTP | `PUBLIC_BASE_URL=https://…` 而 discovery 端点是 `http://`；token 接口返回 302 指向 `http://` | 不开启 OIDC；重定向不被跟随，登录失败 | 桩 discovery + `MockTransport` 返回 302 |
| N14 | 回调或登录后跳转被篡改 | 登录请求带 `?next=https://evil.example`；回调带多余的 `redirect_uri` 参数 | 忽略，只跳 `/` 或 `/login?error=oidc` | TestClient 查 `Location` |
| N15 | 日志泄漏 | 完整回调流程 | 访问日志里回调查询串已脱敏 | `caplog` 捕获 `uvicorn.access` |
| N16 | 伪造的 Back-Channel 请求 | 用另一把密钥签的 logout token；`OIDC_BACKCHANNEL_LOGOUT=false` 时的任意请求 | 400；关闭时 404；会话不变 | 桩签发 |
| N17 | 伪造回调撤会话 | 没有有效登录尝试，直接带着某人的 `sub` 构造回调 | 在原子消费那一步失败，那个人的会话不变 | TestClient |

### 5.4 两个防御性测试示例（拟实现，未执行：被测模块还不存在）

示例 A：配置校验。全部用合成值，不联网。

```python
# backend/tests/test_oidc_config.py（拟实现）
import pytest
from app.services.oidc_config import OidcConfigError, check_discovery, validate_oidc_settings

BASE = dict(
    public_base_url="https://invoice.example.test",
    oidc_enabled=True,
    oidc_issuer="https://idp.example.test/realms/acme",
    oidc_client_id="invoice-manager",
    oidc_client_secret="test-only-secret",
    oidc_admin_groups="/invoice-admins",
)

@pytest.mark.parametrize("override, reason", [
    ({"oidc_issuer": "http://idp.example.test/realms/acme"}, "issuer_not_https"),
    ({"oidc_id_token_algs": "RS256,none"}, "alg_not_allowed"),
    ({"oidc_id_token_algs": "HS256"}, "alg_not_allowed"),
    ({"oidc_admin_groups": ""}, "no_group_mapping"),
])
def test_unsafe_settings_fail_closed(override, reason):
    with pytest.raises(OidcConfigError) as exc:
        validate_oidc_settings(**{**BASE, **override})
    assert exc.value.reason == reason

def test_discovery_issuer_must_match_exactly():
    metadata = {  # 桩数据
        "issuer": BASE["oidc_issuer"] + "/",
        "authorization_endpoint": "https://idp.example.test/auth",
        "token_endpoint": "https://idp.example.test/token",
        "jwks_uri": "https://idp.example.test/certs",
        "code_challenge_methods_supported": ["S256"],
    }
    with pytest.raises(OidcConfigError) as exc:
        check_discovery(metadata, expected_issuer=BASE["oidc_issuer"],
                        public_base_url=BASE["public_base_url"])
    assert exc.value.reason == "issuer_mismatch"
```

示例 B：回调接口拒绝错误浏览器，而且不能因此烧掉合法尝试。不涉及任何令牌。

```python
# backend/tests/test_oidc_callback.py（拟实现）
from datetime import datetime, timedelta, timezone
from hashlib import sha256

def _h(value: str) -> str:
    return sha256(value.encode()).hexdigest()

def test_wrong_browser_cannot_burn_a_valid_attempt(oidc_client, db, stub_idp):
    # 业务规则：别的浏览器拿着合法 state 回调会被拒，且合法浏览器随后仍能完成同一次登录
    db.add(OidcLoginAttempt(
        state_hash=_h("state-1"), browser_hash=_h("browser-A"),
        nonce="n-1", code_verifier="v-1",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
    db.commit()

    oidc_client.cookies.set("im_oidc", "browser-B", path="/api/auth/oidc")
    r = oidc_client.get("/api/auth/oidc/callback?code=c-1&state=state-1", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login?error=oidc"
    assert stub_idp.token_requests == 0
    assert "im_session" not in r.cookies

    oidc_client.cookies.set("im_oidc", "browser-A", path="/api/auth/oidc")
    oidc_client.get("/api/auth/oidc/callback?code=c-1&state=state-1", follow_redirects=False)
    assert stub_idp.token_requests == 1
```

`oidc_client`、`db` 照 `backend/tests/test_m2b_apis.py:117-147` 的夹具写；`stub_idp` 是一个 `httpx.MockTransport`，统计 token 接口被调用的次数。

---

## 6. 已执行的验证和证据边界

以下沿用原作者的探针记录。本次文档冻结未重跑容器。

**环境**：macOS arm64；Docker 29.8.2，Docker Compose v5.5.0；`quay.io/keycloak/keycloak:26.8.2`；`postgres:16-alpine`（PostgreSQL 16.16）；`python:3.11-slim-bookworm`（Python 3.11.18）；`curlimages/curl:8.11.1`。所有脚本、容器和临时文件都在仓库以外，跑完已删除，没有提交。和第 4 步示例唯一的偏差：本机默认地址池已用尽，创建共享网络时加了 `--subnet`，网络和 compose 项目也换了一个不与本机其他环境冲突的名字。

| 检查 | 结果 |
|------|------|
| Keycloak discovery，浏览器侧 | `issuer`、授权、token、`jwks_uri`、`end_session_endpoint` 都是 `http://localhost:8180/…`；`backchannel_logout_supported=true`；`code_challenge_methods_supported=["plain","S256"]`；`id_token_signing_alg_values_supported` 含 `HS256`、`HS384`、`HS512`，不含 `none` |
| Keycloak discovery，容器侧（经服务名访问） | `issuer` 和授权端点不变，仍是 `localhost:8180`；`token_endpoint`、`jwks_uri` 变成 `http://keycloak:8080/…`；`end_session_endpoint` 仍是浏览器侧地址 |
| 不带 PKCE 的授权请求 | 302 回调地址，`error=invalid_request`，`Missing parameter: code_challenge_method`，并带 `iss` 参数 |
| 未登记的回调地址 | HTTP 400 |
| 四个合成账号的真实授权码 + PKCE 登录（不经过应用） | ID Token 的 `iss` 为 `http://localhost:8180/realms/invoice-dev`，`aud` 和 `azp` 为 `invoice-manager`，`sub`、`sid` 非空；三个组账号的 `groups` 为完整路径；不在组的账号**没有** `groups` 声明；它的 `email_verified` 为 `false` |
| 停用只读账号 | 接收端**没收到**登出令牌；IdP 会话仍是 1 个；refresh 被拒：`invalid_grant`、`User disabled` |
| 把记账员移出组 | 没收到登出令牌；IdP 会话仍在；refresh 成功 |
| 管理员在 Keycloak 登出管理员账号 | 收到 1 张登出令牌，含 `iss`、`aud`、`sub`、`sid`、`events`，没有 `nonce`；IdP 会话 0 个；refresh 被拒：`Session not active` |
| 删除不在组的账号 | 没收到新的登出令牌 |
| PostgreSQL：带浏览器绑定的原子消费 | 绑定错误删除 0 行且原记录仍在；过期删除 0 行；并发消费一边 1 行、一边 0 行 |
| PostgreSQL：停用与建会话并发（行锁） | 两种先后顺序下被停用账号的会话都是 0；不加锁的对照组为 1 |
| Compose 叠加端口 | 不加 `!override` 时，后端同时存在全网卡和 `127.0.0.1` 两个映射；加了以后 `db`、`backend`、`frontend` 都只剩 `127.0.0.1`；后端同时在 `default` 和共享网络里，原有环境变量保留。只解析了配置，没有启动 |
| 依赖解析（linux/arm64） | 完整 `backend/requirements.txt` + `invoice-core`，加不加 `authlib==1.9.11` 对比：只新增 `authlib 1.9.11`、`joserfc 1.8.0`，其余版本不变；`cryptography 51.0.1`、`fastapi 0.109.0`、`starlette 0.35.1`、`httpx 0.26.0` |
| 固定栈导入 | FastAPI 0.109.0 / Starlette 0.35.1 / httpx 0.26.0 下导入 Authlib 的 Starlette 和 httpx 客户端成功，有一条 `httpx2` 弃用提示 |
| Authlib 1.9.11 源码 | 2.2–2.4、2.11 引用的行为逐条读过源码 |

**没有执行的**：任何应用侧 OIDC 代码（还不存在）；5.1–5.3 的全部用例；应用端到端；Keycloak 以外的任何 IdP 的实际登录；authentik 文档所说的「停用即发 back-channel」；Keycloak OAuth 2.0 broker 对飞书、钉钉、企业微信的实际对接；Linux 主机上的容器网络；x86_64 上的依赖解析；Safari。

---

## 附：参考资料

**标准**

- [OpenID Connect Core 1.0](https://openid.net/specs/openid-connect-core-1_0.html)：§3.1.3.7 ID Token 校验，§5.7 `iss` + `sub` 是唯一稳定标识
- [OpenID Connect Discovery 1.0](https://openid.net/specs/openid-connect-discovery-1_0.html)：§4.3 issuer 必须一致
- [OpenID Connect Back-Channel Logout 1.0](https://openid.net/specs/openid-connect-backchannel-1_0.html)：§2.4 登出令牌，§2.6 校验，§2.8 响应
- [OpenID Connect RP-Initiated Logout 1.0](https://openid.net/specs/openid-connect-rpinitiated-1_0.html)：`post_logout_redirect_uri` 必须预先登记并精确匹配
- [RFC 9700 OAuth 2.0 Security Best Current Practice](https://www.rfc-editor.org/rfc/rfc9700.html)：§2.1 一次性且绑定浏览器的 state，§2.1.1 PKCE 与 S256，§2.6 不得明文传输授权响应，§4.2.4 Referrer 与 state 失效，§4.4.2 单授权服务器无需防混淆，§4.11.1 不得开放重定向
- RFC 7636（PKCE）、RFC 9207（授权响应中的 `iss` 参数）

**同类产品**

- [GitLab：OpenID Connect](https://docs.gitlab.com/administration/auth/oidc/)、[GitLab：OmniAuth 通用设置](https://docs.gitlab.com/integration/omniauth/)
- [Grafana：Generic OAuth](https://grafana.com/docs/grafana/latest/setup-grafana/configure-access/configure-authentication/generic-oauth/)
- [Outline：OIDC](https://docs.getoutline.com/s/hosting/doc/oidc-8CPBm6uC0I)

**IdP**：见 3.2 各行链接；Keycloak 另见 [hostname](https://www.keycloak.org/server/hostname)、[OAuth 2.0 broker](https://www.keycloak.org/docs/latest/server_admin/index.html#_identity_broker_oauth)、[26.7.5 发布说明](https://www.keycloak.org/docs/26.7.5/release_notes/index.html)；authentik 另见 [前后通道登出](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/frontchannel_and_backchannel_logout/)；Okta 另见 [groups 声明](https://developer.okta.com/docs/guides/customize-tokens-groups-claim/main/)；Entra 另见 [组声明与应用角色](https://learn.microsoft.com/en-us/security/zero-trust/develop/configure-tokens-group-claims-app-roles)；Google 另见 [RISC](https://developers.google.com/identity/protocols/risc)。

**库**：Authlib 1.9.11 源码（`integrations/base_client/async_openid.py`、`integrations/starlette_client/apps.py`、`integrations/httpx_client/utils.py`、`oidc/core/claims.py`、`jose/rfc7519/claims.py`）；joserfc 1.8.0 源码（`jws.py`、`_rfc7518/jws_algs.py`）；uvicorn 0.27.0 源码（`protocols/utils.py`、`protocols/http/h11_impl.py`）。
