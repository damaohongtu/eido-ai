# 用户模型与个人默认模型

模型设置入口为网页/H5 的「账户 → 模型设置」。当前支持 Anthropic Messages
兼容协议；仅有 OpenAI 兼容接口的服务需先经过协议转换网关。

## 配置归属和持久化

沙盒部署中，模型配置、个人默认偏好及上游密钥全部由 **Gateway** 管理：

- 平台公共模型：已有 `backend/config/models.yaml`。
- 管理员用户预置：`EIDO_USER_MODELS_FILE` 指定的 YAML 文件。
- 用户自建模型与个人默认：Gateway 数据卷中的 `model_settings.db`。
- 数据库内容加密，密钥位于同一持久卷的 `.secrets/model-settings.key`；备份和恢复
  必须同时包含数据库与加密密钥，不能只复制数据库。加密密钥不进入用户容器。

用户运行时每次请求/执行从 Gateway 读取不含上游地址和密钥的模型目录，不保存本地
配置副本。个人密钥不会注入用户容器，也不会随设置 GET 响应返回浏览器。
单进程本地模式使用同一套存储与规则，但无需远程读取目录。

## 管理员在 Gateway 启动时预置

将以下文件放入已挂载的 `backend/config/user-models.yaml`：

```yaml
version: 1
users:
  test1:                         # 稳定的认证 user_id，不是显示名称
    default: work                # 当前用户预置 ID，也可填平台目录中的 ID
    models:
      - id: work
        label: 团队 GLM
        model: glm-5.3
        description: 管理员提供的工作模型
        provider:
          base_url: https://example.com/anthropic
          api_key_env: GLM_API_KEY
          small_fast_model: glm-5.3
```

在 `docker/.env` 中设置：

```dotenv
EIDO_USER_MODELS_FILE=/app/config/user-models.yaml
```

密钥变量必须存在于 **Gateway 容器环境**。`GLM_API_KEY` 等现有变量已由 Compose
透传；额外自定义变量需要在部署配置中显式传入 Gateway，不能只写在宿主机 `.env`
就假设容器可读取。也支持 `auth_token_env`，与 `api_key_env` 二选一。
预置模型必须提供独立地址及密钥，不回退使用平台凭据。

启动时校验预置及默认模型；重启不会覆盖用户在页面保存的模型和偏好。预置文件可按
用户持续维护，撤销预置后该模型不再可用。预置模型内部 ID 为 `assigned.<id>`，个人
模型使用生成的 `user.<uuid>`，不会因显示名称相同而覆盖平台模型。

## 默认值与会话

模型优先级：请求明确指定 → 会话已选模型 → 个人默认 → 管理员用户默认 → 平台默认。

- 创建新会话时固定当时解析的模型；修改个人默认不修改已有会话。
- 旧会话没有 model 时，在下一次执行时解析并记录实际模型。
- API 明确传 `model` 时会更新会话模型，保留原有 API 行为。
- 个人模型停用/删除后，个人默认恢复继承；明确指定不可用模型的会话会报错，用户
  必须重新选择，不会静默改用另一个 Provider。
- 排队消息固定其提交时选择的模型 ID。已开始的 SDK 轮次固定其目录快照。
  Gateway 转发每个上游请求时重新验证配置，因此密钥轮换立即对后续上游请求生效，
  停用/删除也会阻止后续请求；不会取消已经建立的响应流。
- 定时任务通过同一用户默认规则创建新会话。

## Chat API 兼容性

`POST /api/v1/chat/chat`（已有会话）、`POST /api/v1/chat/completions`（可自动创建
会话）继续支持可选的 `model`。不传或传 `null`/空串兼容旧调用，按上述优先级选择。
`GET /api/v1/chat/models` 返回当前身份可使用的 ID 及有效默认值，不返回密钥。

```json
{
  "session_id": "example-session",
  "assistant_message_id": "reply-unique-001",
  "model": "user.<从模型列表取得的ID>",
  "messages": [{"role": "user", "content": "你好"}]
}
```

客户端不能引用其他用户的个人模型；Gateway relay 也按用户身份重新校验归属。

## 页面设置与网络访问

个人模型支持新增、编辑、启用/停用、删除及设置默认。编辑时密钥留空表示保留；
变更 Base URL 时必须重新输入密钥。测试连接是独立操作，会发送少量 Token 的
Anthropic Messages 请求；连接成功不代表已经验证完整工具调用和 Agent 能力。

个人地址默认只允许公开 IP，拒绝指向 loopback、内网和元数据地址；转发解析并固定
目标 IP，TLS 保持原始域名验证，不跟随重定向。需要访问可信内网模型时，管理员在
Gateway 显式配置精确的 host:port，例如：

```dotenv
EIDO_MODEL_ALLOWED_HOSTS=llm.internal.example:443,host.docker.internal:4000
```

此放行仅用于个人自建模型。管理员维护的平台/预置地址属于部署配置，不受个人地址
限制。个人模型不继承平台密钥、Base URL 或快速模型；快速模型留空则使用自身模型。

## 升级

本功能同时修改前端、Gateway 和用户运行时，需先执行 `frontend` 的 `npm run build`，
更新 Gateway 及 user 镜像，并在旧任务完成后更新既有用户运行时（保留数据卷）。
旧版用户容器依赖启动时目录快照，不支持本功能的动态目录协议。
