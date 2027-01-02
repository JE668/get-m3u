"""可选被动发现源：360 Quake / 奇安信 Hunter / Shodan InternetDB。

设计原则：
- 全部可选：未配置对应 API Key 时静默跳过，不影响主流程
- 配额友好：Quake/Hunter 结果落盘缓存（默认 24h），避免每 3 小时一次 CI 重复消耗免费额度
- 只负责产出 ip:port 候选；是否真的 udpxy、是否广东电信，交给主流程做指纹验证与归属复核
- 任何异常只告警不抛出，绝不阻断扫描主链路

环境变量：
  QUAKE_API_KEY      360 Quake API Key（配置后启用）
  HUNTER_API_KEY     奇安信 Hunter（鹰图）API Key（配置后启用）
  QUAKE_QUERY        查询语句，默认 response:"udpxy" AND country:"CN"
  HUNTER_QUERY       查询语句，默认 web.body="udpxy" || web.title="udpxy"
  PASSIVE_MAX_PAGES  每个平台最多翻页数，默认 1（省额度）
  PASSIVE_CACHE_TTL  被动源结果缓存秒数，默认 86400
  INTERNETDB_ENABLED 是否启用 InternetDB 端口富化，默认 1
  INTERNETDB_MAX_IPS 单次最多查询的 IP 数，默认 100
"""
import base64
import concurrent.futures
import ipaddress
import json
import os
import time
from typing import Dict, List, Optional

import httpx

from utils import live_print

QUAKE_API_URL = os.environ.get("QUAKE_API_URL", "https://quake.360.net/api/v3/search/quake_service")
QUAKE_QUERY = os.environ.get("QUAKE_QUERY", 'response:"udpxy" AND country:"CN"')
QUAKE_PAGE_SIZE = 500

HUNTER_API_URL = os.environ.get("HUNTER_API_URL", "https://hunter.qianxin.com/openApi/search")
HUNTER_QUERY = os.environ.get("HUNTER_QUERY", 'web.body="udpxy" || web.title="udpxy"')
HUNTER_PAGE_SIZE = 100
HUNTER_IS_WEB = os.environ.get("HUNTER_IS_WEB", "3")

INTERNETDB_URL = "https://internetdb.shodan.io/{ip}"

PASSIVE_MAX_PAGES = int(os.environ.get("PASSIVE_MAX_PAGES", "1"))
PASSIVE_CACHE_FILE = os.environ.get("PASSIVE_CACHE_FILE", "data/passive_cache.json")
PASSIVE_CACHE_TTL = int(os.environ.get("PASSIVE_CACHE_TTL", str(24 * 3600)))
INTERNETDB_ENABLED = os.environ.get("INTERNETDB_ENABLED", "1") != "0"
INTERNETDB_MAX_IPS = int(os.environ.get("INTERNETDB_MAX_IPS", "100"))


def _valid_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_unspecified or addr.is_reserved)


def _add_candidate(out: List[str], seen: set, ip, port) -> None:
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        return
    ip = str(ip or "").strip()
    if not _valid_public_ip(ip) or not (1 <= port_num <= 65535):
        return
    key = f"{ip}:{port_num}"
    if key not in seen:
        seen.add(key)
        out.append(key)


def _extract_quake_items(payload) -> List[dict]:
    """兼容 Quake v3 返回结构：data 为列表，或 data.items / data.data 为列表。"""
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, dict):
        data = data.get("items") or data.get("data") or []
    return data if isinstance(data, list) else []


def _extract_hunter_items(payload) -> List[dict]:
    data = payload.get("data") if isinstance(payload, dict) else {}
    if isinstance(data, dict):
        arr = data.get("arr") or data.get("list") or []
        return arr if isinstance(arr, list) else []
    return data if isinstance(data, list) else []


def fetch_quake_candidates(api_key: Optional[str] = None, query: Optional[str] = None,
                           max_pages: Optional[int] = None) -> List[str]:
    """360 Quake：按 udpxy 响应特征查询，返回去重后的 ip:port 列表。"""
    api_key = api_key if api_key is not None else os.environ.get("QUAKE_API_KEY", "")
    if not api_key:
        return []
    query = query or QUAKE_QUERY
    pages = max(1, max_pages if max_pages is not None else PASSIVE_MAX_PAGES)
    out, seen = [], set()
    for page in range(pages):
        start = page * QUAKE_PAGE_SIZE
        try:
            r = httpx.post(
                QUAKE_API_URL,
                headers={"X-QuakeToken": api_key, "Content-Type": "application/json"},
                json={"query": query, "start": start, "size": QUAKE_PAGE_SIZE},
                timeout=20,
            )
            payload = r.json()
        except Exception as e:
            live_print(f"⚠️ Quake 查询异常（第 {page + 1} 页）: {e}")
            break
        if isinstance(payload, dict) and payload.get("code") not in (0, None):
            live_print(f"⚠️ Quake 返回错误: {payload.get('message') or payload.get('code')}")
            break
        items = _extract_quake_items(payload)
        before = len(out)
        for item in items:
            if not isinstance(item, dict):
                continue
            port = item.get("port")
            if port is None and isinstance(item.get("service"), dict):
                port = item["service"].get("port")
            _add_candidate(out, seen, item.get("ip"), port)
        live_print(f"🛰️ Quake 第 {page + 1} 页: {len(items)} 条（新增 {len(out) - before}）")
        if len(items) < QUAKE_PAGE_SIZE:
            break
    return out


