"""应用配置：从环境变量 / .env 读取，避免硬编码敏感信息。"""
import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# 目录约定（app 搬家后重写 2026-12-02）：
#   BACKEND_DIR = <app>/backend        —— 后端工程根，models/vectordb/static/runtime 都在这
#   APP_DIR     = <app>                —— 桌面 App 根，frontend/ 与 electron/ 在这
# 所有资源都用相对 __file__ 推导，不写死盘符，换目录/换机器都能跑。
BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR.parent
PROJ_DIR = BACKEND_DIR                     # 兼容旧代码里的 PROJ_DIR/'models' 等写法


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / '.env'),
        env_file_encoding='utf-8',
        extra='ignore',
    )

    app_name: str = '情感陪伴对话系统'
    debug: bool = True
    host: str = '0.0.0.0'          # 必须监听 0.0.0.0 供手机局域网访问
    port: int = 8000

    # 数据库
    db_host: str = '127.0.0.1'
    db_port: int = 3306
    db_user: str = 'app'
    db_password: str = 'app2027db'
    db_name: str = 'emotion_companion'
    # 打包成桌面 App 后：数据目录与完整连接串都能被环境变量覆盖。
    #   HECS_DATA_DIR  数据根目录（默认工程根），单个用户装到 AppData 时用得上
    #   HECS_DB_URL    完整 SQLAlchemy URL，给了就优先于下面 mysql 那套拼装
    data_dir: str = os.environ.get('HECS_DATA_DIR', str(PROJ_DIR))
    # 默认落 SQLite（单个文件、免装数据库）；路径由 __file__ 推导，不含盘符。
    # 想继续用 MySQL 就设 HECS_DB_URL=mysql+pymysql://user:pass@host:3306/db?charset=utf8mb4
    db_url: str = os.environ.get(
        'HECS_DB_URL', 'sqlite:///' + str(BACKEND_DIR / 'db' / 'app.db'))

    # 向量检索
    model_dir: str = str(PROJ_DIR / 'models' / 'bge-m3')
    vectordb_dir: str = str(PROJ_DIR / 'vectordb')
    collection_name: str = 'talk'
    top_k: int = 5

    # 情绪识别
    emotion_model_dir: str = str(PROJ_DIR / 'models' / 'emotion-structbert')

    # 人格蒸馏
    # 从聊天记录里抽「她的事实」：抽出来先挂 source='distill_pending'，
    # 用户在导入最后一页逐个勾选后才转正入库。没确认的既进不了检索、
    # 也进不了提示词——所以最坏情况是白抽一场，不会让库里混进假事实。
    import_extract_facts: bool = True

    # 人格模式下要不要注入通用语料库（蒸馏库 talk，含 LCCC 等闲聊片段）。
    # 默认关：这些片段会教模型「比惨式共情」（我说睡不着，她回我也睡不着），
    # 而且和她的真实语料无关；关掉后人格模式只靠她的档案+原话说话。
    # 打开它就是「关 refs」消融实验的对照组。
    persona_use_generic_kb: bool = False

    # 事实注入的弃权阈值：同一桶内 top1 与 top2 的相似度差小于它就一条都不注入。
    # 含义是「没有哪条事实明显更贴这个话题」，这时宁可不提她的生活，也别硬塞无关记忆。
    # bge-m3 绝对分数不可用（各向异性，top1 均值就 0.87），所以用相对间距。
    persona_fact_gap: float = 0.05

    # 「一个回合发几条」的档位：old（1~2 条，实测多气泡 8%）/ soft（默认，允许两条）
    # / new（常见两条，实测 65~85%，明显高于她本人的 37%）。
    # 做成配置是为了能对同一份用例复跑对比，而不是每次改代码再凭记忆比较。
    persona_multi_mode: str = 'soft'
    # 注入几条原话样例。2 是之前定档；10-28 实测样例是长度的主要锚点，
    # 加到 4 条（其中至少一条 8 字以上）看看能不能把平均字数从 3.2 往 5 拉。
    persona_examples_limit: int = 4

    # 记忆 v3（四层 + 衰减 + 四路召回）：这是「大脑」的唯一实现，默认开。
    # v1 / v2 开关已移除：旧链路 2026-11-24 已整体删除，这两个开关从未被代码读取。
    memory_v3_enabled: bool = True

    # 语音合成
    # 本系统定位是「必须联网」：TTS 走云端，本地 VITS 仅作为历史代码保留，
    # 默认不再参与运行。要换回本地，把 TTS_PROVIDER 改成 local。
    tts_provider: str = 'cloud'            # cloud | local
    tts_model_dir: str = str(PROJ_DIR / 'models' / 'vits-zh-hf-fanchen-C')
    tts_cache_dir: str = str(PROJ_DIR / 'tts_cache')

    # 云端语音合成（阿里云百炼）
    dashscope_api_key: str = ''
    dashscope_tts_model: str = 'qwen-audio-3.1-tts-flash'
    cosyvoice_voice_id: str = ''           # 复刻音色 ID，与上面的模型绑定
    dashscope_ws_url: str = 'wss://dashscope.aliyuncs.com/api-ws/v1/inference'
    # 自定义语音（第 2 条：OpenAI 兼容 TTS，默认硅基流动 CosyVoice2）
    # 地址/模型预填好，用户只需填 CUSTOM_TTS_API_KEY。
    # 音色名故意留空：speak() 里它优先于克隆的 cloud_voice_id，
    # 预填会让克隆出来的声音被固定音色覆盖（克隆白做）；克隆成功后自动写入。
    custom_tts_base_url: str = 'https://api.siliconflow.cn/v1'
    custom_tts_api_key: str = ''
    custom_tts_model: str = 'FunAudioLLM/CosyVoice2-0.5B'
    custom_tts_voice: str = ''

    # 前端 H5 构建产物（由后端同源提供，手机经局域网访问同一地址）
    # Vite 构建产物实际就在 <app>/frontend/dist（index.html 在根，不在 build/h5 子目录）。
    # 用 APP_DIR 而非 PROJ_DIR(backend) 推导，避免拼出不存在的路径。
    h5_dir: str = str(APP_DIR / 'frontend' / 'dist')

    # 上传的聊天截图暂存目录
    upload_dir: str = str(PROJ_DIR / 'uploads')

    # 微信聊天记录自动采集：采集产物、脚本位置、可用 Python
    capture_dir: str = str(PROJ_DIR / 'captured')
    # 采集脚本来自 wechat-text-export 技能。
    # 第 9 条：代码里不写死绝对路径 —— 环境变量优先，否则全落在 App 自己的目录里。
    # 2026-12-08：采集用的技能脚本与 wechat-tools 都收进 backend/tools，Desktop 自包含。
    wechat_skill_dir: str = os.environ.get(
        'WECHAT_SKILL_DIR',
        str(PROJ_DIR / 'tools' / 'wechat-capture'))
    wechat_tools_dir: str = os.environ.get(
        'WECHAT_TOOLS_DIR',
        str(PROJ_DIR / 'tools' / 'wechat-tools'))

    # 大语言模型（云端 API）
    # 注意 LLM_MODEL 必须填官方 API 的模型 ID：
    #   DeepSeek-V4.1-Flash -> deepseek-flash
    #   DeepSeek-V4-Pro     -> deepseek-v4-pro
    llm_provider: str = 'deepseek'
    llm_api_key: str = ''
    llm_base_url: str = 'https://api.deepseek.com'
    llm_model: str = 'deepseek-flash'
    llm_timeout: int = 60
    # 思考强度：none 表示关闭思考模式。
    # DeepSeek-V4 系列默认开启思考（effort=high），实测对陪伴型对话是负收益：
    #   开启思考 2.9s / 185 输出 tokens；关闭思考 1.0s / 35 tokens，且回复更自然。
    llm_reasoning_effort: str = 'none'
    #: 聊天用的解码调参（top_p / frequency_penalty / presence_penalty）。
    #: 关掉后回到模型默认，做 A/B 对比时用得上。
    llm_dialogue_tuning: bool = True

    # 解耦部署（第 11 项）：指到独立推理节点时，编排层不再持有密钥。
    # 空字符串 = 仍走进程内直连（老部署方式，向后兼容）。
    #   LLM_NODE_URL=http://127.0.0.1:8101   → services/llm_node.py
    #   TTS_NODE_URL=http://127.0.0.1:8102   → services/tts_node.py
    llm_node_url: str = ''
    tts_node_url: str = ''

    # 访问令牌签名密钥：留空则首次启动时生成随机值并落 runtime/jwt_secret（见 deps.py）。
    # 开源部署务必不要把它写死在配置里；环境变量 JWT_SECRET 优先级最高。
    jwt_secret: str = ''

    # 跨域：默认只放行本机开发地址；局域网/公网访问请用 CORS_ORIGINS 显式加白名单。
    cors_origins: str = 'http://127.0.0.1:5197,http://localhost:5197'

    @property
    def database_url(self) -> str:
        if self.db_url:
            return self.db_url
        return (
            f'mysql+pymysql://{self.db_user}:{self.db_password}'
            f'@{self.db_host}:{self.db_port}/{self.db_name}?charset=utf8mb4'
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
