# 原生常驻服务

生活引擎与 A7670 来电／短信／拨号队列监听使用 Rust。电话接通后的 Hermes 对话、流式识别和语音合成工作进程继续沿用现有 Python 实现，只在通话期间启动；Hermes 原生插件保留少量 Python 接口代码。

## 构建与运行

在 Linux 安装 Rust 和 C 编译器，在本目录执行：

```sh
cargo build --release --locked -j 2
./target/release/halna-life --root ../halna-life --port 9120 --hermes-connected
```

生活服务监听 `127.0.0.1:9120`，读取 `--root` 下原有配置、物品库、网页与 `runtime/life.sqlite3`。数据库、种子方案、Ziggurat 算法、命令幂等记录和 `/api/v1` 接口继续兼容 Python 版本。二进制 `halna-phone-listener` 使用 Linux 串口与目录通知接口；构建整个包应在 Linux 上进行。Windows 上原有 Python 启动入口仍可用于独立预览。

电话监听读取已有环境配置：`FEISHU_WEBHOOK_URL`、`FEISHU_SIGNING_SECRET`、`MODEM_PORT`、`LOCAL_NUMBER`、`A7670_TRUSTED_CALLER`。主人号码必须明确配置，不使用源码里的私人号码默认值。可选 `A7670_VOICE_AGENT`、`A7670_OUTBOUND_ROOT` 覆盖现有工作进程和队列位置。`--check` 只检查配置；不会打开串口、发送消息或拨号。

## 时间与触发

- 生活服务等待下一个活动边界、手持物品阶段、状态提示到期、库存过期、午夜或真实命令。状态变化才推进日程、写库或执行相关随机抽选。
- 普通查询在内存中计算北京时间与活动进度。读取不重新抽菜、不重复扣库存、不增加持久状态的 revision。revision 表示持久状态更新，不能再把每次读取都视为一次更新。
- 保留每分钟一次的系统时钟检查；没有到期事件时不写库。时钟回退保持已服务进度，重启根据持久状态补算，长时间离线仍分批追上。
- 网页根据 `X-Halna-Next-Update` 响应头在事件节点同步，最迟五分钟校准一次；时钟与进度在本地滚动，不再每五秒请求 snapshot 和 context。隐藏页面暂停同步及动画，返回时同步一次。连接失败隔三十秒再试；没有事件响应头的旧 Python 预览服务仍按五秒同步，以保证兼容。
- 来电与短信由串口通知触发，拨号任务由目录通知触发。每五分钟扫描一次作为漏通知和未送达短信的恢复机制。目录通知不可用时拨号队列退回五秒检查。
- 电话接通后音频流需要持续收发，沿用现有流式识别、说话和打断路径。

随机采样器缓存 Ziggurat 表。日程和随机结果保存在原数据库，保留 CPython 整数种子的 MT19937 行为，避免迁移改变生活历史。

## 验证

`tests/parity.py` 对照原 Python 引擎与所有数据库表，含实际数据库的只读备份、库存、事件、幂等命令、随机样本与回退时间。`tests/event_cache.py` 检查事件缓存、时钟读取不写库、临时活动暂停接续与取消。`tests/http_contract.py` 使用临时端口与数据库验证真实接口、防跨来源写入和命令幂等。`tests/benchmark.py` 在同机临时数据库测量 Python／Rust 的读取延迟、进程内存和空闲更新次数。

```sh
cargo test --locked -j 2
python3 tests/parity.py --root /原Python生活程序目录 --binary target/release/halna-life
python3 tests/event_cache.py --root /原Python生活程序目录 --binary target/release/halna-life
python3 tests/http_contract.py --root /原Python生活程序目录 --binary target/release/halna-life
node tests/dashboard_clock.cjs ../web/index.html
```

电话测试使用虚拟串口和假工作进程，验证 Unicode、队列权限、文件通知、来电限制和任务参数；不会给真实号码打电话或发测试消息。

## Fedora 迁移与回退

`scripts/deploy_fedora.py` 默认仅预检查，`--apply` 才切换服务，需要 root 权限。它拒绝在通话或等待拨号时迁移；保存原网页、服务覆盖项和一致 SQLite 备份。生活二进制放在用户目录的版本文件夹；电话监听二进制放在 `/usr/local/bin`，恢复 Fedora 默认执行标签，用 systemd 覆盖项替换启动入口。人格、号码权限、音色、原语音工作进程和生活配置不做修改。

部署记录位于 `~/.local/share/halna-native-backups/时间/deployment.json`，还包含 `restore-map.json`。回退应在无通话时，按映射恢复网页和两个服务覆盖项，重新加载并启动服务；SQLite 格式兼容，不应直接用较早备份覆盖已经形成的新记录。旧 Python 文件保留。

该迁移降低外围常驻服务的负担；Hermes 网关、模型等待和云端语音延迟需要分别测量，不能仅通过替换监听服务推断它们的性能。
