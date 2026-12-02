# 万象画卷（Mohobot）

[![CI](https://github.com/w-sli/mohobot-plugin-omnidraw/actions/workflows/ci.yml/badge.svg)](https://github.com/w-sli/mohobot-plugin-omnidraw/actions/workflows/ci.yml)

这是为 [Mohobot](https://github.com/CarefreeSongs712/mohobot) 独立实现的生图适配插件，功能设计参考公开可见的 [AstrBot OmniDraw](https://github.com/diaomin66/astrbot_plugin_omnidraw) 使用行为；本仓库不复制其 Python 源码、页面构建产物或图片。上游在检查时没有声明 OmniDraw 本体许可证；本适配代码单独采用 MIT。来源与依赖说明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

> 版本 0.1.2：新增与上游一致的文字汇报（等待提示、可选成功耗时/模型）；0.1.1 修复合法 PNG 被误判为 SVG、空 `b64_json` 未回退 `url`、`result_hosts` 扩展白名单。与 AstrBot 版不是配置或 API 兼容包；请在测试实例验证你的 Provider 接口后再用于常驻服务。

## 能力

- `/画 <提示词>`：文生图；附带参考图片时尝试图生图。
- `/gif <动作描述>`：请求 Provider 原生返回 GIF；插件不把静态图片伪装成 GIF。
- `/自拍 <场景描述>`：结合当前人设提示词生成图片。
- `/视频 <提示词>`：调用显式配置的视频节点并等待任务完成。
- 人设查看/切换、链路与模型切换、预设查看/添加/删除、缓存清理与帮助命令。
- 可选 LLM 工具 `omnidraw_draw`；该开关在插件启动时注册，修改 `llm_tool_enabled` 后需重载插件生效。
- 支持 OpenAI Images、OpenAI Chat 图片输出、Gemini 原生协议、声明式自定义 JSON 端点和 OpenAI-style 视频任务。

适配不包含 AstrBot Pages。配置使用 Mohobot 包根 `_conf_schema.json` 标准表单。管理命令中的人设、链路与预设修改只作用于当前进程；配置面板不会自动写回这些运行时修改，插件重载后恢复保存的 schema 配置。

## 常用指令

| 指令 | 用途 |
|---|---|
| `/画 [提示词] [--参数 值]` | 文生图；带图时自动图生图 |
| `/gif [动作描述] [--frame_count 9]` | 生成原生 GIF |
| `/自拍 [动作/场景] [--参数 值]` | 使用当前人设生成自拍 |
| `/视频 [提示词] [--参数 值]` | 提交视频任务，完成后自动发送 |
| `/人设`、`/查看人设 [序号/ID/名称]` | 查看人设列表或详情 |
| `/切换人设 [序号/ID/名称]` | 管理员切换当前人设 |
| `/切换链路 [画图/自拍/gif/视频/副脑] [节点ID]` | 管理员切换链路首选节点 |
| `/切换模型 [画图/自拍/gif/视频] [序号或名称]` | 管理员查看或切换链路节点 |
| `/查看预设 [预设名]`、`/极速宏` | 查看预设列表或单个预设 |
| `/添加预设 <名称> <提示词>` | 管理员添加/更新预设；也支持 `名称:提示词` |
| `/删除预设 <名称>` | 管理员删除预设 |
| `/清理缓存` | 管理员清理插件媒体缓存 |
| `/万象帮助`、`/omnidraw` | 查看帮助 |

### 单次参数

提示词末尾可追加 `--key value` 或 `--key=value`，会作为本次生成的 Provider 参数：

```text
/画 赛博朋克猫咪 --size 1024x1536 --quality high
/gif 小猫挥手 --frame_count 9 --frame_duration_ms 200
/自拍 海边散步 --output_format gif
/视频 森林里跳舞 --seconds 8
```

支持 `size`、`quality`、`style`、`background`、`output_format`、`n`、`image_size`、`aspect_ratio`、`complexity`、`frame_count`、`frame_duration_ms`、`seconds`、`seed`、`temperature`、`top_p`、`top_k`、`max_output_tokens`。各 Provider 只转发自己支持的字段；不认识的 `--参数` 会原样留在提示词里。

## 安装

1. 在 Mohobot 插件市场或手工安装位置安装插件。
2. 确认宿主环境已安装 `aiohttp>=3.9,<4`（该依赖已包含在 Mohobot 基础依赖中；独立安装时可运行 `python -m pip install 'aiohttp>=3.9,<4'`）。外置插件不会由 Mohobot 自动安装依赖。
3. 重载插件并在管理面板配置 Provider。

插件通过 `metadata.yaml` 声明 `api_version: 1`。插件目录、配置与私有数据由宿主管理；私有媒体缓存写在注入的 `data/plugins_data/omnidraw/<cache_directory>/` 下，默认子目录为 `omnidraw_cache`，路径始终限制在插件数据目录内。

## 配置节点

`nodes` 是 JSON object 字符串列表。一个例子（需作为一整行 JSON 字符串粘贴到列表项）：

```json
{"name":"image","kind":"openai_image","url":"https://api.example.com/v1","api_key":"REPLACE_ME","model":"image-model","enabled":true,"timeout_seconds":120,"result_hosts":["cdn.example.com"]}
```

`kind` 可为 `openai_image`、`openai_chat`、`gemini_official`、`custom_endpoint` 或 `video`。节点的 `url` 必须为 HTTPS 公网主机，不支持 IP literal、内网地址、重定向或环境代理。生成结果默认只允许从 Provider 自身的精确主机名下载；结果图/视频域名不同（例如 CDN）时，在节点内配置 `result_hosts` 精确主机名列表，它只扩展允许列表、不会替换 Provider 主机。结果主机不在白名单时错误会给出主机名并提示该配置项；不要为不可信 Provider 扩大该白名单。

链路字段用逗号分隔 ID，例如：

```text
chain_text2img=image,backup
chain_selfie=image
chain_gif=image
chain_video=video
chain_optimizer=
```

参考图片只会从消息图片段读取。OneBot 回传的 `data:` URI（base64 图片，或宿主通过 `get_image` 归一化后的结果）直接解码使用，不经过网络；HTTP(S) 形式的 URL 则要求每个精确主机名出现在 `reference_hosts` 白名单中。插件拒绝 HTTP、IP literal、内网解析结果和重定向，也不会把 Provider API Key 发送到图片主机。

`personas` 同样是 JSON object 字符串列表，例如：

```json
{"id":"coconut","name":"椰子","base_prompt":"固定的人物外观描述","references":[]}
```

`presets` 使用 `{"name":"名称","prompt":"风格提示词"}`。参考图地址暂由消息中的 OneBot 图片段提供；人设 `references` 仅作为配置中的提示来源保留；当前版本不会主动读取本地路径，实际下载仍受 `reference_hosts` 白名单约束。

### Provider 行为

- `openai_image`：标准 Images generations/edits；可用 `size`、`quality`、`background`、`output_format` 等受限参数。
- `openai_chat`：OpenAI-compatible Chat Completions，解析服务商返回的图片数据 URL/base64/HTTPS URL。
- `gemini_official`：直接请求配置中的完整 `generateContent` HTTPS endpoint，使用 Gemini inlineData 响应。
- `custom_endpoint`：POST JSON `{action, mode, model, prompt, references, options}`；响应 `media` 对象必须包含 `kind` 和 base64 `data`/`mime_type` 或受限 HTTPS `url`。提示词优化使用 `{action:"optimize", model, prompt}` 并返回 `{prompt}`。
- `video`：OpenAI-style multipart 提交，响应包含 `id`；随后轮询同源 task URL 或显式 `poll_url` 模板（包含 `{id}`），完成响应给出媒体 URL 或 content URL。不同服务商 API 差异较大，需以测试 Provider 验证。

图片协议中 `b64_json` 为空字符串（同时给出 `url`）时按未提供处理，回退到 URL 下载。PNG 元数据/水印里内嵌的 `<svg` 文本不会被误判为 SVG；只有真正以 XML/SVG 文本开头的响应才会被拒绝。

Provider 不同实现可能仅支持其中一部分能力；失败时插件尝试链路里的下一个节点。响应体、图片、视频均有大小和签名限制，SVG 不接受。参考图支持 `data:` URI 与白名单内的 HTTPS URL；请求不会向这些地址发送 Provider API Key。

### 文字汇报

- 生成开始前先发送一条等待提示：`/画`、`/gif` 使用 `draw_pending_message`（默认「🎨 收到灵感，正在绘制...」），`/自拍` 使用 `selfie_pending_message`（默认带上人设名）。两条文案都支持 `{command}`、`{prompt}`、`{ref_count}`、`{persona_name}` 占位符；留空恢复默认。
- 成功后媒体与可选汇报在同一消息里发送：`show_generation_time` 附带生图/视频耗时，`show_request_model` 附带实际成功节点的模型名（默认都关闭）；视频完成时固定带上「🎬 视频生成完成」。
- 失败时返回可读失败原因；视频先回“已加入队列”，完成后补发媒体。

### 与上游 AstrBot 版的差异

本适配是独立实现，不包含 AstrBot Pages、人设参考图上传/排序、`/签到` 领额度、错误文案模板自定义和聊天内修改人设。等待文案可通过 `draw_pending_message`/`selfie_pending_message` 配置，成功后可选择显示耗时与模型。人设参考图可以通过 `personas[].references` 配置 HTTPS URL（受 `reference_hosts` 约束）。配额是进程内计数，不是持久化计费系统。

## 权限与额度

- `usable_users` 非空时，仅名单和 Mohobot 管理员可用。
- `blocked_users` 优先拒绝；`allowed_users` 和管理员不受每日上限约束。
- `daily_limit: 0` 表示不限次数，非零上限按插件进程内计数；重启后清零。此版本不是持久化计费系统。
- 管理命令默认仅允许宿主注入的管理员。

## 凭据与网络边界

- 插件配置由 Mohobot 标准配置系统存储。插件配置表单不提供主面板级的秘密掩码，**配置中填写的 API Key 可能在配置接口/面板中以明文形式显示**；仅安装给受信任用户，优先考虑单独的 Provider 限权 Key。
- 代码在 Mohobot 主进程权限下运行，不是沙箱。Provider 请求会访问配置的公网 HTTPS 服务；开启提示词优化也会将提示词发给其配置服务。请勿在提示词中包含隐私或机密。
- 插件未实现遥测或分析上报；图像/视频数据只发往所配置 Provider 和 OneBot 适配器。
- `aiohttp` 是运行依赖，许可证由上游维护；无凭据、日志、用户数据或上游页面资源随包分发。

## 开发与测试

在 Mohobot 主仓库根运行（把本仓库目录代入 `<plugin-dir>`）：

```bash
python -m pip install 'aiohttp>=3.9,<4' pytest
PYTHONPATH=<plugin-dir> python -m pytest -q <plugin-dir>/tests
python -m compileall -q <plugin-dir>
ruff check --select E9,F63,F7 <plugin-dir>
python scripts/check_plugin_package.py <plugin-dir> --strict
```

测试使用 stub，不调用真实模型或真实 Bot。请不要将真实 API Key 写入测试、截图、日志或仓库。
