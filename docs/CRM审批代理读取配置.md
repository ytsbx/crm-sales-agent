# CRM 审批代理读取配置

默认保持 OA_DELEGATED_READ_ENABLED=false。业务接口读取开关独立于 OA_APPROVAL_READ_ENABLED（旧个人授权）。本次未变更 OA、生产环境、外部账户或数据库结构。

在测试环境确认 OA_OIDC_ENABLED、IDENTITY_PLATFORM_BINDINGS_ENABLED 已启用，统一登录和服务凭据已配置。复用 OA_OIDC_ISSUER、OA_OIDC_CLIENT_ID、OA_TENANT_ID、OA_SSO_SERVICE_TOKEN。不要替换个人授权客户端，也不要为本功能关闭 OA_OIDC_REQUIRED。若已强制统一登录，其余两种入口仍按原有策略禁用。

在每个环境的安全密钥目录单独生成 RSA 签名密钥。仅 CRM 服务账号可读私钥，勿放入仓库、构建目录、聊天或日志。公钥 PEM 及其 SHA256 指纹通过双方约定的渠道提交 OA。私钥文件需要是本机可读的 PEM，使用密钥管理系统挂载。以下示例在受控空目录执行一次，禁止覆盖现有密钥。

```sh
umask 077
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out employee-signing.pem
openssl pkey -in employee-signing.pem -pubout -out employee-signing.pub.pem
openssl pkey -pubin -in employee-signing.pub.pem -outform DER | openssl dgst -sha256
```

确认 OA 已登记对应应用公钥、允许登录方式、企业标识、员工绑定和开通审批读取，且 audience 与 issuer 拼接路径一致后，再配置并重启 CRM 后端。

```dotenv
OA_DELEGATED_READ_ENABLED=true
OA_DELEGATED_READ_KEY_FILE=/run/secrets/employee-signing.pem
OA_DELEGATED_READ_METHODS=["oa_oidc","dingtalk","password"]
OA_DELEGATED_READ_TIMEOUT=5
```

首次启用时，已有钉钉或密码登录的会话需重新登录取得绑定。登录时身份平台异常不会阻止本地登录，但需等 OA 恢复后重新登录才能代理读取。CRM 续期不重新绑定。OA 登录沿用平台校验。共用初始密码需使用本人 OA 或钉钉核验，或设置独立密码并重新登录。代理失败不回退个人授权或缓存。审批表单目录仍走旧接口。关闭本功能时，将 OA_DELEGATED_READ_ENABLED 改回 false 并重启以恢复个人授权方式。若回退到不识别新会话绑定的老程序，受影响的本地用户需重新登录。

验收按同目录《OA审批代理读取联调提示词.txt》执行，检查站点响应禁止缓存，勿将个人登录凭据贴入验收记录。
