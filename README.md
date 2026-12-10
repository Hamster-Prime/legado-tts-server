# Legado TTS Server

<div align="center">

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/python-3.8+-blue.svg)
![Version](https://img.shields.io/badge/version-1.9.1-green.svg)
![Tests](https://img.shields.io/badge/tests-374%20passed-brightgreen.svg)

**为开源阅读 (Legado) 量身打造的聚合语音合成服务**

</div>

---

<h2 align="center">🤝 特别感谢</h2>

<table>
<tr>
<td width="150" align="center"><a href="https://kfchost.com/center/routeflex"><img src="https://kfchost.com/center/assets/logo-eN3ROGdZ.png" width="72" alt="KFCHost"></a></td>
<td width="1000"><b><a href="https://kfchost.com/center/routeflex">KFCHost</a></b><br><b>东京出发，回国不绕路。</b><br>日本 VPS · RouteFlex 回国路径随心切，按省市、按运营商选路。<i>Cloud, your way.</i></td>
</tr>
<tr>
<td width="150" align="center"><a href="https://rfchost.com/"><img src="assets/sponsors/rfchost.svg" width="126" alt="RFCHost"></a></td>
<td width="1000"><b><a href="https://rfchost.com/">RFCHost</a></b><br><b>从这里，连接世界。</b><br>香港 / 美国 / 日本 / 新加坡全球节点，优化网络畅连全球。</td>
</tr>
<tr>
<td width="150" align="center"><a href="https://po0.io/"><img src="https://console.po0.io/templates/lagom2/assets/img/logo/logo_big.1237348440.png" width="84" alt="po0"></a></td>
<td width="1000"><b><a href="https://po0.io/">PortChannel Zero</a></b><br><b>企业级 VPS，个人也用得起。</b><br>70+ 数据中心，更快、更稳、更安全的云主机。</td>
</tr>
</table>

---

## Android 客户端

[声读 · Legado TTS](android/README.md) 可直接连接本服务，按服务商浏览、试听和收藏音色，分段朗读长文本；也可作为系统文字转语音引擎使用。支持 Android 9 及以上。参见[安装、构建与真机测试](android/README.md)、[交付报告](docs/ANDROID_DELIVERY.md)。

## 特性

**核心能力**
- 多源聚合：Edge TTS (免费)、火山引擎、腾讯云、小米MiMo、Fish Audio
- 智能路由：单一接口，根据音色参数或 Web UI 保存的默认目标分发到对应 provider
- 听书低延迟：火山 TTS 3.0 JSONL 与 2.0 HTTP Chunked 单向流，上游音频分片生成后立即向 Legado 透传
- OpenAI 兼容：`/v1/audio/speech` + `/v1/models`，支持 MP3/WAV/OGG 输出
- 长文本分块：自动按句子边界拆分；流式 Provider 逐段连续输出
- 批量合成：`/api/speech/batch` 一次请求合成最多 20 段文本
- SSML 支持：Edge TTS 原生 SSML 1.0 语法
- 音频格式转换：MP3 / WAV / OGG（需 FFmpeg）

**文本智能处理**
- 文本正规化：数字、日期、时间、百分比、温度、单位自动转中文
- 发音词典：自定义词语发音替换，解决生僻字/专有名词误读
- 语速预设：支持 `fast`/`slow`/`快速`/`慢速`/`1.5x`/`2x` 等自然语言语速

**运维与安全**
- ADMIN_TOKEN 管理接口认证
- API_KEYS 多密钥访问控制（API_KEYS_REQUIRED=1 强制认证）
- IP 滑动窗口限流 + 白名单（RATE_LIMIT_WHITELIST）
- 自动恢复：瞬时故障先重试，重试耗尽后可切换到指定 Edge 音色
- 可配置超时：REQUEST_TIMEOUT 环境变量
- Header 注入防护：voice 参数清理 CRLF/null 字节
- 请求 ID 追踪：X-Request-ID 贯穿响应和审计日志

**监控与诊断**
- Prometheus `/metrics` 端点
- 请求审计日志（环形缓冲区，AUDIT_LOG_SIZE 控制）
- SSE 实时事件流（`/api/events`）
- Per-voice 用量统计 + 热门音色排行（`/api/stats/summary`）
- Kubernetes 就绪/存活探针（`/readyz`、`/livez`）
- Webhook 通知：合成失败时推送告警
- JSON 结构化日志（LOG_JSON=1）

**Web 管理界面**
- 配置管理、TTS 测试、统计面板
- 实时活动面板（SSE 推送）
- 音色搜索过滤 + 试听按钮
- 火山引擎与 Fish Audio 自定义音色库（名称 + ID，服务端持久化）
- 暗色模式切换
- 配置导出/导入
- 重试次数、退避间隔、Edge 备用音色和故障转移开关

---

## 支持音色

| 服务商 | 音色数 | 说明 |
|--------|--------|------|
| Edge TTS | 36 (精选) / 322 (完整) | 免费，中/英/日/韩/粤语/台湾腔，支持情感风格、音量、音调。`/api/voices` 返回精选列表，`/api/voices/edge/live` 返回微软完整列表 |
| 火山引擎 | 69 个 3.0 + 11 个 2.0 预设 + 自定义音色库 | 按音色自动选择模型，可保存多条命名 `voice_type` |
| 腾讯云 | 7 | 智菊、智斌、智兰等 |
| 小米 MiMo | 3 | 风格控制、方言、歌声合成 |
| Fish Audio | 默认 + 自定义音色库 | 可保存多条带名称的声音模型 Reference ID |

**音色别名**：支持 OpenAI 当前内置音色名（alloy/ash/ballad/coral/echo/fable/onyx/nova/sage/shimmer/verse/marin/cedar）、中文名（晓晓/云希）、倍速（1.5x/2x）等

---

## 快速开始

### 安装
```bash
git clone https://github.com/Hamster-Prime/legado-tts-server.git
cd legado-tts-server
pip install -r requirements.txt
PORT=8080 python3 app.py
```

非 mp3 输出格式（wav/ogg/opus/aac/flac/pcm）需要系统安装 `ffmpeg`；
未安装时自动回退为 mp3，并在 `X-TTS-Format` 中如实标注。

### Docker
```bash
docker build -t legado-tts .
# 容器内以非 root 用户监听 8080，宿主机端口可自行映射
docker run -d --name legado-tts -p 8080:8080 -v tts-data:/opt/doubao-tts legado-tts
```

### Docker Compose
```bash
docker compose up -d              # 默认发布在宿主机 8080
HOST_PORT=80 docker compose up -d # 改用 80
```

### Gunicorn（生产）
```bash
gunicorn -c gunicorn.conf.py app:app
```

限流、每日配额、音频缓存和 `/metrics` 都保存在进程内存中，因此默认配置为
**单进程 + 多线程**（`GUNICORN_WORKERS=1`）。需要更高并发请调大
`GUNICORN_THREADS`；若确实要多进程，请在反向代理层做限流。

### Systemd
```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin legado-tts
sudo mkdir -p /opt/legado-tts
sudo cp app.py gunicorn.conf.py requirements.txt /opt/legado-tts/
sudo cp -r templates static /opt/legado-tts/
sudo python3 -m venv /opt/legado-tts/.venv
sudo /opt/legado-tts/.venv/bin/pip install -r /opt/legado-tts/requirements.txt
sudo cp legado-tts.service /etc/systemd/system/
sudo systemctl enable --now legado-tts
```

该 unit 以非 root 用户运行，配置与统计写入 `/var/lib/legado-tts/`
（由 systemd 的 `StateDirectory` 自动创建）。若系统未提供 `venv` 模块，
请先安装发行版对应的 `python3-venv` 软件包。

### 测试
```bash
pip install -r requirements-dev.txt
pytest -q
```

---

## 火山引擎配置

火山引擎同时支持最新 TTS 3.0 和现有 TTS 2.0，两者共用一个 API Key：

1. 在火山引擎控制台的“API Key 管理”创建 Key。
2. 打开本服务 Web 管理页，选择“火山引擎”。
3. 填写已开通相应模型与音色权限的 API Key。
4. 选择名称带“3.0”的音色（如“团子 3.0”“悬疑解说 3.0”）并保存，即可使用新模型。现有 2.0 音色和已保存的默认音色继续使用原接口。
5. 自定义音色可在“我的音色”中填写名称和 `voice_type`。如果复刻音色 ID 不含版本标记，在“自定义音色模型”中选择 3.0；默认“自动识别”会将这类 ID 交给 2.0。

TTS 3.0 调用 `POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming`，将音色 ID 编码为单个路径段，发送以下请求头：

- `X-Api-Key: <你的 API Key>`
- `Content-Type: application/json`
- `X-Request-Id: <每次请求生成的 UUID>`

请求体使用 `model_id: doubao-seed-tts-3.0`、`text`、`output_format` 和 `voice_settings`。服务将 JSONL 的 `audio` 事件逐段解码为 MP3（24 kHz、64 kbps），收到正常的 `final` 事件才视为合成成功。长文本分段共用 `session_id`，保持上下文关联。

阅读接口的 `rate` 和 `volume` 使用百分比（如 `+20%`），3.0 会将它们限制在 0.5–2.0 倍；`style` 可传“温柔自然”等表达指令。OpenAI 兼容接口对应使用 `speed` 和 `instructions`。本接入返回音频，不返回字幕；也不会把原有 `pitch` 的 Hz 值转成 3.0 的音高偏移。

TTS 2.0 保留原 HTTP Chunked 接口和请求头：

- `X-Api-Key: <你的 API Key>`
- `X-Api-Resource-Id: seed-tts-2.0`
- `X-Api-Request-Id: <每次请求生成的 UUID>`

3.0 仅支持 3.0 音色，不能将 2.0 / 1.0 音色送入新接口。内置音色以及含 `_v3_` 标记的音色会自动选择对应版本；`doubao_model` 仅用于无版本信息的自定义 ID，可选 `auto`、`seed-tts-2.0`、`doubao-seed-tts-3.0`。升级不会自动替换已选音色，也不会把原 2.0 请求改发到 3.0。

配置文件中的对应字段为：

```json
{
  "doubao_api_key": "your-api-key",
  "doubao_model": "doubao-seed-tts-3.0",
  "default_voice": "S_custom_voice_123",
  "custom_voices": {
    "doubao": [
      {"id": "S_custom_voice_123", "name": "温柔旁白"}
    ],
    "fishaudio": []
  }
}
```

自定义音色 ID 和名称会保存在服务端配置的 `custom_voices.doubao` 中，当前选中
ID 保存在 `default_voice`。ID 支持字母、数字、点、下划线、连字符和冒号，
最长 128 个字符；2.0 使用上游的 `speaker` 字段，3.0 使用 URL 路径中的 `voice_id`。旧配置中仅有
`default_voice` 的自定义 ID 会自动加入音色库，并使用“未命名自定义音色”作为名称。

如果还在用旧的 `appid`、`access_token`、`cluster` 配置，需要改填 API Key；已有 `doubao_api_key` 的用户不需要重新填写。项目没有独立的 1.0 合成接口，已收录的旧版 `mars/moon` 音色 ID 会自动映射到对应的 `uranus` 2.0 音色。

注意：`doubao_api_key` 是服务访问火山引擎的出站凭证；环境变量 `API_KEYS` 是限制客户端访问本服务的入站凭证，两者用途不同。

官方参考：

- [TTS 3.0 单向流式语音合成 HTTP](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-http-streaming?lang=zh)
- [TTS 3.0 音色列表](https://docs.volcengine.com/docs/doubao-voice/voice-list-3-0-1)
- [TTS 3.0 错误码](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-errors)
- [单向流式语音合成 HTTP（单 API Key）](https://docs.volcengine.com/docs/6561/2528925?lang=zh)
- [HTTP Chunked 响应格式与结束帧](https://www.volcengine.com/docs/6561/1598757?lang=zh)
- [豆包语音合成模型 2.0 音色列表](https://www.volcengine.com/docs/6561/1257544?lang=zh)

---

## Fish Audio 配置

Fish Audio 的 API Key 只放在凭证区。声音模型在“选择音色”的“我的音色”中管理：

- **默认音色**：请求只发送 `text` 和 `format`，不发送 `reference_id`。
- **自定义声音模型**：填写音色名称和 Reference ID 并保存。每条模型会独立出现在
  音色列表中，选中后服务把该条目的 ID 作为 `reference_id` 发送。

自定义 Fish 音色与火山音色一起保存在 `custom_voices`，例如：

```json
{
  "fishaudio_voice": "9a9cf47702da476aa4629e2506d4a857",
  "custom_voices": {
    "doubao": [],
    "fishaudio": [
      {"id": "9a9cf47702da476aa4629e2506d4a857", "name": "我的克隆声"}
    ]
  }
}
```

旧配置中的 `fishaudio_voice=custom` 与 `fishaudio_reference_id` 会自动迁移为一条
实际 ID 音色，已有配置无需手动重建。

旧版本中的 `fish-animated`、`fish-speech-zh`、`fish-audio-male` 和
`fish-narrator` 使用了无效的占位 Reference ID；升级后会自动迁移到默认音色。

官方参考：

- [Fish Audio Text to Speech](https://docs.fish.audio/features/text-to-speech)
- [POST /v1/tts API](https://docs.fish.audio/api-reference/endpoint/openapi-v1/text-to-speech)

---

## Legado 访问认证

开启 `API_KEYS_REQUIRED=1` 后，请同时配置 `API_KEYS`，并为阅读客户端分配独立的
客户端密钥。未配置任何密钥时，匿名请求仍会被拒绝，不会自动退回开放模式。

在 Web 管理界面的“开源阅读 (Legado) 一键接入”区域，将分配的密钥填入
“Legado 客户端 API Key”，然后复制 JSON 配置导入阅读。浏览器会将该密钥写入
引擎的 `Authorization: Bearer ...` 请求头；不会使用服务商凭据或自动复制
管理令牌，也不会将输入保存到服务端或浏览器持久化存储。

**JSON 配置含客户端密钥，请勿公开分享，并通过 HTTPS 使用服务。** 为避免密钥进入
URL、访问日志或共享订阅，开启认证或输入客户端密钥时不提供订阅链接；请使用
JSON 导入。`/api/legado/config` 返回的是不含凭据的模板，直接调用该接口的客户端
需要自行在引擎请求头中添加认证信息。

---

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PORT` | `8080` | 服务端口（Docker 镜像以非 root 运行，无法绑定 <1024） |
| `CONFIG_FILE` | `/opt/doubao-tts/config.json` | 配置文件路径 |
| `STATS_FILE` | `/opt/doubao-tts/stats.json` | 统计文件路径 |
| `MAX_TEXT_LENGTH` | `5000` | 单次合成最大文本长度 |
| `CHUNK_SIZE` | `500` | 长文本分块大小(字符) |
| `AUDIO_CACHE_SIZE` | `100` | 缓存最大条目数 |
| `AUDIO_CACHE_MAX_MB` | `200` | 缓存最大内存(MB) |
| `RATE_LIMIT_RPM` | `120` | 每IP每分钟请求限制(0=不限) |
| `RATE_LIMIT_WHITELIST` | `""` | 显式限流白名单 IP，逗号分隔；默认包括本机在内均限流 |
| `TRUSTED_PROXIES` | `""` | 可信反向代理 IP/CIDR，逗号分隔；仅信任来自这些地址的 `X-Forwarded-For` |
| `ADMIN_TOKEN` | `""` | 管理 API 认证 Token；非本机部署必须设置强随机值 |
| `API_KEYS` | `""` | TTS访问密钥(逗号分隔) |
| `API_KEYS_REQUIRED` | `0` | 强制API密钥认证(1=是)；开启但未配置密钥时拒绝匿名访问，管理令牌仍可认证 |
| `ALLOW_SSML` | `1` | 允许SSML输入(1=是/0=否) |
| `FALLBACK_TO_EDGE` | `1` | 启用自动故障转移(1=是/0=否) |
| `FALLBACK_VOICE` | `zh-CN-XiaoxiaoNeural` | 故障转移时使用的 Edge 音色 |
| `FALLBACK_RETRY_COUNT` | `1` | 瞬时故障的额外重试次数（0–3） |
| `FALLBACK_RETRY_DELAY_MS` | `500` | 首次重试等待时间（0–5000 毫秒，后续指数退避，单次最多 5 秒） |
| `REQUEST_TIMEOUT` | `30` | 单次Provider请求超时(秒) |
| `TEXT_NORMALIZE` | `1` | 启用文本正规化(1=是/0=否) |
| `AUDIT_LOG_SIZE` | `200` | 审计日志保留条数 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `LOG_JSON` | `0` | 启用JSON结构化日志(1=是) |
| `WEBHOOK_URL` | `""` | Webhook通知URL |
| `WEBHOOK_EVENTS` | `error` | Webhook事件类型 |
| `USE_GUNICORN` | `1` | Docker中使用gunicorn(1=是) |
| `DAILY_CHAR_QUOTA` | `0` | 每IP每日字符配额(0=不限) |
| `BATCH_MAX_TEXTS` | `20` | `/api/speech/batch` 单次最大文本条数 |
| `EDGE_VOICES_TTL` | `3600` | Edge 完整语音列表缓存时长(秒) |
| `FFMPEG_TIMEOUT` | `30` | 单次 ffmpeg 转码超时(秒) |
| `GUNICORN_THREADS` | `min(CPU×4, 32)` | gunicorn 线程数(并发调节首选) |
| `GUNICORN_WORKERS` | `1` | gunicorn 进程数，>1 会使限流/配额/缓存按进程各自独立 |
| `SSE_MAX_SUBSCRIBERS` | `20` | SSE 订阅上限；Gunicorn 会根据实际线程数进一步收紧，预留普通请求容量 |

> 安全提示：未设置 `ADMIN_TOKEN` 时，同源 WebUI 与不携带 `Origin` 的直接客户端
> 会继续采用兼容开放模式。只要服务会被局域网或公网访问，就必须设置强随机 Token；
> 跨站浏览器管理请求会被拒绝，但这不能替代身份认证。

---

## API 端点

### TTS 合成

以下合成端点的 `provider` 与 `voice` 都可省略。两者都省略时使用 Web 管理页已保存的
当前服务商及其音色；只传 `provider` 时使用该服务商已保存的音色。显式传入 `voice`
仍按下方路由规则处理，可覆盖服务器默认值。`GET /api/config` 通过
`active_provider` 与 `active_voice` 返回当前默认请求目标。

例如，以下请求会直接使用 Web UI 中保存的服务商与音色：

```bash
curl -X POST http://localhost:8080/speech/stream \
  -H 'Content-Type: application/json' \
  -d '{"text":"这段文本使用服务器默认声音朗读。"}' \
  --output speech.mp3
```

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/speech/stream` | Legado TTS；Edge、火山引擎、Fish Audio 的 MP3 边生成边返回 |
| POST | `/speech/stream/chunked` | 同一流式接口，供声读等客户端使用 |
| POST | `/v1/audio/speech` | OpenAI 兼容 TTS |
| GET | `/v1/models` / `/v1/models/{id}` | OpenAI 兼容模型列表与查询 |
| GET | `/v1/voices` | Provider 音色目录（OpenAI 扩展） |
| POST | `/api/speech/batch` | 批量合成（最多 `BATCH_MAX_TEXTS` 条，默认20） |
| POST | `/api/tts/preview` | 试听短句（返回音频，计入限流与配额） |

OpenAI 兼容端点接受 `gpt-4o-mini-tts`、固定快照
`gpt-4o-mini-tts-2025-12-15`、`tts-1` 和 `tts-1-hd` 模型名。若客户端只支持
标准 OpenAI 字段（`model`、`voice`、`input`），可用以下 Provider 专用模型 ID
固定路由，不需要额外发送非标准的 `provider` 字段：

| 模型 ID | 服务商 | `voice` 示例 |
|----------|--------|--------------|
| `legado-edge-tts` | Edge TTS | `zh-CN-XiaoxiaoNeural` |
| `legado-volcengine-tts` | 火山引擎 | `zh_female_cancan_uranus_bigtts` |
| `doubao-seed-tts-3.0` | 火山引擎 TTS 3.0 | 已选 3.0 音色，否则使用 `multi_female_tuanzi_v3_uranus_bigtts` |
| `legado-tencent-tts` | 腾讯云 | `501002` |
| `legado-xiaomi-mimo-tts` | 小米 MiMo | `mimo_default` / `default_zh` |
| `legado-fish-audio-tts` | Fish Audio | `fish-default` 或已保存的 Reference ID |

模型名也接受短别名，例如 `doubao-tts`、`fishaudio-tts`、`mimo-v2-tts`、
`tencent-tts` 和 `edge-tts`。省略 `voice` 时使用该服务商在 Web 管理页保存的音色。
`doubao-seed-tts-3.0`（别名 `seed-tts-3.0`）固定选择 3.0；省略 `voice`
时使用已保存的 3.0 音色，否则使用“团子 3.0”。`seed-tts-2.0` 固定选择 2.0。
指定的模型版本与音色不匹配时会返回参数错误。
Fish Audio 的任意自定义音色可以先保存在服务端音色库，然后直接作为 `voice` 传入；
常见的 32 位十六进制 Reference ID 也可以直接使用。
也可以使用 `fishaudio:my-reference-id`、`doubao:voice_type` 这样的命名空间音色；
`GET /v1/voices` 会返回可直接复制的 Provider 音色目录。

如果客户端只能填写 `model`、没有单独的 `voice` 字段，可以直接把音色 ID 填在
`model` 中。服务端会识别内置音色、服务端已保存的自定义音色，以及 Fish Audio
常见的 32 位十六进制 Reference ID。例如：

| `model` 中填写的值 | 实际服务商 |
|--------------------|------------|
| `e6882dded6cb4a96b36453914dc231db` | Fish Audio |
| `mimo_default` | 小米 MiMo |
| `501002` | 腾讯云 TTS |
| `zh-CN-XiaoxiaoNeural` | Edge TTS |

普通 OpenAI 模型名仍按标准请求处理；如果客户端同时发送了非空 `voice`，则以
`voice` 为准。服务端上游 API Key 仍只需在 Web 管理页配置，客户端不需要填写。

例如，标准 OpenAI TTS 客户端可将 Base URL 指向本服务，并使用：

```json
{
  "model": "doubao-seed-tts-3.0",
  "voice": "multi_female_tuanzi_v3_uranus_bigtts",
  "input": "这段文字由火山引擎 TTS 3.0 合成。",
  "instructions": "温柔自然，适合有声阅读"
}
```

客户端配置时，Base URL 填服务地址加 `/v1`，例如
`http://127.0.0.1:8080/v1`；如果客户端要求 API Key，在服务未设置
`API_KEYS_REQUIRED=1` 时可填任意占位值。火山、腾讯、MiMo、Fish Audio 的上游
凭证仍需先在本服务 Web 管理页配置并保存，客户端只访问本服务，不直接访问这些上游。
同一个 Base URL 可以添加多个模型条目，分别选择不同 Provider。

Provider 专用模型请求失败时不会静默切换到 Edge，客户端会收到错误；成功响应的
`X-TTS-Provider` 和 `X-TTS-Voice` 头部会标明实际目标。火山 TTS 3.0 的
`instructions` 会传入上游表达指令，其他服务商仍忽略该字段；语速请使用标准
`speed` 参数。使用 `stream_format=sse` 时，服务返回 OpenAI 标准的
`speech.audio.delta` / `speech.audio.done` 事件；本地服务商不提供 OpenAI token
计量，因此结束事件中的 `usage` 三项为 `0`。默认 MP3 对 Edge、火山引擎和 Fish Audio
逐块返回；转码格式需要等完整音频，不会因为选择 SSE 就变成实时转码。

### 音色管理
| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/voices?provider=xxx` | 按Provider查询音色 |
| GET | `/api/voices/all` | 所有音色 |
| GET | `/api/voices/edge/live` | Edge TTS 微软完整语音列表(322，缓存 `EDGE_VOICES_TTL` 秒) |
| GET | `/api/voices/search` | 按名称/语言/性别搜索音色 |
| GET/POST/DELETE | `/api/custom-voices` | 火山/Fish 自定义音色库 CRUD 🔒 |
| GET/POST/DELETE | `/api/favorites` | 音色收藏夹 🔒 |

> 🔒 = 设置 `ADMIN_TOKEN` 后，该行所列方法需要管理令牌
> （`Authorization: Bearer <token>`）。未设置 `ADMIN_TOKEN` 时不做鉴权。
> 注意 `/api/stats` 的 `GET` 是公开的，只有 `DELETE`（重置）受保护。

### 配置管理
| 方法 | 路径 | 说明 |
|------|------|------|
| GET/POST | `/api/config` | 获取/修改配置 🔒 |
| POST | `/api/config/test` | 测试当前配置 🔒 |
| GET | `/api/config/export` | 导出配置JSON 🔒 |
| POST | `/api/config/import` | 导入配置JSON 🔒 |
| GET/POST/DELETE | `/api/pronunciation` | 发音词典CRUD 🔒 |

### 监控与诊断
| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/health` | 健康检查（详细信息） |
| GET | `/livez` | K8s 存活探针 |
| GET | `/readyz` | K8s 就绪探针 |
| GET | `/metrics` | Prometheus 指标 |
| GET | `/api/info` | 系统信息总览 |
| GET | `/api/stats` | 用量统计 |
| GET | `/api/stats/summary` | 热门音色排行 |
| DELETE | `/api/stats` | 重置统计 🔒 |
| GET | `/api/cache/stats` | 缓存状态 |
| DELETE | `/api/cache/clear` | 清除缓存 🔒 |
| GET | `/api/audit` | 审计日志 🔒 |
| GET | `/api/events` | SSE 实时事件流 🔒 |
| GET | `/api/openapi.json` | OpenAPI 3.0 规范 |

`/api/events` 与 `/api/audit` 会暴露客户端 IP、音色与字符数，因此同样受
`ADMIN_TOKEN` 保护。令牌必须通过 `Authorization` 请求头传递，
不再接受 `?token=` 查询参数，以免管理密钥进入访问日志。浏览器可用 fetch 读取 SSE：

```js
const response = await fetch('/api/events', {
  headers: {Authorization: `Bearer ${token}`, Accept: 'text/event-stream'}
});
const reader = response.body.getReader(); // 按 SSE 格式增量解析
```

并发订阅数受 `SSE_MAX_SUBSCRIBERS`（默认 20）限制；超出时返回 `503` 并带
`Retry-After: 30`（每个订阅会占用一个工作线程）。Gunicorn 按实际线程数
至少预留一个、最多四个普通请求线程，只有一个线程时禁用 SSE。
WebUI 仅在日志面板可见时建立连接，离开后关闭；积压过多的订阅会被断开。
内置 Gunicorn 访问日志不再记录查询参数，外部代理仍应配置日志脱敏。

### Legado 专用
| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/legado/config` | Legado 配置JSON |
| GET | `/api/legado/subscribe` | Legado 订阅链接 |

### 音频路由规则
| voice 格式 | Provider |
|------------|----------|
| 省略 `voice` 与 `provider` | Web UI 已保存的当前服务商与音色 |
| 仅传 `provider` | 该 Provider 已保存的音色 |
| 包含 `Neural` 且有 `-` | Edge TTS |
| 纯数字 1-999999 | 腾讯云 |
| 以 `zh_` / `en_` / `multi_` / `ICL_` / `saturn_` 开头 | 火山引擎 |
| 请求中显式传入 `provider` | 按指定 Provider 路由已保存的自定义音色 ID |
| `mimo_*` / `default_zh` | 小米 MiMo |
| `fish-default` | Fish Audio 默认音色 |
| 32 位十六进制 Reference ID | Fish Audio 自定义音色 |
| 已保存的 Reference ID + `provider=fishaudio` | Fish Audio 自定义音色 |
| 别名/中文名 | 自动解析 |

### 响应头

合成端点返回以下头部，便于客户端确认实际生效的参数：

| 头部 | 说明 |
|------|------|
| `X-TTS-Provider` | 实际合成的 Provider |
| `X-TTS-Voice` | 实际使用的音色 |
| `X-TTS-Chars` | 计费字符数 |
| `X-TTS-Retry-Count` | 发出响应头前执行的上游重试次数 |
| `X-TTS-Format` | 实际输出格式（转码失败时回退为 `mp3`） |
| `X-TTS-Fallback` | 发生故障转移时为 `true` |
| `X-TTS-Requested-Provider` | 故障转移时，原本请求的 Provider |
| `X-TTS-Requested-Voice` | 故障转移时，原本请求的音色 |
| `X-RateLimit-Limit` | 每分钟请求上限 |
| `X-RateLimit-Remaining` | 当前窗口剩余请求数 |
| `X-RateLimit-Reset` | 限流窗口重置时间(Unix 时间戳) |

> 故障转移时 `X-TTS-Provider` / `X-TTS-Voice` 报告**实际**合成方，
> `X-TTS-Requested-*` 保留原始请求值。

重试只针对连接失败、超时、响应解码中断，以及 HTTP `408`、`425`、`429`
和 `5xx` 等瞬时故障。鉴权、参数和服务商业务错误不会盲目重试。服务端会采用
有上限的指数退避；上游返回 `Retry-After` 时会取两者较长值（最多等待 60 秒）。对流式
响应，只在首个音频块发出前允许从头重试或回退到 Edge；开始播放后，服务端不会
重播已发出的音频，也不会混入另一种音色。关闭故障转移开关只禁止切换 Edge，
原服务重试仍按配置执行。

环境变量为旧配置文件提供初始默认值；在 Web 管理界面保存后，持久化设置立即生效
并优先用于后续请求。

---

## 流式部署说明

反向代理部署请显式设置 `TRUSTED_PROXIES`（例如同机 Nginx 设置为
`127.0.0.1/32,::1/128`），并让代理覆盖或正确追加 `X-Forwarded-For`。
应用从右向左剥离可信代理地址，以第一个不可信地址作为客户端 IP。
不要配置为所有网络，也不要把代理地址加入 `RATE_LIMIT_WHITELIST`。
未配置可信代理时，转发头被忽略，所有代理后的用户会共享代理 IP 的限流/配额。
应用端口应只允许这些代理连接，或直接在入口代理实施限流。

- `/speech/stream`、`/speech/stream/chunked` 及 `/v1/audio/speech`（默认 MP3）收到 Edge 音频块、火山引擎音频事件或 Fish Audio 的 MP3 数据块就转发。Fish 使用上游的 `latency: balanced` 模式。腾讯云和小米当前使用的接口按段返回；长文本会先发已合成的段，不再等整篇拼接完成。
- 流式响应不设置 `Content-Length`，并发送 `X-Accel-Buffering: no`。
- 如前置 Nginx，请关闭该路径的响应缓冲和缓存，并把读取超时设置得足够覆盖长段落：

```nginx
location /speech/stream {
    proxy_pass http://legado_tts;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 300s;
}
```

对 `/v1/audio/speech` 也应用相同配置（上述前缀已覆盖 `/speech/stream/chunked`）；外层 CDN 或网关也须关闭响应缓冲。

直接调用时要**增量读取并交给播放器**，不要等 `response.content` 或 `response.blob()` 返回后再播。可用下面的命令过一遍实际播放链路（需要 `ffplay`，示例使用已配置的 Fish Audio；启用鉴权时添加 Bearer 请求头）：

```sh
curl --fail --no-buffer -sS http://localhost:8080/speech/stream \
  -H 'Content-Type: application/json' \
  -d '{"provider":"fishaudio","text":"第一段开始朗读。这里可以换成你实际听到停顿的多段长文本。"}' \
  | ffplay -loglevel error -nodisp -autoexit -f mp3 -i pipe:0
```

若调用方每段单独请求，请在当前段播放时预取下一段，或在单次字数上限内合并段落。服务端无法预先合成客户端还未提交的文本。转码、批量和 Base64 试听仍收集完整音频；它们不适合验证首声延迟。

---

## 安全设计

- 所有错误响应返回标准化 JSON（含 request_id）
- 全局 404/405/500 错误处理
- Voice 参数自动清理 CRLF/null 字节（防 Header 注入）
- 已认证请求自动绕过限流
- CORS 开放（TTS 服务需要被任意客户端访问）

## License

MIT License