def fetch_hunter_candidates(api_key: Optional[str] = None, query: Optional[str] = None,
                            max_pages: Optional[int] = None) -> List[str]:
    """奇安信 Hunter（鹰图）：查询 web.body/web.title 含 udpxy 的资产。"""
    api_key = api_key if api_key is not None else os.environ.get("HUNTER_API_KEY", "")
    if not api_key:
        return []
    query = query or HUNTER_QUERY
    pages = max(1, max_pages if max_pages is not None else PASSIVE_MAX_PAGES)
    search_b64 = base64.b64encode(query.encode()).decode()
    out, seen = [], set()
    for page in range(1, pages + 1):
        try:
            r = httpx.get(
                HUNTER_API_URL,
                params={"api-key": api_key, "search": search_b64, "page": page,
                        "page_size": HUNTER_PAGE_SIZE, "is_web": HUNTER_IS_WEB},
                timeout=20,
            )
            payload = r.json()
        except Exception as e:
            live_print(f"⚠️ Hunter 查询异常（第 {page} 页）: {e}")
            break
        if isinstance(payload, dict) and payload.get("code") not in (200, 0, None):
            live_print(f"⚠️ Hunter 返回错误: {payload.get('message') or payload.get('code')}")
            break
        items = _extract_hunter_items(payload)
        before = len(out)
        for item in items:
            if not isinstance(item, dict):
                continue
            _add_candidate(out, seen, item.get("ip"), item.get("port"))
        live_print(f"🛰️ Hunter 第 {page} 页: {len(items)} 条（新增 {len(out) - before}）")
        if len(items) < HUNTER_PAGE_SIZE:
            break
    return out


def _load_cache() -> Optional[List[str]]:
    try:
        if os.path.exists(PASSIVE_CACHE_FILE):
            with open(PASSIVE_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if time.time() - data.get("ts", 0) < PASSIVE_CACHE_TTL:
                return data.get("candidates", [])
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return None


def _save_cache(candidates: List[str]) -> None:
    try:
        os.makedirs(os.path.dirname(PASSIVE_CACHE_FILE) or ".", exist_ok=True)
        with open(PASSIVE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "candidates": candidates}, f, ensure_ascii=False)
    except OSError as e:
        live_print(f"⚠️ 被动源缓存写入失败: {e}")


def fetch_passive_candidates(force: bool = False) -> List[str]:
    """汇总已配置的被动源候选；结果带 24h 缓存，未配置任何 Key 时直接返回空。"""
    has_key = bool(os.environ.get("QUAKE_API_KEY") or os.environ.get("HUNTER_API_KEY"))
    if not has_key:
        return []
    cached = None if force else _load_cache()
    if cached is not None:
        live_print(f"📦 被动源缓存命中: {len(cached)} 个 ip:port (24h 内)")
        return cached
    results: List[str] = []
    if os.environ.get("QUAKE_API_KEY"):
        q = fetch_quake_candidates()
        live_print(f"🛰️ Quake 候选: {len(q)} 个")
        results.extend(q)
    if os.environ.get("HUNTER_API_KEY"):
        h = fetch_hunter_candidates()
        live_print(f"🛰️ Hunter 候选: {len(h)} 个")
        results.extend(h)
    results = list(dict.fromkeys(results))
    if results:
        _save_cache(results)
    else:
        live_print("ℹ️ 被动源本轮无结果（不写缓存，下轮重试）")
    return results


def enrich_internetdb_ports(ips: List[str], max_ips: Optional[int] = None,
                            timeout: float = 5.0) -> Dict[str, List[int]]:
    """Shodan InternetDB（免费、无需 Key）：按 IP 查开放端口，用于端口富化。

    只返回有开放端口的 IP；404/异常/非法 IP 静默跳过。
    """
    if not INTERNETDB_ENABLED:
        return {}
    limit = max_ips if max_ips is not None else INTERNETDB_MAX_IPS
    targets = []
    for ip in dict.fromkeys(str(x).strip() for x in (ips or [])):
        if _valid_public_ip(ip):
            targets.append(ip)
    if limit > 0:
        targets = targets[:limit]
    if not targets:
        return {}

    def _query(ip: str):
        try:
            r = httpx.get(INTERNETDB_URL.format(ip=ip), timeout=timeout)
            if r.status_code == 200:
                data = r.json()
                ports = []
                for p in data.get("ports", []) or []:
                    try:
                        p = int(p)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= p <= 65535:
                        ports.append(p)
                return ip, sorted(set(ports))
        except Exception:
            pass
        return ip, []

    out: Dict[str, List[int]] = {}
    workers = min(8, max(1, len(targets)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for ip, ports in ex.map(_query, targets):
            if ports:
                out[ip] = ports
    live_print(f"🛰️ InternetDB: 查询 {len(targets)} 个 IP → {len(out)} 个有开放端口")
    return out
