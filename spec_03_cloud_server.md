# 云服务端规格说明（公网平台）

## 1. 文档目的

本文档定义云服务端的业务职责、接口范围、任务编排、数据库结构与验收标准。

云服务端是整个系统的业务中心，面向教师与管理员提供预约、审批、远程开锁、记录查询和导出能力，并为本地 `API` 网关下发任务。

## 2. 角色定位

云服务端负责：

- 管理教师、设备、柜门、预约、人脸资料
- 接收教师远程开锁请求
- 将业务动作编排为设备执行任务
- 跟踪任务状态
- 汇总本地 `API` 网关回传的开锁记录与设备状态

## 3. 设计目标

- 提供统一公网访问入口
- 支持高校多媒体钥匙预约业务
- 支持按时间窗管理设备临时人脸授权
- 支持教师远程开锁
- 支持日志留存、查询与导出
- 支持预约临近结束时通过邮箱或短信提醒归还钥匙

## 4. 非目标

- 不直接访问局域网设备
- 不负责具体设备协议细节
- `V1` 不做多实例高并发设计

## 4.1 技术栈要求

- 后端框架：`FastAPI`
- HTTP 服务：`Uvicorn`
- 数据库：`SQLite`
- 数据访问层：推荐 `SQLAlchemy` 或 `SQLModel`
- 数据校验：`Pydantic`
- 前端形式：静态网页 `HTML + CSS + JavaScript`

## 4.2 前端实现约束

- `V1` 不采用复杂单页前端框架作为硬性要求
- 教师端与管理端页面均采用静态网页实现
- 静态页面由同一个 `FastAPI` 服务托管
- 静态资源建议目录：`static/`
- 页面文件建议目录：`static/pages/`
- 页面通过调用同源 JSON 接口完成数据交互
- 若前后端同源部署，默认不引入独立网关与复杂跨域配置

## 5. 角色与权限

### 5.1 管理员

可执行：

- 设备与柜门管理
- 教师资料管理
- 人脸资料管理
- 预约审批
- 强制远程开锁
- 提醒模板与提醒策略管理
- 日志查询与导出

### 5.2 教师

可执行：

- 提交预约
- 查看本人预约
- 在有效期内发起远程开锁
- 查看本人开锁记录

### 5.3 本地 `API` 网关

可执行：

- 注册
- 心跳上报
- 拉取任务
- 回传任务结果
- 回传设备开锁记录和状态信息

## 6. 核心业务流程

### 6.1 预约授权流程

- 教师提交预约
- 管理员审批通过
- 云端生成 `GRANT_USER` 任务，但只有到达 `startTime` 后才允许被网关拉取并下发
- 云端生成 `REVOKE_USER` 任务，执行时间为 `endTime + 0~60 秒`
- 本地 `API` 网关领取任务并执行
- 云端根据结果更新预约与任务状态

### 6.2 远程开锁流程

- 教师或管理员发起远程开锁
- 云端写入 `OPEN_LOCK` 任务
- 本地 `API` 网关在下一次轮询时领取并执行
- 云端接收执行结果并更新前端展示状态

### 6.3 开锁记录汇总流程

- 设备把开锁记录上报到本地 `API` 网关
- 本地 `API` 网关批量同步云端
- 云端入库后用于查询、审计和导出

### 6.4 预约结束提醒流程

- 云端根据预约结束时间计算提醒触发点
- 当预约距离结束还有指定时间且尚未归还钥匙时，生成提醒任务
- 云端通过邮件或短信通道发送提醒
- 若已检测到归还记录，则取消后续未发送提醒
- 所有提醒发送结果必须入库留痕

## 7. 业务规则

### 7.1 预约规则

- 一个预约必须绑定一个教师、一个设备、一个柜门、一个时间区间
- 同一柜门同一时间段不允许重叠预约
- 预约取消后，如已下发授权，必须立即创建 `REVOKE_USER`
- 预约修改后，旧任务作废，新任务重建

### 7.2 授权规则

- 钥匙柜内仅保留当前时间窗内有效用户
- 预约开始前 `10 分钟` 下发授权
- 预约结束后立即删除授权
- 删除失败需保留重试状态，直到成功或人工处理

### 7.3 远程开锁规则

- 教师可直接发起远程开锁
- 管理员可直接发起远程开锁
- 单次远程开锁请求对应一条独立任务记录
- 前端必须可见状态：`处理中`、`成功`、`失败`、`超时`

### 7.4 归还判定规则

- 云端以预约、柜门、教师、时间窗口为基础进行归还判定
- 当收到设备记录且 `operatorType=1` 时，视为一次“存钥匙/归还钥匙”行为
- 若该归还记录命中某个进行中或最近结束的预约，则将该预约标记为 `RETURNED`
- 若预约被标记为 `RETURNED`，则不再发送后续归还提醒
- 若仅有 `operatorType=0` 且无归还记录，则视为“已取未还”

