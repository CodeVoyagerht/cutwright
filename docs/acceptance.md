# 验收记录

这台机器上的实测结果，不是「应该能跑」。所有命令都在仓库根目录执行，
`py` 指本机 Python 3.12，`cutwright` 指 `python -m cutwright.cli`
（等价于 `PYTHONPATH=src python -m cutwright`）。

## 0. 环境

| 项 | 值 |
| --- | --- |
| 系统 | Windows 11 |
| Python | 3.12.14（numpy 2.3.5、Pillow 12.3.0） |
| ffmpeg | 9.0.2-essentials_build-www.gyan.dev（`config.discover()` 自动找到） |
| 剪映专业版 | 11.7.0.14652（安装目录）/ 11.6.0.14552（可用的加密 DLL 在这里） |
| 剪映草稿库 | `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft` |
| 达芬奇 | 已安装但未开外部脚本（doctor 里如实标出来） |

`cutwright doctor` 的三行结论：

```
[OK] ffmpeg        D:\AutoClip Desktop\resources\ffmpeg\ffmpeg.exe  9.0.2
[OK] jianying      剪映 11.7.0.14652，草稿库 …\com.lveditor.draft
[OK] resolve       C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support
3/3 个后端可用
```

## 1. 结构校验（`validate`）

```
cutwright validate examples\demo\shotlist.json --check-files
0 个错误，0 个警告。 镜头 7 个，时长 0:13.80。
```

`--check-files` 会真的去 stat 每个素材，所以这一条同时证明了
`material_dir` / `asset_dir` 的相对解析是对的。

## 2. 排布（`plan`）

```
7 镜 / 0:13.80 / 1080x1920 @ 30.0fps
平均镜长 1.971s（1.6–2.4s），字幕 6 条、旁白 3 段、叠加 1 层
分幕 hook 2.0s / body 9.8s / end 2.0s
```

## 3. 真渲（`build`）

```
cutwright build examples\demo\shotlist.json -o examples\demo\out
```

产物 `examples\demo\out\demo-reel.mp4`，ffprobe：

```
codec h264 / 1080x1920 / 30 fps / 13.800 s / aac 48000 Hz 双声道 / 636,967 字节
```

