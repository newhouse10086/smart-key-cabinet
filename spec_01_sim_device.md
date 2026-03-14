# 模拟本地端规格说明（设备模拟器）

## 1. 文档目的

本文档定义“模拟本地端（设备模拟器）”的设计范围、接口行为、数据结构与验收标准。

该模块用于在真实钥匙柜硬件未到货前，模拟真实设备行为，供本地 `API` 网关与云服务端联调。模拟器必须尽量兼容现有设备接口文档：

- `api_to_device_doc.md`
- `device_to_api_doc.md`

## 2. 角色定位

模拟本地端扮演“真实钥匙柜设备”，负责：

- 暴露被 `API` 网关调用的设备接口
- 维护设备信息、柜门状态、用户授权、人脸记录
- 生成开锁记录
- 可选模拟心跳和主动上报行为

## 3. 设计目标

- 在无真实硬件情况下提供稳定联调目标
- 尽量复刻设备接口格式、返回结构与主要业务规则
- 支持预约授权、到期删除、远程开锁、日志查询
- 支持后续无缝替换为真实设备

## 4. 非目标

- 不模拟真实人脸算法
- 不模拟真实门锁电气特性
- 不实现高并发集群能力
- 不要求与真实固件 100% 一致，只要求满足项目联调与业务验证

## 5. 运行方式

- 部署位置：开发机或测试机
- 监听端口：`8091`
- 协议：`HTTP POST + JSON`
- 时区：`Asia/Shanghai`
- 数据库：本地独立 `SQLite`

建议数据库文件名：`device_sim.db`

## 5.1 技术栈要求

- 后端框架：`FastAPI`
- HTTP 服务：`Uvicorn`
- 数据库：`SQLite`
- 数据访问层：推荐 `SQLAlchemy` 或 `SQLModel`
- 数据校验：`Pydantic`
- 前端形式：调试页面使用静态网页 `HTML + CSS + JavaScript`

## 5.2 页面与接口组织要求

- 模拟器主业务接口继续保持设备协议风格，不为静态页面改变接口字段
- 如需提供调试页面，建议由同一个 `FastAPI` 服务托管
- 静态资源建议目录：`static/`
- 调试页面建议目录：`static/pages/`
- 调试页面只用于开发联调，不属于真实设备协议的一部分

## 6. 对外接口范围

### 6.1 必须实现的设备接口

以下接口由本地 `API` 网关主动调用，模拟器必须实现：

- `POST /cabinet/getDeviceInfo`
- `POST /cabinet/synTime`
- `POST /cabinet/openLock`
- `POST /cabinet/clearLocks`
- `POST /cabinet/invalidLock`
- `POST /cabinet/addManager`
- `POST /cabinet/deleteManager`
- `POST /cabinet/updateManagers`
- `POST /cabinet/addNormalUser`
- `POST /cabinet/deleteNormalUser`
- `POST /cabinet/updateNormalUsers`
- `POST /cabinet/reboot`
- `POST /cabinet/recovery`
- `POST /cabinet/update`
- `POST /cabinet/sendSID`

### 6.2 可选实现的主动上报接口行为

模拟器可主动向本地 `API` 网关发起以下回调：

- `POST {apiBaseUrl}/cabinet/uploadDeviceInfo`
- `POST {apiBaseUrl}/cabinet/heartbeat`
- `POST {apiBaseUrl}/cabinet/uploadRecord`

## 7. 统一返回格式

所有设备接口必须返回以下结构：

```json
{
  "bizCode": "SUCCESS",
  "bizMsg": "/cabinet/openLock 操作成功",
  "returnTime": "20260307 10:00:02",
  "receiverTime": "20260307 10:00:01",
  "bizContent": {}
}
```

### 7.1 `bizCode` 约定

- `SUCCESS`：执行成功
- `FAILED`：业务失败
- `UNKNOWN`：未处理异常

## 8. 核心业务行为

### 8.1 获取设备信息

- 返回设备名称、型号、版本号、设备编码、IP、MAC、总柜数、箱柜使用类型、验证模式等
- 若已设置 `SID`，返回当前生效 `SID`

### 8.2 同步时间

- 接收 `serviceTime`
- 记录最后一次同步时间
- 不要求真实修改系统时间，只需保存为设备时间基准

### 8.3 远程开锁

- 接收 `lockNo`
- 若柜门存在且未处于禁止开锁状态，返回成功
- 成功时生成一条本地开锁记录
- 开锁记录默认来源记为 `REMOTE_COMMAND`

### 8.4 锁定/解锁柜门

- 通过 `invalidLock` 接口实现
- `state=0` 表示锁定
- `state=1` 表示解锁
- 被用户占用且策略禁止锁定时，应返回失败

### 8.5 添加普通用户

- 接收 `id`、`name`、`no`、`faceImage`、`userType`、`department`、`lockNo`、`updateTime` 等
- 以 `id + updateTime` 作为更新判定依据
- `lockNo` 支持多柜，使用 `-` 分隔
- 成功后写入本地授权用户表

### 8.6 删除普通用户

- `userNo` 必填
- 当 `lockNo` 为空字符串时，删除整个用户
- 当 `lockNo` 非空时，仅解除该用户与指定柜门的绑定

