# H3 私有视频生成服务——客户端接口简版

## 1. 基本信息

```text
Base URL: https://<gateway-host>
API Version: v1
```

除健康检查外，请求需要携带 Token：

```http
Authorization: Bearer <TOKEN>
```

客户端只使用 HTTPS。TLS 可由 Gateway 进程直接终止，也可由受信任的私网反向代理终止；客户端必须验证服务器证书，不得关闭证书校验。Worker 和内部回调端口不对客户端开放。

## 2. 查询服务状态

### 2.1 健康检查

```http
GET /v1/health
```

不需要认证。

响应示例：

```json
{
  "status": "ok",
  "version": "0.1.0",
  "workers": {
    "total": 4,
    "healthy": 4,
    "busy": 0
  },
  "memory_pressure": "NORMAL"
}
```

### 2.2 查询服务能力

```http
GET /v1/capabilities
Authorization: Bearer <TOKEN>
```

响应示例：

```json
{
  "modes": ["t2v", "i2v"],
  "resolutions": [
    {"width": 768, "height": 768}
  ],
  "durations_seconds": [5, 10, 15],
  "audio_supported": true,
  "ready_ttl_seconds": 600,
  "server_version": "0.1.0",
  "limits": {
    "max_prompt_utf8_bytes": 32768,
    "max_asset_bytes": 33554432,
    "max_result_bytes": 536870912,
    "max_queue_size": 16,
    "max_owner_submitted_jobs": 8,
    "max_token_running_jobs": 4,
    "max_result_readers": 4
  },
  "result_storage_mode": "memory",
  "api_version": "v1"
}
```

客户端应以该接口返回的能力为准。

## 3. T2V 文生视频

### 3.1 创建任务

```http
POST /v1/jobs
Authorization: Bearer <TOKEN>
Content-Type: application/json
Idempotency-Key: <客户端生成的唯一值>
```

请求：

```json
{
  "mode": "t2v",
  "prompt": "A cat walking through a rainy city at night",
  "width": 768,
  "height": 768,
  "duration_seconds": 5,
  "steps": 20,
  "seed": 42,
  "audio": false
}
```

响应示例：

```json
{
  "job_id": "任务 UUID",
  "state": "CREATED",
  "assets": []
}
```

客户端应保存 `job_id`。

### 3.2 提交任务

```http
POST /v1/jobs/{job_id}/submit
Authorization: Bearer <TOKEN>
Content-Length: 0
```

请求体必须为空。

响应示例：

```json
{
  "job_id": "任务 UUID",
  "state": "QUEUED",
  "queue_position": 1
}
```

## 4. I2V 参考图生成视频

### 4.1 创建任务

```http
POST /v1/jobs
Authorization: Bearer <TOKEN>
Content-Type: application/json
Idempotency-Key: <客户端生成的唯一值>
```

请求：

```json
{
  "mode": "i2v",
  "prompt": "The character slowly turns toward the camera",
  "width": 768,
  "height": 768,
  "duration_seconds": 5,
  "steps": 20,
  "seed": 42,
  "audio": false
}
```

响应中会包含参考图上传槽：

```json
{
  "job_id": "任务 UUID",
  "state": "CREATED",
  "assets": [
    {
      "asset_id": "资产 UUID",
      "role": "input_image",
      "max_size_bytes": 33554432
    }
  ]
}
```

### 4.2 上传参考图

客户端先计算图片原始字节的 SHA-256：

```http
PUT /v1/jobs/{job_id}/assets/{asset_id}
Authorization: Bearer <TOKEN>
Content-Type: application/octet-stream
Content-Length: <图片字节数>
X-Content-SHA256: <64 位小写 SHA-256>
```

请求体直接传输图片原始字节，不要使用 Base64 或 multipart。

响应示例：

```json
{
  "asset_id": "资产 UUID",
  "state": "VERIFIED",
  "size_bytes": 123456
}
```

### 4.3 提交任务

参考图验证成功后调用：

```http
POST /v1/jobs/{job_id}/submit
Authorization: Bearer <TOKEN>
Content-Length: 0
```

## 5. 查询任务状态

```http
GET /v1/jobs/{job_id}
Authorization: Bearer <TOKEN>
```

响应示例：

```json
{
  "job_id": "任务 UUID",
  "mode": "t2v",
  "state": "RUNNING",
  "progress": {
    "stage": "inference",
    "percent": 42
  },
  "queue_position": null,
  "result": null,
  "error": null
}
```

常见状态：

| 状态 | 含义 |
| --- | --- |
| `CREATED` | 已创建，尚未提交 |
| `UPLOADING` | 正在上传参考图 |
| `QUEUED` | 排队中 |
| `RUNNING` | 模型推理中 |
| `ENCODING` | MP4 编码中 |
| `READY` | 可以下载 |
| `FAILED` | 生成失败 |
| `CANCELLED` | 已取消 |
| `PURGED` | 结果已清理 |

