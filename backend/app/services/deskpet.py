"""桌宠形象层：本地 RuiC-2D 播放器 + 自定义图片 + 默认背景板。

RuiC-2D（github.com/HRuiCcc/RuiC-2D）是独立进程，默认监听 127.0.0.1:8796；
它的 `public/player.html?project=<包名>` 只渲染角色本体、背景透明，
正好可以当全屏底层的 iframe 用（不像它的 demo 落地页那样带一整套网页 UI）。
"""
from __future__ import annotations

import logging

import json
import os
import socket
import subprocess
import sys
import json
import time
from pathlib import Path
from urllib.parse import quote

from app.config import PROJ_DIR

PET_DIR = PROJ_DIR / 'pet'
ASSET_DIR = PET_DIR / 'assets'
STATE_PATH = PROJ_DIR / 'runtime' / 'deskpet.json'
#: RuiC-2D 本体已于 2026-12-01 移出仓库，
#: 正式版只用内置播放器；这里的路径保留只为兼容旧接口，找不到就按「未安装」处理。
LOCAL_REPO = PET_DIR / 'RuiC-2D'
LOCAL_BASE = 'http://127.0.0.1:8796'

#: 正式版把播放器与角色库内置进后端：RuiC-2D 本体已移出仓库，
#: 运行时不再需要它的进程（8796 起不起都不影响桌宠）。
BACKEND_DIR = Path(__file__).resolve().parents[2]
STATIC_DIR = BACKEND_DIR / 'static'
LIVLIV_PLAYER_DIR = STATIC_DIR / 'livliv'
LIVLIV_CHARS_DIR = STATIC_DIR / 'characters'

DEFAULTS = {
    'source': 'auto',          # auto | livliv | ruic2d_local | image | board
    'image': '',               # ASSET_DIR 下的文件名
    'project': 'da-fei-yu-1',  # RuiC-2D 里的形象包
    'character': '1112-398631',  # LivLiv 角色包（characters/<id>.livliv）
    'camera': False,           # 摄像头人脸追踪（桌宠跟着你的脸动）
    'opacity': 0.85,
    'scale': 1.0,
    'bottom': 0.0,             # 距底部（%）
}

#: 按人格分开存（第 8 项：给小霜设的形象不该出现在别的人格里）。
#: 落盘结构 { "defaults": {...}, "personas": { "31": {...} } }，
#: 老版本的扁平结构读进来会自动当成 defaults，不需要迁移脚本。
STATE_VERSION = 2


def _tracking_state() -> dict:
    """追踪就绪检查：播放器要 tracking.js，模型要 mediapipe/face_landmarker.task。"""
    vendor = STATIC_DIR / 'livliv' / 'vendor' / 'livliv' / 'tracking.js'
    task = STATIC_DIR / 'livliv' / 'mediapipe' / 'face_landmarker.task'
    wasm = STATIC_DIR / 'livliv' / 'mediapipe'
    ok = vendor.exists() and task.exists()
    hint = ''
    if not vendor.exists():
        hint = '缺 vendor/livliv/tracking.js（播放器自带的追踪模块）'
    elif not task.exists():
        hint = '缺 mediapipe/face_landmarker.task（把模型放进 backend/static/livliv/mediapipe/）'
    return {
        'ready': bool(ok),
        'vendor': vendor.exists(),
        'task': task.exists(),
        'wasm': wasm.exists(),
        'task_mb': round(task.stat().st_size / 1048576, 2) if task.exists() else 0,
        'hint': hint,
    }


def _read_raw() -> dict:
    try:
        # utf-8-sig：PowerShell 写过的 JSON 会带 BOM，普通 utf-8 解码会整份读不出来
        data = json.loads(STATE_PATH.read_text('utf-8-sig'))
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return {}