中间件留在 `out\_build\`（`seg_000.mp4` … `render.log`），出问题时能直接看到
是哪一段、哪条滤镜炸的。

**空档怎么办**：分镜表两段各 2s、第二段从 5.0s 开始（中间空 3s）。`build --force` 出片
**7.000s**，`duration_match 差 +0.000s`；抽帧与音量实测

```
1.0s  YAVG=121.9  mean_volume -14.4 dB   ← 第一镜
3.5s  YAVG=16.0   mean_volume -91.0 dB   ← 空档：纯黑 + 静音
5.4s  YAVG=126.6  mean_volume -12.3 dB   ← 第二镜，声音准时接上
```

修前同一条命令出片 6.200s（空档被 concat 吃掉、后面整体左移 0.8s），
`qc` 的 `duration_match` 直接判失败——但如果没有这道检查，错位是看不出来的。

**从第 1 秒开始的配乐**：两个无声镜头（0–2s、5–7s）＋一段 `tl_start: 1.0`、1 秒长的配乐。
修前整条音轨 **-91 dB**（一个音都没有）：`afade` 排在 `adelay` 之后，淡出窗口落在音频
真正开始之前，把延迟后的整段配乐淡成了 0。把淡出挪到延迟之前后：

```
全片       mean_volume -24.2 dB / max -11.0 dB
0.6–1.0s   -90.3 dB   ← 配乐还没开始
1.1–1.6s   -15.6 dB   ← 配乐准时响
1.7–2.0s   -16.3 dB
2.4–2.9s   -91.0 dB   ← 配乐该结束了
5.5–6.0s   -91.0 dB
```

**旁白（`kind: "vo"`）**：一个无声镜头（3s）＋一段 1 秒的 `kind: "vo"` 音频。
修前成片**根本没有音轨**（`audio: False`，`qc` 的 `has_audio` 判失败），因为混音只收
`kind == "music"`；而 `audio_exists` 只看文件在不在盘上，照样报「1 条音频都在盘上」。
修后：

```
audio: True
0–1s     mean_volume -25.6 dB   ← 旁白响着
1.5–2.5s -91.0 dB               ← 旁白只有 1 秒，后面是静音
```

`kind: "sfx"` 走同一条路：按自己的 `gain_db` 叠加，不循环、不进 ducking 侧链
（被环境声压下去的该是配乐，不是台词本身）。

## 4. 成片体检（`qc`）——24 项全过

```
clips_present  starts_at_zero  no_gaps  no_overlaps  no_zero_length
speed_sane     texts_in_range  vo_hidden  overlays_valid  audio_exists
sources_exist  duration_positive  file_exists  file_nonempty  has_video
duration_match 实际 13.800s vs 期望 13.800s（差 +0.000s）
canvas_match   1080x1920
has_audio      loudness_match     true_peak
no_long_black  no_long_silence
全部通过。
```

## 5. 目视——单测抓不到的两件事

![三帧对照](images/demo-frames.png)

抽 `1.2s / 3.0s / 9.0s` 三帧拼成一张（左：标题卡；中：关键词换色；右：真 alpha 画框）。
这一步逼出两个只有看像素才会发现的 bug，都已修：

1. **画框是黑窟窿**：生成 PNG 走的是 ffmpeg lavfi，出来的图 alpha 全 255。
   改成用 `cutwright.demo.write_rgba_png()` 手写 RGBA PNG，中心 alpha 严格为 0。
2. **竖线印在画面上**：关键词分隔符只认半角 `|`，文案里写的是全角 `｜`，
   于是竖线原样印出来、关键词也不换色。现在 `|` 和 `｜` 等价，成对交替
   （`自动裁剪｜变速｜补增益` → 白 / 黄 / 白）。

## 6. 剪映草稿（`-b jianying`）

```
cutwright build examples\demo\shotlist.json -b jianying -o .tmp-jy --opt encrypt=true --opt install=false
构建成功（jianying）… encrypted: True
```

17 个文件，根级与 `Timelines\902B0C3F-DE89-4465-B8C7-1FEE818F21B0\` **双写**；
`draft_content.json` 42,636 字节且是 base64 密文（`b'CG7dKmL6B04vDlQZ…'`）。
加密走的是本机 `videoeditor.dll`（11.6.0.14552，先做 encrypt→decrypt 回环自检），
仓库不附带、也不分发这个 DLL。

两条如实写进报告的已知限制：

- 叠加层的淡入 / 滑动 / 悬浮动效还没有映射成剪映关键帧，草稿里按静态图片写；
- 没有模板时 `Timelines/<id>/template.tmp` 不写，缺它是否影响加载未验证。

**读回来（`cutwright import`）**：用同一份 `examples/story/shotlist.json` 写成加密草稿
（`videoeditor.dll` 真加密，36,304 字节），再让 `read_draft` 读回：

```
读回：.tmp-enc-draft：8 镜 / 8 条字幕 / 1 条音频 / 1080x1920 / 12.90s（加密草稿）
--plain-only → 草稿是加密的（draft_content.json），但这次明确不要加载 videoeditor.dll。
```

镜数、字幕数、音频数、画幅、总时长与写之前一致；`--plain-only` 遇密文按设计报错退出。

**读剪映自己手剪的草稿**（`D:\Jianying\JianyingPro Drafts\11月13日`，48,896 字节，
本机 `videoeditor.dll` 解开）：

```
cutwright import "D:\Jianying\JianyingPro Drafts\11月13日" -o real-11-13.json
读回：11月13日：2 镜 / 9 条字幕 / 1 条音频 / 1280x720 / 18.03s（加密草稿）
cutwright validate real-11-13.json --check-files
0 个错误，0 个警告。
cutwright build real-11-13.json -o out
构建成功（ffmpeg）：out\11月13日.mp4，1280x720 @ 30.000fps，18.033s
成片体检 8 项全部 OK（duration_match 差 +0.000s / has_audio / no_long_black / no_long_silence 等）
```

这一步逼出两个真问题，都已修：

1. **图片段被丢掉**：草稿第一条是 `type: "photo"` 的 PNG（0–3s），旧版 `import` 把它当
   「没画面」略过，读回来只有 1 镜、时间线凭空短 3 秒，`validate` 只报一条 `W018`。
   现在图片段按**静帧**（`"still": true`）保留，重建时铺成同样时长。
2. **朗读音频路径成了假路径**：剪映把朗读存在草稿目录下，路径写成
   `##_draftpath_placeholder_<uuid>_##\textReading\….wav`。旧版把它当相对当前目录，
   报出一串指向 `workspace\##_draftpath…` 的 `E051`。现在占位前缀会被还原成草稿目录下的
   真路径，同一条命令变成 `0 个错误，0 个警告`。

