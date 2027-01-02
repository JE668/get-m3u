"""
从公开 M3U 列表提取 C-segment，用于扩展扫描范围。
无需 FOFA cookie，零成本获取新扫描目标。

原理：
1. 从公开 M3U 源抓取 HTTP 直播地址
2. 提取 IP 地址
3. 按 C-segment (/24) 分组
4. 返回这些 segment 供扫描器使用
"""

import re
import ipaddress
import requests
from typing import Set, Dict, List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

from utils import live_print

# ── 公开 M3U 源列表 ──
PUBLIC_M3U_SOURCES = [
    # 国内电信 IPTV 公开列表
    "https://iptv-org.github.io/iptv/countries/cn.m3u",
    "https://iptv-org.github.io/iptv/languages/zho.m3u",
    "https://iptv-org.github.io/iptv/categories/news.m3u",
    "https://iptv-org.github.io/iptv/categories/sports.m3u",
    "https://iptv-org.github.io/iptv/categories/kids.m3u",
    # 国内 IPTV 社区维护
    "https://raw.githubusercontent.com/tukuaa/iptv/master/tv/m3u/iptv.m3u",
    "https://raw.githubusercontent.com/qist/iptv/master/tv.m3u",
    "https://raw.githubusercontent.com/evils0t/iptv/master/m3u/iptv.m3u",
    # Tzwcard 系列（与 get-m3u 相同源）
    "https://raw.githubusercontent.com/Tzwcard/ChinaTelecom-GuangdongIPTV-RTP-List/refs/heads/master/GuangdongIPTV_rtp_all.m3u",
    "https://raw.githubusercontent.com/Tzwcard/ChinaTelecom-GuangdongIPTV-RTP-List/refs/heads/master/GuangdongIPTV_rtp_4k.m3u",
    "https://raw.githubusercontent.com/Tzwcard/ChinaTelecom-GuangdongIPTV-RTP-List/refs/heads/master/GuangdongIPTV_rtp_hd.m3u",
]

# ── 额外可配置的 M3U 源（从环境变量或配置文件读取） ──
EXTRA_M3U_URLS = []

# 复用 m3u-checker-max 维护的公开源清单（40 个 URL），避免两边源列表各自维护
CHECKER_SOURCES_URL = (
    "https://raw.githubusercontent.com/JE668/m3u-checker-max/refs/heads/main/config/sources.txt"
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

# ── IP 提取正则 ──
# 1) http/https URL 中的 IP，端口可省略（默认 80）
URL_IP_PATTERN = re.compile(
    r'(?P<scheme>https?)://(?P<ip>(?:\d{1,3}\.){3}\d{1,3})(?::(?P<port>\d{1,5}))?'
)
# 2) 任意位置出现的裸 IP:PORT（覆盖 rtsp/rtmp/udp/纯文本列表等）
BARE_IP_PORT_PATTERN = re.compile(
    r'(?<![\d.])(?P<ip>(?:\d{1,3}\.){3}\d{1,3}):(?P<port>\d{1,5})(?!\d)'
)

# ── 缓存文件 ──
SEGMENT_CACHE_FILE = "data/segments_cache.json"
CACHE_TTL = 6 * 3600  # 6小时缓存


def is_valid_public_ip(ip: str) -> bool:
    """检查 IP 是否为有效的公网地址"""
    try:
        addr = ipaddress.ip_address(ip)
        return (
            not addr.is_private and
            not addr.is_loopback and
            not addr.is_link_local and
            not addr.is_multicast and
            not addr.is_unspecified and
            not addr.is_reserved
        )
    except ValueError:
        return False


def extract_ips_from_m3u(content: str) -> List[Tuple[str, str]]:
    """从 M3U/文本内容中提取 (ip, port) 对（去重、过滤内网/组播/非法端口）"""
    results = []
    seen = set()

    def _add(ip: str, port: str) -> None:
        try:
            port_num = int(port)
        except (TypeError, ValueError):
            return
        if not (1 <= port_num <= 65535) or not is_valid_public_ip(ip):
            return
        key = (ip, str(port_num))
        if key not in seen:
            seen.add(key)
            results.append(key)

    for match in URL_IP_PATTERN.finditer(content):
        default_port = "443" if match.group("scheme") == "https" else "80"
        _add(match.group("ip"), match.group("port") or default_port)
    for match in BARE_IP_PORT_PATTERN.finditer(content):
        _add(match.group("ip"), match.group("port"))
    return results


def parse_source_lines(text: str) -> List[str]:
    """解析 sources.txt：忽略空行与 # 注释，只保留 http(s) URL"""
    urls = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("http://") or line.startswith("https://"):
            urls.append(line)
    return urls


def load_checker_source_urls(timeout: int = 10) -> List[str]:
    """拉取 m3u-checker-max 的公开源清单；失败时返回空列表（不影响主流程）"""
    try:
        r = requests.get(CHECKER_SOURCES_URL, headers=HEADERS, timeout=timeout)
        if r.status_code == 200:
            urls = parse_source_lines(r.text)
            if urls:
                live_print(f"  📋 复用 checker 公开源清单: {len(urls)} 个 URL")
            return urls
    except requests.RequestException:
        pass
    return []


def ip_to_segment(ip: str) -> str:
    """将 IP 转换为 C-segment (/24)"""
    parts = ip.split('.')
    return f"{parts[0]}.{parts[1]}.{parts[2]}.0/24"


def fetch_single_m3u(url: str, timeout: int = 15) -> Tuple[str, List[Tuple[str, str]]]:
    """抓取单个 M3U 并提取 IP 列表"""
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200:
            ips = extract_ips_from_m3u(r.text)
            return url, ips
        else:
            return url, []
    except (requests.RequestException, Exception):
        return url, []


def fetch_all_m3u_sources(urls: List[str] = None, max_workers: int = 10) -> Dict[str, List[Tuple[str, str]]]:
    """并行抓取所有 M3U 源"""
    if urls is None:
        urls = list(dict.fromkeys(PUBLIC_M3U_SOURCES + load_checker_source_urls() + EXTRA_M3U_URLS))
    
    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_single_m3u, url): url for url in urls}
        for future in as_completed(futures):
            url, ips = future.result()
            results[url] = ips
            if ips:
                live_print(f"  📡 {url}: {len(ips)} 个 IP")
    
    return results