def _bucket(data: dict, key: str) -> dict:
    """取出某个桶（defaults 或 personas[<id>]）并补齐默认值。

    人格桶是「默认配置 + 这个人格的差异」，不是只有差异——
    只有差异的话，没单独设过 image 的人格会拿到空图片（踩过一次）。
    """
    if int(data.get('version', 1) or 1) >= STATE_VERSION:
        base = {**DEFAULTS, **(data.get('defaults') or {})}
        if key == 'defaults':
            return base
        personas = data.get('personas') or {}
        return {**base, **(personas.get(str(key)) or {})}
    # 老结构：整个文件就是一份配置
    return {**DEFAULTS, **{k: v for k, v in data.items()
                           if k in DEFAULTS}}


def _read(pid: int | None = None) -> dict:
    data = _read_raw()
    return _bucket(data, 'defaults' if not pid else pid)


def _write(data: dict, pid: int | None = None) -> None:
    """写回某个桶：该人格有的字段覆盖，其余留空继承 defaults。"""
    raw = _read_raw()
    if int(raw.get('version', 1) or 1) < STATE_VERSION:
        raw = {'version': STATE_VERSION, 'defaults': _bucket(raw, 'defaults'),
               'personas': {}}
    raw['version'] = STATE_VERSION
    raw.setdefault('defaults', {**DEFAULTS})
    raw.setdefault('personas', {})
    if not pid:
        raw['defaults'] = {**raw.get('defaults', {}), **data}
    else:
        # 只存和默认值不同的键，文件不至于随人格数量膨胀
        diff = {k: v for k, v in data.items() if raw['defaults'].get(k) != v}
        raw['personas'][str(pid)] = diff
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(STATE_PATH)


def forget(pid: int) -> bool:
    """删掉一个人格的桌宠配置。

    否则 SQLite 复用了这个 id 的新人格会直接继承旧形象/摄像头开关。
    """
    raw = _read_raw()
    personas = raw.get('personas') or {}
    key = str(pid)
    if key not in personas:
        return False
    personas.pop(key, None)
    raw['personas'] = personas
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(STATE_PATH)
    return True



def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def installed() -> bool:
    return (LOCAL_REPO / 'server.mjs').exists()


def running() -> bool:
    return _port_open('127.0.0.1', 8796)


def player_url(project: str = '') -> str:
    """指到「同源反代」而不是直连 8796：跨源 iframe 在 Edge 里会被画成深底，
    整片聊天区变灰（用户报的「朦胧」）。反代之后同源、还能在控制台里调试。"""
    project = project or DEFAULTS['project']
    return (f'/api/deskpet/pet/public/player.html?project={quote(project)}'
            f'&bg=transparent')


def livliv_dir() -> Path:
    """角色库目录：内置到 backend/static/characters（老仓库布局作兜底）。"""
    if LIVLIV_CHARS_DIR.exists():
        return LIVLIV_CHARS_DIR
    return LOCAL_REPO / 'characters'


def player_ready() -> bool:
    """内置播放器是否就绪（h5 + 运行时都在）。"""
    return ((LIVLIV_PLAYER_DIR / 'livliv.html').exists()
            and (LIVLIV_PLAYER_DIR / 'vendor' / 'livliv' / 'index.js').exists())


def livliv_installed(character: str = '') -> bool:
    """角色包在不在（<characters>/<id>.livliv）。"""
    name = character or DEFAULTS['character']
    return (livliv_dir() / f'{name}.livliv').is_file()


def livliv_url(character: str = '', camera: bool = False) -> str:
    """LivLiv 播放页（同源反代）。

    chrome=0 隐藏它自己的工具条与角色库侧栏，只留画布；
    bg=transparent 让整页透明，聊天页的纸色透上来；
    cam=1 让播放页自己把摄像头追踪打开（chrome=0 下它自己的按钮是隐藏的）。
    """
    name = character or DEFAULTS['character']
    url = (f'/api/deskpet/livliv/livliv.html?id={quote(name)}'
           f'&chrome=0&bg=transparent')
    return url + ('&cam=1' if camera else '')


