# astrbot_plugin_music_companion

音乐陪伴桥接与自主听歌插件（MIT License）。

## 核心特性

- **普通用户开箱即用（零硬依赖通用降级）**：未安装 `private_companion` / `memory_companion` / `aether_sandbox` 时，自动降级为本地安静时段门禁 + AstrBot 默认人格写推荐语 + 原生主动推送 + SQLite 本地去重。
- **优先零侵入桥接 `music_hub`**：运行时动态复用 `astrbot_plugin_music_hub`（MIT License）的三音源（网易云 / QQ 音乐 / 酷狗）、登录态、音质阶梯（含超清母带 `jymaster` / `master` / `flac`）与加密/解灰解析，亦支持网易云 API 直连兜底。
- **100MB 级母带多线程 Range 下载与大文件弹性投递**：
  - 1~16 线程并发分片拉取 + 自动校验完整性 + 无加密音频魔数头校验（拦截加密壳与错误页）；
  - 超过 `base64_inline_max_mb`（默认 18MB）绝不转 base64 撑爆内存，自动走磁盘路径 `upload_private_file` / `upload_group_file` / `Comp.File`；
  - 可配 `max_file_mb` 与 `oversize_strategy`（自动降档音质 / ffmpeg 转码 / 降级卡片链接 / 强发），拒绝因文件大小直接报错。
- **全可选项载体矩阵**：`smart_file_card_link`、`smart_voice_card_link`、`file_only`、`voice_only`、`card_only`、`file_and_card`、`message_only`、`off`，支持零孤儿发送顺序。
- **伴侣全栈联动与以太/ACP 兼容**：
  - 有 PC 时走角色门禁（睡眠/忙碌/冷却）→ Path 1A 主动联系（经主聊天链天然过 Aether Hook 与 ACP 缓存复用）→ 写 W3 活动轨迹与 W2 记忆推送；
  - 有 MC 时经 W2 或直写 `record_persona_life` 幂等落入长期记忆；
  - 后台选歌/评分强制无状态隔离与结构化标记，避免污染主会话与 ACP 回放缓存。
- **指令与工具**：LLM 工具 `music_hub_proactive_browse`（对标主动刷歌指令），通用聊天指令 `/刷歌`、`/推首歌`、`/听歌订阅`、`/听歌退订`、`/听歌状态`。
