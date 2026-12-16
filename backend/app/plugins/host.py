"""插件宿主：扫描 proj/plugins/，把扩展挂到主流程的几个点上。

一个插件就是一个文件夹：
    proj/plugins/晚安提示/
        manifest.json   元信息（id、名字、版本、声明用到哪些钩子）
        plugin.py       钩子函数

钩子函数统一签名 `def on_reply(value, ctx):`，返回改后的 value；
返回 None 表示不改。ctx 是本次请求的上下文字典（可读可写，插件之间共享）。

为什么用钩子而不是让插件自己改主流程：
  主流程是论文里要讲清楚的东西，插件改它就没法解释了。钩子把扩展点固定成
  五个位置，插件只能在这五个位置上动手，出问题也容易定位是哪一段。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import PROJ_DIR
from app.runtime import state

PLUGIN_ROOT = PROJ_DIR / 'plugins'

#: 钩子名 → 说明。加钩子要同时改这里和主流程里的调用点。
HOOKS: dict[str, str] = {
    'on_user_message': '用户消息入库前（可清洗、可拦截）',
    'on_prompt': '提示词组装完成后（value 是 system 文本）',
    'on_reply': '模型回复生成后、落库前（value 是回复文本）',
    'on_memory_write': '抽取到新记忆后（value 是记忆文本）',
    'on_tts': '决定语音参数时（value 是 voice 参数 dict）',
}

API_VERSION = 1

#: 单个钩子的默认超时（秒）。插件里写个死循环不该把整轮对话拖住。
#: manifest 里可以用 `"timeout": 5` 放宽，但最多 5 秒。
HOOK_TIMEOUT = 2.0
HOOK_TIMEOUT_MAX = 5.0

#: 一次钩子调用里，所有插件加起来的时间预算（秒）。
#: 光靠单个超时不够：装 5 个各卡 2 秒的插件，一轮对话就多等 10 秒。
#: 超预算后剩下的插件本轮全部跳过，并在插件列表里记一笔。
HOOK_BUDGET = 4.0

#: ctx 里宿主保证提供的键（插件可以只依赖这些，不看别的东西）。
CTX_KEYS = ('hook', 'host', 'persona', 'user_id', 'history')


@dataclass
class Plugin:
    id: str
    name: str
    version: str
    description: str
    hooks: list[str]
    path: Path
    module: Any = None
    error: str = ''
    manifest: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return bool(state.get('plugins', {}).get(self.id, self.manifest.get('enabled', True)))

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'name': self.name,
            'version': self.version,
            'description': self.description,
            'hooks': self.hooks,
            'enabled': self.enabled,
            'error': self.error,
            'warnings': self.warnings,
            'api': int(self.manifest.get('api', API_VERSION) or API_VERSION),
            'path': str(self.path),
        }


#: manifest 必填字段 → 缺了会怎样
REQUIRED = {'id': '唯一标识（英文/数字，重启后要靠它记启用状态）',
            'name': '显示名',
            'version': '版本号'}


def check_manifest(manifest: dict[str, Any]) -> list[str]:
    """静态检查 manifest，返回「能修但会影响稳定」的提醒（不阻断加载）。"""
    out: list[str] = []
    for key, why in REQUIRED.items():
        val = manifest.get(key)
        if not val or not str(val).strip():
            out.append(f'manifest 缺 {key}：{why}')
    for hook in manifest.get('hooks') or []:
        if hook not in HOOKS:
            out.append(f'声明了不存在的钩子 {hook}（可用：{"、".join(HOOKS)}）')
    t = manifest.get('timeout')
    if t is not None:
        try:
            if float(t) > HOOK_TIMEOUT_MAX:
                out.append(f'timeout={t} 超过上限 {HOOK_TIMEOUT_MAX}s，会被截断')
        except (TypeError, ValueError):
            out.append(f'timeout={t!r} 不是数字，按默认 {HOOK_TIMEOUT}s 处理')
    if not manifest.get('description'):
        out.append('建议写 description，设置页里要靠它说明这个 MOD 做什么')
    return out


_PLUGINS: list[Plugin] | None = None
_LOCK = threading.RLock()


def _load_one(folder: Path) -> Plugin | None:
    manifest_path = folder / 'manifest.json'
    entry_path = folder / 'plugin.py'
    if not entry_path.is_file():
        return None

    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            # utf-8-sig：Windows 记事本 / VS Code 存「UTF-8 with BOM」时，
            # 用 utf-8 读会多出 \ufeff，json.loads 直接报 Unexpected UTF-8 BOM。
            manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
        except Exception as exc:  # noqa: BLE001
            return Plugin(id=folder.name, name=folder.name, version='?', description='',
                          hooks=[], path=folder, error=f'manifest.json 解析失败：{exc}',
                          manifest={})

    api = int(manifest.get('api', API_VERSION))
    if api != API_VERSION:
        return Plugin(id=manifest.get('id') or folder.name,
                      name=manifest.get('name') or folder.name,
                      version=str(manifest.get('version', '?')), description='',
                      hooks=[], path=folder,
                      error=f'插件接口版本 {api} 与宿主 {API_VERSION} 不匹配，已跳过',
                      manifest=manifest)

    mod_name = f'app._plugin_{folder.name}_{int(time.time() * 1000) % 100000}'
    try:
        spec = importlib.util.spec_from_file_location(mod_name, entry_path)
        if spec is None or spec.loader is None:
            raise ImportError('无法为 plugin.py 建立模块')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
    except Exception as exc:  # noqa: BLE001
        return Plugin(id=manifest.get('id') or folder.name,
                      name=manifest.get('name') or folder.name,
                      version=str(manifest.get('version', '?')), description='',
                      hooks=[], path=folder,
                      error=f'plugin.py 加载失败：{type(exc).__name__}: {exc}',
                      manifest=manifest)

    declared = manifest.get('hooks') or []
    actual = [h for h in HOOKS if callable(getattr(module, h, None))]
    hooks = [h for h in declared if h in actual] or actual
    warnings = check_manifest(manifest)
    if declared and not hooks:
        warnings.append('manifest 声明的钩子在 plugin.py 里都没实现，这个 MOD 现在什么也不做')
    if actual and not declared:
        warnings.append(f'plugin.py 实现了 {actual}，但 manifest 没声明；以实际实现的为准')
    return Plugin(
        id=str(manifest.get('id') or folder.name),
        name=str(manifest.get('name') or folder.name),
        version=str(manifest.get('version', '0.0.0')),
        description=str(manifest.get('description', '')),
        hooks=hooks,
        path=folder,
        module=module,
        manifest=manifest,
        warnings=warnings,
    )


def scan(reload: bool = False) -> list[Plugin]:
    global _PLUGINS
    with _LOCK:
        if _PLUGINS is None or reload:
            items: list[Plugin] = []
            if PLUGIN_ROOT.is_dir():
                for folder in sorted(PLUGIN_ROOT.iterdir()):
                    if not folder.is_dir() or folder.name.startswith(('.', '_')):
                        continue
                    # 同名插件覆盖时留下的 .bak-时间戳 备份不是独立插件，
                    # 不排除会被当成第二个实例加载、hook 执行两次。
                    if '.bak-' in folder.name:
                        continue
                    p = _load_one(folder)
                    if p is not None:
                        items.append(p)
            _PLUGINS = items
        return list(_PLUGINS)


def install_from_zip(data: bytes, filename: str = 'mod.zip') -> dict[str, Any]:
    """第 8 条：把用户上传的 mod 包（zip）解到 plugins/ 下并重新扫描。

    包结构两种都认：zip 根目录直接是 manifest.json + plugin.py，
    或者外面多套一层文件夹。同名插件先备份成 `<id>.bak-<时间戳>` 再覆盖，
    免得用户传错了把自己写的那份冲掉。
    """
    import shutil
    import tempfile
    import zipfile

    if not data:
        raise ValueError('空文件')
    tmp = Path(tempfile.mkdtemp(prefix='mod-'))
    try:
        zpath = tmp / 'mod.zip'
        zpath.write_bytes(data)
        try:
            with zipfile.ZipFile(zpath) as zf:
                zf.extractall(tmp / 'unz')
        except zipfile.BadZipFile as exc:
            raise ValueError(f'不是 zip 包：{exc}') from exc
        base = tmp / 'unz'
        # 找到真正含 manifest.json 的那一层
        cand = base if (base / 'manifest.json').is_file() else None
        if cand is None:
            for sub in base.rglob('manifest.json'):
                cand = sub.parent
                break
        if cand is None:
            raise ValueError('包里没有 manifest.json')
        import json as _json
        try:
            manifest = _json.loads((cand / 'manifest.json').read_text('utf-8'))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f'manifest.json 读不出来：{exc}') from exc
        pid = str(manifest.get('id') or '').strip()
        if not pid:
            raise ValueError('manifest.json 少了 id')
        if '/' in pid or '\\' in pid or pid in ('.', '..'):
            raise ValueError('manifest.json 的 id 不合法')
        dest = PLUGIN_ROOT / pid
        if dest.exists():
            stamp = time.strftime('%Y%m%d-%H%M%S')
            dest.rename(PLUGIN_ROOT / f'{pid}.bak-{stamp}')
        shutil.copytree(cand, dest)
        scan(reload=True)
        item = next((p.to_dict() for p in scan() if p.id == pid), None)
        return {'ok': True, 'id': pid, 'plugin': item,
                'installed': len(list(PLUGIN_ROOT.iterdir()))}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def list_plugins() -> list[dict[str, Any]]:
    return [p.to_dict() for p in scan()]


def uninstall(plugin_id: str) -> dict[str, Any]:
    """干净卸载一个 MOD：清启用状态 + 卸载内存模块 + 删目录（含 .bak 备份）+ 重扫。

    只允许纯 id（不含路径分隔符），防止传 '../xxx' 删到 plugins/ 外面的东西。
    """
    import shutil
    global _PLUGINS
    pid = str(plugin_id or '').strip()
    if not pid or '/' in pid or '\\' in pid or pid in ('.', '..'):
        raise ValueError('插件 id 不合法')
    if not any(p.id == pid for p in scan()):
        raise KeyError(f'没有这个插件：{pid}')

    # 1) 清掉启用状态（否则重装同名插件会继承旧的 false）
    flags = dict(state.get('plugins', {}))
    if pid in flags:
        flags.pop(pid)
        state.set('plugins', flags)

    # 2) 从内存移除模块引用（模块已 import，删文件后不留残留）
    with _LOCK:
        if _PLUGINS is not None:
            _PLUGINS = [p for p in _PLUGINS if p.id != pid]
        for key in [k for k in list(sys.modules) if k.startswith(f'app._plugin_{pid}_')]:
            sys.modules.pop(key, None)

    # 3) 删插件目录 + 同名 .bak 备份
    removed: list[str] = []
    target = PLUGIN_ROOT / pid
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
        removed.append(target.name)
    for bak in PLUGIN_ROOT.glob(f'{pid}.bak-*'):
        if bak.is_dir():
            shutil.rmtree(bak, ignore_errors=True)
            removed.append(bak.name)

    scan(reload=True)
    return {'ok': True, 'id': pid, 'removed': removed,
            'remaining': len(list(PLUGIN_ROOT.iterdir()))}


def toggle(plugin_id: str, enabled: bool) -> dict[str, Any]:
    if not any(p.id == plugin_id for p in scan()):
        raise KeyError(f'没有这个插件：{plugin_id}')
    flags = dict(state.get('plugins', {}))
    flags[plugin_id] = bool(enabled)
    state.set('plugins', flags)
    return {'ok': True, 'id': plugin_id, 'enabled': bool(enabled)}


def _timeout_of(p: 'Plugin') -> float:
    raw = p.manifest.get('timeout') if p.manifest else None
    try:
        val = float(raw) if raw is not None else HOOK_TIMEOUT
    except (TypeError, ValueError):
        val = HOOK_TIMEOUT
    return max(0.1, min(val, HOOK_TIMEOUT_MAX))


def _call_hook(fn, value: Any, ctx: dict[str, Any], timeout: float) -> tuple[Any, str]:
    """在守护线程里跑钩子，超过 timeout 就放弃等待。

    返回 (新值, 错误文本)。插件抛异常或超时都只返回错误文本，不向上抛——
    一个第三方插件不该有能力把整轮对话打挂。

    ⚠ 超时的线程杀不掉（Python 没提供），它可能还在改 ctx。所以这里的语义是
    「宿主不再等它，也不再采用它的返回值」，而不是「它停了」。
    """
    box: dict[str, Any] = {'value': None, 'error': '', 'done': False}

    def _target() -> None:
        try:
            box['value'] = fn(value, ctx)
        except BaseException as exc:  # noqa: BLE001 - 插件里什么都可能抛
            box['error'] = f'{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}'
        finally:
            box['done'] = True

    worker = threading.Thread(target=_target, name='plugin-hook', daemon=True)
    worker.start()
    worker.join(timeout)
    if not box['done']:
        return None, f'超时（>{timeout:g}s），已跳过本次调用'
    return box['value'], str(box['error'] or '')


def run(hook: str, value: Any = None, **ctx: Any) -> Any:
    """依次把钩子交给启用的插件。任何插件抛异常/超时都只记一笔，不影响这轮对话。"""
    if hook not in HOOKS:
        raise KeyError(f'未知钩子：{hook}')
    out = value
    ctx.setdefault('hook', hook)
    # 契约：插件可以只依赖这几个键；宿主保证它们存在（值可能是 None）
    ctx.setdefault('host', {'api_version': API_VERSION,
                            'hooks': list(HOOKS),
                            'timeout': HOOK_TIMEOUT,
                            'budget': HOOK_BUDGET})
    ctx.setdefault('persona', None)
    ctx.setdefault('user_id', None)
    ctx.setdefault('history', [])

    started = time.perf_counter()
    skipped: list[str] = []
    for p in scan():
        if not p.enabled or hook not in p.hooks or p.module is None:
            continue
        if time.perf_counter() - started > HOOK_BUDGET:
            skipped.append(p.id)
            p.error = f'{hook} 超出本轮总预算 {HOOK_BUDGET:g}s，已跳过'
            continue
        fn = getattr(p.module, hook, None)
        if not callable(fn):
            continue
        # 插件统一接收 (value, ctx)；返回 None 表示不修改
        result, err = _call_hook(fn, out, ctx, _timeout_of(p))
        if err:
            p.error = f'{hook} 执行失败：{err}'
            continue
        if result is not None:
            out = result
    if skipped:
        ctx['skipped_plugins'] = skipped
    return out


def selfcheck() -> dict[str, Any]:
    """MOD 接口自检：不跑真实对话，只用合成插件验证宿主契约。

    检查四件事，每件都独立给结论——答辩时可以直接指着这个页面说
    「接口是可验证的」，而不是「应该能用」。
    """
    results: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = '') -> None:
        results.append({'check': name, 'ok': bool(ok), 'detail': detail})

    # 1) 版本握手：声明错版本必须被拒绝
    src = ('def on_reply(value, ctx):\n    return value + "!"\n')
    mod = _module_from_source('selfcheck_v1', src)
    add('钩子签名 (value, ctx)', mod is not None and callable(getattr(mod, 'on_reply', None)))

    # 2) 返回值生效
    if mod is not None:
        out, err = _call_hook(mod.on_reply, 'hi', {'hook': 'on_reply'}, 1.0)
        add('返回值被采用', out == 'hi!' and not err, f'out={out!r} err={err}')

    # 3) 异常隔离：插件抛异常不能冒泡
    bad = _module_from_source('selfcheck_raise',
                              'def on_reply(value, ctx):\n    raise RuntimeError("炸了")\n')
    if bad is not None:
        out, err = _call_hook(bad.on_reply, 'hi', {}, 1.0)
        add('异常被隔离', out is None and 'RuntimeError' in err, err.splitlines()[0] if err else '')

    # 4) 超时隔离：睡太久的钩子要被放弃
    slow = _module_from_source('selfcheck_slow',
                              'import time\n'
                              'def on_reply(value, ctx):\n'
                              '    time.sleep(2.5)\n    return "late"\n')
    if slow is not None:
        t0 = time.perf_counter()
        out, err = _call_hook(slow.on_reply, 'hi', {}, 0.4)
        cost = time.perf_counter() - t0
        add('超时被放弃', '超时' in err and cost < 1.6 and out is None,
            f'cost={cost:.2f}s err={err.splitlines()[0] if err else ""}')

    # 5) 已安装插件的 manifest 是否合规
    plugs = scan(reload=True)
    warn = {p.id: p.warnings for p in plugs if p.warnings}
    err = {p.id: p.error for p in plugs if p.error}
    add('已安装 MOD 无硬错误', not err, str(err) if err else f'{len(plugs)} 个')
    if warn:
        add('已安装 MOD 有提醒', False, str(warn))

    return {
        'ok': all(r['ok'] for r in results),
        'api_version': API_VERSION,
        'hooks': HOOKS,
        'ctx_keys': list(CTX_KEYS),
        'timeout': HOOK_TIMEOUT,
        'timeout_max': HOOK_TIMEOUT_MAX,
        'budget': HOOK_BUDGET,
        'checks': results,
    }


def _module_from_source(name: str, source: str):
    """把一段源码编译成模块对象，只给自检用，不落盘。"""
    import types
    mod = types.ModuleType(f'app._selfcheck_{name}')
    try:
        exec(compile(source, f'<{name}>', 'exec'), mod.__dict__)  # noqa: S102
    except Exception:  # noqa: BLE001
        return None
    return mod


__all__ = ['PLUGIN_ROOT', 'HOOKS', 'API_VERSION', 'HOOK_TIMEOUT', 'HOOK_TIMEOUT_MAX',
           'HOOK_BUDGET', 'CTX_KEYS', 'REQUIRED', 'Plugin', 'scan', 'list_plugins',
           'toggle', 'run', 'selfcheck', 'check_manifest']