def build_segment_index(ip_results: Dict[str, List[Tuple[str, str]]]) -> Dict[str, List[Tuple[str, str]]]:
    """
    构建 segment 索引：{segment: [(ip, port), ...]}
    
    每个 segment 记录所有已知的存活 IP 和端口，
    用于优先扫描这些 segment 的其他端口。
    """
    segment_index = {}
    
    for url, ips in ip_results.items():
        for ip, port in ips:
            seg = ip_to_segment(ip)
            if seg not in segment_index:
                segment_index[seg] = []
            # 避免重复添加
            if (ip, port) not in segment_index[seg]:
                segment_index[seg].append((ip, port))
    
    return segment_index


def get_priority_segments(segment_index: Dict[str, List[Tuple[str, str]]], 
                           min_ips: int = 3) -> List[str]:
    """
    获取优先扫描的 segment 列表
    
    选择标准：
    - segment 中至少有 min_ips 个已知存活 IP
    - 按 IP 数量降序排列
    """
    filtered = {
        seg: ips 
        for seg, ips in segment_index.items() 
        if len(ips) >= min_ips
    }
    
    # 按 IP 数量降序排列
    sorted_segments = sorted(filtered.keys(), 
                             key=lambda seg: len(filtered[seg]), 
                             reverse=True)
    
    return sorted_segments


def save_segment_cache(segment_index: Dict[str, List[Tuple[str, str]]]) -> None:
    """保存 segment 索引到缓存文件"""
    import json
    import os
    import time
    
    try:
        os.makedirs(os.path.dirname(SEGMENT_CACHE_FILE), exist_ok=True)
        cache = {
            "_timestamp": time.time(),
            "segments": {seg: [(ip, port) for ip, port in ips] 
                        for seg, ips in segment_index.items()}
        }
        with open(SEGMENT_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except (OSError, TypeError):
        pass


def load_segment_cache(max_age: float = None) -> Dict[str, List[Tuple[str, str]]]:
    """从缓存文件加载 segment 索引"""
    import json
    import os
    import time
    
    if max_age is None:
        max_age = CACHE_TTL
    
    try:
        if os.path.exists(SEGMENT_CACHE_FILE):
            with open(SEGMENT_CACHE_FILE, 'r', encoding='utf-8') as f:
                cache = json.load(f)
            age = time.time() - cache.get("_timestamp", 0)
            if age < max_age:
                return {seg: [(ip, port) for ip, port in ips] 
                       for seg, ips in cache.get("segments", {}).items()}
    except (json.JSONDecodeError, OSError):
        pass
    
    return {}


def crawl_segments(use_cache: bool = True) -> List[str]:
    """
    主入口：从公开 M3U 爬取 segment 列表
    
    返回：优先扫描的 segment 列表
    """
    # 尝试加载缓存
    if use_cache:
        cached = load_segment_cache()
        if cached:
            live_print(f"📦 从缓存加载 {len(cached)} 个 segment")
            segments = get_priority_segments(cached)
            if segments:
                return segments
    
    # 爬取新的数据
    live_print("🕷️ 从公开 M3U 爬取 segment...")
    ip_results = fetch_all_m3u_sources()
    
    # 构建索引
    segment_index = build_segment_index(ip_results)
    live_print(f"📊 共发现 {len(segment_index)} 个 segment，"
               f"覆盖 {sum(len(v) for v in segment_index.values())} 个 IP")
    
    # 保存缓存
    save_segment_cache(segment_index)
    
    # 获取优先 segment
    segments = get_priority_segments(segment_index)
    live_print(f"🎯 优先扫描 {len(segments)} 个高价值 segment")
    
    return segments


# ── 额外：从 IP 列表提取 segment（供其他模块调用） ──
def segments_from_ip_list(ips: List[str]) -> List[str]:
    """从 IP 列表提取唯一的 C-segment"""
    segments = set()
    for ip in ips:
        if is_valid_public_ip(ip):
            segments.add(ip_to_segment(ip))
    return list(segments)


def crawl_ports() -> List[str]:
    """从爬虫缓存的 ip:port 对里提取端口集合（新端口入池的另一个来源）。

    无需额外网络请求：复用 crawl_segments 已保存的 data/segments_cache.json。
    """
    cache = load_segment_cache()
    ports = set()
    for ips in cache.values():
        for _ip, port in ips:
            if str(port).isdigit():
                ports.add(str(port))
    return sorted(ports, key=int)


def crawl_ip_ports(use_cache: bool = True) -> List[str]:
    """返回公开源里提取到的全部 ip:port 候选（供直接做 udpxy 指纹验证）。

    优先复用 crawl_segments 保存的缓存；缓存不存在/过期时重新抓取。
    """
    cache = load_segment_cache() if use_cache else {}
    if not cache:
        ip_results = fetch_all_m3u_sources()
        cache = build_segment_index(ip_results)
        save_segment_cache(cache)
    seen = set()
    out = []
    for ips in cache.values():
        for ip, port in ips:
            key = f"{ip}:{port}"
            if key not in seen:
                seen.add(key)
                out.append(key)
    return sorted(out, key=lambda x: (int(x.rsplit(":", 1)[1]), x))
