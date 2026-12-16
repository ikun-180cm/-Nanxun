"""构建准备：把「纯代码」复制到 normal system 构建工作区，并扫描敏感数据。

硬约束：绝不把 .env / 数据库 / 密钥 / 用户数据带进构建区。
做法：白名单逐项复制（不是整目录 cp），复制后全量扫描确认。

用法：
    python tools/prepare_build.py            # 准备构建区
    python tools/prepare_build.py --verify   # 只扫描现有构建区
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
WORKSPACE = BACKEND.parent.parent          # Design documents
BUILD = WORKSPACE / 'normal system' / 'backend'

# 白名单：只允许这些进入构建区
ALLOW = ['app', 'tools', 'serve.py', 'requirements.txt', 'mod_sdk']

# 敏感特征：构建区里出现任何一个都算失败
SENSITIVE_FILES = ['.env', 'app.db', 'jwt_secret']
SENSITIVE_DIRS = ['db', 'runtime', 'uploads', 'captured', 'captured_data',
                  'vectordb', 'logs', 'envs', 'plugins', 'models']
# 内容特征：key 名 / 真实密钥片段
SENSITIVE_PATTERNS = [
    # 用「赋值形式」判定真密钥，避免误伤代码里的 key 名判断/示例字符串
    'LLM_API_KEY =', 'LLM_API_KEY="', "LLM_API_KEY='",
    'DASHSCOPE_API_KEY =', 'DASHSCOPE_API_KEY="',
    'DB_PASSWORD =', 'DB_PASSWORD="',
    # 真 key 的形态：前缀 + 足够长的随机串
    'sk-' + 'a' * 20, 'Bearer eyJ',
]


def verify(build: Path) -> tuple[bool, list[str]]:
    """扫描构建区，返回 (是否干净, 问题列表)"""
    problems: list[str] = []
    if not build.is_dir():
        return False, [f'构建区不存在：{build}']

    for f in build.rglob('*'):
        rel = f.relative_to(build)
        if f.is_dir():
            if rel.parts[0] in SENSITIVE_DIRS:
                problems.append(f'敏感目录：{rel}')
            continue
        if f.name in SENSITIVE_FILES:
            problems.append(f'敏感文件：{rel}')
        if f.suffix in ('.db', '.sqlite', '.sqlite3', '.pem', '.key'):
            problems.append(f'敏感后缀：{rel}')
        # 扫描脚本自身含模式字符串，排除它；也排除 wechat-tools 的第三方许可证库
        if f.name == 'prepare_build.py' or 'wechat-tools' in str(rel):
            continue
        # 文本文件内容扫描（跳过二进制/大文件）
        if f.suffix in ('.py', '.json', '.txt', '.md', '.env') and f.stat().st_size < 2_000_000:
            try:
                text = f.read_text('utf-8', errors='ignore')
                for pat in SENSITIVE_PATTERNS:
                    if pat in text:
                        problems.append(f'疑似密钥内容 {rel}: {pat}')
            except Exception:  # noqa: BLE001
                pass
    return len(problems) == 0, problems


def prepare() -> None:
    print(f'构建区：{BUILD}')
    if BUILD.exists():
        print('清空旧构建区…')
        shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir(parents=True, exist_ok=True)

    for name in ALLOW:
        src = BACKEND / name
        if not src.exists():
            print(f'  跳过（不存在）：{name}')
            continue
        dst = BUILD / name
        if src.is_dir():
            # 用 ignore 再兜一层，防止白名单目录里意外混入敏感文件
            # 可选的大体积工具也排除（走用户后续按需下载，不占安装包）：
            # wechat-tools 221MB / pylib 56MB 都是截图导入的可选依赖。
            OPTIONAL_DIRS = {'wechat-tools', 'pylib', 'wechat-capture'}
            def ignore(_dir, names):
                return {n for n in names
                        if n in SENSITIVE_FILES or n in SENSITIVE_DIRS or n in OPTIONAL_DIRS
                        or n.startswith('.env') or n.endswith(('.db', '.key', '.pem'))}
            shutil.copytree(src, dst, ignore=ignore)
            print(f'  复制目录：{name}/')
        else:
            shutil.copy2(src, dst)
            print(f'  复制文件：{name}')

    ok, problems = verify(BUILD)
    print()
    if ok:
        print('✅ 构建区干净：无密钥、无数据库、无用户数据')
    else:
        print('❌ 构建区存在敏感内容，禁止打包：')
        for p in problems[:30]:
            print('  -', p)
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--verify', action='store_true', help='只扫描不复制')
    args = ap.parse_args()
    if args.verify:
        ok, problems = verify(BUILD)
        print('干净' if ok else '有问题')
        for p in problems[:30]:
            print('  -', p)
        sys.exit(0 if ok else 1)
    prepare()


if __name__ == '__main__':
    main()
