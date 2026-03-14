# API端规格说明（本地网关）

## 1. 文档目的

本文档定义本地 `API` 端的职责、接口、数据结构、调度机制与验收标准。

本模块部署在设备所在局域网内，负责连接“公网云服务端”和“局域网钥匙柜设备”。

## 2. 角色定位

本地 `API` 端是“执行代理 + 协议适配器 + 本地日志中心”，负责：

- 主动轮询云服务端获取任务
- 调用设备 `8091` 接口执行命令
- 接收设备主动回调
- 缓存与补传执行结果
- 保存本地日志与可导出记录

## 3. 设计目标

- 在云端无法主动访问内网设备时，实现可靠控制
- 支持教师远程开锁
- 支持预约开始前下发人脸授权
- 支持预约结束后及时删除设备上的授权
- 在断网或设备异常情况下具备最小恢复能力

## 4. 非目标

- 不直接面向教师前端提供业务界面
- 不承担预约审批逻辑
- 不承担全校主数据管理

## 5. 部署与运行约束

- 部署位置：设备同一局域网内
- 对外监听端口：`8092`
- 能访问设备：`http://设备IP:8091`
- 能访问公网云服务端
- 数据库：本地独立 `SQLite`
- 时区：`Asia/Shanghai`

建议数据库文件名：`gateway.db`

## 5.1 技术栈要求

- 后端框架：`FastAPI`
- HTTP 服务：`Uvicorn`
- 数据库：`SQLite`
- 数据访问层：推荐 `SQLAlchemy` 或 `SQLModel`
- 数据校验：`Pydantic`
- 页面形式：本地运维页面使用静态网页 `HTML + CSS + JavaScript`

## 5.2 页面与服务组织要求

- 本地 `API` 网关的业务接口与设备回调接口由 `FastAPI` 提供
- 本地运维和调试页面由同一进程托管静态文件
- 静态资源建议目录：`static/`
- 运维页面建议目录：`static/pages/`
- 若静态页面和接口同源部署，`V1` 可不单独处理复杂跨域问题

## 6. 核心职责

### 6.1 拉取云端任务

必须支持从云服务端拉取以下任务：

- `FETCH_DEVICE_INFO`
- `SYNC_TIME`
- `OPEN_LOCK`
- `LOCK_LOCKER`
- `GRANT_USER`
- `REVOKE_USER`
- `FULL_SYNC_USERS`

### 6.2 调用设备接口

任务与设备接口映射如下：

- `FETCH_DEVICE_INFO` → `POST /cabinet/getDeviceInfo`
- `SYNC_TIME` → `POST /cabinet/synTime`
- `OPEN_LOCK` → `POST /cabinet/openLock`
- `LOCK_LOCKER` → `POST /cabinet/invalidLock`
- `GRANT_USER` → `POST /cabinet/addNormalUser`
- `REVOKE_USER` → `POST /cabinet/deleteNormalUser`
- `FULL_SYNC_USERS` → `POST /cabinet/updateNormalUsers`

### 6.3 接收设备回调

必须实现以下设备回调接口：

- `POST /cabinet/uploadDeviceInfo`
- `POST /cabinet/heartbeat`
- `POST /cabinet/uploadRecord`

以下回调接口在 `V1` 可先做“记录原始数据 + 返回成功”：

- `POST /cabinet/syncAddManager`
- `POST /cabinet/syncDeleteManager`
- `POST /cabinet/getAllManagers`
- `POST /cabinet/syncAddNormalUser`
- `POST /cabinet/syncDeleteNormalUser`
- `POST /cabinet/syncDeleteAllNormalUser`
- `POST /cabinet/getAllNormalUsers`
- `POST /cabinet/syncLockLock`

### 6.4 结果回传云端

执行完任务后，必须回传：

- 任务执行状态
- 设备响应码
- 设备响应内容
- 本地执行时间
- 失败原因

### 6.5 本地兜底与补偿

必须具备：

- 断网时本地落库
- 网络恢复后补传
- 授权过期兜底巡检
- 命令重复执行保护

## 7. 任务调度策略