**画中画轨**：合成一份「主轨 0–4s + flag=2 轨 1–3s」的草稿，`import` 只读出主轨一段
（`videos: [(0.0, 4.0)]`），警告写「草稿里有 1 段画中画/副视频轨……不会读回来」，
`validate` 不再报 `W019`（修前两条轨的段都进来，1s 处与 4s 的主轨重叠）。

**说清丢了多少**：拿一份合成的三转场草稿（2 个转场 + 1 个特效 + 2 个关键帧）跑 `import`：

```
注意: 这些读进来了但不还原：转场 2 个、特效/滤镜 1 个、关键帧 2 个——重建后一律变成硬切/静态。
  不还原: 转场 2 个、特效/滤镜 1 个、关键帧 2 个
```

同一份草稿还逼出一个读长度的问题：片段没写 `source_timerange` 时按「素材全长」读，
2 秒的片段被当成 4 秒，成片凭空多 2 秒；现在优先用 `target_timerange`，命令行的
`4.00s` 与分镜表的 `0:04.00` 一致。

**字幕样式尽量像原来那样摆**：同一份 `11月13日` 草稿，第 2–9 条是黄字（`#ffde00`）、
`clip.transform.y = -0.73`（画面上方）、带描边、`subtitle_keywords` 有关键词。
读回来不再是「一律白字底部」：颜色 / 上下位置 / 描边有无 / 关键词高亮都认出来了，
归成一个 `import_N` 样式组。

![读回来的黄字在上](images/import-style.jpg)

字号与描边粗细仍是画布默认：剪映的 `font_size`（实测 `5.0`，1280×720）没有公开单位，
换算成 px 只能靠试，猜错比不猜更糟——这条也写进 `warnings`。

## 7. 达芬奇（`-b resolve`）

本机 `import DaVinciResolveScript` 失败（`fusionscript` DLL 找不到，外部脚本没开），
`doctor` 与 `build` 都如实报错并给出排查提示，不假装成功。resolve 后端有
26 个纯 mock 用例覆盖桥接逻辑，但没有在本机真实时间线上跑过——**这是未验收项**。

## 8. 单元测试

```
python -m unittest discover -s tests -t .
Ran 452 tests in 54.955s
OK (skipped=2)
```

两个 skip 是「本机有剪映 DLL」时才会跑的真实草稿回读用例。
全项目零第三方依赖，测试只依赖标准库（`render` / `beats` 两个 extra 是可选的）。

## 9. 长剧本压测（66 镜 / 2:37）

短例子（3 场 8 句）证明不了排片在长剧本上还站得住，所以另造一集：
`examples/stress_long/`，6 场 61 句、5 个演员、14 段素材（比镜头数少得多，逼着它复用）。

```
python examples/stress_long/make_episode.py
cutwright index examples/stress_long/materials -o materials.json   → 14 个镜头
cutwright story examples/stress_long/screenplay.json --index materials.json -o shotlist.json
  → 6 场 / 61 句 → 66 镜 / 2:37.67（S01 12 镜 S02 12 S03 10 S04 10 S05 11 S06 11）
  字幕 56 条  旁白 5 段  音频 1 条
  素材复用 14 段撑 66 镜（最多 7 次）
cutwright validate shotlist.json --check-files → 0 个错误，0 个警告
cutwright build shotlist.json -o out --opt jobs=4 → 157.7s，成片体检 8 项全 OK
cutwright qc shotlist.json --mp4 "out\长夜名单 第1集.mp4" → 24 项全过
```

响度：同一条片子做完响度归一化后积分 **-13.8 LUFS**（峰值 -11.9 dB）；
归一化之前只有 RMS -19.6 dB / 峰值 -15.3 dB——手机外放会明显小一截。
`--opt loudness=false` 可关掉（关掉后实测约 -17.3 LUFS）。

