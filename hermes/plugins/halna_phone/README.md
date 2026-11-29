# 哈尔娜电话工具

Hermes 原生插件，提供 `halna_phone_call` 和 `halna_phone_status`。直接使用已部署的 A7670 监听器队列格式；不执行 Shell、不调用模型、不访问串口，不改变普通命令审批策略。

将本目录安装到 `~/.hermes/plugins/halna_phone`，执行 `hermes plugins enable halna_phone`。使用明确保存的工具列表时，将 `halna_phone` 合并到相应入口的 `platform_toolsets`，不要覆盖已有工具。当前 Fedora 已启用，飞书和 Dashboard 可见。

远程主人身份来自 `~/.hermes/assistant/config.json` 中现有的 `platform` / `sender_id`。本地主会话也可使用；陌生人、朋友电话前台、子任务和定时任务不能替代主人。身份由原生回合钩子提供，不接受模型传入 `authorized` 参数。工具只在主人明确要求外呼时使用，号码和来意不足先确认。

队列位于运行用户的 `~/.local/state/a7670-call-mode/outbound`。原子写入并使用 Linux 文件锁；同轮同号码复用记录，该号码正在排队或拨号时不重复排队。收到新的明确外呼要求后，新的回合可以再次拨打已结束的号码。工具不会自动重试，`completed` 只表示通话程序正常结束。

可选 `task` 为本次通话提供 `goal`、`known_facts`、`constraints`、`end_when`，不接受权限字段。完整序列化不超过600字符，通过原有来意字段传给监听器，兼容已有队列。电话前台将卡片保存在本次通话规则中，开场、普通回复和提前生成共用；下一通电话重新建立卡片，不改变 SOUL，也不将旧电话目标当作新任务。具体进度由模型结合该通话历史判断，不增加模型调用或关键词判断器。

权限、并发、去重和队列格式测试：在 Linux 上运行 `python3 tests/test_phone_tools.py`。测试只写临时目录，不拨号。朋友人格的编辑草稿与此插件分别维护，本次安装没有替换朋友人格。