### 7.1 轮询频率

- `OPEN_LOCK`：每 `2 秒`
- `GRANT_USER` / `REVOKE_USER`：由统一 `3 秒` 同步循环检查是否到达执行时间
- 云端心跳：每 `10 秒`
- 本地补传：由统一 `3 秒` 同步循环批量补传
- 兜底巡检：每 `5 分钟`

### 7.2 优先级

任务优先级按以下顺序执行：

1. `OPEN_LOCK`
2. `REVOKE_USER`
3. `GRANT_USER`
4. `SYNC_TIME`
5. `FETCH_DEVICE_INFO`
6. `FULL_SYNC_USERS`

### 7.3 认领机制

网关拉取任务时，必须只处理云端已“认领”给当前网关的任务。

### 7.4 重试策略

- `OPEN_LOCK`：失败后立即重试 `1 次`
- `GRANT_USER` / `REVOKE_USER`：网络错误或设备暂不可达时保留为可重试状态，由后续同步循环再次执行
- 网络错误与设备不可达视为可重试
- 参数错误与业务冲突视为不可重试

## 8. 预约授权业务规则

### 8.1 授权下发

- 云端只会在到达预约开始时间 `start_time` 后才允许 `GRANT_USER` 被网关拉取并下发
- 网关执行 `addNormalUser`
- 成功后本地状态记为 `ACTIVE`

### 8.2 授权删除

- 云端会在预约结束后立即生成 `REVOKE_USER`
- 网关执行 `deleteNormalUser`
- 成功后本地状态记为 `REVOKED`

### 8.3 兜底清理

- 每 `5 分钟` 巡检本地授权表
- 发现已过期但设备侧仍应清理的数据时，重新发起删除

### 8.4 取消预约

- 若预约取消且设备已下发授权，必须优先执行 `REVOKE_USER`

### 8.5 归还提醒相关记录同步

- 网关接收到设备 `uploadRecord` 后，必须保留原始 `operatorType`
- `operatorType=0` 视为取钥匙记录
- `operatorType=1` 视为存钥匙/归还钥匙记录
- 网关必须将这两类记录尽快同步到云端，供云端判断是否需要发送“预约即将结束提醒”
- `V1` 目标：设备开锁记录通常在下一次心跳与 3 秒同步循环后尽快到达云端

- `getAllNormalUsers` 只能返回“当前处于有效预约时间窗内”的普通用户，不能包含未来预约
- 如果同一用户当前同时拥有多个柜门权限，返回给设备时必须聚合为单条用户记录，`lockNo` 使用 `01-02-12` 形式

## 9. 远程开锁业务规则

- 教师端和管理员端均通过云服务端发起远程开锁
- 本地网关拉取 `OPEN_LOCK` 后立即调用设备 `openLock`
- 允许整体链路 `1~5 秒` 延迟
- 成功后写本地执行记录，并回传云端

## 10. 对云服务端接口

### 10.1 `POST /api/agent/register`

用于网关首次注册。

### 10.2 `POST /api/agent/heartbeat`

用于周期性上报：

- 网关状态
- 管理设备列表
- 最后轮询时间
- 版本号

### 10.3 `POST /api/agent/tasks/pull`

网关按任务类型或优先级拉取待执行任务。

请求建议：

```json
{
  "agentCode": "AGENT_001",
  "siteCode": "SITE_A",
  "capabilities": ["OPEN_LOCK", "GRANT_USER", "REVOKE_USER"],
  "maxTasks": 10,
  "traceId": "..."
}
```

### 10.4 `POST /api/agent/tasks/{taskId}/result`

回传任务执行结果。

### 10.5 `POST /api/agent/device-records/batch`

批量上传开锁记录。

### 10.6 `POST /api/agent/device-status/batch`

批量上传设备心跳与设备状态。

## 11. 对设备回调接口

### 11.1 `POST /cabinet/uploadDeviceInfo`

处理设备基础信息上报，更新本地设备信息与在线状态。

### 11.2 `POST /cabinet/heartbeat`

处理设备心跳，更新：

