# 能力档位与自带模型

这份文档回答两个问题：**我这个 agent 现在能不能看图**、**看不见的时候怎么把眼睛接上**。

## 一、三档是怎么判的

档位不是配置项，是每次现算的结论。输入只有两个：

1. **宿主声明**：这个模型收不收图片（`cutwright capability --vision native|none --save`）。
2. **外部视觉**：用户有没有配一个「有 `vision_model` 且有 key」的提供方。

| 宿主能收图 | 外部视觉可用 | 档位 |
| --- | --- | --- |
| 是 | 有或没有 | `vision-native` |
| 否 | 有 | `vision-proxy` |
| 否 | 没有 | `blind` |
| **没声明** | 没有 | `blind`，并附一句「还没声明过」 |

顺序是有意的：**宿主自己能看图时，外部视觉只是备份**，不该把 agent 降级成"只能看转述"。

```bash
cutwright capability --json | jq '{tier, model, vision_provider}'
```

`--json` 的形状：

```json
{
  "tier": "vision-proxy",
  "label": "外部视觉（宿主看不见，靠 cutwright vision 转述）",
  "model": "small-llm",
  "native_vision": false,
  "language": "standard",
  "edit": "standard",
  "level_label": "标准（可以按素材调整，改动要说清依据）",
  "declared_at": "2026-11-30T14:41:06",
  "vision_provider": "main",
  "vision_model": "gpt-4o-mini",
  "local": {"ffmpeg": true, "ffprobe": true, "jianying": true, "resolve": true},
  "notes": [],
  "advice": ["…"]
}
```

`advice` 是给人（或 agent）看的下一步，不用自己再拼。

### 语言与剪辑也有三档（`basic` / `standard` / `strong`）

视觉能力有硬信号（收不收得进图片），语言与剪辑能力没有——**测不出来**，只能声明。
所以这里的原则是：**认不出就是 `standard`**。猜强了会让 agent 承诺做不到的事，
猜弱了只是多做几步确定性检查，后者便宜得多。

| 档位 | 允许做的事 | 禁止 |
| --- | --- | --- |
| `basic` | 用默认参数跑 validate → plan → build → qc，报数字 | 改剪点/构图/字幕断句；一次干多件事 |
| `standard`（默认） | 按素材调剪点、`cx`、`zoom`、字幕断句；`fit_duration` 拟合时长 | 不说依据就改；「应该没问题」当结论 |
| `strong` | 两趟活：渲一版 → 抽帧/qc → 改一次重渲（一次会话最多一轮） | 无限迭代；改完不贴 qc 数字 |

优先级：**命令行 > 声明文件 > 环境变量 > 模型名粗筛 > `standard`**。

```bash
cutwright capability --level strong                 # 这次会话按 strong 干
cutwright capability --model gpt-5-mini --vision native --level strong --save   # 记下来
CUTWRIGHT_MODEL_LEVEL=basic cutwright capability    # 宿主脚本直接传
```

模型名粗筛用的是一张短表（`gpt-5` / `claude-4` / `deepseek-v4` / `gemini-3` …），
命中就记一条 note 说明「这是猜的」；没命中按 `standard`。**想精确就显式传 `--level`。**

## 二、声明存在哪

`%APPDATA%\cutwright\agent.json`（非 Windows 是 `~/.config/cutwright/agent.json`）。
测试或多套环境可以用 `CUTWRIGHT_AGENT_STATE` 指到别处。

```json
{
  "model": "small-llm",
  "native_vision": false,
  "declared_at": "2026-11-30T14:41:06",
  "note": "客户现场那台机器"
}
```

文件坏了（半截 JSON、权限不对）不会让 `doctor` 崩：当作「没声明」并在 `notes` 里说明。
**别把 `native_vision` 猜成 true**——猜错的代价是它开始编造画面细节，比承认看不见糟得多。

### 宿主能直接报，就别让人写文件

装 agent 的脚本、或知道模型名的宿主，用两个环境变量把事实传进来即可：

| 变量 | 值 | 作用 |
| --- | --- | --- |
| `CUTWRIGHT_MODEL` | 模型名 | 填 `model`（声明文件里的同名值优先） |
| `CUTWRIGHT_MODEL_VISION` | `native`/`1`/`true`/`yes`/`on` 或 `none`/`0`/`false`/`no`/`off` | 直接给出「收不收图」 |

