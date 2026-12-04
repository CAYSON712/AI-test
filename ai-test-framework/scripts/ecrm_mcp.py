# -*- coding: utf-8 -*-
"""EasyCRM MCP 通用入口（uatecrmmcp.proton-system.com）。

所有针对 EasyCRM MCP 的探测/查询/复测都走这里，不要再写一次性脚本。
（SKILL 铁律：不要为某个具体 MCP 写 _probe_<系统>.py 这类一次性脚本）

用法:
  python scripts/ecrm_mcp.py login                      # 用 .env 账号登录，缓存 token
  python scripts/ecrm_mcp.py whoami                     # 解 token，看身份/店铺声明
  python scripts/ecrm_mcp.py tools                      # 列全部工具
  python scripts/ecrm_mcp.py tools member -v            # 过滤 + 显示必填
  python scripts/ecrm_mcp.py schema get_orders          # 看某工具完整入参
  python scripts/ecrm_mcp.py call get_merchs_by_current_user
  python scripts/ecrm_mcp.py call get_tag_list --json source=AI
  python scripts/ecrm_mcp.py call get_customer_profile --json-file p.json

参数外壳自动包 toolParams；token 自动从 .env / 本地缓存取，可用 --token 覆盖。

环境变量（.env）:
  ECRM_LOGIN_URL   https://testecrm.proton-system.com
  ECRM_EMAIL / ECRM_PASSWORD
  ECRM_MCP_URL / ECRM_MCP_TOKEN
"""
import argparse
import asyncio
import base64
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
os.chdir(_ROOT)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv import load_dotenv

load_dotenv(os.path.join(_ROOT, ".env"))

import httpx

URL = os.environ.get("ECRM_MCP_URL", "https://uatecrmmcp.proton-system.com/mcp")
# 前端 baseurl.js 声明的 NET_URL（网页 testecrm.* 只是静态壳，API 在 testapi-ecrm.*）
LOGIN_BASE = os.environ.get("ECRM_API_BASE", "https://testapi-ecrm.proton-system.com")
EMAIL = os.environ.get("ECRM_EMAIL", "")
PASSWORD = os.environ.get("ECRM_PASSWORD", "")
WRAP = "toolParams"
TOKEN_CACHE = os.path.join(_ROOT, "results", "_ecrm_token.json")


# =====================================================================
# 登录（网页 #/external/login）
# =====================================================================
# 前端 login-ec85578a.js 实测的请求体：
#   {email, password, enterpriseId, merchId}
# 首次不传 enterpriseId/merchId，靠返回 code 走「选公司 / 选门店」分支：
#   code=OK(+jwt)          直接拿到 jwt.accessToken
#   code=SelectEnterprise  返回 enterprises，需要再传 enterpriseId
#   code=SelectStore       返回 merchants，需要再传 merchId
LOGIN_PATH = "/api/auth/systemSignIn"
LOGIN_CANDIDATES = [
    ("POST", LOGIN_PATH, {"email": "{email}", "password": "{password}",
                          "enterpriseId": None, "merchId": None}),
]


def _sanity_check_utc(host):
    """本机时钟偏差自检：JWT 的 nbf/exp 由服务端按 UTC 生成，本机时间若超前
    会被前端库判成 nbf>exp（表现为 500 'Expires must be after NotBefore'）。"""
    from datetime import datetime, timezone
    try:
        r = httpx.head(host, timeout=10)
        srv = r.headers.get("date")
        if not srv:
            return
        from email.utils import parsedate_to_datetime
        server_dt = parsedate_to_datetime(srv).astimezone(timezone.utc)
        local_dt = datetime.now(timezone.utc)
        delta = (local_dt - server_dt).total_seconds()
        flag = "  ⚠ 偏差过大，建议校准系统时间" if abs(delta) > 120 else ""
        print(f"[*] 本机 UTC {local_dt:%Y-%m-%d %H:%M:%S} / 服务端 {server_dt:%Y-%m-%d %H:%M:%S}，偏差 {delta:+.0f}s{flag}")
    except Exception as e:
        print(f"[*] 时间自检跳过: {type(e).__name__}")