### 7.5 预约结束提醒规则

- 提醒功能默认由云服务端负责，不依赖本地 `API` 网关发送短信或邮件
- `V1` 至少支持两类渠道：`EMAIL`、`SMS`
- `V1` 可允许短信通道先预留接口，实际先接入邮箱发送
- 每个预约至少支持一个提醒时间点，推荐默认值：距预约结束 `15 分钟`
- 可扩展支持多提醒点，例如距结束 `30 分钟`、`15 分钟`、`5 分钟`
- 若提醒触发时预约尚未归还，则发送提醒
- 若提醒触发时预约已归还，则跳过发送
- 若发送失败，允许按策略重试并记录失败原因
- 管理员可配置是否启用邮件、短信，及提醒模板内容

## 8. 任务中心设计

### 8.1 任务类型

- `FETCH_DEVICE_INFO`
- `SYNC_TIME`
- `OPEN_LOCK`
- `LOCK_LOCKER`
- `GRANT_USER`
- `REVOKE_USER`
- `FULL_SYNC_USERS`

### 8.2 任务状态

- `PENDING`
- `CLAIMED`
- `RUNNING`
- `SUCCESS`
- `FAILED`
- `CANCELLED`
- `TIMEOUT`

### 8.3 任务字段要求

每个任务至少包含：

- `taskId`
- `taskType`
- `deviceCode`
- `lockerNo`
- `reservationId` 或 `unlockRequestId`
- `payloadJson`
- `status`
- `priority`
- `executeAfter`
- `claimedBy`
- `claimedAt`
- `finishedAt`
- `resultCode`
- `resultMsg`
- `traceId`

## 9. 对教师与管理员前端接口

### 9.1 预约相关

- `POST /api/reservations`
- `GET /api/reservations`
- `GET /api/reservations/{id}`
- `POST /api/reservations/{id}/approve`
- `POST /api/reservations/{id}/cancel`

### 9.2 远程开锁相关

- `POST /api/unlock`
- `GET /api/unlock/{taskId}`

### 9.3 日志与报表相关

- `GET /api/logs/open-lock`
- `GET /api/logs/device-sync`
- `GET /api/export/open-lock.csv`
- `GET /api/export/device-sync.csv`
- `GET /api/export/reservations.csv`

### 9.4 提醒与通知管理接口

- `GET /api/notifications/templates`
- `POST /api/notifications/templates`
- `PUT /api/notifications/templates/{id}`
- `GET /api/notifications/logs`
- `GET /api/notifications/settings`
- `PUT /api/notifications/settings`

## 9.1 静态前端页面范围

云服务端必须提供静态网页前端，至少包含以下页面：

- 登录页
- 教师预约列表页
- 教师新建预约页
- 教师远程开锁页
- 教师本人记录查询页
- 管理员设备与柜门管理页
- 管理员预约审批页
- 管理员开锁记录查询页
- 管理员提醒模板与发送记录页
- 管理员导出页

建议页面路径：

- `GET /`
- `GET /pages/login`
- `GET /pages/teacher/reservations`
- `GET /pages/teacher/unlock`
- `GET /pages/teacher/records`
- `GET /pages/admin/cabinets`
- `GET /pages/admin/approvals`
- `GET /pages/admin/records`
- `GET /pages/admin/notifications`
- `GET /pages/admin/exports`

## 9.2 前端交互要求

- 页面通过 `fetch` 或等价浏览器原生方式调用 JSON 接口
- 页面不依赖大型前端构建工具作为 `V1` 必选项
- 所有表格查询页必须支持基础筛选、分页和导出入口
- 所有写操作页面必须显示明确的成功、失败、处理中状态
- 远程开锁页必须支持轮询任务状态

## 10. 对本地 API 网关接口

### 10.1 `POST /api/agent/register`

用于首次注册网关。

请求建议字段：

- `agentCode`
- `siteCode`
- `version`
- `ip`
- `hostname`
- `traceId`

### 10.2 `POST /api/agent/heartbeat`

用于周期性汇报网关存活状态。

### 10.3 `POST /api/agent/tasks/pull`

返回当前网关可执行的任务列表。

### 10.4 `POST /api/agent/tasks/{taskId}/result`

用于接收任务执行结果。

### 10.5 `POST /api/agent/device-records/batch`

用于批量接收开锁记录。

### 10.6 `POST /api/agent/device-status/batch`

用于批量接收设备状态、心跳、柜门状态。

## 11. 任务载荷示例

### 11.1 `GRANT_USER`