优先级：**命令行参数 > 声明文件 > 环境变量**。环境变量生效时 `notes` 里会写明来源，
`capability --json` 里能查到，不会出现「不知道为什么是这一档」。

`doctor` 也会打这一行：

```
cutwright 0.1.0  ·  Python 3.12.14  ·  win32
视觉能力  vision-proxy —— 外部视觉（宿主看不见，靠 cutwright vision 转述）（main / gpt-4o-mini）
```

## 三、接入自己的模型

最常见的组合：**语言模型一般（写文案、排结构够用），但手上有个很强的多模态模型**。
这种情况不该整体换 agent，只把"眼睛"接上：

```bash
# ① 加一个提供方（OpenAI 兼容 /chat/completions；国内中转、vLLM、自建网关都走这个）
cutwright models add main \
  --base-url https://api.openai.com/v1 \
  --api-key-env OPENAI_API_KEY \
  --vision-model gpt-4o-mini \
  --activate

# ② 自检：发一张 1×1 的图，问它回 OK
cutwright models test main

# ③ 用：把几帧丢给它，拿回文字
cutwright vision out/f_3.png out/f_9.png --prompt "字幕压住人脸了吗？画面偏暗吗？"
```

`models add` 是**更新语义**：不给的字段保留原值，所以改一个模型名不用重填全部。

```bash
cutwright models list          # * = active，含 key 来源与缺什么
cutwright models use backup    # 切换默认
cutwright models remove old    # 删掉
```

### 密钥放哪

优先级：**`api_key_env` 指向的环境变量 > 配置文件里的 `api_key`**。

```bash
cutwright models add main --api-key-env OPENAI_API_KEY   # 推荐
cutwright models add main --api-key sk-xxxx              # 会写进文件并 chmod 600
```

配置文件在用户自己的目录（`%APPDATA%\cutwright\models.json` / `~/.config/cutwright/models.json`），
不进仓库、不进分镜表。`list` / `--json` / 日志里一律只出现 `****后四位` 和 `key_source`
——**整把 key 不落任何输出**。

## 四、`vision` 的边界

- 一次最多 **8 张图**；单张超过 **8 MB** 直接报错并给缩图命令（`ffmpeg -vf scale=...`），
  不会静悄悄超时。
- 长边超过 **1024** 时若有 Pillow 会自动缩（`pip install pillow`，或 `.[render]` extra）；
  没装就原样发。
- 请求走 OpenAI 兼容的 `/chat/completions`，`temperature=0.2`、`max_tokens=800`。
- 失败一律抛人能读的消息：

| HTTP | 它说什么 |
| --- | --- |
| 401 | key 不对或没生效；用 `models list` 看 `key_source`，环境变量要重开终端 |
| 403 | 这个 key 没有该模型的权限 |
| 404 | `base_url` 写错（常见是少了 `/v1`），或模型名不存在 |
| 429 | 限速/欠费，稍后重试或换提供方 |

## 五、两档的自检清单

**`vision-native`**：抽三帧看，说出画面里有什么；说不出来就是这一档配错了。

```bash
ffmpeg -ss 3 -i out.mp4 -frames:v 1 f.png    # 然后直接看图
```

**`vision-proxy`**：先 `models test` 通过，再 `vision` 一张真实截图，确认回来的文字
确实描述了那张图（不是套话）。

**`blind`**：把要目视的结论交出去——给出时间点，请用户自己看：

```bash
cutwright qc shotlist.json --mp4 out/demo.mp4     # 黑场/静音/响度/帧数都是确定性的
```

## 六、常见问题

| 现象 | 原因 | 怎么办 |
| --- | --- | --- |
| `capability` 一直说 blind | 没声明 + 没配视觉模型 | 先 `--save` 声明一次，或 `models add ... --vision-model` |
| `models test` 说缺 key | 环境变量没设/没重开终端 | 设好后重开终端，或临时用 `--api-key` |
| `vision` 说没配 `vision_model` | 提供方只填了 `base_url` | `models add main --vision-model <名>`（其余字段保留） |
| 多提供方时 `vision` 报错 | 没设 active | `models use <名字>` 或加 `--provider` |
| 返回"空内容" | 被安全策略拦了 / 中转丢字段 | 换 prompt 或换提供方；`--json` 里能看到原始形状 |
