-- ============================================================================
-- 聊天记录导入 → 人格蒸馏 链路：建表 / 改表 SQL
-- 库：emotion_companion（MySQL 8.0.28）  用户：app  密码：app2027db
--
-- 说明
--   1) 本文件是「可读的、能贴进 Navicat 手动跑」的参考版；
--      实际部署推荐跑 `python backend/migrate_distill.py`，它会先查
--      information_schema，只补缺的列，重复执行不会报错。
--   2) MySQL 8 不支持 ADD COLUMN IF NOT EXISTS，所以本文件里重复执行
--      会报 1060 / 1061（Duplicate column / Duplicate key name），
--      这类报错可以直接忽略，或者干脆用上面的 Python 迁移脚本。
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 一、新表 1：import_messages —— 从截图里识别出来的每一条消息
--     不复用 messages 表：那张表是「用户 ⇄ AI」的对话（role=user/assistant），
--     这张表是「用户 ⇄ 目标对象」的历史聊天（speaker=me/other，时间可缺）。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS import_messages (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    job_id      INT           NOT NULL COMMENT '归属的导入任务',
    seq         INT           NOT NULL DEFAULT 0 COMMENT '任务内全序：截图顺序 + 图内顺序，合并去重后重排',
    speaker     VARCHAR(16)   NOT NULL DEFAULT 'other' COMMENT 'me=用户本人(右侧) / other=目标对象(左侧) / system / time',
    kind        VARCHAR(16)   NOT NULL DEFAULT 'text'  COMMENT 'text / media / time / system',
    content     TEXT          NOT NULL COMMENT '消息正文；媒体消息存 [图片]/[语音] 这类占位',
    ts_raw      VARCHAR(32)   NOT NULL DEFAULT ''      COMMENT '时间条原文，如 10月14日 17:17',
    ts          DATETIME      NULL                     COMMENT '只有拿到「年月日+时分」才填，其余留空不猜',
    ts_est      TINYINT       NOT NULL DEFAULT 0       COMMENT '1=时间继承自上方时间条，界面上标「约」',
    image_index INT           NOT NULL DEFAULT 0       COMMENT '来自第几张截图（0 起），校对时定位回原图',
    score       FLOAT         NOT NULL DEFAULT 0       COMMENT 'OCR 置信度（本地引擎有，大模型视觉留 0）',
    created_at  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_import_msg_job_seq (job_id, seq),
    KEY idx_import_msg_speaker (job_id, speaker),
    CONSTRAINT fk_import_msg_job FOREIGN KEY (job_id) REFERENCES import_jobs (id) ON DELETE CASCADE
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '截图导入产生的结构化消息';

-- ----------------------------------------------------------------------------
-- 二、新表 2：persona_profiles —— 一次蒸馏产出的「人格档案快照」（可版本化/回滚）
--     persona_facts / style_examples 是「可用素材」，这张表是「素材的定格」。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS persona_profiles (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    persona_id     INT      NOT NULL,
    job_id         INT      NULL COMMENT '哪个导入/蒸馏任务产出的，用于溯源',
    version        INT      NOT NULL DEFAULT 1 COMMENT '同一人格内自增；越大越新',
    is_current     TINYINT  NOT NULL DEFAULT 0 COMMENT '1=当前生效版本（同一人格只应有一个 1）',
    status         VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready=全部大模型产出 / partial=风格走了规则降级',
    corpus         JSON     NULL COMMENT '{messages, her_messages, turns, with_time, span:{start,end}}',
    style          JSON     NULL COMMENT '五维风格：vocabulary/syntax/pragmatics/topics/time',
    profile        JSON     NULL COMMENT '完整档案（persona-profile/v1），前端直接渲染',
    summary        TEXT     NULL COMMENT '五维风格拼成的人话，同时写回 personas.speaking_style',
    facts_count    INT      NOT NULL DEFAULT 0,
    examples_count INT      NOT NULL DEFAULT 0,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_profile_persona (persona_id, version),
    KEY idx_profile_current (persona_id, is_current),
    KEY idx_profile_job (job_id),
    CONSTRAINT fk_profile_persona FOREIGN KEY (persona_id) REFERENCES personas (id) ON DELETE CASCADE
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COMMENT '人格档案快照（版本化）';

-- ----------------------------------------------------------------------------
-- 三、改表：import_jobs —— 阶段化 / 进度 / 断点续跑 / 失败重试
-- ----------------------------------------------------------------------------
ALTER TABLE import_jobs
    ADD COLUMN progress     INT          NOT NULL DEFAULT 0  COMMENT '0~100 总进度，前端进度条只认这个',
    ADD COLUMN stage_index  INT          NOT NULL DEFAULT 0  COMMENT '当前第几个阶段（0 起）',
    ADD COLUMN stage_total  INT          NOT NULL DEFAULT 0  COMMENT '总共几个阶段',
    ADD COLUMN stages       JSON         NULL                 COMMENT '阶段清单 [{key,label,status,started_at,finished_at,note}]',
    ADD COLUMN failed_stage VARCHAR(24)  NOT NULL DEFAULT '' COMMENT '停在哪个阶段（ocr/structure/store/facts/style/examples/persist）',
    ADD COLUMN attempts     INT          NOT NULL DEFAULT 0  COMMENT '已尝试次数（含手动重试）',
    ADD COLUMN params       JSON         NULL                 COMMENT '本次任务参数与产物 {engine, mode, images, profile_id, distill_mode}',
    ADD COLUMN ocr_engine   VARCHAR(24)  NOT NULL DEFAULT '' COMMENT '实际使用的 OCR 引擎：llm / local / text',
    ADD COLUMN heartbeat_at DATETIME     NULL                 COMMENT '最近一次心跳，判断任务是死是活',
    ADD COLUMN updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP;

-- ----------------------------------------------------------------------------
-- 四、改表：persona_facts —— 溯源（哪条事实来自哪个任务、依据哪句原话、多可信）
-- ----------------------------------------------------------------------------
ALTER TABLE persona_facts
    ADD COLUMN confidence FLOAT        NOT NULL DEFAULT 1.0 COMMENT '抽取置信度 0~1，低的在提示词里降权',
    ADD COLUMN job_id     INT          NULL                  COMMENT '哪个任务蒸馏出来的（可点回原始对话）',
    ADD COLUMN evidence   VARCHAR(64)  NOT NULL DEFAULT ''   COMMENT '原文依据（截断到 64 字），人工复核用',
    ADD KEY idx_fact_job (job_id),
    ADD KEY idx_fact_conf (persona_id, confidence);

-- ----------------------------------------------------------------------------
-- 五、改表：style_examples —— 成对样例（对方一句 → 她这一句）+ 场景标签
-- ----------------------------------------------------------------------------
ALTER TABLE style_examples
    ADD COLUMN scene      VARCHAR(24)  NOT NULL DEFAULT '日常' COMMENT '安慰/吐槽/关心/想念/玩笑/争执/日常',
    ADD COLUMN source     VARCHAR(32)  NOT NULL DEFAULT 'chat_log' COMMENT 'chat_log / distill / manual',
    ADD COLUMN confidence FLOAT        NOT NULL DEFAULT 1.0 COMMENT '质量分 0~1，低分不进 few-shot',
    ADD COLUMN job_id     INT          NULL                  COMMENT '来源任务',
    ADD COLUMN ts         DATETIME     NULL                  COMMENT '这句发生在什么时候（只有带完整日期才有）',
    ADD KEY idx_example_job (job_id),
    ADD KEY idx_example_scene (persona_id, scene);

-- ============================================================================
-- 校验：跑完这些之后，下面几条应该都有结果
-- ============================================================================
-- SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE()
--   AND table_name = 'import_jobs';
-- SELECT table_name, column_name FROM information_schema.columns
--   WHERE table_schema = DATABASE()
--     AND ((table_name = 'persona_facts' AND column_name IN ('confidence','job_id','evidence'))
--       OR (table_name = 'style_examples' AND column_name IN ('scene','source','confidence','job_id','ts')));
-- SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()
--   AND table_name IN ('import_messages','persona_profiles');
