# 万象画卷（Mohobot）

[![CI](https://github.com/w-sli/mohobot-plugin-omnidraw/actions/workflows/ci.yml/badge.svg)](https://github.com/w-sli/mohobot-plugin-omnidraw/actions/workflows/ci.yml)

这是为 [Mohobot](https://github.com/CarefreeSongs712/mohobot) 独立实现的生图适配插件，功能设计参考公开可见的 [AstrBot OmniDraw](https://github.com/diaomin66/astrbot_plugin_omnidraw) 使用行为；本仓库不复制其 Python 源码、页面构建产物或图片。上游在检查时没有声明 OmniDraw 本体许可证；本适配代码单独采用 MIT。来源与依赖说明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

> 版本 0.1.4：对照上游 `828af2b` 修复 GIF 全入口校验、参考图 GIF 路由、Gemini 原生参数/最终图选择、Chat 图片响应及候选优先级、默认参数优先级、预设解析和自拍人设保留；每次仅支持 1 张成品。现有 `custom_endpoint` 协议保持不变。
>
> 已发布版本 0.1.3：修复视频 JSON 提交、`mode`、轮询路径/瞬时失败重试，并对齐 OpenAI 图片与 Chat 的中转协议；同步完善发布说明。0.1.2 新增与上游一致的文字汇报（等待提示、可选成功耗时/模型）；0.1.1 修复合法 PNG 被误判为 SVG、空 `b64_json` 未回退 `url`、`result_hosts` 扩展白名单。与 AstrBot 版不是配置或 API 兼容包；请在测试实例验证你的 Provider 接口后再用于常驻服务。

## 从 0.1.3 升级

- GIF 全入口共用严格参数校验；不支持的节点会被跳过，请确认 GIF 链路包含服务商已开通能力的 Images 模型或自定义端点。参考图 GIF 始终走 edits multipart。
- 每次只支持 1 张成品，`n>1` 会明确拒绝；参考图最多 8 张。超长的人设与动作组合会拒绝，不再截断人设。
- Chat 优先采用明确的图片字段，文字里的图片链接仅作后备，避免把说明中的参考图当成生成结果。

## 从 0.1.2 升级

- 视频默认改用 JSON。旧服务只接受 multipart 时，在视频节点对象顶层设置 `"video_protocol":"multipart"`。
- Chat 不再默认发送 `modalities`。需要此字段的节点在对象顶层设置 `"modalities":["image","text"]`。
- 配置了完整 `/images/generations` URL 的节点，静态改图仍请求这一路径，最多传前 3 张。要保留静态 edits multipart 行为，把 URL 改为版本根（例如 `https://api.example.com/v1`）或显式 `/images/edits` 地址；0.1.4 起参考图 GIF 始终切到 edits multipart。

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

支持 `size`、`quality`、`style`、`background`、`output_format`、`image_size`、`aspect_ratio`、`complexity`、`frame_count`、`frame_duration_ms`、`seconds`、`seed`、`temperature`、`top_p`、`top_k`、`max_output_tokens`、`max_tokens`、`max_completion_tokens`。各 Provider 只转发自己支持的字段；不认识的 `--参数` 会原样留在提示词里。每次返回 1 张成品，`--n` 仅接受 `1`；大于 1 时在生成前拒绝，不再向 Provider 请求多张后只交付第一张。

`/gif`、`/画 --output_format gif` 和 `/自拍 --output_format gif` 共用动图规则：默认 9 帧、每帧 200ms、`size:auto`，不继承节点的静态默认参数，也不调用静态提示词优化器。帧数必须为 2–16 的整数，帧间隔必须为 20–2000ms 的整数；`size` 只接受 `auto` 或宽高均为正整数且是 16 倍数的 `宽x高`，`complexity` 只接受 `low`、`medium`、`high`。GIF 不支持 `aspect_ratio`、流式/局部图片、mask 或压缩参数；非法值在生成前明确拒绝，不再静默夹值。标准 Images 节点仅接受已确认支持 GIF 的 `gpt-image-2.6-sunburst` / `gpt-image-2.6-flare`（含日期后缀）模型；Chat、Gemini、旧图片模型会被跳过。服务商仍须开通对应能力。声明式自定义端点可返回原生 GIF，但所有 GIF 请求都会校验真实返回格式；静态图不会作为成功结果发送。

## 安装

1. 索引收录后可从 Mohobot 插件市场安装；也可从 [Releases](https://github.com/w-sli/mohobot-plugin-omnidraw/releases) 下载版本 ZIP，将包根文件解压到宿主的 `data/plugins/omnidraw/`。
2. 如宿主环境未安装 `aiohttp>=3.9,<4`，在宿主的 Python 环境执行 `python -m pip install 'aiohttp>=3.9,<4'`。Mohobot 不会替外置插件自动安装依赖。
3. 在管理面板「插件管理 → 已安装」启用插件，配置节点和链路；手工安装后先重载插件列表。

插件通过 `metadata.yaml` 声明 `api_version: 1`。插件目录、配置与私有数据由宿主管理；私有媒体缓存写在注入的 `data/plugins_data/omnidraw/<cache_directory>/` 下，默认子目录为 `omnidraw_cache`，路径始终限制在插件数据目录内。

## 配置节点

`nodes` 是 JSON object 字符串列表。一个例子（需作为一整行 JSON 字符串粘贴到列表项）：

```json
{"name":"image","kind":"openai_image","url":"https://api.example.com/v1","api_key":"REPLACE_ME","model":"image-model","enabled":true,"timeout_seconds":120,"result_hosts":["cdn.example.com"]}
```

节点字段包括 `name`/`id`、`kind`（默认 `openai_image`）、`url`、`key`/`api_key`（服务需要鉴权时填写）、`model`、`enabled`（填写 URL 和模型时默认启用）、`timeout_seconds`（默认 120）、`result_hosts`（默认空列表）。扩展字段直接写在节点对象里，不套 `extra`。`options` 是节点默认参数对象，单次命令参数优先，各协议只使用其支持的字段；用户本次只指定 `aspect_ratio` 时会移除节点默认 `size`，本次同时指定非 `auto` 的 `size` 时仍按显式尺寸处理。

视频节点示例（默认 JSON 协议）：

```json
{"name":"video","kind":"video","url":"https://video.example/v1/videos","api_key":"REPLACE_ME","model":"video-model","video_protocol":"json"}
```

把 `chain_video` 设为 `video`，在**插件全局表单**将 `poll_interval` 设为正数（例如 `2`），否则 `/视频` 不会提交任务。`url` 必须填写完整提交地址。只接受 multipart 的旧服务可设置 `"video_protocol":"multipart"`。可选的 `poll_url` 必须是 Provider 同源 HTTPS URL 且含 `{id}`，例如 `https://video.example/v1/videos/{id}`。不填写时从提交地址推导任务 URL；未返回结果地址时，默认从提交地址推导出的任务路径加 `/content` 下载。

全局默认值：`poll_interval: 0`（禁用视频提交）、`polling_timeout_seconds: 180`、`polling_max_attempts: 90`、`max_reference_images: 8`、`max_prompt_chars: 4000`、`daily_limit: 0`（不限次数）、`cache_max_mb: 512`、`cache_ttl_hours: 24`、`cache_directory: omnidraw_cache`。`optimizer_enabled`、`llm_tool_enabled`、`show_generation_time` 和 `show_request_model` 默认均为 `false`。开启优化时在 `chain_optimizer` 填写逗号分隔的优化节点链，按顺序尝试；`/切换链路 副脑 <节点ID>` 会改变实际使用顺序。视频连续三次轮询请求失败即停止，不会向备用节点重复提交已接受的任务；轮询次数与等待时间也分别受配置限制，且有效轮询等待上限还受节点 `timeout_seconds` 约束。

`kind` 可为 `openai_image`、`openai_chat`、`gemini_official`、`custom_endpoint` 或 `video`。节点的 `url` 必须为 HTTPS 公网主机，不支持 IP literal、内网地址、重定向或环境代理。生成结果默认只允许从 Provider 自身的精确主机名下载；结果图/视频域名不同（例如 CDN）时，在节点内配置 `result_hosts` 精确主机名列表，它只扩展允许列表、不会替换 Provider 主机。普通结果 URL 的主机不在白名单时，请核对 Provider 的结果域名和 `result_hosts`；图片请求失败的日志会给出主机名，已提交的视频则优先提示按任务 ID 核查。不要为不可信 Provider 扩大该白名单。

链路字段用逗号分隔 ID，例如：

```text
chain_text2img=image,backup
chain_selfie=image
chain_gif=image
chain_video=video
chain_optimizer=
```

参考图来自当前消息的图片段，自拍先放入当前人设的 `references`，再合并消息图片并去重，最多 8 张（可调低）；固定人设和负面描述不交给优化器改写，仅优化本次动作后再拼接。合并人设后超出 `max_prompt_chars` 会明确拒绝，不截断人设或动作。`data:` URI 直接解码，不经过网络；HTTPS URL 的精确主机名须在 `reference_hosts` 白名单内。插件拒绝 HTTP、IP 字面量、内网解析结果和重定向，不向参考图主机发送 Provider API Key，也不读取本地图片路径。

`personas` 同样是 JSON object 字符串列表，例如：

```json
{"id":"coconut","name":"椰子","base_prompt":"固定的人物外观描述","references":[]}
```

`presets` 使用 `{"name":"名称","prompt":"风格提示词"}`。生成请求以 `@预设名` 开头即可使用预设。

### Provider 行为

- `openai_image`：标准 Images generations/edits；无参考图时发送 JSON，带参考图时默认使用 edits multipart。若节点 URL 明确以 `/images/generations` 结尾，静态改图保留该端点并用 JSON 的 `image`/`image2` data URI 传图，最多发送 3 张；参考图 GIF 始终切换到 edits multipart。可用 `size`、`quality`、`background`、`output_format` 等受限参数；`aspect_ratio` 会转换为 OpenAI Images 接受的 `size`，显式的非 `auto` `size` 优先，`size:auto` 会允许比例转换。
- `openai_chat`：OpenAI-compatible Chat Completions，参考图放在用户文本之前；优先解析明确的图片字段；没有结构化图片时，再从文本解析纯图片 URL、Markdown 图片、文本段内图片链接或 data URI，避免说明中的参考图链接覆盖生成结果。转发受支持的图像中转参数（如 `size`、`aspect_ratio`、`image_size`、`quality`）；`max_output_tokens` 转为 `max_tokens`，显式 `max_tokens` / `max_completion_tokens` 优先。需要图像输出声明的中转可在节点中设置 `"modalities":["image","text"]`；默认不发送。
- `gemini_official`：使用 Gemini 原生协议；完整 `:generateContent` 地址保持原样，显式版本路径/代理前缀后追加 `/models/{model}:generateContent`，裸 HTTPS 主机后使用 `/v1beta/models/{model}:generateContent`；路径中已固定的模型优先。必须配置明确的公网 HTTPS URL，不自动回退到外部服务。`top_p` / `top_k` 正确映射到 `topP` / `topK`，支持 `seed`、`maxOutputTokens` 和图片比例/尺寸配置；`size` 转为最接近的原生比例，显式 `aspect_ratio` 优先。响应选择首个有效候选中的最后一张非思考图片，不发送思考草图。
- `custom_endpoint`：保留本插件已发布协议，POST JSON `{action, mode, model, prompt, references, options}`；响应 `media` 对象必须包含 `kind` 和 base64 `data`/`mime_type` 或受限 HTTPS `url`。提示词优化使用 `{action:"optimize", model, prompt}` 并返回 `{prompt}`。这个类型的协议与 AstrBot 版的同名类型不同，不能直接复制其节点配置。
- `video`：默认提交 JSON `{model,prompt,mode}`；无参考图时 `mode` 为 `text`，有参考图时为 `reference`，并附带 `images` data URI 数组。提交和轮询支持常见的嵌套任务 ID、状态和结果字段。普通媒体 URL 下载不附带 Provider 凭据；带鉴权的 content URL 必须与提交地址同源。

Images / Chat 返回的相对图片路径先解析到配置的 Provider，再执行原有 HTTPS、精确主机白名单和媒体签名校验；不会向结果地址发送 API Key。绝对 URL 仍须符合 `result_hosts` 规则，HTTP、URL 凭据、内网地址及重定向仍被拒绝。

图片协议中 `b64_json` 为空字符串（同时给出 `url`）时按未提供处理，回退到 URL 下载。PNG 元数据/水印里内嵌的 `<svg` 文本不会被误判为 SVG；只有真正以 XML/SVG 文本开头的响应才会被拒绝。

Provider 不同实现可能仅支持其中一部分能力；图片/Chat 请求失败时插件尝试链路里的下一个节点。视频在提交前遇到配置错误、或收到明确的 4xx 拒绝时可以回退；408、409、5xx、网络异常或无法确认提交状态时不会回退。已接受的任务如果轮询或下载失败，也不会向备用节点重复提交；有任务 ID 时请凭此到 Provider 任务列表核查。响应体、图片、视频均有大小和签名限制，SVG 不接受。参考图支持 `data:` URI 与白名单内的 HTTPS URL；请求不会向这些地址发送 Provider API Key。视频协议和端点形状属于服务商约定，发布前应使用脱敏的测试节点验证提交、轮询和结果下载三个请求。

### 文字汇报

- 生成开始前先发送一条等待提示：`/画`、`/gif` 使用 `draw_pending_message`（默认「🎨 收到灵感，正在绘制...」），`/自拍` 使用 `selfie_pending_message`（默认带上人设名）。两条文案都支持 `{command}`、`{prompt}`、`{ref_count}`、`{persona_name}` 占位符；留空恢复默认。
- 成功后媒体与可选汇报在同一消息里发送：`show_generation_time` 附带生图/视频耗时，`show_request_model` 附带实际成功节点的模型名（默认都关闭）；视频完成时固定带上「🎬 视频生成完成」。
- 视频先回“已加入队列”，处理完成后再发媒体；提交或后续处理确定有问题时另发失败说明。
- 宿主返回 `sent` 才算确认送达；`failed` / `blocked` 是明确失败。宿主返回 `unknown`（或旧宿主没有状态 API）时不会自动重发媒体。图片命令会提示先查看会话；后台视频不会额外发送可能误导的失败通知。

### 与上游 AstrBot 版的差异

本适配是独立实现，不包含 AstrBot Pages、人设参考图上传/排序、`/签到` 领额度、错误文案模板自定义和聊天内修改人设。等待文案可通过 `draw_pending_message`/`selfie_pending_message` 配置，成功后可选择显示耗时与模型。人设参考图可以通过 `personas[].references` 配置 HTTPS URL（受 `reference_hosts` 约束）。配额是进程内计数，不是持久化计费系统。

预设使用 `/画 @预设名`，未实现上游的直接 `/预设名` 宏；`/切换模型` 目前选择链路首选节点，不修改同一节点的模型列表。参考图读取当前消息的顶层图片段，不读取引用消息或 @ 用户头像；LLM 工具当前可使用自拍人设图，但宿主没有提供当前消息图片上下文，因此不支持自然语言工具调用时自动拿到本次图片。工具可用 `mode:selfie` 并在 `prompt` 里加 `--output_format gif` 请求动态自拍。这些流程扩展、完整批量生成和上游式自定义端点协议需另行设计。

## 权限与额度

- `usable_users` 非空时，仅名单和 Mohobot 管理员可用。
- `blocked_users` 优先拒绝；`allowed_users` 和管理员不受每日上限约束。
- `daily_limit: 0` 表示不限次数，非零上限按插件进程内计数；重启后清零。已接受或提交状态不明的视频任务、投递未确认的媒体均保留本次额度；所有视频节点都明确拒绝提交时退回额度。该计数不是持久化计费系统。
- 管理命令默认仅允许宿主注入的管理员。

## 凭据与网络边界

- 插件配置由 Mohobot 标准配置系统存储。插件配置表单不提供主面板级的秘密掩码，**配置中填写的 API Key 可能在配置接口/面板中以明文形式显示**；仅安装给受信任用户，优先考虑单独的 Provider 限权 Key。
- 代码在 Mohobot 主进程权限下运行，不是沙箱。Provider 请求会访问配置的公网 HTTPS 服务；开启提示词优化也会将提示词发给其配置服务。请勿在提示词中包含隐私或机密。
- 插件未实现遥测或分析上报；图像/视频数据只发往所配置 Provider 和 OneBot 适配器。
- `aiohttp` 是运行依赖，许可证由上游维护；无凭据、日志、用户数据或上游页面资源随包分发。

## 开发与测试

在 Mohobot 主仓库根运行（把本仓库目录代入 `<plugin-dir>`）：

```bash
python -m pip install 'aiohttp>=3.9,<4' pytest ruff pyyaml packaging
PYTHONPATH=<plugin-dir> python -m pytest -q <plugin-dir>/tests
python -m compileall -q <plugin-dir>
ruff check --select E9,F63,F7 <plugin-dir>
python scripts/check_plugin_package.py <plugin-dir> --strict
```

测试使用 stub，不调用真实模型或真实 Bot。请不要将真实 API Key 写入测试、截图、日志或仓库。