窗口去重实测：同一份 66 镜重排，`recent_window=3` 后任意连续 3 镜内重复 0 处，
最多复用 7 → 6 次（只保相邻时窗口内仍会重样）。

自检指标：66 镜 / 14 段 = 平均每段用 4.7 次，相邻同源 0 次，镜长 1.00–3.60s（均值 2.39），
时间线断点 0，字幕与旁白都落在画面内。

**压测逼出来的问题（已修）**：长台词被拆成 2 镜时，字幕原先锚在**最后一镜**上，
于是它压到下一句头上——屏幕上同时挂两行字，实测重叠 2.10s（3 处）。
现在字幕锚在这一句的第一镜、时长覆盖它占的**所有**镜。这条只有多镜长句才暴露，
8 句的短例子碰不到。

顺带补了「素材复用」报告：`story` 现在会说出「14 段撑 66 镜（最多 7 次）」，
6 次以上就提示补拍。素材数是硬上限，`镜头数 ÷ 素材数` 低于 4 才比较耐看。

## 10. 换台机器会怎样

- ffmpeg 自动发现找不到时，`doctor` 会说清楚缺什么，`build` 不会半途炸；
- 剪映那条线需要 Windows + 剪映 11.6 的 `videoeditor.dll`，别的平台会明确报不可用；
- 字体按候选列表探测，找不到就省略描边并在报告里记 warning，不会写出失效的绝对路径。

## 11. 能力档位与外部视觉（本机实测）

三条命令都在本机真跑过，配置写到临时目录（`CUTWRIGHT_AGENT_STATE` /
`CUTWRIGHT_MODELS` 指过去），没有碰用户主目录。

**① 什么都没声明**

```
$ cutwright capability
注意: 还没声明过模型能力（`cutwright capability --vision native|none --save`），也没有配视觉模型——按看不见处理。
视觉能力: blind —— 看不见（没有任何视觉能力）
  宿主模型  未声明（`cutwright capability --model <名> --vision native|none --save`）
  外部视觉  没配（`cutwright models add main --base-url ... --vision-model ...`）
  本地工具  ffmpeg ✓  ffprobe ✓  jianying ✓  resolve ✓
```

**② 声明自己看得见**

```
$ cutwright capability --model deepseek-v4 --vision native --save
视觉能力: vision-native —— 原生视觉（宿主模型自己看得见画面）
  宿主模型  deepseek-v4（2026-11-30T14:40:56 声明）
```

**③ 声明看不见 + 配了视觉模型 → 外部视觉**

```
$ cutwright capability --model small-llm --vision none --save
注意: 外部视觉: main / test-vl
视觉能力: vision-proxy —— 外部视觉（宿主看不见，靠 cutwright vision 转述）
  外部视觉  main / test-vl
```

**④ 宿主直接报（不写声明文件）**

```
$ CUTWRIGHT_MODEL=host-vl-model CUTWRIGHT_MODEL_VISION=native cutwright capability
注意: 视觉能力来自环境变量 CUTWRIGHT_MODEL_VISION=native
视觉能力: vision-native —— 原生视觉（宿主模型自己看得见画面）
  宿主模型  host-vl-model
```

`doctor` 第一屏也会打当前档位：`视觉能力  blind —— 看不见（没有任何视觉能力）`。

**⑤ 接口不通时的说法**（本机到 `api.example.com` 不通，正好验错误路径）

```
$ cutwright models test main
[FAIL] main：连不上 https://api.example.com/v1/chat/completions：
[Errno 11001] getaddrinfo failed。检查 base_url 是否要带 /v1、公司网络是否要代理。

$ cutwright vision docs/images/import-style.jpg
看不了：连不上 https://api.example.com/v1/chat/completions：…（同上）
```

这两种情况都退出 1，`--json` 里是 `{"ok": false, "error": …}`。

**⑥ 语言/剪辑档位**

