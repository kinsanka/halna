# Halna

基于 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 构建的个人 AI 伴侣全栈工程——整合了 **A7670 实时语音通话**、**电话 ↔ 飞书按时间游标实时双向同步与不断线任务转交**、**自然主动来电与情绪分流**、**独立生活状态引擎**、**夜间睡眠期记忆巩固与 QMD 向量化** 以及全部自定义 Hermes 插件、技能与 systemd 部署模板。

---

## 目录结构（4 个顶层职责域）

为了避免部署时文件散落，仓库收敛为 4 个顶层目录，并提供一键幂等安装脚本 [`deploy.sh`](./deploy.sh)：

```text
halna/
├── deploy.sh                         # 一键幂等部署脚本（支持用户态与 --system-only 系统单元分离）
├── LICENSE                           # MIT 许可证
├── config.examples/                  # 全部配置模板集中存放（绝不含真实密钥或号码）
│   ├── a7670-sms-forwarder.env.example
│   ├── doubao-stt.json.example
│   └── proactive-call.config.json
├── apps/                             # 5 个独立运行模块（各自含入口、源码与离线测试）
│   ├── phone-agent/                  # A7670 实时电话（ElevenLabs v4、豆包流式 STT、双工打断、飞书实时流与转交）
│   ├── halna-native/                 # 可选 Rust 原生高性能电话监听器 & halna-life 守护进程源码
│   ├── halna-life/                   # 独立生活状态引擎（HTTP API、物件与日常作息模拟、单测）
│   ├── proactive-call/               # 主动来电/发消息调度 CLI 与离线单测
│   └── sleep-consolidation/          # 夜间睡眠期日记沉淀、记忆整理与 QMD 增量向量化
├── hermes/                           # 与 ~/.hermes/ 一一对应的扩展目录
│   ├── plugins/                      # 6 个 Hermes 插件（halna_proactive / halna_life / halna_assistant / halna_phone / halna_router / halna_workload）
│   ├── skills/                       # 3 个自定义技能（halna-assistant / halna-checkin / halna-visual）
│   ├── scripts/                      # 辅助脚本（halna_reminder_gate.py）
│   └── personas/                     # 飞书文字版 SOUL.md 与实时电话专属 PHONE_SOUL.md
└── deploy/
    └── systemd/
        ├── user/                     # 默认用户级 systemd service & timer（使用 %h，零硬编码用户名）
        ├── system/                   # 系统级 A7670 服务模板（--system-only 自动渲染用户与家目录）
        ├── optional-rust/            # 可选 Rust 二进制 drop-in 覆盖（--with-rust 显式启用）
        └── optional-obsidian/        # 可选 Obsidian rclone bisync 定时器（--with-obsidian 显式启用）
```

---

## 核心特性

### 1. 实时语音通话（`apps/phone-agent` + 可选 `apps/halna-native`）
- **硬件链路**：SIMCom A7670 4G 模组 AT 控制 + ALSA 模拟音频全双工通话，可选 Python 或 Rust 监听器常驻监控来电/外呼队列。
- **低延迟语音管线**：豆包（Doubao）流式 STT（或回退 ElevenLabs Scribe）+ ElevenLabs v4 Turbo 流式 PCM TTS + 抢跑预测（`PreviewCoordinator`）+ 120ms 余弦平滑淡出打断（barge-in）。
- **电话专属表演人格**：`hermes/personas/PHONE_SOUL.md` 热重载，采用 ElevenLabs v4 原生 `[...]` 表演标签、逐轮重置 `previous_text` 防止跨轮语调锁死。
- **朋友来电严格隔离**：非主人号码强制使用隔离会话（`a7670-friend-v1-*`），零工具、不加载主人记忆/生活态/飞书上下文，特殊请求一律降级为“待主人确认”。

### 2. 电话 ↔ 飞书按时间游标闭环（`a7670_feishu_live.py` + `a7670_feishu_handoff.py`）
- **飞书 → 电话（非语音实时增量）**：开场带一次 24h 飞书背景并立高水位游标，通话中只读轮询（`<1ms`）伴侣新消息与后台任务回执；空闲 1.5s 主动顺口搭话，开口或打断时自动合并进语音回合不丢事件，且不改系统提示、不击穿 Codex 前缀缓存。
- **电话 → 飞书（默认不断线转交）**：通话中交代需要查资料、记笔记、改日程或操作电脑的任务时，通过 `[[FEISHU_HANDOFF]]` 保持通话不断线，由 `systemd-run --user` 拉起独立沙箱 worker 跑完整工具并将结果发回飞书私聊，同时回写回执供通话中顺口提醒。

### 3. 主动来电与情绪分流（`apps/proactive-call` + `hermes/plugins/halna_proactive`）
- 结合北京时间、作息窗口（早起叫醒 / 深夜催睡 / 临时回催 / 免打扰）、近期互动与未回飞书升级（40–180 分钟无回复可触发担心/气鼓鼓来电），严格受硬静音时段、冷却与防重拨保护。