# 用户把角色包丢在这三个目录里，点「选 LivLiv 角色」时自动收进来（第 5 条）
def import_roots():
    """各盘符根目录下的 livliv 目录（外部素材约定位置，不是项目路径）。"""
    roots = []
    for letter in 'CDEFGHIJKLMNOPQRSTUVWXYZ':
        base = Path(f'{letter}:/livliv')
        try:
            if base.is_dir():
                roots.append(str(base))
        except OSError:
            continue
    return roots


IMPORT_ROOTS = import_roots()


def _index_path() -> Path:
    return livliv_dir() / 'index.json'


def _read_index() -> list[dict]:
    try:
        raw = json.loads(_index_path().read_text('utf-8'))
        return [c for c in raw if isinstance(c, dict) and c.get('id')]
    except Exception:  # noqa: BLE001
        return []


def _write_index(items: list[dict]) -> None:
    _index_path().write_text(
        json.dumps(items, ensure_ascii=False, indent=2) + '\n', 'utf-8')



def _cover_dir() -> Path:
    """角色封面目录：/characters/cover-small/<id>.webp（前端 charCover() 直接取这个地址）"""
    d = livliv_dir() / 'cover-small'
    d.mkdir(parents=True, exist_ok=True)
    return d


def _pack_meta(pack: Path) -> dict:
    """读 .livliv（本质是 zip）：取 model.json 里的 name，把 avatar.webp 抽成封面。

    用户 11-18 报的第 3 条：从 livliv.ai 下载的角色包在选角列表里只显示编号、
    没有设计时起的名字，也没有形象图。其实包里两样都有，只是导入时没读。
    """
    import zipfile

    out = {'name': '', 'cover': False}
    try:
        with zipfile.ZipFile(pack) as z:
            names = set(z.namelist())
            if 'model.json' in names:
                try:
                    mj = json.loads(z.read('model.json').decode('utf-8'))
                    nm = str(mj.get('name') or '').strip()
                    if nm:
                        out['name'] = nm
                except Exception as exc:
                    logging.getLogger(__name__).debug('忽略异常：exc', exc)
            for cand in ('avatar.webp', 'cover.webp', 'thumbnail.webp', 'preview.webp'):
                if cand in names:
                    data = z.read(cand)
                    if data:
                        (_cover_dir() / (pack.stem + '.webp')).write_bytes(data)
                        out['cover'] = True
                    break
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return out


def _refresh_pack(index: list[dict]) -> list[str]:
    """把 index 里那些「名字还是编号」的条目补上真名和封面（含历史导入的）"""
    changed: list[str] = []
    for row in index:
        cid = str(row.get('id') or '')
        if not cid:
            continue
        pack = livliv_dir() / (cid + '.livliv')
        if not pack.exists():
            continue
        need_name = str(row.get('name') or '') in ('', cid)
        need_cover = not (_cover_dir() / (cid + '.webp')).exists()
        if not (need_name or need_cover):
            continue
        meta = _pack_meta(pack)
        if need_name and meta.get('name'):
            row['name'] = meta['name']
            changed.append(cid)
        elif need_name and not meta.get('name'):
            pass
    return changed


