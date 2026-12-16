"""云 GPU 选型服务：筛选、排序、自检、SSH 指令解析。

背景：VoxCPM2 需要约 5.5GB 显存，本机 4GB 装不下会走 PCIe，
实测慢到 46 秒一句（详见 voxcpm_bench 的结果）。所以要引导用户去租云 GPU。

**这个模块刻意不做的事**：
  - 不聚合「实时」库存。各平台没有公开 API，要登录态、要反爬，
    平台改一次就得重写。改为内置价格表 + 采集时间戳 + 一键跳转平台，
    让用户在自己看得见的地方确认真实价格与库存。
  - 不碰支付。代收代付需要商户资质，且等于转售云服务，
    平台涨价/宕机/封号的风险都会落到我们头上。改为引导用户自行下单。
"""
from __future__ import annotations

import logging

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

#: 模型权重搬运总量（GB）。4.3GB 权重 × 118 步 ≈ 507GB —— 这是速度的决定因素。
#: 实测依据：本机 4.3GB ÷ PCIe 10GB/s = 0.43 秒/步，与实测 0.39 秒/步 吻合（误差 10%）。
TOTAL_TRAFFIC_GB = 507.0
#: 参考语句的音频时长（秒），用于把带宽换算成"算一句要多久"
REF_AUDIO_SECONDS = 3.2

CATALOG = Path(__file__).resolve().parents[1] / 'data' / 'gpu_catalog.json'
RUNTIME = Path(__file__).resolve().parents[2] / 'uploads' / 'gpu_market_state.json'

#: 可获取程度 -> 排序用的分值
AVAILABILITY_LEVEL = {
    '充足': 3,
    '紧张': 2,
    '未知': 1,
    '已满': 0,
}


def _load() -> dict:
    return json.loads(CATALOG.read_text(encoding='utf-8'))


def _runtime() -> dict:
    """人工刷新覆盖的价格/库存（不动静态目录文件）。

    为什么分开存：静态文件是版本管理的"基准数据"，
    而刷新结果是一次性的、会过期的，混在一起会把基准数据搞脏。
    """
    if RUNTIME.is_file():
        try:
            return json.loads(RUNTIME.read_text(encoding='utf-8'))
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return {'refreshed_at': '', 'overrides': {}, 'errors': []}


def _overrides() -> dict:
    return _runtime().get('overrides', {})


def _offer_key(platform_key: str, card_id: str) -> str:
    return f'{platform_key}|{card_id}'


# --------------------------------------------------------------------------
# 本地 GPU 自检
# --------------------------------------------------------------------------
def check_local_gpu() -> dict:
    """本机能不能扛住 VoxCPM2。

    判据是**显存够不够装下模型**，不是算力。
    装不下时每步都要把权重从内存搬进显存，实测会慢 60-100 倍。
    """
    req = _load()['requirement']
    need = req['model_vram_gb']
    floor = req.get('min_vram_for_model_gb', 8)
    out: dict = {
        'available': False,
        'need_vram_gb': need,
        'min_vram_gb': floor,
        'verdict': 'unknown',
    }
    try:
        import torch
    except Exception:
        out['verdict'] = 'no_torch'
        out['message'] = '没有装 PyTorch，无法检测本机显卡'
        return out

    out['cuda_available'] = bool(torch.cuda.is_available())
    if not torch.cuda.is_available():
        out['verdict'] = 'no_cuda'
        out['message'] = '本机没有可用的 NVIDIA 显卡（或驱动/CUDA 不可用），只能走云端'
        return out

    p = torch.cuda.get_device_properties(0)
    vram = p.total_memory / 1024 ** 3
    out.update({
        'name': p.name,
        'vram_gb': round(vram, 1),
        'compute': f'{p.major}.{p.minor}',
    })
    # 留一点余量：权重之外还要装激活值和 KV 缓存
    if vram >= need * 1.15:
        out['available'] = True
        out['verdict'] = 'ok'
        out['message'] = f'{p.name}（{vram:.1f}GB）能装下 VoxCPM2，可直接本地使用'
    elif vram >= floor:
        out['verdict'] = 'tight'
        out['message'] = (f'{p.name}（{vram:.1f}GB）勉强够，但余量很小，'
                          f'可能会变慢；建议优先云端')
    else:
        out['verdict'] = 'insufficient'
        out['message'] = (
            f'{p.name} 只有 {vram:.1f}GB，装不下 VoxCPM2（需要约 {need:.1f}GB）。'
            f'强行本地跑会让每步都走 PCIe，实测慢约 60 倍（46 秒一句）。建议用云端 GPU。')
    return out


