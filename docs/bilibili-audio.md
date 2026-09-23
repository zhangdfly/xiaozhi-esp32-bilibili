# Bilibili 音频播放固件

本仓库的 `product` 分支基于
[`78/xiaozhi-esp32@4632dc51`](https://github.com/78/xiaozhi-esp32/tree/4632dc51f0a5ad26e08542e131e6e48da41e4ff3)，
增加设备 MCP 播放工具、外部 Music MCP client 和长时 Ogg/Opus 播放器。

第三方 Xiaozhi Server 继续负责 ASR、LLM 和设备工具调用，不需要修改。配套的
[Music MCP 与媒体网关](https://github.com/zhangdfly/xiaozhi-bilibili-audio)
负责 Bilibili 搜索、解析、缓存和 FFmpeg 转码；固件不保存 Bilibili Cookie，也不直接访问
Bilibili CDN。

## 分支

- `main`：保持为官方历史，用于快进同步 `78/xiaozhi-esp32`。
- `product`：发布分支，包含本项目的固件修改。

已发布的 `product` 不重写历史。同步官方代码时按
[上游同步规则](upstream-sync.md)合并 `main`。

## 实现

- `self.bilibili.play(query, page)`：异步调用外部 Music MCP，媒体达到最低预缓冲后返回成功。
- `self.bilibili.stop()`：递增播放 generation，停止当前解析或播放。
- `ExternalMcpClient`：实现 MCP `2025-06-18` 初始化、工具发现和固定工具调用。
- `MediaPlayer`：只播放配置前缀下的 HTTPS 单声道 Ogg/Opus，复用现有 Ogg demux 和 Opus 解码链。
- `BilibiliPlaybackController`：串行解析请求，隔离过期回调，并仲裁 Server TTS、本地音乐、唤醒词、按键和新会话。

Music MCP 解析期限为 15 秒，工具从接收到完成预缓冲的总期限为 25 秒。停止后扬声器队列立即清空；正在阻塞的 HTTP 读取最多仍需等待 10 秒超时后退出。

## 配置

功能默认关闭。先按上游方式选择目标板，再运行 `idf.py menuconfig`，在
`Bilibili Audio Playback` 中设置：

| Kconfig | 要求 |
|---|---|
| `CONFIG_BILIBILI_AUDIO_ENABLED` | 启用设备工具和播放链 |
| `CONFIG_BILIBILI_MCP_ENDPOINT` | 完整 HTTPS MCP 地址，例如 `https://media.example/mcp` |
| `CONFIG_BILIBILI_MEDIA_URL_PREFIX` | 允许的播放 URL 前缀，必须以 `/` 结尾，例如 `https://media.example/v1/play/` |
| `CONFIG_BILIBILI_DEVICE_TOKEN` | 与 Music 服务中该设备凭据一致，32 至 512 个非空白字节 |

每台设备必须使用独立 Token。Token 只写入本机未跟踪的 `sdkconfig` 或生产烧录配置，不能提交到仓库，也不能在多台设备间共享。

## 构建

推荐 ESP-IDF 6.1。以已经验证的 `bread-compact-wifi` ESP32-S3 为例：

```powershell
python scripts\build.py bread-compact-wifi --name bread-compact-wifi
idf.py menuconfig
idf.py build
```

`scripts\build.py` 会重新生成板型配置，因此应先选择板型，再通过 `menuconfig` 写入本机的 Bilibili 配置。

## 检查

```powershell
python -m unittest discover -s scripts\tests -v
clang-format --dry-run -Werror <changed-cpp-files>
idf.py build
```

功能开启和关闭两种配置均已在 ESP-IDF 6.1、`bread-compact-wifi` ESP32-S3 上完整构建通过；Windows 可运行的 77 个上游 host tests 已通过。

当前没有物理设备，30 分钟连续播放、弱网恢复、唤醒词中断和真实扬声器听感仍需上板验证。