```json
{
  "taskId": "tsk_20260307_0001",
  "type": "GRANT_USER",
  "priority": "NORMAL",
  "deviceCode": "CABINET_A_01",
  "lockerNo": "03",
  "executeAfter": "2026-03-07T09:50:00+08:00",
  "payload": {
    "reservationId": "res_1001",
    "teacherNo": "T000123",
    "teacherName": "张三",
    "department": "信息学院",
    "faceImageBase64": "...",
    "startTime": "2026-03-07T10:00:00+08:00",
    "endTime": "2026-03-07T12:00:00+08:00"
  }
}
```

### 11.2 `OPEN_LOCK`

```json
{
  "taskId": "tsk_20260307_0002",
  "type": "OPEN_LOCK",
  "priority": "HIGH",
  "deviceCode": "CABINET_A_01",
  "lockerNo": "03",
  "executeAfter": "2026-03-07T10:01:00+08:00",
  "payload": {
    "unlockRequestId": "unlock_2001",
    "operatorRole": "TEACHER",
    "operatorNo": "T000123"
  }
}
```

## 12. 数据库设计

### 12.1 `teachers`

- `id`
- `teacher_no`
- `teacher_name`
- `department`
- `phone`
- `status`
- `created_at`
- `updated_at`

### 12.2 `teacher_faces`

- `id`
- `teacher_no`
- `face_image_base64`
- `version_no`
- `updated_at`

### 12.3 `cabinets`

- `id`
- `device_code`
- `device_name`
- `campus`
- `building`
- `room_no`
- `status`
- `created_at`
- `updated_at`

### 12.4 `lockers`

- `id`
- `device_code`
- `locker_no`
- `locker_status`
- `created_at`
- `updated_at`

### 12.5 `reservations`

- `id`
- `reservation_id`
- `teacher_no`
- `device_code`
- `locker_no`
- `start_time`
- `end_time`
- `purpose`
- `reservation_status`
- `approved_by`
- `approved_at`
- `created_at`
- `updated_at`

### 12.6 `reservation_audit`

- `id`
- `reservation_id`
- `action_type`
- `operator_no`
- `remark`
- `created_at`

### 12.7 `device_tasks`

- `id`
- `task_id`
- `task_type`
- `device_code`
- `locker_no`
- `reservation_id`
- `unlock_request_id`
- `payload_json`
- `status`
- `priority`
- `execute_after`
- `claimed_by`
- `claimed_at`
- `finished_at`
- `result_code`
- `result_msg`
- `trace_id`
- `created_at`
- `updated_at`

### 12.8 `unlock_requests`

- `id`
- `unlock_request_id`
- `teacher_no`
- `device_code`
- `locker_no`
- `request_status`
- `created_at`
- `updated_at`

### 12.9 `open_lock_records_cloud`

- `id`
- `record_id`
- `device_code`
- `locker_no`
- `user_no`
- `operator_type`
- `open_type`
- `record_source`
- `record_time`
- `received_at`

### 12.10 `reservation_reminders`

- `id`
- `reservation_id`
- `teacher_no`
- `device_code`
- `locker_no`
- `channel_type`
- `trigger_at`
- `send_status`
- `sent_at`
- `retry_count`
- `failure_reason`
- `created_at`
- `updated_at`

### 12.11 `notification_templates`

- `id`
- `template_code`
- `channel_type`
- `template_name`
- `subject_template`
- `content_template`
- `is_enabled`
- `created_at`
- `updated_at`

### 12.12 `notification_logs`

- `id`
- `reservation_id`
- `teacher_no`
- `channel_type`
- `receiver`
- `template_code`
- `send_status`
- `provider_message_id`
- `failure_reason`
- `payload_json`
- `created_at`

### 12.13 `notification_settings`

- `id`
- `sms_enabled`
- `email_enabled`
- `default_remind_minutes_before_end`
- `retry_policy_json`
- `updated_at`

### 12.14 `agent_registry`

- `id`
- `agent_code`
- `site_code`
- `version`
- `ip`
- `hostname`
- `status`
- `last_heartbeat_at`
- `created_at`
- `updated_at`

### 12.15 `agent_heartbeats`

- `id`
- `agent_code`
- `payload_json`
- `created_at`

### 12.16 `device_record_inbox`

- `id`
- `agent_code`
- `record_type`
- `payload_json`
- `created_at`

### 12.17 `audit_logs`

- `id`
- `operator_role`
- `operator_no`
- `action_type`
- `target_id`
- `detail_json`
- `created_at`

## 13. 报表与导出

必须支持：

- 按教师查询开锁记录
- 按设备查询开锁记录
- 按柜门查询开锁记录
- 按时间范围查询预约和开锁记录
- 按提醒状态查询“未归还即将到期”预约
- 按发送渠道查询提醒发送记录
- 导出 `CSV`

## 14. 日志与审计

云端必须记录：

- 预约创建、审批、取消日志
- 远程开锁请求日志
- 提醒模板修改与提醒发送日志
- 任务创建、认领、完成、失败日志
- 网关注册与心跳日志
- 导出操作审计日志