# --------------------------------------------------------------------------
# 推荐列表
# --------------------------------------------------------------------------
@dataclass
class Offer:
    platform: str
    platform_key: str
    card_id: str
    card_name: str
    vram_gb: int
    bandwidth_gbs: int
    price_per_hour: float
    availability: str
    url: str
    source: str
    free: bool = False
    quota: str = ''
    cond: str = ''

    def to_dict(self) -> dict:
        # 一句 3.2 秒的话要多久：总搬运量 ÷ 带宽
        est = TOTAL_TRAFFIC_GB / self.bandwidth_gbs if self.bandwidth_gbs else 0
        return {
            'platform': self.platform,
            'platform_key': self.platform_key,
            'card_id': self.card_id,
            'card_name': self.card_name,
            'vram_gb': self.vram_gb,
            'bandwidth_gbs': self.bandwidth_gbs,
            'price_per_hour': self.price_per_hour,
            'price_label': '免费额度' if self.free else f'¥{self.price_per_hour:.2f}/时',
            'availability': self.availability,
            'availability_level': AVAILABILITY_LEVEL.get(self.availability, 1),
            'url': self.url,
            'source': self.source,
            'free': self.free,
            'quota': self.quota,
            'condition': self.cond,
            'est_seconds': round(est, 2),
            'realtime': est < REF_AUDIO_SECONDS,
        }


def _collect(data: dict) -> list[Offer]:
    cards = {c['id']: c for c in data['cards']}
    req = data['requirement']
    ov = _overrides()
    out: list[Offer] = []

    def mk(platform, pkey, card_id, price, avail, url, src,
           free=False, quota='', cond='') -> Offer | None:
        c = cards.get(card_id)
        if not c:
            return None
        # 硬性筛选：显存区间 + 带宽下限
        if not (req['min_vram_gb'] <= c['vram_gb'] <= req['max_vram_gb']):
            return None
        if c['bandwidth_gbs'] < req['min_bandwidth_gbs']:
            return None
        # 人工刷新过的值优先
        o = ov.get(_offer_key(pkey, card_id)) or {}
        return Offer(
            platform=platform, platform_key=pkey, card_id=card_id,
            card_name=c['name'], vram_gb=c['vram_gb'],
            bandwidth_gbs=c['bandwidth_gbs'],
            price_per_hour=float(o.get('price_per_hour', price)),
            availability=str(o.get('availability', avail)),
            url=url, source=src, free=free, quota=quota, cond=cond,
        )

    for o in data['offers']:
        x = mk(o['platform'], o['platform_key'], o['card_id'],
               o['price_per_hour'], o.get('availability', '未知'),
               o['url'], o.get('source', ''))
        if x:
            out.append(x)

    for f in data.get('free_tiers', []):
        x = mk(f['platform'], f['platform_key'], f['card_id'], 0,
               f.get('availability', '未知'), f['url'], f.get('source', ''),
               free=True, quota=f.get('quota', ''), cond=f.get('condition', ''))
        if x:
            out.append(x)

    # 免费额度优先：花钱之前先看有没有不要钱的
    out.sort(key=lambda o: (0 if o.free else 1, o.price_per_hour,
                            -AVAILABILITY_LEVEL.get(o.availability, 1)))
    return out


def recommend() -> dict:
    """返回筛选 + 排序后的推荐列表。

    排序规则（用户明确要求的「低价高数量优先」）：
      1. 免费额度永远排最前
      2. 再按价格从低到高
      3. 同价位按可获取程度从高到低
    """
    data = _load()
    offers = _collect(data)
    rt = _runtime()
    return {
        'updated_at': data.get('updated_at', ''),
        'refreshed_at': rt.get('refreshed_at', ''),
        'stale': _is_stale(rt.get('refreshed_at') or data.get('updated_at', '')),
        'refresh_errors': rt.get('errors', []),
        'requirement': data['requirement'],
        'count': len(offers),
        'items': [o.to_dict() for o in offers],
        'free_tiers': [o.to_dict() for o in offers if o.free],
        'platforms': data.get('platforms', []),
    }


def _is_stale(stamp: str) -> bool:
    """数据是否已过期（超过 30 天就提醒用户刷新）。"""
    try:
        y, m, d = (int(x) for x in stamp[:10].split('-'))
        return (date.today() - date(y, m, d)).days > 30
    except Exception:
        return True