def _try_json_post(client, path, body):
    try:
        r = client.post(LOGIN_BASE + path, json=body, timeout=20)
        txt = r.text
        try:
            obj = r.json()
        except Exception:
            obj = None
        return r.status_code, obj, txt[:300]
    except Exception as e:
        return None, None, f"EXC {type(e).__name__}: {e}"


def _find_token(obj):
    """在任意嵌套结构里找形如 JWT（含两个点）或长 token 字符串。"""
    found = []

    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else k)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")
        elif isinstance(node, str):
            if node.count(".") == 2 and len(node) > 40 and not node.startswith("http"):
                found.append((path, node))
            elif path.lower().endswith(("token", "accesstoken", "authorization")) and len(node) > 20:
                found.append((path, node))

    walk(obj)
    return found


def cmd_login(args):
    if not EMAIL or not PASSWORD:
        print("[!] .env 缺 ECRM_EMAIL / ECRM_PASSWORD")
        return 1
    body = {"email": EMAIL, "password": PASSWORD,
            "enterpriseId": getattr(args, "enterprise_id", None),
            "merchId": getattr(args, "merch_id", None)}
    # 前端 request 拦截器实锤（index-65b61b3e.js）：
    #   /#/external/ 路径 → source_system = web_merchant（商户后台）
    #   否则（admin 后台）  → source_system = web_admin
    # 缺这个头后端直接 500 "Source System is required"
    hdr = {
        "User-Agent": "Mozilla/5.0",
        "Content-Type": "application/json; charset=utf-8",
        "source_system": getattr(args, "source_system", None) or os.environ.get("ECRM_SOURCE_SYSTEM") or "web_merchant",
        "language_code": "zh-TW",
    }
    with httpx.Client(headers=hdr) as c:
        print(f"[*] 登录: {LOGIN_BASE}{LOGIN_PATH}")
        print(f"[*] body: {json.dumps({k: v for k, v in body.items() if k != 'password'}, ensure_ascii=False)}")
        _sanity_check_utc(LOGIN_BASE)
        code, obj, raw = _try_json_post(c, LOGIN_PATH, body)
        print(f"  -> HTTP {code}")
        print(json.dumps(obj, ensure_ascii=False, indent=2)[:3000] if obj else raw)

        if not (code == 200 and obj):
            return 1
        # code=0 且带 jwt → 直接拿到 accessToken
        data = obj.get("data") or obj
        biz = data.get("code")
        jwt = data.get("jwt") or {}
        if jwt.get("accessToken"):
            _save_token(obj, jwt["accessToken"], data, hdr.get("source_system"))
            print(f"\n[OK] accessToken 已缓存 -> {TOKEN_CACHE}")
            print(f"     {jwt['accessToken'][:60]}...")
            return 0

        # 需要选公司
        ents = data.get("enterprises") or []
        if ents:
            print(f"\n[!] 需要选择公司（code={biz}），共 {len(ents)} 家：")
            for e in ents:
                print(f"    id={e.get('id')}  name={e.get('name')}")
            print("    用 --enterprise-id <id> 重新跑 login")
            return 2

        # 需要选门店
        merchs = data.get("merchants") or []
        if merchs:
            print(f"\n[!] 需要选择门店（code={biz}），共 {len(merchs)} 家：")
            for m in merchs:
                print(f"    id={m.get('id')}  name={m.get('name')}")
            print("    用 --merch-id <id> 重新跑 login")
            return 2

        print(f"\n[!] 未拿到 token，业务 code={biz} msg={data.get('msg')}")
        return 1


def _save_token(resp_obj, token, data=None, source_system=None):
    os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
    with open(TOKEN_CACHE, "w", encoding="utf-8") as f:
        json.dump({"token": token, "source_system": source_system, "response": resp_obj},
                  f, ensure_ascii=False, indent=2)


def load_token(cli_token=None):
    if cli_token:
        return cli_token
    if os.environ.get("ECRM_MCP_TOKEN"):
        return os.environ["ECRM_MCP_TOKEN"]
    if os.path.exists(TOKEN_CACHE):
        with open(TOKEN_CACHE, encoding="utf-8") as f:
            return json.load(f).get("token")
    return None


