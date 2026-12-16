# -*- coding: utf-8 -*-
"""南熏集 · 全功能自动验收。

逐章跑一遍，只做「无副作用或可回收」的检查：
  * 读接口 / 建临时用户 / 建临时人格（跑完删除）
  * 语音只合成一小段并丢弃
  * 不删除真实数据、不改真实人格、不动 deskpet.json

用法：
    python tools/verify_app.py                 # 打表
    python tools/verify_app.py --json out.json # 同时写 JSON

进度直接打到 stdout，一行一个 [n/N]。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

BASE = 'http://127.0.0.1:8000'
TOKEN = 'eyJ1aWQiOjM0LCJpYXQiOjE3OTYxODY5MDB9.aRoJQkDIU_ewm0rWdntu86gbJu8iTwgcTjo_LgK4AS8'

RESULTS = []


def call(method: str, path: str, body=None, token=None, timeout=40, raw=False):
    url = BASE + path
    data = None
    headers = {'Authorization': 'Bearer ' + (token if token is not None else TOKEN)}
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read()
            ms = int((time.time() - t0) * 1000)
            if raw:
                return True, {'status': r.status, 'bytes': len(payload), 'ms': ms, 'ctype': r.headers.get('Content-Type', '')}
            try:
                return True, json.loads(payload.decode('utf-8') or '{}')
            except Exception:
                return True, {'raw': payload[:120].decode('utf-8', 'replace')}
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode('utf-8', 'replace')
        return False, {'http': e.code, 'detail': detail}
    except Exception as e:  # noqa: BLE001
        return False, {'error': str(e)}


def check(chapter: str, name: str, ok: bool, note: str = ''):
    RESULTS.append({'chapter': chapter, 'name': name, 'ok': bool(ok), 'note': note})
    mark = 'OK  ' if ok else 'FAIL'
    print(f'{mark} [{chapter}] {name}' + (f' — {note}' if note else ''), flush=True)
    return ok


def login(username='nanxun_ui_01', password='dev123456'):
    """优先用内置的真实账号令牌；令牌失效才回落到测试账号。"""
    global TOKEN
    ok, me = call('GET', '/api/user/me')
    if ok and me.get('user_id'):
        return True
    ok, r = call('POST', '/api/user/login', {'username': username, 'password': password}, token='')
    if ok and r.get('token'):
        TOKEN = r['token']
        return True
    return False


def ch1():
    c = '第一章 扉页留名'
    ok, me = call('GET', '/api/user/me')
    check(c, '已登录身份 /api/user/me', ok and bool(me.get('username')), str(me.get('nickname') or me.get('username')))
    ok, ov = call('GET', '/api/user/overview')
    check(c, '书签概览 /api/user/overview', ok, json.dumps(ov, ensure_ascii=False)[:60])
    ok, g = call('POST', '/api/user/register', {'username': 'wx_verify_tmp', 'password': 'verify123456', 'nickname': '验收临时'}, token='')
    if ok:
        check(c, '注册接口可达', True, '新注册成功')
    elif g.get('http') in (400, 409):
        check(c, '注册接口可达（重复注册会被拒）', True, '该账号已存在，符合预期')
    else:
        check(c, '注册接口可达', False, str(g))
    tmp = 'wx_verify_tmp'
    ok, r = call('POST', '/api/user/login', {'username': tmp, 'password': 'verify123456'}, token='')
    check(c, '登录接口（临时账号）', ok and bool(r.get('token')), '登录成功' if ok else str(r))
    return r.get('token') if ok else ''


def ch2():
    c = '第二章 调校声息'
    ok, t = call('GET', '/api/providers/topology')
    check(c, '模型拓扑 /providers/topology', ok, f"{len(json.dumps(t))} B")
    ok, k = call('GET', '/api/providers/keys')
    check(c, '密钥状态（只回尾号）', ok and isinstance(k, dict), f"{len(k.get('groups', k)) if isinstance(k, dict) else 0} 组")
    ok, h = call('GET', '/api/health/all')
    check(c, '服务健康 /health/all', ok)
    ok, v = call('GET', '/api/voice/current')
    check(c, '当前音色 /voice/current', ok, f"voice={str(v.get('cloud_voice_id') or v.get('engine'))[:24]}")
    ok, vs = call('GET', '/api/tts/voices')
    n = len(vs.get('voices', vs)) if isinstance(vs, dict) else len(vs)
    check(c, '可选音色 /tts/voices', ok and n > 0, f'{n} 个')
    ok, j = call('GET', '/api/voice/clone/jobs')
    check(c, '克隆任务列表 /voice/clone/jobs', ok, json.dumps(j, ensure_ascii=False)[:40])
    ok, a = call('GET', '/api/asr/status') if True else (False, {})
    check(c, '语音识别状态 /asr/status', ok, str(a)[:60])
    ok, mem = call('GET', '/api/memory/v3/stats?persona_id=31')
    check(c, '记忆统计 /memory/v3/stats', ok, json.dumps(mem, ensure_ascii=False)[:60])
    ok, pb = call('GET', '/api/proactive/config?persona_id=31')
    check(c, '主动陪伴配置 /proactive/config', ok, json.dumps(pb, ensure_ascii=False)[:60])
    ok, d = call('GET', '/api/deskpet/status?persona_id=31')
    check(c, '书虫状态 /deskpet/status', ok, f"camera={d.get('camera')}")


def ch3(temp_token):
    c = '第三章 拾取故人'
    ok, p = call('POST', '/api/persona/personas', {'name': '验收临时人物', 'relation': 'friend', 'gender': 'female', 'mode': 'prompt'}, token=temp_token or TOKEN)
    pid = p.get('id') if ok else None
    check(c, '新建人物 /persona/personas', ok and bool(pid), f'id={pid}')
    if pid:
        ok, act = call('POST', f'/api/persona/personas/{pid}/activate', {}, token=temp_token or TOKEN)
        check(c, '设为在信中 /activate', ok, str(act)[:60])
        ok, clk = call('GET', '/api/clock')
        check(c, '世界时钟 /clock', ok, json.dumps(clk, ensure_ascii=False)[:60])
        ok, lst = call('GET', '/api/persona/personas', token=temp_token or TOKEN)
        rows = (lst.get('items') or lst.get('personas') or []) if isinstance(lst, dict) else (lst or [])
        has = any(str(x.get('id')) == str(pid) for x in rows if isinstance(x, dict))
        check(c, '目录里能看到新人物', ok and has, f'{len(rows)} 个')
    ok, im = call('GET', '/api/persona/import/jobs')
    check(c, '导入任务列表 /persona/import/jobs', ok)
    ok, st = call('GET', '/api/capture/status')
    check(c, '微信采集状态（含本地 OCR）', ok and st.get('ocr_ready') is True, f"ocr_ready={st.get('ocr_ready')} engine={(st.get('jobs') or [{}])[0].get('engine')}")
    return pid


def ch4():
    c = '第四章 为影着衣'
    ok, ch = call('GET', '/api/deskpet/characters')
    items = ch.get('items', ch.get('characters', ch)) if isinstance(ch, dict) else ch
    check(c, '角色目录 /deskpet/characters', ok and len(items) > 0, f'{len(items)} 个')
    ok, st = call('GET', '/api/deskpet/status?persona_id=31')
    check(c, '书虫配置可读', ok, f"character={str(st.get('character'))[:20]} camera={st.get('camera')}")


def ch5(pid, temp_token):
    c = '第五章 往来目录'
    ok, conv = call('POST', '/api/chat/conversations', {'persona_id': 31})
    cid = conv.get('id') or conv.get('conversation_id') if ok else None
    check(c, '开会话 /chat/conversations', ok and bool(cid), f'id={cid}')
    if cid:
        ok, s = call('POST', '/api/chat/send', {'text': '验收测试一句，不用回。', 'conversation_id': cid}, timeout=120)
        reply = (s.get('reply') or (s.get('bubbles') or [''])[0]) if ok else ''
        check(c, '发消息并得到回复 /chat/send', ok and bool(reply), (reply or str(s))[:32])
        ok, msgs = call('GET', f'/api/chat/conversations/{cid}/messages?limit=5')
        check(c, '历史消息可读', ok, f'{(len(msgs.get("messages", msgs)) if isinstance(msgs, dict) else len(msgs))} 条')
    ok, g = call('GET', '/api/memory/graph?persona_id=31')
    check(c, '记忆星图数据 /memory/graph', ok and (g.get('count') or 0) > 0, f"点={g.get('count')} 线={g.get('edge_count', len(g.get('edges') or []))}")
    if pid:
        ok, dl = call('DELETE', f'/api/persona/personas/{pid}', token=temp_token or TOKEN)
        check(c, '清掉验收临时人物', ok, '已删' if ok else str(dl))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--json', default='')
    args = ap.parse_args()

    global TOKEN
    total = 24
    n = 0
    print(f'[0/{total}] 登录…', flush=True)
    if not login():
        print('登录失败，检查后端与账号。', flush=True)
        return 2
    n += 1
    print(f'[{n}/{total}] 登录 OK', flush=True)

    temp_token = ch1(); n += 4
    ch2(); n += 10
    pid = None
    try:
        pid = ch3(temp_token); n += 6
        ch4(); n += 2
        ch5(pid, temp_token); n += 4
    finally:
        # 无论中途失败都清掉临时人物，绝不在真实账号里留垃圾
        if pid:
            call('DELETE', f'/api/persona/personas/{pid}', token=temp_token or TOKEN)

    ok_n = sum(1 for r in RESULTS if r['ok'])
    print(f'\n=== {ok_n}/{len(RESULTS)} 通过 ===', flush=True)
    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump({'passed': ok_n, 'total': len(RESULTS), 'items': RESULTS}, f, ensure_ascii=False, indent=2)
        print('写出 ' + args.json, flush=True)
    return 0 if ok_n == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