```
$ cutwright capability --level strong
注意: 语言/剪辑档位来自命令行: strong
视觉能力: blind —— 看不见（没有任何视觉能力）
  语言/剪辑  strong —— 强（允许自查一轮再改，复杂剧本一次排完）
  …
    - 允许两趟：先渲一版、抽帧或跑 qc、再改一次重渲——但一次会话最多改一轮。
    - 复杂剧本可以一次排完：分场、拆句、按台词长短分镜，再统一检查节奏。
    - 改动要能说出依据（「第 3 镜 4.2s 太长，观众会等」），不许只说「优化了」。

$ cutwright capability --model gpt-5-mini --vision native
注意: 语言/剪辑档位是按模型名粗筛的（gpt-5-mini）——认得出就用，认不出按 standard 算；要精确就显式传 --level。
  语言/剪辑  strong —— 强（允许自查一轮再改，复杂剧本一次排完）
```

三档的差别只体现在 `advice` 与实际允许的动作范围上，不改任何数据格式——所以老分镜表
在 basic 档上照样能跑通，只是不该做「两趟修改」这种消耗。

**没验的部分**：真实厂商端点的成功回包（本机没有可用的多模态 key）。请求体形状与回包
解析由 `tests/test_vision.py` 的 19 个用例覆盖（mock 掉 `_post_json`），但「某家真实
服务返回什么」没有实测——这条如实记为未验收项。


## 12. 沙箱压测（坏掉的机器上会怎样）

`tools/sandbox_stress.py` 把「用户机器可能是坏的」逐条做成用例：独立进程、独立工作目录，
判据是**退出码 + 输出里有没有那句话**，不是「看起来没报错」。八条全过（本机 Windows）：

| 用例 | 造的场景 | 期望 / 实测 |
| --- | --- | --- |
| `missing-ffmpeg` | `CUTWRIGHT_FFMPEG` 指到一个不是可执行文件的 txt | 0.7s，报清「不是可执行文件」 |
| `readonly` | `icacls <dir> /deny <user>:(W)` | 0.3s，报「拒绝访问」 |
| `longpath` | 中文 + 空格 + 14 层长目录，路径超 260 字符 | 16.9s，正常出片 |
| `concurrent` | 两个进程同时 build 同一个 `-o` | 16.1s，`codes=[1,0]`，成片可播 13.80s |
| `no-pillow` | `PYTHONPATH` 前置一个抛 ImportError 的 `PIL.py` | 0.3s，报「装 Pillow」 |
| `bad-home` | `APPDATA`/`HOME` 指到 `Z:\definitely-not-here` | 0.4s，`capability` 照常给 JSON |
| `garbage` | canvas 0/-1、fps 0、`speed` 0 与 1e9、负 `tl_dur`、`kind: "musci"` | 0.2s，E001 等校验报出来 |
| `interrupt` | 构建 4 秒后 kill 进程，再重跑 | 20.2s，第二轮正常出片 |

`concurrent` 这条抓到一个真 bug：两个进程会同时写同一个 `<name>.mp4`，成品是
`Invalid NAL unit size`——文件名、时长都对，就是播不了。现在切片临时名带 pid 与序号，
输出目录用操作系统文件锁挡住后来者，拿不到锁明确报「输出目录正被另一个构建使用」。


## 13. 多时间线草稿（`Timelines/<uuid>/`）

11.6 起一份草稿可以有多条时间线。本机 `D:\Jianying\JianyingPro Drafts` 里 49 份草稿中
有 7 份是 2 条时间线（例如 `10月22日`：根级 19,836 B + `Timelines/6CC8CC8A…/` 9,792 B，
`timeline_layout.json` 记着 `activeTimeline` 与两条的名字）。

实测（用本工具写出的明文草稿复制成「只有子目录」与「两条 + 布局」两种形态）：

```
$ cutwright import <只有 Timelines/AAAAAAAA…/> -o only-sub.json
only-sub：7 镜 / 9 条字幕 / 1 条音频 / 1080x1920 / 13.80s
  时间线: 时间线 1
注意: 正文只在 Timelines/AAAAAAAA/ 下，没有根级那份——按这唯一的一条读。

$ cutwright import <两条 + activeTimeline=第二条> -o active.json
注意: 草稿里有 2 条时间线，没有根级正文；按 timeline_layout.json 的 activeTimeline 读了 时间线 2（当前）。要读别的：--timeline <名字或序号>

$ cutwright import <同目录> --timeline "时间线 1" -o by-name.json
  时间线: 时间线 1
```

读根级那份时也会提示「草稿里有 2 条时间线（时间线 1（当前）、时间线 2）……」。