def cmd_whoami(_args):
    tok = load_token()
    if not tok:
        print("[!] 无 token，先跑 login")
        return 1
    parts = tok.split(".")
    if len(parts) == 3:
        pad = "=" * (-len(parts[1]) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        except Exception as e:
            print("[!] payload 解析失败", e)
    else:
        print("[!] 不是标准 JWT")
    return 0


# =====================================================================
# MCP
# =====================================================================
def _headers(token, extra=None):
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if extra:
        h.update(extra)
    return h


def cached_source_system():
    """login 时用的 source_system（token 与之绑定，调 MCP 时要一起带上）。"""
    if os.environ.get("ECRM_SOURCE_SYSTEM"):
        return os.environ["ECRM_SOURCE_SYSTEM"]
    if os.path.exists(TOKEN_CACHE):
        with open(TOKEN_CACHE, encoding="utf-8") as f:
            return json.load(f).get("source_system") or "WebAdmin"
    return "WebAdmin"


async def _session(token, fn, extra_headers=None):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    # ECRM_BARE=1 → 只发 Authorization，不带 source_system / language_code
    # （2026-11-19 首轮成功时就是这种裸头，需保留对照能力）
    hdr = {} if os.environ.get("ECRM_BARE") == "1" else {
        "source_system": cached_source_system(), "language_code": "zh-TW"}
    if extra_headers:
        hdr.update(extra_headers)
    if os.environ.get("ECRM_DEBUG_HEADERS") == "1":
        full = _headers(token, hdr)
        print("[debug] 请求头:", {k: (v[:32] + "...") if k.lower() == "authorization" else v for k, v in full.items()})
    async with httpx.AsyncClient(headers=_headers(token, hdr), timeout=60.0) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                return await fn(s)


def _one_line(res):
    """把 call_tool 结果压成一行，便于对比。"""
    out = []
    for item in res.content or []:
        txt = getattr(item, "text", None)
        if txt is None:
            continue
        try:
            o = json.loads(txt)
            out.append(f"code={o.get('code')} msg={str(o.get('msg'))[:60]}")
        except Exception:
            out.append(str(txt)[:100])
    if getattr(res, "isError", False):
        out.append("[isError]")
    return " | ".join(out) or "(空响应)"


def cmd_probe_headers(args):
    """对比不同鉴权头组合对同一工具的效果，用来定位「哪个头才是 MCP 认的」。"""
    tok = load_token(args.token)
    if not tok:
        print("[!] 无 token，先跑 login")
        return 1
    ss = cached_source_system()
    combos = [
        ("无鉴权", None, {"source_system": ""}),
        ("Bearer token", tok, {"source_system": ""}),
        ("Bearer + source_system(小写)", tok, {"source_system": ss.lower()}),
        ("Bearer + source_system(缓存值 %s)" % ss, tok, None),
    ]

    async def run():
        for name, t, extra in combos:
            def _mk(t=t):
                async def fn(s):
                    return await s.call_tool(args.tool, {WRAP: {}})
                return fn

            try:
                res = await _session(t, _mk(), extra)
                print(f"  {name:40s} -> {_one_line(res)}")
            except Exception as e:
                print(f"  {name:40s} -> EXC {type(e).__name__}: {str(e)[:120]}")

    print(f"[*] 工具: {args.tool}（空参数）  缓存 source_system={ss}")
    asyncio.run(run())
    return 0


def cmd_smoke(args):
    """全工具空参数冒烟：看哪些工具在当前鉴权下真的能返回业务数据。
    用途：新接入时快速定位「是不是整体没鉴权通、还是个别工具要特定上下文」。"""
    tok = load_token(args.token)

    async def run():
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        hdr = {"source_system": cached_source_system(), "language_code": "zh-TW"}
        results = []
        async with httpx.AsyncClient(headers=_headers(tok, hdr), timeout=90.0) as http:
            async with streamable_http_client(URL, http_client=http) as (read, write):
                async with ClientSession(read, write) as s:
                    await s.initialize()
                    tools = (await s.list_tools()).tools
                    for t in tools:
                        try:
                            res = await s.call_tool(t.name, {WRAP: {}})
                            results.append((t.name, _one_line(res)))
                        except Exception as e:
                            results.append((t.name, f"EXC {type(e).__name__}: {str(e)[:80]}"))
        ok = [r for r in results if "code=0" in r[1] or "code=20000" in r[1]]
        print(f"[*] 共 {len(results)} 个工具，空参数下能返回 success 的 {len(ok)} 个\n")
        for name, line in results:
            mark = "OK  " if (name, line) in ok else "FAIL"
            print(f"  [{mark}] {name:34s} {line}")
        return 0

    return asyncio.run(run())


def _schema(tool):
    sc = getattr(tool, "inputSchema", None) or {}
    props = sc.get("properties") or {}
    inner = (props.get(WRAP) or {})
    return inner.get("properties") or {}, inner.get("required") or []


def cmd_tools(args):
    async def go(s):
        return (await s.list_tools()).tools

    tools = asyncio.run(_session(load_token(args.token), go))
    kw = (args.filter or "").lower()
    print(f"[{len(tools)} 个工具]")
    for t in tools:
        if kw and kw not in t.name.lower():
            continue
        props, req = _schema(t)
        print(f"  - {t.name}" + (f"  required={req}" if args.verbose else ""))
        if args.verbose:
            print(f"      props={list(props.keys())}")
            print(f"      desc: {(t.description or '')[:200]}")
    return 0


def cmd_schema(args):
    async def go(s):
        return (await s.list_tools()).tools

    for t in asyncio.run(_session(load_token(args.token), go)):
        if t.name == args.tool:
            print(json.dumps({"name": t.name, "description": t.description,
                              "inputSchema": getattr(t, "inputSchema", None)},
                             ensure_ascii=False, indent=2, default=str))
            return 0
    print(f"[!] 未找到工具 {args.tool}")
    return 1


def _parse_json_arg(raw, json_file):
    if json_file:
        with open(json_file, encoding="utf-8-sig") as f:
            return json.load(f)
    if not raw:
        return {}
    raw = raw.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    out = {}
    for seg in raw.split(","):
        if not seg.strip():
            continue
        k, _, v = seg.partition("=")
        out[k.strip()] = v.strip().strip("'\"")
    return out


def cmd_call(args):
    inner = _parse_json_arg(args.json, args.json_file)
    payload = {WRAP: inner}

    async def go(s):
        return await s.call_tool(args.tool, payload)

    extra = None
    if getattr(args, "header", None):
        extra = {}
        for seg in args.header.split(","):
            if seg.strip():
                k, _, v = seg.partition(":")
                extra[k.strip()] = v.strip()
    res = asyncio.run(_session(load_token(args.token), go, extra))
    for item in res.content or []:
        txt = getattr(item, "text", None)
        if txt is None:
            print(item)
            continue
        try:
            print(json.dumps(json.loads(txt), ensure_ascii=False, indent=2))
        except Exception:
            print(txt)
    if getattr(res, "isError", False):
        print("[isError] true")
    return 0


def main():
    ap = argparse.ArgumentParser(description="EasyCRM MCP 常驻入口")
    ap.add_argument("--token", help="覆盖 .env / 缓存的 token")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # --token 允许写在子命令前后（与 rooster_mcp.py 一致的做法）
    _parent = argparse.ArgumentParser(add_help=False)
    _parent.add_argument("--token", default=argparse.SUPPRESS)

    p = sub.add_parser("login")
    p.add_argument("--enterprise-id", dest="enterprise_id")
    p.add_argument("--merch-id", dest="merch_id")
    p.add_argument("--source-system", dest="source_system", help="默认 web_merchant")
    p.set_defaults(func=cmd_login)
    sub.add_parser("whoami").set_defaults(func=cmd_whoami)

    p = sub.add_parser("tools")
    p.add_argument("filter", nargs="?")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_tools)

    p = sub.add_parser("schema")
    p.add_argument("tool")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("call", parents=[_parent])
    p.add_argument("tool")
    p.add_argument("--json")
    p.add_argument("--json-file")
    p.add_argument("--header", help="额外 HTTP 头，形如 'MerchId:123,Key:val'")
    p.set_defaults(func=cmd_call)

    p = sub.add_parser("probe-headers", parents=[_parent], help="对比不同鉴权头组合的效果")
    p.add_argument("tool", nargs="?", default="get_store_stats")
    p.set_defaults(func=cmd_probe_headers)

    sub.add_parser("smoke", parents=[_parent], help="全工具空参数冒烟").set_defaults(func=cmd_smoke)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