如果采用轮询，建议每 1～2 秒查询一次。收到 `READY` 后应及时下载。

## 6. SSE 实时进度（可选）

```http
GET /v1/jobs/{job_id}/events
Authorization: Bearer <TOKEN>
Accept: text/event-stream
```

断线重连可携带：

```http
Last-Event-ID: <最后收到的事件 ID>
```

客户端不需要开放接收端口；SSE 使用当前 HTTP 连接持续接收事件。

## 7. 下载 MP4

任务状态为 `READY` 后调用：

```http
GET /v1/jobs/{job_id}/result
Authorization: Bearer <TOKEN>
```

响应头：

```http
Content-Type: video/mp4
Content-Length: <MP4 字节数>
X-Content-SHA256: <MP4 的 SHA-256>
Cache-Control: no-store
Accept-Ranges: none
```

响应体为完整 MP4 二进制字节。客户端必须：

1. 顺序接收全部字节。
2. 校验实际字节数是否等于 `Content-Length`。
3. 计算 SHA-256 并与 `X-Content-SHA256` 比较。
4. 校验成功后发送仅包含接收字节数的 ACK。

当前不支持 Range 分段下载。

## 8. 确认接收 ACK

```http
POST /v1/jobs/{job_id}/ack
Authorization: Bearer <TOKEN>
Content-Type: application/json
```

请求：

```json
{
  "size_bytes": 1378912
}
```

响应示例：

```json
{
  "job_id": "任务 UUID",
  "state": "PURGED"
}
```

ACK 成功后，服务端会清理该结果。重复发送相同 ACK 是安全的。

如果字节数不匹配，服务端返回 `409 ACK_MISMATCH`，不会销毁结果；客户端可以重新下载并校验。SHA-256 仍必须由客户端对照下载响应头验证，但不放入 ACK 请求体。

## 9. 取消或删除任务

```http
DELETE /v1/jobs/{job_id}
Authorization: Bearer <TOKEN>
```

成功响应：

```http
204 No Content
```

可用于取消排队、推理或编码中的任务，也可删除尚未 ACK 的结果。

## 10. 错误格式

所有错误统一返回：

```json
{
  "error": {
    "code": "JOB_NOT_READY",
    "message": "固定的安全错误描述",
    "trace_id": "用于服务端排查的 ID"
  }
}
```

常见错误码：

| HTTP | `code` | 含义 |
| ---: | --- | --- |
| 401 | `AUTH_REQUIRED` | Token 缺失或无效 |
| 404 | `JOB_NOT_FOUND` | 任务不存在或不属于当前用户 |
| 409 | `JOB_NOT_READY` | 当前状态不能执行该操作 |
| 409 | `ACK_MISMATCH` | ACK 中的 MP4 字节数不匹配 |
| 410 | `JOB_EXPIRED` | 结果已过期清理 |
| 413 | `ASSET_TOO_LARGE` | 参考图超过限制 |
| 415 | `UNSUPPORTED_MEDIA` | Content-Type 或媒体格式不支持 |
| 422 | `INVALID_ARGUMENT` | 参数格式或取值错误 |
| 429 | `QUEUE_FULL` | 全局队列已满 |
| 429 | `RATE_LIMITED` | 请求或任务配额超限 |
| 500 | `GENERATION_FAILED` | 模型生成失败 |
| 500 | `ENCODING_FAILED` | MP4 编码失败 |
| 503 | `GPU_OOM` | GPU 显存不足 |
| 503 | `WORKER_UNAVAILABLE` | Worker 不可用 |
| 507 | `RESULT_STORAGE_FAILED` | 结果存储失败 |

`GPU_OOM`、`WORKER_UNAVAILABLE`、`GENERATION_FAILED`、`ENCODING_FAILED`、`RESULT_TOO_LARGE` 和 `RESULT_STORAGE_FAILED` 属于服务端专用错误码。客户端应将它们视为稳定枚举，不解析 `message` 文本。

对于 `429` 和 `503`，客户端应遵守响应中的 `Retry-After`（如果存在），并采用带上限的退避重试。

## 11. 客户端最小流程

```text
GET  /v1/capabilities
POST /v1/jobs
PUT  /v1/jobs/{job_id}/assets/{asset_id}   仅 I2V
POST /v1/jobs/{job_id}/submit
GET  /v1/jobs/{job_id}                     轮询到 READY
GET  /v1/jobs/{job_id}/result              接收 MP4
校验 Content-Length 和 SHA-256
POST /v1/jobs/{job_id}/ack
```

客户端不需要启动接收服务，也不需要开放入站端口，只需主动连接 Gateway。
