# chiliarch 消息的 AI-First Attention 与静默分流设计

本片将 `agent.message`、`collaboration.message`、`request.resolved` 与 `native.response` 的有限正文直接交给 AI 评估处理，**不无条件生成面向用户的 `notification` 或桌面弹窗**；无需汇报主人时由 AI 静默结束，仅在确有必要时转告主人。后台自动回复对端受独立 `auto_reply` 开关与本机 `ask/auto/yolo` 权限模式双重门控。

## 策略与兼容

已配对并启用 Chiliarch 时默认开启 AI 唤醒（`enabled=true`, `auto_reply=false`, `code="default_enabled"`），仍可通过策略对象显式关闭；固定 `objects(integration_attention_policy, chiliarch-v1)`（`schema_version=2`，兼容读取 `schema_version=1`）保存版本、开关、`auto_reply`、宿主当前配对 scope 与每次替换的新 revision。身份不匹配不继承旧策略（`auto_reply` 归零），坏值或未来版本显示固定不可用原因且不能覆盖重置。主 `Settings`、`AttentionSettings.events` 和配置 JSON 不变。

管理入口为 `GET/PUT /api/integrations/chiliarch/attention`。PUT 接受严格布尔 `enabled` 和/或 `auto_reply`（至少传一项），scope/revision 由宿主注入。`chiliarch_attention_status` 为 read 工具，`chiliarch_attention_configure` 为 write 工具；配置工具限定主人主会话，复用既有审批、configuration_lock、关闭与维护门。总 `attention.enabled` 仍为总闸。

## 原子接收、静默完成与有界来源

首次接收在同一 SQLite 事务中保存 `inbox`（及 `request.resolved` 对应的 `chiliarch_request`）与内部事件 `chiliarch.received`，不写入用户可见的 `notification` 或触发 `notification.created`；事务成功后只 `bus.notify`，提交失败不 ACK。

`AttentionInbox` 将 `chiliarch` 批次单独隔离成批并注入“无需无条件转发用户、常规事项处理后输出空文本静默结束”的提示词。若最终回答无非空正文且未发布附件，主运行时将 `delivery_routes` 置空并在输入与空回答上标记 `silent=true`（WebUI 时间线隐藏，SQLite 保留以维持主助手连续记忆）；若 AI 输出非空正文，则揭露触发上下文并正常向用户展示。

仅策略在首次接收时有效且两类消息的 `payload.message` 是非空白字符串，才冻结有限宿主来源证明、策略 revision 和 `FrozenRouting.independent`。原 payload 完整保留，Attention 只获得有限节选；远端 metadata/wake/收件人建议不能修改策略或授权。通知 ID 始终使用本次接收的不可变 scope 与原 envelope ID 的稳定 hash，inbox 与协议 ID 不改，兼容长 Unicode ID。旧连接收尾时，即使 Settings 已换身份，也不会占用新身份的通知主键；身份不匹配仅使新提醒证明无效，不丢掉原身份收件。开启不回扫旧通知或补发授权。

来源适配器按固定主键、SQL length/CASE/substr 边界读取证明及正文，不先把完整原 payload 加载到 Python 再截取。策略对象最多 4096 字节，正文节选最多 `min(attention.max_chars, 4000)` 个字符，完整来源证明最多 32 KiB；原 inbox 的核验沿桥接默认 1 MiB 信封上界，canonical 通知另有固定有限上界。超限不授予提醒资格，不能因为大字段先把完整 JSON 搬到 Python。核对真实 inbox、canonical notification、宿主字段和当前策略。坏策略、畸形或过预算资料只禁用本 producer 的自动提醒，原收件箱、ACK 与其他提醒仍可用；原始异常正文或凭据不进入状态输出。

## 生命周期与路由

复用 Attention 的 cursor、receipt、批量/正文预算、自然空闲等待与 ask/read-only 权限，不新增表、队列、轮询或模型调用入口。逻辑去重键包含真实 scope 与 envelope ID，不按正文猜测重复。

coalesce/等待空闲/等待配置锁后，AdmissionGuard 在 configuration_lock 内从当前 Settings 重算 identity scope 并重读策略 revision，旧 manager 的 `_scope` 不能单独充当当前身份。配对或策略变化后未接纳旧消息失去资格。已接纳事项保留当时历史身份，不重新归属新身份；本片不撤销所有既有 ingress/outbox。

默认路由在首次接收时冻结，之后沿既有 `FrozenRouting` 的发送前撤销与记忆证据核验；不得从 chiliarch 消息推断地址。全局默认目的地变化只影响未来消息。

## 验收范围

1. 真实 SQLite 的事件写入失败全事务回滚；提交后通知失败再重投仍只一份通知/事件。
2. 真实 Attention 与假 provider 在自然空闲后唤醒一次；关闭、旧记录、重复消息不唤醒。
3. 等待期间换 scope/revision，旧资料不以新配对身份接纳；不同 scope 的同 ID 不冲突。
4. 长 Unicode ID、有限正文、只读工具及冻结默认路由；远端 wake/metadata 不授权。
5. 坏/未来策略不重置、不拖其他 reminder；管理入口真实鉴权、锁、关闭门及主配置 bytes 不变。

## 本地验证

旧实现的真实 SQLite 反例已稳定失败：事件写入拒绝触发器未被调用，入站及通知已提交。修复后 `tests/test_chiliarch_attention.py` 与 `tests/test_chiliarch_attention_management.py` 共 37 项通过（1.38 秒，守卫峰值 147.7 MiB、swap 0），包括事件失败整体回滚、通知丢返回后重投、自然空闲与只读工具、coalesce/配置锁期间策略失效、不同身份同 ID、坏或过大证明隔离，以及 HTTP 认证/同源/严格输入/关闭门。

既有 `test_integration_manager.py`、`test_chiliarch.py`、`test_attention.py`、`test_system_events.py`、`test_proactive_delivery.py`、`test_application_integrations.py` 六文件共 134 项通过（1.75 秒，峰值 136.6 MiB、swap 0），与新文件不重叠。8 个修改源码通过严格 mypy（峰值 174 MiB、swap 0），10 个 Python 文件通过 Ruff 与格式检查。全部检查经共享资源守卫串行执行，每次硬上限 30 秒；没有真实 chiliarch、账户、渠道外发或模型调用，本轮未执行远端平台矩阵。
