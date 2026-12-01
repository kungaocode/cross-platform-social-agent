# Local configuration / 本地配置

Run `python scripts/init_local.py` from a fresh checkout. It copies public
templates, creates a common memory directory, and leaves existing files intact.
Generated paths are absolute so platform-specific relative-path conventions do
not split memory into different directories.

| Local file | Contents |
| --- | --- |
| `private/secrets/api_deepseek.txt` | DeepSeek key on the first non-comment line |
| `private/secrets/api_qwen.txt` | Qwen vision/PDF key; an optional compatible endpoint can also be specified |
| `private/secrets/api_audio.txt` | Qwen ASR/video key and, if needed, its service endpoint |
| `private/secrets/weather_api.txt` | AMap weather key; environment variables can be used instead |
| `private/secrets/search_credentials.json` | Search provider credentials, following the public example |
| `private/accounts/qq/credentials.json` | Bot `appId` and `appSecret`; alternatively use `QQBOT_APPID` / `QQBOT_SECRET` |
| `private/accounts/bilibili/credentials.json` | Account session material, including `SESSDATA` and `bili_jct` when sending is needed |
| `private/accounts/douyin/credentials-api.json` | Optional API account binding and security material, obtained through the local setup workflow |
| `config.json` | Common models, shared memory, WeChat scope and tools |
| `qq/config.json`, `bilibili/config.json`, `douyin/config.json` | Local platform configuration and allowlists |
| `douyin/config.api.local.json` | Optional Douyin hybrid transport configuration |
| `scheduler.json` | Cross-process model request limits |

All files in this table are ignored by Git. Do not put real values in the
versioned `*.example.json` files.

## Models and features

The common configuration selects the final conversation model, task model and
perception providers. `runtime.agent_memory_enabled` and
`runtime.agent_memory_path` enable a shared memory store. Keep platform memory
directories and inherited base configuration aligned.

Read-only and action tools have independent switches. The template deliberately
leaves WeChat tools off until configured. Configure the relevant tool switches
before expecting weather, search, file or platform operations to be available.
Shared memory does not by itself enable sending or identify two accounts as the
same person.

QQ document reading is controlled by `document_reading_enabled`. Group file
events also follow `group_multimodal_global`. PDF files are limited to 150 MiB,
other documents to 30 MiB; a message may contain up to two attachments.
Office visual analysis requires LibreOffice on PATH.

## 共享记忆混合检索

给已有共享库增加向量索引时，在项目根目录执行以下两条命令。

```powershell
python -m pip install -r requirements-memory.txt
python run_agent_memory.py index-vectors
```

把共用 `config.json` 的 `runtime.agent_memory_vector_enabled` 设为 `true`，再重启使用该配置的服务。第一次建索引时会下载约 235 MB 的多语言 MiniLM 模型，之后聊天和后台索引只读取当前系统用户的本地模型缓存。记忆正文和查询在本机计算向量。

关键词与向量的候选合并后，按已有的层级、重要性、提及次数和时间衰减排序，两路都命中的记录会获得更高的相关度。公共会话可见范围、显式身份关联和时效过滤适用于两路。长记录按片段匹配，保留原始发言和来源。

新记忆由后台定时补建向量，每轮最多处理 32 条。可用 `python run_agent_memory.py stats` 查看索引数和待处理条数，也可以随时重跑 `index-vectors` 补齐索引。模型或索引暂不可用时会使用关键词检索。默认余弦阈值为 `0.5`，可通过 `runtime.agent_memory_vector_min_similarity` 调整。

## 共享记忆容量

`runtime.agent_memory_max_gib` 默认是 50，按共享 SQLite 主文件计量。关键词和向量索引占用同一份容量。SQLite 为写入保留临时 WAL 日志，检查点过后会复用或截断日志。

