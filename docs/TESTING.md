# UtaSyncNext 验证指南

测试都在 `UtaSyncNext` 根目录执行。默认不联网、不下载大模型、不调用真实翻译 API、不跑长视频和 Demucs 长任务。

## 测试矩阵

| profile | 命令 | 覆盖 | 外部副作用 |
| --- | --- | --- | --- |
| `health` | `.\.venv\Scripts\python.exe tools\verify_next_stack.py --profile health` | 编译、缓存隔离、离线模型策略、协议/缓存/回归契约，以及大量本地 smoke、字体/样式预览和 Tk 小窗口 | 可能创建 `test_logs` 和临时输出；跳过翻译器假 API smoke，不执行 UI import 检查 |
| `quick` | `.\.venv\Scripts\python.exe tools\verify_next_stack.py --profile quick` | `health` 加双语/纯中文假 API translator smoke、UI imports | 本地 smoke；需要轻量依赖 |
| `network` | `... --profile network --model small --source official --proxy 10808` | HuggingFace 源清单预检、文件数和大小 | 联网，不下载完整模型 |
| `model` | `... --profile model --model small` | 本地 snapshot 完整性和 Faster-Whisper 加载 | 加载本地模型，消耗 CPU/GPU |
| `pipeline` | `... --profile pipeline --model small --media "..." --ass --timeout 600` | 真实 worker、音频、ASR、SRT、可选 ASS、缓存 | 使用真实媒体和本地模型；启用 `--demucs` 会消耗更多资源 |
| `full` | `... --profile full --model small --media "..." --ass` | network + model + pipeline | 联网、模型加载、真实媒体 |
| `download` | `... --profile download --model large-v2 --confirm-download` | 真实 HuggingFace 下载和完整性校验 | 会下载数 GB；必须明确加 `--confirm-download` |

`health` 名称表示不执行真实翻译/大模型管线，并不表示完全不触碰 Tk 或 FFmpeg：当前 runner 会运行 `smoke_font_preview_window.py`、`smoke_style_workbench_preview.py`、图标、回归和其它本地 smoke。需要只验证语法时使用：

```powershell
.\.venv\Scripts\python.exe -m compileall app.py controllers core engine ui utils tools
```

## CI（GitHub Actions）

`.github/workflows/verify.yml` 在 `windows-latest` 上跑和本地同一套检查：

```powershell
python tools/verify_next_stack.py --profile health --skip network-proxy,preset-catalog --json-report test_logs/health.json
```

只排除两项，因为它们的失败取决于本机环境而不是代码：

- `network-proxy` 需要本机已安装 Next 引擎（`.engine`）才能走到代理预检提示；
- `preset-catalog` 用 `fonts/` 目录里的字体渲染，而该目录不进 Git。

`--skip` 只影响这一次运行；本地完整执行 `--profile health` 时它们照常跑。CI 里也不调用
`tools/v3_guard.py`：克隆出来的检出旁边没有 V3 参考目录，guard 会打印跳过说明并以 0 退出。

## 改动后的推荐顺序

```powershell
.\.venv\Scripts\python.exe tools\v3_guard.py begin
.\.venv\Scripts\python.exe tools\verify_next_stack.py --profile health --json-report test_logs\health.json
.\.venv\Scripts\python.exe tools\check_no_secrets.py
.\.venv\Scripts\python.exe tools\v3_guard.py verify
```

修改 worker、缓存或 UI 状态时，再追加对应专题 smoke，例如：

```powershell
.\.venv\Scripts\python.exe tools\smoke_task_state.py
.\.venv\Scripts\python.exe tools\smoke_pipeline_worker.py
.\.venv\Scripts\python.exe tools\smoke_task_recovery.py
.\.venv\Scripts\python.exe tools\smoke_preset_store.py
.\.venv\Scripts\python.exe tools\smoke_instance_activation.py
.\.venv\Scripts\python.exe tools\smoke_translation_guardrails.py
```

真实 API 翻译是显式选择：只在本地 `user_settings.json` 已配置、确认额度并确认输入内容可以发送给所配置服务后运行 `tools\smoke_real_translation.py` 或 `smoke_full_pipeline.py --use-settings-api`。测试素材与软件里上次保存的歌词无关时，加 `--ignore-cached-lyrics`，避免把不相关的缓存歌词带入请求。长视频、large-v2/large-v3 下载、Demucs 长任务、删除缓存测试和打包体积测试都应单独安排。

## 回归证据

`test_workspace` 采用三层证据：`guardrail`（已定位问题）、`anchor`（日常短片）、`milestone`（长 Live/电台）。自动稿只能验证结构、时间轴、异常文本和性能；只有 `human_approved` 才能作为翻译/听感质量基准。运行：

```powershell
.\.venv\Scripts\python.exe tools\regression_workspace.py report
```

字幕校对器可同时加载媒体、原文和译文 SRT：

```powershell
.\.venv\Scripts\python.exe tools\subtitle_reviewer.py --media "E:\path\sample.mp3" --source-srt "E:\path\source.srt" --translated-srt "E:\path\translated.srt"
```

字幕二次校验的本地 smoke 覆盖 SRT/ASS/TSV 角色识别、ASR 连续证据聚合、缓存与 API trace、风险排序、过期校对表拒绝、安全修订副本、字符级差异、CLI `scan/apply`、`--open-report` 和 UI 报告目录：

```powershell
.\.venv\Scripts\python.exe tools\smoke_subtitle_revalidation.py
```

该 smoke 已注册到 `verify_next_stack --profile health` 的 `subtitle-revalidation` 项。手工验收 CLI 时可直接运行：

```powershell
.\.venv\Scripts\python.exe tools\subtitle_revalidate.py scan --input "output\任务名\subtitles\任务名_极致打轴_双语字幕.srt" --source "output\任务名\subtitles\任务名_极致打轴.srt" --open-report
.\.venv\Scripts\python.exe tools\subtitle_revalidate.py apply --input "output\任务名\subtitles\任务名_极致打轴_双语字幕.srt" --edits "output\任务名\review\任务名_极致打轴_双语字幕_校对表_<revision>.tsv" --source "output\任务名\subtitles\任务名_极致打轴.srt" --open-report
```

`scan` 与 `apply` 都不修改输入文件；`apply` 的校对版和对比报告仍写入 `review/`。如果要验证真实任务，核对源字幕、ASS、翻译缓存和识别诊断在操作前后的 SHA-256 或修改时间不变。

## 发布验收的分级

缓存正确性、编译、核心 smoke、密钥扫描、V3 边界和打包后的关闭探针属于发布前闸门；真实 API、干净环境首启、另一台机器的成品验证属于有条件的 P1；长视频、Demucs 耐久、真实 Intel/AMD 编码和长期性能基线属于 P2。具体成本和判断见 [`PERFORMANCE_TESTING.md`](PERFORMANCE_TESTING.md)。

## 不要把这些测试写成默认 CI

- 真实 API 请求、真实模型下载和大模型加载。
- 长视频、Demucs 长分离、CUDA 驱动升级。
- 删除 `output`/缓存的破坏性用例。
- 依赖本机字体注册表或个人媒体路径的 UI 证据。

这些测试需要在报告中记录输入媒体、设置、模型 snapshot 和人工结论，避免把本机状态误写成通用结论。