### 4. 夜间睡眠期记忆巩固与 QMD 向量化（`apps/sleep-consolidation`）
- 每日凌晨在用户睡眠时段（且无通话、无活跃聊天）增量提取当日跨渠道对话，归档日记至 `~/.hermes/memories/daily/`、安全维护长期记忆，并在 WAL 并发可读保护下自动完成 QMD 增量向量化与孤立分块清理。

### 5. 独立生活状态引擎（`apps/halna-life`）
- 本地回环 HTTP 服务（`127.0.0.1:9120`），维护当前地点、活动进度、手持/周边物品与餐食状态，通过 `pre_llm_call` 实时注入对话上下文。

---

## 前置依赖

- **基础环境**：Linux（systemd 用户会话已启用 `loginctl enable-linger "$USER"`）、Python 3.12+、已安装并完成飞书私聊配置的 [Hermes Agent](https://github.com/NousResearch/hermes-agent)（`~/.hermes/`）。
- **实时电话额外依赖**：`alsa-utils`（`aplay`/`arecord`/`amixer`）、`sox`、Python `webrtcvad`、`elevenlabs`、`httpx`、运行用户需加入 `dialout` 与 `audio` 组，并配置 ElevenLabs API Key。
- **夜间记忆巩固额外依赖**：Node.js 与已初始化的 QMD 索引（位于 `~/.hermes/assistant/qmd/`，或通过 `HALNA_NODE` 指定 Node 路径）。
- **可选组件**：Rust 工具链（仅编译 `apps/halna-native` 时需要）、`rclone`（仅启用 Obsidian 双向同步时需要）。

---

## 快速部署

### 1. 准备本地私有配置文件（绝不提交到 Git）
参考 `config.examples/` 创建并设置 `chmod 600`：
- `~/.config/a7670-sms-forwarder.env`（必填 `LOCAL_NUMBER`、`A7670_TRUSTED_CALLER`、`MODEM_PORT`、`FEISHU_WEBHOOK_URL` 及 ALSA 设备）
- `~/.local/state/a7670-call-mode/doubao-stt.json`（可选；`enabled: true` 且填入 `api_key` 即启用豆包流式 STT，否则自动使用 ElevenLabs Scribe）
- `~/.local/state/halna-proactive-call/config.json`（首次运行 `./deploy.sh` 自动从模板初始化，后续不会覆盖）

### 2. 一键部署用户态组件（普通用户运行，不要加 `sudo`）

```bash
git clone https://github.com/kinsanka/halna.git
cd halna

# 先预览安装路径（不修改系统）
./deploy.sh --dry-run

# 部署全部用户态应用、Hermes 插件、技能、脚本与默认 user systemd 单元
./deploy.sh

# 可选：首次安装 SOUL.md / PHONE_SOUL.md（不会覆盖已有文件；如需备份并覆盖用 --force-personas）
./deploy.sh --with-personas

# 可选：只部署单个模块（phone | proactive | sleep | life | plugins | skills | personas | systemd）
./deploy.sh --only phone

# 可选：同时部署离线单元测试到运行目录
./deploy.sh --with-tests
```

### 3. 安装系统级 A7670 电话服务（仅需安装系统单元时使用 `sudo`）

```bash
# 仅渲染并安装 /etc/systemd/system/a7670-sms-forwarder.service，绝不写入 /root
sudo ./deploy.sh --system-only
sudo systemctl enable --now a7670-sms-forwarder.service
```

### 4. 可选：启用 Rust 原生守护进程或 Obsidian 同步

```bash
# 编译并安装 Rust 原生二进制到稳定路径
cd apps/halna-native && cargo build --release
install -m 0755 target/release/halna-life ~/.local/bin/halna-life
sudo install -m 0755 target/release/halna-phone-listener /usr/local/bin/halna-phone-listener

# 安装对应的 systemd drop-in 覆盖
cd ../..
./deploy.sh --only systemd --with-rust
sudo ./deploy.sh --system-only --with-rust

# 如需启用 Obsidian rclone bisync（需先配好 ~/.config/rclone/halna-vault.conf 与过滤规则）
./deploy.sh --only systemd --with-obsidian
```

### 5. 启动用户级服务与定时器

```bash
systemctl --user enable --now \
  halna-life.service \
  halna-proactive-call.timer \
  halna-sleep-consolidate.timer

# 重启 Hermes 网关以加载插件
systemctl --user restart hermes-gateway.service
```

---

## 本地运行离线测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s apps/halna-life/tests -v
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=apps/sleep-consolidation/lib:hermes/plugins python3 -m unittest discover -s apps/sleep-consolidation/tests -v
```

---

## 隐私与安全约定

本仓库仅包含代码、配置模板、技能文档与人格设定模板，**不包含**任何 API Key、Token、密码、真实手机号、飞书会话/用户 ID、聊天数据库（`state.db`）、个人记忆（`MEMORY.md` / `USER.md`）或每日日记。