已用页数接近上限的 98% 时，后台分批整理。先无损压缩至少 90 天前的长期记忆，再把稳定称呼、偏好、习惯和可识别的长期约定等短期事实提为长期。同一会话、同一发言来源的重复文本会合并，保留较新的原文和出现次数。容量仍紧张时，先淘汰问候、过期或时效性强的内容等低价值记忆，再淘汰普通记录。核心记忆和稳定事实保留优先级最高。

整理释放的页可用于后续写入。旧版库会在内部复用这些页，新的共享库也会逐步归还空闲页。`python run_agent_memory.py stats` 的 `storage` 字段显示容量上限、已用和可复用空间、压缩条数以及已淘汰或合并的条数。

## Douyin API setup

The initializer creates an inactive API configuration from
`douyin/config.api.example.json`. Install the optional isolated backend as
described in [third-party setup](../third_party/README.md). Establish the
project browser profile through manual login, then use `run_douyin_api.py`
`export` / `setup` / `bind` / `status` to prepare the same account's local
credentials. Consult `python run_douyin_api.py --help` for commands.

Only enable writes after account and contact bindings have been verified.
`setup` may need a manual visit to an existing personal conversation; normal
message receiving/sending uses the backend. Browser comment publishing uses
the dedicated profile and checks the selected @ target and publication result.
Login or verification challenges still require manual handling.

Existing deployments may keep their API credentials and profiles beside an
external memory store. Keep that location private; moving it is not required
to publish source code. The active API configuration must explicitly select the
intended credential path. Never copy runtime-generated job configurations into
version control.

## 中文说明

首次克隆后运行初始化脚本，再填写 `private/secrets/` 和
`private/accounts/`。已有配置不会被覆盖。各端白名单、账号绑定、模型配置、
登录资料和写操作开关需要分别准备；启用共享记忆不会自动开启发布或发送权限。

实际配置和模板分开保存：只提交模板，实际 `config.json` 仍留本地。已有项目在
外置目录保存的抖音凭据、浏览器资料和记忆库继续保持原路径，也不得上传。
抖音 API 配置与默认网页配置是两个入口；统一启动器明确使用 API 配置，单独运行
`run_douyin.py` 时仍通过 `--config` 选择。

## Starting and stopping

After preparing credentials, accounts and enabled modules, run from the project root:

```powershell
python run_services.py start
python run_services.py status
python run_services.py restart
python run_services.py stop
```

Windows users can double-click `启动全部服务.cmd`, `查看服务状态.cmd`,
`重启全部服务.cmd` or `停止全部服务.cmd`. These wrappers use `.venv/Scripts/python.exe`
when available, otherwise `python` from PATH. Activate the intended environment
first when invoking the Python command directly.

The launcher starts:

| Platform | Entry point |
| --- | --- |
| WeChat | `run_wechat.py` |
| QQ | `run_qq.py` |
| Bilibili | `run_bilibili.py listen` |
| Douyin | `run_douyin.py listen --config douyin/config.api.local.json` |

Append `--only qq bilibili douyin` to omit WeChat, or `--only douyin` to manage
only the Douyin listener. The launcher recognizes both the default browser and
API Douyin configuration for duplicate detection and stopping. A separately
launched listener without manager-owned log records may show as running but
without confirmed readiness.

Startup waits for each listener's readiness marker. It does not publish a
Moment or start video browsing by itself; those actions follow their own triggers
and configuration. Existing messages may still be handled according to each
platform listener's rules. Local status and logs are written to
`reports/services-status.json` and `reports/*-chat-*.log`, which remain ignored
by Git. This status command reports process and startup readiness, not a full
end-to-end health check.

中文：本机统一入口已更新为四端启动，其中抖音使用后台私信与网页评论混合链路。
启动前打开并登录兼容的微信客户端；其他端保持已准备的本地账号资料。启动后可
用状态脚本查看各端是否就绪；失败时查看 `reports/` 中对应平台的错误日志。
查看状态和停止脚本不会启动服务，日志也不应上传仓库。