### 8.7 更新所有普通用户

- `V1` 允许简化为返回成功
- 如果后续需要增强，可扩展为“清空后重建”的全量同步策略

### 8.8 管理员用户

- `V1` 必须支持添加、删除、更新接口的入参与存储
- `V1` 不要求做复杂管理员权限控制

### 8.9 重启/恢复/升级

- `reboot`：记录一次“模拟重启”事件并返回成功
- `recovery`：重置用户、柜门占用、锁定状态与配置，但保留基础设备身份信息
- `update`：记录升级请求参数并返回成功，不做真实升级

### 8.10 下发 `SID`

- 接收并保存 `SID`
- 后续心跳与设备信息上报中使用该 `SID`

## 9. 开发辅助接口

以下接口不属于真实设备协议，仅用于开发联调：

- `GET /sim/state`
- `POST /sim/config`
- `POST /sim/face-open`
- `POST /sim/heartbeat-now`
- `POST /sim/upload-device-info-now`
- `POST /sim/reset`

## 9.1 调试页面要求

模拟器建议额外提供静态调试页面，至少包含：

- 设备基础信息查看页
- 当前柜门状态页
- 当前用户授权列表页
- 最近开锁记录页
- 手动触发心跳/开锁/用户下发测试页

建议页面路径：

- `GET /sim/ui`
- `GET /sim/ui/state`
- `GET /sim/ui/users`
- `GET /sim/ui/records`

页面资源可由 `FastAPI` 直接托管静态文件，不要求使用前端框架。

### 9.1 `GET /sim/state`

返回当前模拟器状态：

- 基础设备信息
- 所有柜门状态
- 当前用户列表
- 最近开锁记录
- 当前回调目标地址

### 9.2 `POST /sim/config`

用于设置：

- 本地 `API` 网关地址
- 是否启用自动心跳
- 心跳间隔秒数
- 是否启用自动上报设备信息

### 9.3 `POST /sim/face-open`

用于模拟某用户刷脸开锁。

入参建议：

```json
{
  "userNo": "T0001",
  "lockNo": "03",
  "openType": "0",
  "operatorType": 0
}
```

行为：

- 校验用户是否存在且绑定该柜门
- 成功则写入本地开锁记录
- 若已配置 `API` 网关地址，则主动调用 `/cabinet/uploadRecord`

说明：

- `operatorType=0` 表示取钥匙
- `operatorType=1` 表示存钥匙/归还钥匙
- 为配合“预约结束提醒归还钥匙”功能，模拟器必须支持通过 `operatorType=1` 生成归还记录

## 10. 数据库设计

### 10.1 `device_profile`

- `id`
- `device_code`
- `device_name`
- `device_model`
- `device_version`
- `device_version_code`
- `ip`
- `mac`
- `sid`
- `cabinet_use_type`
- `verify_mode`
- `total_lock_num`
- `created_at`
- `updated_at`

### 10.2 `locker_state`

- `id`
- `lock_no`
- `lock_state`
- `assigned_user_no`
- `is_locked`
- `last_open_at`
- `updated_at`

### 10.3 `device_users`

- `id`
- `user_id`
- `user_no`
- `user_name`
- `user_type`
- `department`
- `face_image_base64`
- `lock_no_raw`
- `card_no`
- `finger_index`
- `open_password`
- `update_time_raw`
- `is_active`
- `created_at`
- `updated_at`

### 10.4 `open_records`

- `id`
- `record_id`
- `user_no`
- `lock_no`
- `operator_type`
- `open_type`
- `record_source`
- `reg_image_base64`
- `reg_time`
- `uploaded_to_api`
- `created_at`

### 10.5 `sim_config`

- `id`
- `api_base_url`
- `auto_heartbeat_enabled`
- `heartbeat_interval_seconds`
- `auto_upload_device_info_enabled`
- `created_at`
- `updated_at`

## 11. 定时任务

### 11.1 自动心跳

- 默认关闭
- 启用后按配置周期主动向 `API` 网关发送 `heartbeat`

### 11.2 自动补传开锁记录

- 若 `uploadRecord` 发送失败，保留在本地库中
- 可由定时任务按 `30 秒` 周期重试

## 12. 错误处理

以下场景返回 `FAILED`：

- 柜门不存在
- 用户不存在
- 用户未绑定目标柜门
- 柜门被锁定且当前命令不允许执行
- 请求参数缺失
- 请求体无法解析

## 13. 日志要求

必须记录以下日志：

- 接收到的设备接口请求
- 主动发出的回调请求
- 开锁记录生成日志
- 用户增删改日志
- 配置修改日志

## 14. 验收标准

- 本地 `API` 网关可无修改接入模拟器
- 可完成设备信息获取、远程开锁、用户授权下发、授权删除
- 可生成并回调开锁记录
- 可生成“取钥匙”和“归还钥匙”两类记录，供云端提醒逻辑联调
- 可通过辅助接口查询当前状态
- 重启模拟器后数据从 `SQLite` 恢复

## 15. 后续扩展点

- 增加更精细的验证模式模拟
- 增加不同柜门策略
- 增加开锁截图模拟
- 增加批量用户同步能力