## 15. 安全要求

- 云端所有接口要求身份鉴权
- 网关接口要求令牌校验
- 教师与管理员操作必须写审计日志
- 人脸数据仅用于设备授权，不得用于其他业务场景

## 16. 验收标准

- 教师预约后可自动生成授权任务
- 本地 `API` 网关可拉取任务并完成回传
- 教师可远程开锁并查看结果
- 云端可查询并导出开锁记录与任务记录
- 当预约即将结束且未归还钥匙时，云端可发送邮件或短信提醒
- 当检测到归还记录后，未发送的提醒会被自动取消或跳过
- 对预约取消、授权删除失败、设备离线等情况有明确状态表达

## 17. 建议开发顺序

### 第一阶段

- 教师、设备、柜门主数据
- 远程开锁任务链路
- 网关注册与任务拉取
- 静态登录页、教师远程开锁页、管理员设备页

### 第二阶段

- 预约审批
- 授权下发与删除
- 开锁记录汇总
- 教师预约页、管理员审批页、记录查询页
- 预约结束提醒、邮箱通道、提醒模板页

### 第三阶段

- 导出报表
- 失败补偿
- 兜底巡检与异常告警
- 导出页与系统运维页
- 短信通道接入与多提醒点策略

## 18. 增补：学生注册与资料维护

自本阶段起，云服务端的借用人模型不再仅限教师，必须明确支持学生。

新增设计约束：

- 学生必须可以使用学号、手机号、邮箱完成自助注册。
- 学生注册时必须上传证件照或可用于识别的人像照片。
- 云端必须将该人像资料存入用户档案，用于后续预约审批时的人脸授权下发。
- 学生必须可以按学号查询并修改自己的邮箱、手机号、学院/专业和人像资料。
- 后续预约流程不再要求学生在每次预约时重复上传人像图片，而是直接复用档案中的人像。
- 若借用人缺少有效人像资料，则不应进入需要下发设备人脸权限的预约授权流程。

建议新增或固定的云端接口：

- `POST /api/students/register`
- `GET /api/students/{student_no}`
- `PUT /api/students/{student_no}`

静态前端至少应包含：

- 学生注册区域或页面
- 学生资料维护区域或页面
- 学生预约区域或页面
- 学生远程开锁区域或页面

## 19. 增补：学生端页面与登录流程

当前前端已拆分为两个入口：

- 管理端：`/admin`（兼容根路径 `/`）
- 学生端：`/student`

学生端应包含以下能力：

- 学生注册
- 学生登录
- 学生查看与修改本人资料
- 学生创建预约
- 学生查看本人预约
- 学生在预约有效期内发起远程开锁

当前原型中的学生登录为“轻量原型登录”，采用：

- 学号 + 手机号 或
- 学号 + 邮箱

该登录方式仅用于当前原型联调，不等同于正式生产级认证方案。正式版本应进一步升级为短信验证码、邮箱验证码、统一身份认证或校园 SSO。

## 20. 增补：预约并发规则调整

自本阶段起，预约规则调整如下：

- 同一时间段、同一柜门，可以被多名学生或教师同时预约。
- 是否允许开锁，不再以“该柜门该时间只有一个预约”为前提，而是以“当前发起者本人在当前时刻是否存在有效预约”为准。
- 因此，设备端需要支持同一柜门在同一时段下发给多个普通用户。
- 当某个学生的预约结束后，应尽快撤销该学生对该柜门的授权，不影响其他仍在有效期内的预约用户。

## 21. 增补：教师端页面与轻量登录

当前前端已形成三个入口：

- 管理端：`/admin` 或 `/`
- 学生端：`/student`
- 教师端：`/teacher`

教师端当前支持：

- 工号 + 手机号/邮箱 登录
- 查看并修改本人资料
- 创建预约
- 查询本人预约
- 取消本人预约
- 发起远程开锁
- 查询本人开锁请求状态

## 22. 增补：个人侧通用接口

为学生端与教师端提供统一的个人侧接口：

- `POST /api/auth/login`
- `GET /api/users/{user_no}`
- `PUT /api/users/{user_no}`
- `GET /api/users/{user_no}/reservations`
- `POST /api/users/{user_no}/reservations/{reservation_id}/cancel`
- `GET /api/users/{user_no}/unlock-requests`

## V2 Addendum：主动轮询模型

从当前版本开始，云端与网关之间的同步模型以 `spec_04_cloud_gateway_polling.md` 为准。

关键约束：

- 云端只记录业务事件和设备任务，不直接向网关推送。
- 网关通过统一 `sync/pull` 接口每 3 秒主动拉取增量变化。
- 已进入 `APPROVED` 的预约才会派生设备授权任务；教师预约来自管理员审批，学生预约来自自动审批。
- 远程开锁请求会派生设备开锁任务。
