<div align="center">

<img src="./logo.png" width="140" alt="Music Companion Logo" />

# 音乐陪伴 · Music Companion (`astrbot_plugin_music_companion`)

**让你的 AI 伙伴真正会「自主听歌、按指令去刷歌、发无加密母带大文件、并把听歌经历记住」的 AstrBot 音乐陪伴插件。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.28.0-blueviolet.svg)](https://github.com/AstrBotDevs/AstrBot)
[![CI](https://github.com/miyasakiasuna/astrbot_plugin_music_companion/actions/workflows/ci.yml/badge.svg)](https://github.com/miyasakiasuna/astrbot_plugin_music_companion/actions/workflows/ci.yml)
[![Marketplace](https://img.shields.io/badge/AstrBot%20Cloud-插件市场-success.svg)](https://cloud.astrbot.app/plugin/miyasakiasuna/astrbot_plugin_music_companion)

</div>

---

## ✨ 为什么做这个插件？

普通的点歌插件通常是「你点一首 → 它发一首」，缺乏陪伴感与记忆连续性；而许多自主互动插件又强绑定特定伴侣框架，普通用户装不上。

**Music Companion** 参考了成熟的陪伴型自主浏览架构，同时坚持两大底层原则：

1. **普通用户 100% 开箱即用（零硬依赖通用降级）**：不需要强装任何其他伴侣插件；缺哪环自动平滑降级，装了哪些生态插件就自动解锁哪些高阶联动。
2. **一切能力皆为用户可选项**：从发现音源、音质档位、载体形式、多线程分片数、大文件超限策略、独立模型槽位到记忆写入上限，全部暴露在面板配置中，按需自由开关。

---

## 🧩 生态联动与通用降级矩阵

| 可选生态组件 | 已安装（自动联动） | 未安装（普通用户自动降级） |
|---|---|---|
| **`astrbot_plugin_music_hub`** | 运行期零侵入复用三音源（网易云 / QQ 音乐 / 酷狗）、登录态、音质阶梯（`jymaster` / `master` / `flac`）与加密/解灰解析 | 支持切换 `ncm_direct` 直连自建网易云 API（地址 + Cookie），不装 `music_hub` 也能跑 |
| **`astrbot_plugin_private_companion`（PC）** | 自动启用 PC 角色状态门禁（睡眠/忙碌/勿扰/冷却）→ Path 1A 主动联系（零孤儿送达顺序）→ 写 W3 `RoleActivity` 活动轨迹 | 自动切换独立模式：本地安静时段作息保护 + 读取 AstrBot 默认人格写推荐语 + 原生 `context.send_message` 推送 |
| **`astrbot_plugin_memory_companion`（MC）** | PC 在场经 W2 `MemoryPushPort` 推送进 MC；无 PC 时直连 MC `record_persona_life`（带幂等防重） | 静默跳过 MC 写入，本地 SQLite 完整保留听歌历史、去重与口味统计 |
| **`aether_sandbox` + `antigravity_acp`** | 主动文案与工具回复走主聊天链顺滑过 Hook；后台选歌评分支持独立快模型或无状态隔离（自动触发 Aether `bypass_background_utility`，保护 ACP 缓存与回放） | 任意 AstrBot 标准 Chat Provider 原生直通 |
| **IM 平台（OneBot / QQ / Telegram / Discord 等）** | OneBot 支持大文件 `upload_private_file` / `upload_group_file` 直传与原生音乐卡片 | 自动回退通用 `Comp.File` / `Comp.Record` / 纯文本+链接 |

---

## 🚀 安装与快速上手

### 方式一：AstrBot 插件市场一键安装（推荐）

1. 打开 AstrBot WebUI → **插件市场**，搜索 **`音乐陪伴`** 或 **`astrbot_plugin_music_companion`** 点击安装。
2. 或访问插件市场页面：[Music Companion - AstrBot Cloud](https://cloud.astrbot.app/plugin/miyasakiasuna/astrbot_plugin_music_companion)。

### 方式二：通过 GitHub 仓库地址安装

在 AstrBot WebUI → 插件管理 → 从 GitHub 安装，填入：

```text
https://github.com/miyasakiasuna/astrbot_plugin_music_companion
```

> 依赖项（`httpx>=0.27.0`、`aiosqlite>=0.20.0`）会随 `requirements.txt` 自动安装。如需使用 `oversize_strategy = transcode` 转码压缩功能，请确保系统 PATH 中已安装 `ffmpeg`。

---

## 🎯 三套推荐配置（直接抄作业）

### 1. 普通用户开箱方案（无 PC / 无 MC）
- `discovery.music_backend`: `auto_music_hub`（若已装 `music_hub`）或 `ncm_direct`（填网易云 API 地址与 Cookie）
- `proactive.standalone_quiet_hours`: `"00:00-08:00"`（夜间不打扰）
- 在需要接收推歌的私聊或群聊里发送 **`/听歌订阅`**
- 按需打开 `proactive.auto_listen_enabled = true` 即可定时收歌，或随时发 **`/刷歌`** 手动来一首！

### 2. 发烧友 100MB 超清母带方案
- `delivery.preferred_quality`: `jymaster`（超清母带）或 `hires` / `lossless`
- `delivery.share_carrier_mode`: `smart_file_card_link`（优先发无加密原文件 → 卡片 → 链接）
- `delivery.download_threads`: `8`（支持 1–16 线程 HTTP Range 分片并发下载）
- `delivery.base64_inline_max_mb`: `18`（超过 18MB 绝不转 base64 撑爆内存，自动走磁盘路径上传）
- `delivery.max_file_mb`: `-1`（不限制，或自定义如 `120`）
- `delivery.oversize_strategy`: `downgrade_quality`（若超限或协议端拒收，自动按 `jymaster → hires → lossless → 320 → 128` 优雅降档，绝不直接报错）
- `delivery.verify_unencrypted_magic`: `true`（发送前校验无加密音频魔数头，拦截 `.ncm`/`.kgm` 加密壳与错误页）

### 3. PC + MC + Aether / ACP 全栈陪伴方案
- `companion.companion_mode`: `auto`、`companion.role_gate_mode`: `auto`
- `companion.record_pc_activity`: `true`、`companion.record_memory`: `true`
- `delivery.zero_orphan_ordering`: `true`（先由 PC 主对话链发出角色推荐语并确认送达，再附发音频文件/卡片，杜绝孤儿文件）
- `llm.pick_provider_id`: 填入轻量快模型（如 `deepseek/deepseek-flash`），零占用主聊天模型额度
- `llm.aether_acp_stateless_bg`: `true`（即使未填独立模型，后台选歌也强制 `session_id=None / contexts=[] / func_tool=None` + 后台 JSON 标记，零干扰 ACP 会话缓存）

---

## 💬 指令与 LLM 工具一览

### 聊天指令（普通用户通用）

| 指令 | 别名 | 说明 |
|---|---|---|
| `/刷歌 [关键词]` | `/推首歌 [关键词]` | 立即执行一次发现 → 去重 → 评分 → 载体投递（支持带歌手/风格关键词，绕过忙碌与意愿门禁） |
| `/听歌订阅` | — | 独立模式（无 PC）下将当前会话加入自主听歌推送目标列表 |
| `/听歌退订` | — | 将当前会话移出独立模式自主听歌推送目标列表 |
| `/听歌状态` | — | 查看音源后端、PC/MC 连接态、音质与载体配置、多线程与大文件策略及今日统计 |

### LLM 函数工具（自然语言「去刷歌」）

插件注册了 `@filter.llm_tool(name="music_hub_proactive_browse")`。当你在私聊中对角色说：
- *“你去刷会儿歌，挑首好听的发我听听”*
- *“找首无损的周杰伦发给我”*
- *“去听点日系摇滚，不用发文件只聊聊就行”*

模型会自动调用 `music_hub_proactive_browse`：

| 参数 | 类型 | 说明 |
|---|---|---|
| `keyword` | `string` | 可选，歌曲/歌手/风格主题；留空则按日推/FM/歌单自然探索 |
| `source` | `string` | `all`（全音源）/ `ncm` / `qq` / `kg` |
| `carrier` | `string` | 可选载体覆盖（如 `file_only` / `card_only` / `message_only` / `off`），留空沿用面板配置 |
| `dry_run` | `boolean` | 为 `true` 时仅演练选歌评分，不外发文件、不写库 |

> 工具默认受 `companion.owner_only_browse_tool = true` 保护（自动放行 PC 绑定主人、`owner_user_ids` 及 AstrBot 管理员），返回精简稳定 JSON 以保护主对话上下文与 ACP 缓存。

---

## 🎧 100MB+ 超清母带下载与大文件防报错机制

针对 QQ 音乐 / 网易云超清母带（单曲常达 **80~120 MB**）在机器人场景下最容易踩的 3 个坑，插件做了全链路防护：

1. **多线程 HTTP Range 分片下载（`core/downloader.py`）**
   - 自动通过 `HEAD` / `Range: bytes=0-0` 探测服务端分片能力与总大小；
   - 支持 Range 时按 `download_threads`（1–16）并发拉取分片、单分片自动重试、落盘校验总字节数；不支持时自动回退单流下载；
   - 内置 SSRF 内网地址拦截，避免重定向攻击。
2. **真·无加密音频魔数头校验**
   - 下载完成后读取文件头魔数，放行 `fLaC`（FLAC）、`ID3`/MPEG 帧头（MP3/AAC）、`ftyp`（M4A）、`RIFF..WAVE`（WAV）、`OggS`（OGG）、`#!AMR`、`#!SILK`；
   - 主动拦截 `.ncm`（`CTENFDAM`）、`.kgm`、`.vpr` 加密壳与 CDN HTML/JSON 错误页，异常时自动降档重拉。
3. **大文件弹性上传（绝不因文件体积直接报错）**
   - 体积超过 `base64_inline_max_mb`（默认 `18 MB`）时，绝不读入内存转 base64，改走本地绝对路径调 OneBot `upload_private_file` / `upload_group_file` 或 AstrBot `Comp.File`；
   - 独立的 `file_upload_timeout_s`（默认 `180s`），临时文件清理倒计时严格放在上传 `await` 完成后再启动（默认缓冲 `120s`）；
   - 当文件超出 `max_file_mb` 或被协议端拒收时，按 `oversize_strategy` 自动执行：**音质逐档降级重拉** / **`ffmpeg` 转码** / **平滑降级为音乐卡片或链接**。

---

## ⚙️ 全量配置项速查（`_conf_schema.json`）

<details>
<summary>点击展开查看全部 6 大分组配置项与默认值</summary>

### 顶层开关
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `enable` | `true` | 插件总开关（运行中修改即时生效） |

### 1. `proactive`（自主听歌与调度）
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `auto_listen_enabled` | `false` | 开启后台自主听歌循环 |
| `interval_minutes` | `180` | 自主听歌基础间隔（分钟，最小 5） |
| `jitter_minutes` | `25` | 随机时间抖动（分钟） |
| `min_gap_seconds` | `30` | 两次刷歌最短冷却间隔（秒） |
| `daily_listen_limit` | `20` | 每日听歌上限（`-1` 为不限） |
| `daily_share_limit` | `5` | 每日主动分享上限（`-1` 为不限） |
| `max_shares_per_session` | `1` | 单次刷歌最多分享首数 |
| `allow_silent_listen` | `true` | 达记录分但未达分享分时静默听歌只写记忆 |
| `dry_run` | `false` | 演练模式（仅选歌评分，不外发不落库） |
| `standalone_quiet_hours` | `"00:00-08:00"` | 无 PC 时的本地安静时段（支持跨午夜，留空不限） |
| `standalone_target_umos` | `[]` | 独立模式手动指定的推送目标 UMO 列表 |

### 2. `discovery`（音源桥接与选歌策略）
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `music_backend` | `"auto_music_hub"` | `auto_music_hub`（优先桥接 `music_hub`）/ `ncm_direct`（网易云直连） |
| `ncm_direct_api_base` | `"http://127.0.0.1:3000"` | 网易云直连兜底 API 地址 |
| `ncm_direct_cookie` | `""` | 网易云直连兜底 Cookie |
| `enabled_sources` | `["ncm", "qq", "kg"]` | 启用音源多选 |
| `discovery_channels` | `["daily_recommend", "personal_fm", "recommend_playlist", "followed_artists", "interest_search"]` | 发现频道多选 |
| `interests` | `[]` | 音乐兴趣关键词列表 |
| `max_candidates_per_run` | `8` | 每轮送审的最大候选曲目数 |
| `explore_rate` | `0.25` | 冷门/新风格探索比例（`0.0~1.0`） |
| `share_min_score` | `7.5` | 主动分享最低评分门槛（`1.0~10.0`） |
| `promote_min_score` | `6.0` | 静默写入记忆/活动的最低评分门槛 |
| `dedup_window_days` | `30` | 同曲目去重天数（`0` 为仅当日去重） |

### 3. `delivery`（载体、多线程下载与大文件策略）
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `preferred_quality` | `"auto"` | `auto` / `jymaster` / `hires` / `lossless` / `320` / `128` |
| `share_carrier_mode` | `"smart_file_card_link"` | `smart_file_card_link` / `smart_voice_card_link` / `file_only` / `voice_only` / `card_only` / `file_and_card` / `message_only` / `off` |
| `zero_orphan_ordering` | `true` | 零孤儿顺序：确认角色文案送达后再附发文件/卡片 |
| `include_url_in_text` | `true` | 纯文案模式是否附带歌曲链接 |
| `download_threads` | `8` | Range 多线程并发数（`1~16`） |
| `download_chunk_mb` | `4` | 分片目标块大小（MB，`1~32`） |
| `download_timeout_s` | `180` | 单曲下载总超时（秒） |
| `file_upload_timeout_s` | `180` | 大文件上传超时（秒） |
| `base64_inline_max_mb` | `18` | Base64 直传上限（MB，超限自动改磁盘路径直传） |
| `max_file_mb` | `-1` | 最大允许文件体积（MB，`-1` 不限） |
| `oversize_strategy` | `"downgrade_quality"` | `downgrade_quality` / `transcode` / `fallback_card_link` / `force_send` |
| `transcode_format` | `"mp3_320"` | `flac_16bit` / `mp3_320` / `mp3_192` |
| `verify_unencrypted_magic` | `true` | 校验无加密音频魔数头 |
| `keep_temp_file_s` | `120` | 上传后临时文件延迟清理时间（秒） |
| `temp_dir` | `""` | 自定义临时下载目录（留空使用插件数据目录） |

### 4. `llm`（模型槽位与以太/ACP 兼容）
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `pick_provider_id` | `""` | 选歌评分模型 ID（留空用默认，建议填快模型） |
| `judge_provider_id` | `""` | 门禁判断模型 ID |
| `copy_provider_id` | `""` | 独立模式推荐语文案模型 ID |
| `aether_acp_stateless_bg` | `true` | 后台选歌评分强制无状态隔离与 Aether bypass 标记 |
| `llm_timeout_s` | `30` | 后台 LLM 超时（秒） |
| `use_host_persona_in_standalone` | `true` | 独立模式自动注入 AstrBot 默认人格 |

### 5. `companion`（PC / MC 伴侣联动）
| 配置键 | 默认值 | 说明 |
|---|---|---|
| `companion_mode` | `"auto"` | `auto` / `force_standalone` / `pc_only` |
| `role_gate_mode` | `"auto"` | `auto` / `off` |
| `record_pc_activity` | `true` | 写入 PC W3 `RoleActivity` |
| `record_memory` | `true` | 写入长期记忆（PC W2 `MemoryPushPort` / MC 直写兜底） |
| `daily_memory_write_cap` | `3` | 每日记忆写入上限（`-1` 不限，`0` 关闭） |
| `companion_delivery_wait_s` | `35.0` | 零孤儿等待 PC 文案送达超时（秒） |
| `owner_only_browse_tool` | `true` | 限制 `music_hub_proactive_browse` 仅主人/管理员可调 |
| `owner_user_ids` | `[]` | 手动指定主人用户 ID 列表（留空自动识别） |

</details>

---

## 🏗️ 项目结构与本地测试

```text
astrbot_plugin_music_companion/
├── main.py                      # 插件入口、LLM 工具与通用指令
├── metadata.yaml                # AstrBot 插件市场元数据
├── _conf_schema.json            # 全可选项配置 Schema
├── requirements.txt             # 运行依赖（httpx, aiosqlite）
├── core/
│   ├── config.py                # 强类型全可选项配置解析
│   ├── store.py                 # 异步 SQLite 状态与去重存储
│   ├── source_bridge.py         # music_hub 零侵入三音源桥接 + 网易云直连兜底
│   ├── downloader.py            # HTTP Range 多线程分片下载 + 魔数校验 + ffmpeg 转码
│   ├── delivery.py              # 多载体投递链与大文件弹性自愈
│   ├── llm_helper.py            # 以太 Aether / ACP 无状态后台调用与 <think> 清洗
│   ├── role_gate.py             # PC 角色状态门禁 + 无 PC 本地作息降级
│   ├── companion_bridge.py      # PC Path 1A 主动联系 + W2/W3 + MC 直写兜底
│   └── proactive.py             # 自主听歌编排器与后台持久化调度循环
└── tests/
    └── test_music_companion.py  # 全场景自动化测试（含真实本地 Range HTTP Server）
```

运行本地全量测试：

```bash
pip install -r requirements.txt pytest pytest-asyncio
pytest -p no:cacheprovider -v tests/
```

---

## 📄 开源协议与致谢

- 本项目采用 **[MIT License](./LICENSE)** 开源。
- 致谢与生态互操作声明：
  - [`astrbot_plugin_music_hub`](https://github.com/wbndmqaq/astrbot_plugin_music_hub)（MIT License）：本插件优先在运行期零侵入桥接其三音源管理、登录态与音质解析能力，不捆绑其源码及外部音乐 API 服务；
  - [`AstrBot`](https://github.com/AstrBotDevs/AstrBot) 及社区伴侣生态插件（`private_companion`、`memory_companion`、`video_watch`、`aether_sandbox`、`antigravity_acp`）提供的扩展契约与设计灵感。