# --------------------------------------------------------------------------
# 手动刷新（尽力而为，失败就保留旧值）
# --------------------------------------------------------------------------
#: 各平台的价格抓取器。
#: 目前都是"未实现"——各平台市场页是 JS 渲染的、且要登录，
#: 静态抓取拿不到。保留这个扩展点：以后哪个平台开放了接口，
#: 在这里加一个函数即可，不用改上层逻辑。
SCRAPERS: dict[str, callable] = {}


def refresh(platforms: list[str] | None = None) -> dict:
    """按用户要求重新抓一次价格。

    抓不到的平台**保留旧值并把失败原因如实回报**，
    绝不用"猜"的数据覆盖已知价格。
    """
    data = _load()
    known = {p['key'] for p in data.get('platforms', [])}
    want = [p for p in (platforms or sorted(known)) if p in known]

    overrides: dict = dict(_overrides())
    ok: list[str] = []
    errors: list[str] = []
    for key in want:
        fn = SCRAPERS.get(key)
        if fn is None:
            errors.append(f'{key}：该平台未开放价格接口，已保留上次采集的价格')
            continue
        try:
            got = fn()
            for card_id, info in (got or {}).items():
                k = _offer_key(key, card_id)
                overrides[k] = {**overrides.get(k, {}), **info}
            ok.append(key)
        except Exception as exc:  # noqa: BLE001
            errors.append(f'{key}：刷新失败 {type(exc).__name__}: {str(exc)[:80]}')

    state = {
        'refreshed_at': date.today().isoformat(),
        'overrides': overrides,
        'errors': errors,
    }
    RUNTIME.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                       encoding='utf-8')
    return {'refreshed_at': state['refreshed_at'], 'ok': ok, 'errors': errors}


# --------------------------------------------------------------------------
# SSH 指令解析
# --------------------------------------------------------------------------
#: 主机与用户：允许 user@host 或裸 host
_RE_SSH_HOST = re.compile(r'(?:(?P<user>[\w.\-]+)@)?(?P<host>[A-Za-z0-9][\w.\-]*)')
#: 端口：-p 形式，或 :端口 形式
_RE_SSH_PORT = re.compile(r'(?:-p\s+|:)(\d{2,5})\b')


def parse_ssh(command: str) -> dict:
    """把用户从平台复制来的 ssh 指令拆成主机/端口/用户。

    为什么要做这个：让用户分别填三个字段，出错率很高。
    平台页面上能一键复制的就是这一整行，直接粘进来自动拆最省事。

    实际收到的写法五花八门，所以**不强求固定格式**：
        ssh -p 35271 root@connect.westb.seetacloud.com
        ssh root@1.2.3.4 -p 2222          （端口在后面）
        root@1.2.3.4:2222                 （冒号形式）
        root@example.com                  （省略端口，默认 22）
        ssh -i key.pem -p 2222 ubuntu@1.2.3.4
    """
    raw = (command or '').strip()
    if not raw:
        return {'ok': False, 'message': '请粘贴平台上复制的 SSH 登录指令'}

    # 顺序很重要：**先从原文取端口，再清理字符串**。
    # 反过来做的话，"-p 2222" 已经被删掉，端口就只能取到默认值 22。
    mp = _RE_SSH_PORT.search(raw)

    # 清理：整段删掉选项及其取值，免得被当成主机名。
    # 注意要连值一起删（"-p 22" 而不是只删 "-p"），
    # 否则剩下的数字或选项字母会被当成主机名
    # （踩过两次：ssh -p 35271 root@host 解析出主机名是 "p"）。
    cleaned = re.sub(r'-i\s+\S+', ' ', raw)
    cleaned = re.sub(r'-p\s+\d+', ' ', cleaned)
    cleaned = re.sub(r'\bssh\b', ' ', cleaned, count=1)

    m = _RE_SSH_HOST.search(cleaned)
    if not m or not m.group('host'):
        return {
            'ok': False,
            'message': '没看懂这条指令，它应该长这样：ssh -p 35271 root@connect.xxx.com',
        }

    port = int(mp.group(1)) if mp else 22
    if not 1 <= port <= 65535:
        return {'ok': False, 'message': f'端口号 {port} 不合法'}

    return {
        'ok': True,
        'host': m.group('host'),
        'port': port,
        'user': m.group('user') or 'root',
    }
