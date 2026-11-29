# Halna 聊天与联网搜索

| 用途 | Provider | 模型 | Reasoning |
| --- | --- | --- | --- |
| 日常聊天、资料分析与引用 | openai-codex | gpt-6.2-sol | high |
| 独立联网搜索 | openai-codex | gpt-6.2-sol | low |

日常聊天与资料分析由 Hermes 的默认路由处理，`/model daily` 与 `/model work`
也使用该模型。两者使用同一模型时，插件跳过工作量分类和转发，继续独立注册
`web.search_backend: halna-openai-search`。

搜索请求只接收查询文字。只有出现在原生搜索来源或引用标注中的链接会被返回。
没有完成搜索或没有可核对链接时返回失败。网页正文提取沿用 Hermes 的提取后端。