- 设备在线状态
- 柜门占用情况
- 可用柜数量
- 占用柜数量

### 11.3 `POST /cabinet/uploadRecord`

接收开锁记录，写入本地开锁记录表，并异步同步云端。

补充要求：

- 必须保留 `operatorType` 原值
- 必须保留 `recordTime`
- 必须保留 `userNo` 与 `lockerNo`
- 云端将基于 `operatorType=1` 判断该预约是否已归还钥匙

## 12. 本地数据库设计

### 12.1 `gateway_config`

- `id`
- `agent_code`
- `site_code`
- `cloud_base_url`
- `agent_token`
- `pull_interval_open_lock_seconds`
- `pull_interval_sync_seconds`
- `heartbeat_interval_seconds`
- `created_at`
- `updated_at`

### 12.2 `managed_devices`

- `id`
- `device_code`
- `device_name`
- `local_ip`
- `mac`
- `sid`
- `status`
- `last_heartbeat_at`
- `last_sync_time`
- `created_at`
- `updated_at`

### 12.3 `task_exec_log`

- `id`
- `task_id`
- `task_type`
- `device_code`
- `request_json`
- `response_json`
- `exec_status`
- `retry_count`
- `started_at`
- `finished_at`
- `error_message`
- `created_at`

### 12.4 `face_grants_local`

- `id`
- `reservation_id`
- `device_code`
- `locker_no`
- `teacher_no`
- `teacher_name`
- `device_user_no`
- `grant_status`
- `grant_start_at`
- `grant_end_at`
- `last_sync_result`
- `created_at`
- `updated_at`

### 12.5 `device_callback_log`

- `id`
- `callback_type`
- `device_code`
- `raw_json`
- `received_at`

### 12.6 `open_lock_records_local`

- `id`
- `record_id`
- `device_code`
- `locker_no`
- `user_no`
- `operator_type`
- `open_type`
- `record_source`
- `record_time`
- `synced_to_cloud`
- `created_at`

### 12.7 `outbox_cloud`

- `id`
- `outbox_type`
- `related_id`
- `payload_json`
- `send_status`
- `retry_count`
- `last_retry_at`
- `created_at`

## 13. 导出能力

本地网关必须支持导出：

- 执行日志 `CSV`
- 设备回调记录 `CSV`
- 开锁记录 `CSV`
- 授权下发/删除记录 `CSV`

## 13.1 本地静态页面要求

本地网关建议提供静态运维页面，至少包含：

- 设备在线状态页面
- 云端连接状态页面
- 待执行任务与执行结果页面
- 本地开锁记录页面
- 导出页面

建议页面路径：

- `GET /ui`
- `GET /ui/devices`
- `GET /ui/tasks`
- `GET /ui/records`
- `GET /ui/exports`

页面仅作为运维辅助，不承载教师预约业务。

## 14. 日志与审计

必须记录：

- 云端任务拉取日志
- 设备调用请求与响应日志
- 设备回调原始日志
- 云端补传日志
- 授权兜底清理日志

## 15. 安全要求

- 网关与云端通信必须带令牌认证
- 所有云端请求必须带 `traceId`
- 本地保存敏感配置时至少做基础加密或脱敏
- 导出日志时可对人脸字段做脱敏处理

## 16. 验收标准

- 可从云端拉取并执行远程开锁任务
- 可接收设备开锁记录并同步到云端
- 可按预约时间窗下发和删除用户授权
- 可正确同步“取钥匙/归还钥匙”记录，支撑云端提醒逻辑
- 断网恢复后可补传未同步记录
- 本地日志可独立查询与导出

## 17. 后续扩展点

- 增加长轮询或 `WebSocket`
- 增加多设备并行调度
- 增加更细的告警与通知能力

## V2 Addendum：主动轮询模型

从当前版本开始，网关与云端之间的同步模型以 `spec_04_cloud_gateway_polling.md` 为准。

关键约束：

- 云端不能主动调用网关。
- 云端不能主动调用设备。
- 网关必须每 3 秒主动轮询云端获得业务事件与待执行设备任务。
- 网关再根据任务逻辑调用设备厂家接口。