def scan_livliv(roots: list[str] | None = None) -> dict:
    """第 5 条：把用户丢在各盘符根目录 livliv 里的角色包收进来。

    用「搬」不用「复制」：一个角色包几百 MB，而且用户的意图本来就是
    「放这儿，系统自己管」。已经在库里的不动（同名同大小算已导入），
    同名不同大小也不覆盖 —— 不替用户决定用哪个版本。
    """
    import shutil

    target = livliv_dir()
    target.mkdir(parents=True, exist_ok=True)
    cand_roots = [Path(r) for r in (roots or IMPORT_ROOTS)]
    index = _read_index()
    have = {str(c.get('id')) for c in index}
    imported: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []
    seen = 0
    for base in cand_roots:
        if not base.is_dir():
            missing.append(str(base))
            continue
        for src in sorted(base.rglob('*.livliv')):
            seen += 1
            cid = src.stem
            dest = target / f'{cid}.livliv'
            try:
                if dest.exists():
                    if cid not in have:
                        meta = _pack_meta(dest)
                        index.append({'id': cid, 'name': (meta.get('name') or cid)})
                        have.add(cid)
                    skipped.append(cid)
                    continue
                shutil.move(str(src), str(dest))
                if cid not in have:
                    meta = _pack_meta(dest)
                    index.append({'id': cid, 'name': (meta.get('name') or cid)})
                    have.add(cid)
                imported.append(cid)
            except OSError as exc:
                skipped.append(f'{cid}（{exc}）')
    # 库里已有 .livliv 但没登记的，一并补进 index（以前手工丢进去的那些）
    for f in sorted(target.glob('*.livliv')):
        if f.stem not in have:
            meta = _pack_meta(f)
            index.append({'id': f.stem, 'name': (meta.get('name') or f.stem)})
            have.add(f.stem)
            imported.append(f.stem + '（补登记）')
    # 历史导入的条目：名字还是编号、或者没有封面的，这次一并补齐
    fixed = _refresh_pack(index)
    imported.extend([c + '（补名字）' for c in fixed])
    if imported:
        _write_index(index)
    return {'ok': True, 'scanned': seen, 'imported': imported,
            'skipped': skipped, 'missing_roots': missing,
            'characters': characters()}


def characters() -> list[dict]:
    """已入册的 LivLiv 角色（读 characters/index.json，坏文件就当空）。"""
    try:
        raw = json.loads((livliv_dir() / 'index.json').read_text('utf-8'))
        return [{'id': str(c.get('id')), 'name': c.get('name') or c.get('id'),
                 'credit': c.get('credit') or ''}
                for c in raw if isinstance(c, dict) and c.get('id')]
    except Exception:  # noqa: BLE001
        return []


def projects() -> list[dict]:
    """本地已导出的形象包（projects/<id>/rig.json 存在才算）。"""
    out: list[dict] = []
    root = LOCAL_REPO / 'projects'
    if not root.exists():
        return out
    for p in sorted(root.iterdir()):
        if (p / 'rig.json').exists():
            out.append({'id': p.name,
                        'has_built': (p / 'built' / 'layers.json').exists()})
    return out


def _node_bin() -> str:
    """找一个能跑 server.mjs 的 node。优先用环境变量，其次 PATH，最后用 DSH 自带运行时。"""
    for env in ('RUI_2D_NODE', 'NODE_BIN'):
        cand = os.environ.get(env, '')
        if cand and Path(cand).exists():
            return cand
    import shutil
    found = shutil.which('node')
    if found:
        return found
    fallback = Path(os.environ.get('USERPROFILE', '')) / '.dsh' / 'dsh-runtimes' / \
        'dsh-primary-runtime' / 'dependencies' / 'node' / 'bin' / 'node.exe'
    return str(fallback)


_PY_CACHE: dict = {}


