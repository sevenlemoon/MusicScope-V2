# MusicScope：本地音乐分轨与混音系统

面向单机使用的毕业设计。用户导入本地音频，或从已连接的网易云资料库选择可播放曲目，由本机 Demucs 模型分离为人声、鼓、贝斯、吉他、钢琴和其他声音，再在浏览器中试听、调整混音，并下载原始 FLAC 声部。试听中的音量、静音、独奏和变速调整不会写入下载文件。

## 核心功能

- 本地上传 MP3、WAV、FLAC、M4A/AAC，限制为 200 MiB、15 分钟。
- 六声部分离、任务进度、取消、失败重试、分页历史任务和已完成结果复用。
- 多轨播放、波形定位、逐轨增益、静音、独奏、变速、A–B 循环及 FLAC 下载。
- 网易云扫码连接，支持资料同步、歌单/收藏专辑浏览、搜索、排序及歌曲播放。
- 播放器歌词、实时频谱、中英文切换；模型和依赖准备后可进行本地离线分轨。

## 技术与目录

前端使用 Next.js、React、TypeScript 和 Web Audio；后端使用 FastAPI、SQLAlchemy；音频进程使用 PyTorch、Demucs 和 FFmpeg。默认本机启动使用 SQLite，旧 Docker 环境仍支持 PostgreSQL。Windows 桌面外壳使用 Electron。

```text
MusicScope/
├── README.md                 使用说明与答辩阅读入口
├── MusicScope.command        macOS 一键启动
├── MusicScope.cmd            Windows 源码启动
├── Makefile                  开发与检查命令
├── apps/
│   ├── web/
│   │   ├── app/              页面路由、布局与全局样式
│   │   ├── components/       资料库、播放器、分轨工作台
│   │   ├── hooks/            集合查询、歌词、分轨交互
│   │   └── lib/              API 客户端、接口类型、音频分析
│   ├── api/
│   │   ├── app/api/          HTTP 路由、请求与响应结构
│   │   ├── app/services/     资料同步、身份映射、音频任务
│   │   ├── app/providers/    网易云来源适配
│   │   ├── app/domain/       数据表与状态枚举
│   │   ├── app/core/         配置、数据库、会话加密
│   │   ├── alembic/          既有数据库升级记录
│   │   └── tests/            后端回归测试
│   ├── audio-worker/         独立分轨进程、模型准备与测试
│   └── desktop/              桌面窗口、进程管理与测试
├── services/netease-api/     本机网易云连接服务
├── contracts/openapi.json    API 合约与前端类型生成来源
├── scripts/                  启动、打包、验收脚本
└── docker-compose.yml        可选的旧 PostgreSQL 运行环境
```

前端测试放在对应组件旁。`compat/` 是安装所需的受限兼容补丁，不是废弃代码。`.venv/`、`node_modules/`、`.next/`、`.tools/` 和日志是本机依赖或生成物，不属于手写业务代码。`毕业论文成果/` 是本地论文材料，不参与应用运行。

## 安装与运行

### macOS（Apple silicon）

