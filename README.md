# 南熏集 · Human Emotion Companion Desktop

单机、单用户的长期情感陪伴桌面应用。从微信聊天记录 / 人物小传蒸馏出人物的语言风格与记忆，配长期记忆、情绪状态、克隆音色与桌宠，以「一本书」的形式通信、通话、整理回忆。

## 目录

- `backend/` — FastAPI + SQLAlchemy + SQLite（默认 `db/app.db`），业务在 `app/services/`，路由在 `app/api/`
- `frontend/` — Vue 3 + Vite + Electron，`src/` 是界面，`electron/` 是桌面壳
- `docs/` — 设计说明与交接记录
- `runtime/` — 日志与运行时状态（不入库、不随包发布）

所有资源路径均以 `__file__` 相对推导，**不含硬编码盘符**，可换机器 / 打包分发。LivLiv 形象包扫描 `X:/livliv`（动态枚举盘符）是唯一面向外部素材的路径约定。

## 快速开始

### 方式一：直接打包成桌面应用（推荐）

仓库自带精简 Python 运行时（`python/`，含 modelscope，不含 torch），
`npm run dist` 会用 electron-builder 产出 `南熏集-安装版-0.1.0.exe`。

```powershell
cd frontend
npm install
npm run dist
```

生成的安装包在安装向导里勾选模型档位（核心 / 核心+语音 / 暂不下载），
安装阶段会用包内 Python 自动下载所选模型，下载完才进入「完成」页。

### 方式二：源码运行（开发调试）

后端依赖：Python 3.12 + `pip install -r backend/requirements.txt`。
仓库自带的 `python/` 只有下载模型所需的依赖，**不足以跑后端**，
源码运行请用你自己的 Python 环境安装完整依赖。

```powershell
# 后端（端口 8000）
cd backend
python -m pip install -r requirements.txt
python -u serve.py

# 前端（另一个终端，端口 5197，代理 /api 到 8000）
cd frontend
npm install
npm run dev
```

### 下载模型（可选）

安装包会自动下载；若你选了「暂不下载」或源码运行，可手动触发：

```powershell
python backend/tools/fetch_models.py core    # 核心三件套
python backend/tools/fetch_models.py full    # 含语音全套
python backend/tools/fetch_models.py --list  # 查看状态
```

- bge-m3 / bge-reranker 走 modelscope 公共源；
- emotion / asr / vits 从 GitHub Release 下载 tar.gz（约 1.6GB），
  网速慢可用国内镜像：设环境变量 `NANXUN_MODEL_RELEASE` 为加速后的地址。
- 下载源与判定逻辑见 `backend/tools/fetch_models.py`。

## 账号与安全

- 注册时**必须设置安全问答**；忘记密码可在登录页「重置密码」用问答自助重置。旧账号没设问答的，可用原密码重置。
- 密码最短 8 位，前后端一致；PBKDF2-HMAC-SHA256 加盐摘要，不明文落库。
- 连续 10 次登录失败锁定 3 分钟（本地状态）。
- **JWT 签名密钥**：默认留空，首次启动在 `backend/runtime/jwt_secret` 生成随机值；换机器 / 重装请删掉该文件让它重新生成，或用环境变量 `JWT_SECRET` 指定。旧令牌会随之失效，属预期行为。
- **跨域**：默认只放行 `http://127.0.0.1:5197` 与 `http://localhost:5197`。手机局域网访问时，用 `CORS_ORIGINS=http://<你的内网IP>:5197,...` 显式加白名单，**不要用 `*`**。
- 密钥（DeepSeek / 硅基流动 / 百炼等）通过界面填入后存本地，接口只回尾号；不要提交 `.env` 到公开仓库。

## 数据

- `GET /api/system/backup` 一次导出整库 JSON（人格 / 事实 / 原话 / 会话 / 消息 / 记忆 / 音色 / 主动陪伴），前端「导出数据 / 备份」会把它连同本机书页状态合成一个可离线阅读的备份文件。
- 备份不含密钥明文与音频二进制。恢复请按 JSON 分段手工导入，暂无一键恢复。
- SQLite 单写者，无迁移框架；启动时自动补缺失列（`memory/migrate.py`、`db_migrate.py`）。

## 已知限制

- 语音统一走云端 TTS（硅基流动 / 百炼 / 自定义 OpenAI 兼容服务），离线或额度不足时报 503。**内置本地 VoxCPM 已移除**；如需本地 TTS，请自行上传插件（MOD）对接 `on_tts` 钩子。
- 克隆音色 ID 由硅基流动签发并绑定克隆模型：更换语音服务商或克隆模型后需重新克隆；降级到百炼时会临时改用预置音色（界面会提示"非 ta 原声"）。
- MOD 上传无体积限制，但请只安装来源可信、已审阅代码的插件（插件在进程内运行，非沙箱）。
- 微信截图采集依赖 Windows 计划任务 + 桌面会话，仅 Windows 可用。
- 无 pytest 回归套件；验证靠 `backend/tools/verify_app.py` 冒烟脚本。
- 插件（MOD）在进程内执行 Python，非沙箱，只装信任的来源。