def _python_bin() -> str:
    """给 RuiC-2D 找一个真有 PIL/numpy/cv2 的 python。

    它的 editor 用 `YOUXING_PYTHON || 'python3'` 跑 tools/pipeline.py，
    而 Windows 上 `python3.exe` 往往只是商店存根（spawn 出去立刻失败，
    前端只能看到 Failed to fetch）。这里优先用后端自己的解释器
    （实测 anaconda 3.12 三个包都有），并当场验证一次再返回。
    """
    if _PY_CACHE.get('exe'):
        return _PY_CACHE['exe']
    # 第 9 条：不再把 anaconda 的绝对路径写死。顺序是「用户指定 → 后端自己
    # → 项目内 venv → PATH 里能找到的 python」，换机器照常工作。
    import shutil as _shutil
    cands = [os.environ.get('RUI_2D_PYTHON', ''), sys.executable,
             str(PROJ_DIR / 'env-voxcpm' / 'Scripts' / 'python.exe'),
             _shutil.which('python') or '', _shutil.which('python3') or '']
    for cand in cands:
        if not cand or not Path(cand).exists():
            continue
        try:
            r = subprocess.run([cand, '-c', 'import PIL, numpy, cv2; print("ok")'],
                               capture_output=True, text=True, timeout=25,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except Exception:  # noqa: BLE001
            continue
        if 'ok' in (r.stdout or ''):
            _PY_CACHE['exe'] = cand
            _PY_CACHE['detail'] = f'PIL/numpy/cv2 就绪：{cand}'
            return cand
    _PY_CACHE['exe'] = ''
    _PY_CACHE['detail'] = '没找到同时有 PIL/numpy/cv2 的 python，编辑器会做不出形象'
    return ''


def start_server(timeout: float = 15.0) -> dict:
    """拉起本地 RuiC-2D（已在跑就直接返回）。失败不抛，把原因写进 hint。"""
    if running():
        return {'ok': True, 'already': True, 'message': 'RuiC-2D 已在运行'}
    if not installed():
        return {'ok': False, 'message': '还没下载 RuiC-2D：pet/RuiC-2D 里没有 server.mjs'}
    node = _node_bin()
    if not Path(node).exists():
        return {'ok': False, 'message': f'找不到 node：{node}'}
    env = dict(os.environ)
    py = _python_bin()
    if py:
        # 不注入的话 server.mjs 会去 spawn 商店存根的 python3
        env['YOUXING_PYTHON'] = py
        env['PATH'] = str(Path(py).parent) + os.pathsep + env.get('PATH', '')
    # pipeline 会往 stdout 打中文（部件名）。Windows 默认 cp936，
    # 遇到 '˚'/'˫' 这类字符直接 UnicodeEncodeError，前端看到的是乱码或 Failed to fetch。
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    kwargs: dict = {'cwd': str(LOCAL_REPO), 'stdout': subprocess.DEVNULL,
                    'stderr': subprocess.DEVNULL, 'env': env}
    if sys.platform == 'win32':
        kwargs['creationflags'] = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    try:
        subprocess.Popen([node, 'server.mjs'], **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'message': f'启动失败：{exc}'}
    deadline = time.time() + timeout
    while time.time() < deadline:
        if running():
            return {'ok': True, 'message': 'RuiC-2D 已启动',
                    'python': py or '', 'python_ok': bool(py)}
        time.sleep(0.4)
    return {'ok': False, 'message': '等不到 8796 端口：node 版本要 20+，或用系统的 启动RuiC-2D.command',
            'python': py or ''}


def status(persona_id: int | None = None) -> dict:
    data = _read(persona_id)
    inst, run = installed(), running()
    image = data.get('image') or ''
    proj = data.get('project') or DEFAULTS['project']
    char = data.get('character') or DEFAULTS['character']
    has_char = livliv_installed(char)
    ready = player_ready()
    hint = ''
    src = data['source']
    # 正式版只有两条来源：LivLiv 角色包、我的图。
    # 老配置里的 ruic2d_* 一律并到 auto 的语义（有包用包、没包用图）。
    if src in ('auto', 'ruic2d_online', 'ruic2d_local'):
        src = 'livliv' if (has_char and ready) else ('image' if image else 'board')
        if src == 'board':
            hint = ('播放器还没就绪：backend/static/livliv 缺文件'
                    if not ready else '还没有形象：选一个 LivLiv 角色，或传一张自己的图')

    if src == 'livliv':
        if has_char and ready:
            url, kind = livliv_url(char, bool(data.get('camera'))), 'livliv'
        else:
            kind, url = 'board', ''
            hint = ('播放器还没就绪：backend/static/livliv 缺文件' if not ready
                    else '这个角色包没装好：点「选 LivLiv 角色」重新选')
    elif src == 'image' and image:
        url, kind = f'/api/deskpet/image/{quote(image)}', 'image'
    else:
        kind, url = 'board', ''

    return {
        'persona_id': persona_id or 0,
        'source': src,
        'requested_source': data['source'],
        'kind': kind,                      # livliv | image | board
        'url': url,
        'hint': hint,
        'installed': inst,
        'running': run,
        'player_ready': ready,
        'repo_path': str(LOCAL_REPO) if inst else '',
        'project': proj,
        'projects': projects(),
        'character': char,
        'characters': characters(),
        'livliv_installed': has_char,
        'camera': bool(data.get('camera')),
        'tracking': _tracking_state(),
        'editor_url': '',
        'image': image,
        'images': sorted(p.name for p in ASSET_DIR.glob('*') if p.is_file())
        if ASSET_DIR.exists() else [],
        'opacity': data['opacity'],
        'scale': data['scale'],
        'bottom': data['bottom'],
        'checked_at': time.strftime('%H:%M:%S'),
    }


def save(persona_id: int | None = None, **kw) -> dict:
    data = _read(persona_id)
    for k in ('source', 'image', 'project', 'character', 'camera',
              'opacity', 'scale', 'bottom'):
        if k in kw and kw[k] is not None:
            data[k] = kw[k]
    _write(data, persona_id)
    # 一个角色包只归一个人：选走之后，从别人名下清掉同一个 character，
    # 否则会出现「小霜换成了真善美的书虫」这种交叉。
    char = data.get('character')
    if persona_id and data.get('source') == 'livliv' and char:
        raw = _read_raw()
        changed = False
        for key, entry in (raw.get('personas') or {}).items():
            if str(key) != str(persona_id) and isinstance(entry, dict) and entry.get('character') == char:
                entry.pop('character', None)
                changed = True
        if changed:
            STATE_PATH.write_text(json.dumps(raw, ensure_ascii=False, indent=1) + '\n', 'utf-8')
    return status(persona_id)


def save_image(filename: str, content: bytes, persona_id: int | None = None) -> dict:
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    ext = Path(filename).suffix.lower() or '.png'
    if ext not in ('.png', '.jpg', '.jpeg', '.webp', '.gif'):
        raise ValueError('只支持 PNG / JPG / WEBP / GIF')
    name = f'pet_{int(time.time())}{ext}'
    (ASSET_DIR / name).write_bytes(content)
    data = _read(persona_id)
    data['image'] = name
    # 传了图就立刻看到它（否则 auto 会继续用 RuiC-2D，用户会以为没生效）
    data['source'] = 'image'
    _write(data, persona_id)
    return status(persona_id)


def image_path(name: str) -> Path:
    p = (ASSET_DIR / Path(name).name).resolve()
    if ASSET_DIR.resolve() not in p.parents:
        raise FileNotFoundError(name)
    return p


def install_pack(filename: str, content: bytes) -> dict:
    """把用户上传的 .livliv / zip 收进角色库，并写进 index.json。

    .livliv 本质是 zip；必须有 model.json，否则播放器打不开。文件名只用来
    生成 id，真实名字仍从包里 model.json 的 name 取。
    """
    import io
    import re
    import zipfile

    if not content:
        raise ValueError('空文件')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names = z.namelist()
            if 'model.json' not in names and not any(n.endswith('/model.json') for n in names):
                raise ValueError('这个包里没有 model.json，不是角色包')
    except zipfile.BadZipFile as exc:
        raise ValueError('不是有效的 .livliv / zip') from exc

    stem = (Path(filename or 'pack').stem or 'pack')
    cid = re.sub(r'[^0-9A-Za-z_\-\u4e00-\u9fa5]+', '-', stem).strip('-')[:40] or f'imp-{int(time.time())}'
    root = livliv_dir()
    root.mkdir(parents=True, exist_ok=True)
    target = root / f'{cid}.livliv'
    n = 2
    while target.exists():
        cid2 = f'{cid}-{n}'
        target = root / f'{cid2}.livliv'
        n += 1
    if target.stem != cid:
        cid = target.stem
    target.write_bytes(content)

    meta = _pack_meta(target)
    name = str(meta.get('name') or cid)
    items = _read_index()
    items = [row for row in items if str(row.get('id')) != cid]
    items.append({'id': cid, 'name': name, 'credit': '本地导入'})
    _write_index(items)
    return {'id': cid, 'name': name, 'count': len(items)}