准备 Node.js **24.21.0 或更新的 24.x**、[uv](https://docs.astral.sh/uv/)、FFmpeg（含 ffprobe）。已安装 nvm 时可在项目根目录执行：

```bash
nvm install
./MusicScope.command
```

也可双击 `MusicScope.command`。默认无需 Docker，启动器准备依赖、构建网页并启动服务；浏览器打开 `http://127.0.0.1:3100/studio`。首次安装和模型下载需要网络。

```bash
./MusicScope.command --status   # 只读检查
./MusicScope.command --setup    # 仅准备环境
./MusicScope.command --no-open  # 启动但不打开浏览器
```

默认资料保存在 `~/Library/Application Support/MusicScope/workspace`。若要打开旧 PostgreSQL 资料，先启动 Docker Desktop，再执行 `./MusicScope.command --legacy-docker`；两套资料不会自动合并。

分轨前可勾选“长期保留本次原始音频和分轨结果”，默认不勾选。临时任务结束（成功、失败或取消）24 小时后，由运行中的音频进程定期清理；服务停止时顺延至下次启动。重新提交同一临时任务会延长其保留时间。结果页下方的“管理任务文件”提供手动清理按钮，先取消正在处理的任务才能清理。清理范围包括任务的 FLAC 音轨、波形及不再被其他任务使用的临时导入副本，不会删除电脑中的原文件或手动下载的文件。已有任务继续长期保留；未完成任务创建的临时上传也会在 24 小时后回收。

文件清理先记录可恢复的删除意图，再提交数据库变更；若磁盘删除中断，后台会在后续清理时重试。仍被数据库引用的音频不会因重放删除意图而删除。

项目目录包含应用依赖和构建产物，但不是完整的可搬运环境：macOS 启动仍使用系统安装的 Node.js、uv、Python 和 FFmpeg；模型默认位于 `~/Library/Caches/MusicScope/models`，用户数据库和音频在上述用户资料目录中。

### Windows

源码运行：双击 `MusicScope.cmd`，由启动器准备 Node、uv、Python 3.12、FFmpeg 和项目依赖，默认资料库为项目内的 `storage/library.sqlite3`。旧 PostgreSQL 用户可使用 `MusicScope.cmd -LegacyDocker`。

已打包桌面版：完整解压后打开 `MusicScope.exe`；资料位于 `%APPDATA%/MusicScope/workspace`。首次模型准备仍需网络。

更新时保留对应资料目录、`.env` 与密钥，否则已有账号会话可能无法解密。只绑定本机地址；本地用户选择接口并非公网认证。

### 开发与验证

在根目录运行，需有 Node/npm、uv；音频验证还需要 FFmpeg：

```bash
make install                   # 安装 API、网页与网易云服务的开发依赖
uv sync --project apps/audio-worker --extra dev --locked
make lint typecheck test       # 静态检查、TS 类型检查、前后端测试
make worker-check              # 音频进程静态检查与测试
make contract-check build      # 接口一致性与生产构建
make sidecar-check web-dependency-check
npm --prefix apps/desktop run check
node --test scripts/mac_launcher.test.cjs
```

`make check` 还包含 PostgreSQL 数据一致性和 Docker 配置检查，需准备旧 Docker 环境及其数据库。Python 的 `typecheck` 部分是编译检查，并非完整静态类型推断。修改 API 后使用 `make contract-generate` 更新合约与前端类型。

## 答辩时点击页面定位源码（macOS）

双击项目根目录的 `答辩代码定位.command`。启动器会打开 `http://127.0.0.1:3110/studio`，并复用本项目的分轨后端和历史任务。安装了 VS Code 时，页面可直接跳到文件行号。

1. 正常操作页面。老师指出某处时，按 **Option + Shift + I**，把鼠标移到该元素上。
2. 点击高亮的元素，VS Code 会打开其 JSX 位置。这次点击只用于定位。按住 **Shift** 点击可优先跳到交互代码。页面右下角也会显示行号和可用的跳转按钮。
3. 回到浏览器后，页面已恢复可操作状态。再次按快捷键可定位下一处，按 **Esc** 可关闭提示。

如果编辑器未打开，可以复制浮层中的路径和行号，回到用 VS Code 打开的项目目录，按 **⌘P** 粘贴跳转。分轨模型和 FastAPI 在独立进程里，追完整链路时可沿事件代码里的请求路径查后端路由。普通演示仍可从 `MusicScope.command` 启动。

## 核心实现与答辩顺序

1. **分轨任务**：`StudioExperience.tsx` → `api/routes/studio.py` → `services/audio_studio.py`。上传、校验音频并将任务写入数据库，浏览器轮询进度。
2. **音频处理**：`audio-worker/audio_worker/worker.py` 领取任务，调用 Demucs、用 FFmpeg 校验/转换音轨并生成波形；结果路径和状态写回数据库。独立进程避免模型计算阻塞 HTTP 请求。
3. **混音工作台**：`StudioExperience.tsx` 管理任务加载、操作与历史分页；`StudioMixer.tsx` 用 Web Audio 管理多个声部的播放、增益与循环；`StudioSpectrum.tsx` 展示频谱。模型是第三方能力，项目重点是任务管理和完整交互流程。
4. **资料库与账号**：`ConnectExperience.tsx`、`CollectionBrowser.tsx` → API → `music_connections.py`、`library_sync.py` → 网易云适配器。通过 `ExternalIdentity` 把来源 ID 映射为本地实体，减少重复记录；会话在服务端加密保存。
5. **连续播放与歌词**：`PlayerProvider.tsx` 在页面布局层保持播放状态，`PlayerPresentation.tsx` 展示控制界面，歌词 hooks 处理加载和定位。

演示建议：先用短音频完成本地分轨，再展示独奏、静音、循环和下载，最后演示资料库与歌词。提前准备一个完成的任务，避免首次下载拖延答辩。分离效果可能有串音，BPM 是估算；不要把模型效果描述为自己训练的算法，也不要宣称未经测试的音质或性能。

历史推荐、演出功能已退出运行入口，其映射集中在 `app/domain/legacy_models.py`，由 `models.py` 兼容导出。数据表和迁移仍保留，避免破坏旧数据库。Studio 接口类型由 `contracts/openapi.json` 生成，`lib/studio.ts` 只保留页面需要的类型适配与格式化函数。界面功能以当前源码为准，旧发布包可能不同。

第三方基础能力来自 [Demucs](https://github.com/facebookresearch/demucs)、[PyTorch](https://pytorch.org/)、[FFmpeg](https://ffmpeg.org/) 和 [NeteaseCloudMusicApiEnhanced](https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced)。仅处理自己有权使用的音频；桌面打包脚本保留第三方许可声明生成过程。
