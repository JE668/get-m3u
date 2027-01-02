"""源发现扩展的单元测试：APNIC 全量枚举 / 端口轮换复活 / FOFA 分页 /
公开源直接候选 / 被动源适配器 / 扫描配额预算。

全部离线运行（网络调用均 mock），不读写真实的 data/ 状态文件。
"""
import base64
import json
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import main as M  # noqa: E402
import utils.crawler as CR  # noqa: E402
import utils.passive as PS  # noqa: E402
import utils.prefixes as P  # noqa: E402


class _FakeGeo:
    def __init__(self, region):
        self.region = region

    def search(self, ip):
        return self.region


class TestApnicFullEnumeration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "apnic.json")
        for p in (
            mock.patch.object(P, "CACHE_FILE", self.cache),
            mock.patch.object(P, "APNIC_URL", "http://fake-apnic"),
            mock.patch.object(P, "MAX_24_PER_BLOCK", 0),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _run(self, text, region="中国|广东省|广州市|电信|CN"):
        fake_resp = mock.Mock()
        fake_resp.read.return_value = text.encode()
        with mock.patch.object(P.urllib.request, "urlopen", return_value=fake_resp):
            return P.enumerate_gd_chinanet_segments(_FakeGeo(region))

    def test_large_block_is_not_truncated_at_64(self):
        # 65536 IP = 256 个 /24；旧实现只展开前 64 个
        text = "apnic|CN|ipv4|10.0.0.0|65536|20200101|20200101|allocated\n"
        segs = self._run(text)
        self.assertEqual(len(segs), 256)
        self.assertIn("10.0.64", segs)
        self.assertIn("10.0.255", segs)
        with open(self.cache, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["version"], P.CACHE_VERSION)
        self.assertEqual(len(data["segments"]), 256)

    def test_non_gd_telecom_is_filtered(self):
        text = "apnic|CN|ipv4|10.1.0.0|512|20200101|20200101|allocated\n"
        self.assertEqual(self._run(text, "中国|北京市|北京市|联通|CN"), [])

    def test_old_unversioned_cache_is_ignored(self):
        with open(self.cache, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "segments": ["1.2.3"]}, f)
        text = "apnic|CN|ipv4|10.0.0.0|512|20200101|20200101|allocated\n"
        segs = self._run(text)
        self.assertEqual(segs, ["10.0.0", "10.0.1"])


class TestPortRevival(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (
            mock.patch.object(M, "PORT_STATS_FILE", os.path.join(self.tmp.name, "port-stats.json")),
            mock.patch.object(M, "DORMANT_PORT_REVIVAL_PER_RUN", 2),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _stats(self):
        def ent(hits, active, misses=3, runs=10):
            return {"runs": runs, "hits": hits, "missed_streak": misses, "active": active}
        return {
            "version": 1, "run_counter": 1, "last_run": "", "revival_cursor": 0,
            "ports": {
                "4022": ent(8, True, 0),
                "1024": ent(0, False, 6, runs=915),
                "4000": ent(9, False),
                "16883": ent(7, False),
                "8888": ent(6, False),
                "9999": ent(0, False),
            },
        }

    def test_revives_top_hit_dormant_ports_and_skips_zero_hit(self):
        stats = self._stats()
        ports = list(stats["ports"].keys())
        result = M._filter_ports_by_stats(ports, stats)
        self.assertIn("4022", result)
        self.assertIn("4000", result)
        self.assertIn("16883", result)
        self.assertNotIn("8888", result)
        self.assertNotIn("1024", result)  # 低产默认端口不再强制复活
        self.assertNotIn("9999", result)
        self.assertTrue(stats["ports"]["4000"]["active"])
        self.assertEqual(stats["ports"]["4000"]["missed_streak"], 0)
        self.assertEqual(stats["ports"]["4000"]["revived_runs"], 1)
        self.assertFalse(stats["ports"]["1024"]["active"])

    def test_cursor_rotates_to_other_dormant_ports(self):
        stats = self._stats()
        ports = list(stats["ports"].keys())
        M._filter_ports_by_stats(ports, stats)
        # 模拟 4000/16883 再次连续零命中休眠
        for p in ("4000", "16883"):
            stats["ports"][p]["active"] = False
            stats["ports"][p]["missed_streak"] = 3
        result = M._filter_ports_by_stats(ports, stats)
        self.assertIn("8888", result)
        self.assertTrue(stats["ports"]["8888"]["active"])


class TestFofa(unittest.TestCase):
    def test_query_uses_real_udpxy_fingerprint(self):
        self.assertIn('body="udpxy"', M.FOFA_QUERY)
        self.assertNotIn("UDPXYY", M.FOFA_QUERY)
        m = re.search(r"qbase64=([^&]+)", M.FOFA_URL)
        self.assertIsNotNone(m)
        self.assertEqual(base64.b64decode(m.group(1)).decode(), M.FOFA_QUERY)

    def test_api_paginates_and_dedupes(self):
        pages = {
            "1": {"error": False, "size": 150,
                  "results": [["h", "1.1.1.1", "80"], ["h", "2.2.2.2", "4022"]]},
            "2": {"error": False, "size": 150,
                  "results": [["h", "1.1.1.1", "80"], ["h", "3.3.3.3", "4022"]]},
            "3": {"error": False, "size": 150, "results": []},
        }
        calls = []
        queries = []

        def fake_get(url, params=None, timeout=None):
            calls.append(params["page"])
            queries.append(base64.b64decode(params["qbase64"]).decode())
            resp = mock.Mock()
            resp.json.return_value = pages[params["page"]]
            return resp

        env = {"FOFA_EMAIL": "e@example.com", "FOFA_API_KEY": "k"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(M, "FOFA_API_PAGES", 3), \
             mock.patch.object(M, "FOFA_API_PAGE_SIZE", 2), \
             mock.patch.object(M.httpx, "get", side_effect=fake_get):
            result = M.scrape_fofa_api()
        self.assertEqual(result, ["1.1.1.1:80", "2.2.2.2:4022", "3.3.3.3:4022"])
        self.assertEqual(calls, ["1", "2", "3"])
        self.assertTrue(all(q == M.FOFA_QUERY for q in queries))

    def test_api_error_on_first_page_returns_none_for_fallback(self):
        resp = mock.Mock()
        resp.json.return_value = {"error": True, "errmsg": "F point not enough"}
        env = {"FOFA_EMAIL": "e@example.com", "FOFA_API_KEY": "k"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(M, "FOFA_API_PAGES", 3), \
             mock.patch.object(M.httpx, "get", return_value=resp):
            self.assertIsNone(M.scrape_fofa_api())


class TestCrawler(unittest.TestCase):
    def test_extract_multiple_url_forms_and_filter_invalid(self):
        content = """
#EXTM3U
http://1.2.3.4:4022/rtp/239.253.43.70:5146
https://5.6.7.8/live.m3u8
rtsp://9.10.11.12:554/stream
rtp://239.1.1.1:5146
http://192.168.1.1:4022/x
http://10.0.0.1/x
8.8.4.4:8080
1.2.3.4:4022
"""
        res = CR.extract_ips_from_m3u(content)
        self.assertIn(("1.2.3.4", "4022"), res)
        self.assertIn(("5.6.7.8", "443"), res)
        self.assertIn(("9.10.11.12", "554"), res)
        self.assertIn(("8.8.4.4", "8080"), res)
        self.assertEqual(len(res), len(set(res)))
        for ip, _ in res:
            self.assertFalse(ip.startswith("239."))
            self.assertFalse(ip.startswith("192.168."))
            self.assertFalse(ip.startswith("10."))

    def test_parse_source_lines_strips_comments(self):
        text = "# header\nhttps://a.example/x.m3u  # 繁体中文\n\nhttp://b.example/y\nftp://ignore\n"
        self.assertEqual(CR.parse_source_lines(text),
                         ["https://a.example/x.m3u", "http://b.example/y"])

    def test_crawl_ip_ports_reads_cache(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache_path = os.path.join(tmp.name, "segments_cache.json")
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"_timestamp": time.time(),
                       "segments": {"1.2.3.0/24": [["1.2.3.4", "4022"], ["1.2.3.5", "80"]]}}, f)
        with mock.patch.object(CR, "SEGMENT_CACHE_FILE", cache_path):
            out = CR.crawl_ip_ports()
        self.assertEqual(out, ["1.2.3.5:80", "1.2.3.4:4022"])


class TestPassiveSources(unittest.TestCase):
    def test_quake_parses_items_and_filters_private(self):
        payload = {"code": 0, "data": [
            {"ip": "1.2.3.4", "port": 4022},
            {"ip": "5.6.7.8", "service": {"port": "8080"}},
            {"ip": "10.0.0.1", "port": 80},
        ]}
        resp = mock.Mock()
        resp.json.return_value = payload
        with mock.patch.object(PS.httpx, "post", return_value=resp) as mp:
            res = PS.fetch_quake_candidates(api_key="qk", max_pages=1)
        self.assertEqual(res, ["1.2.3.4:4022", "5.6.7.8:8080"])
        kwargs = mp.call_args.kwargs
        self.assertEqual(kwargs["headers"]["X-QuakeToken"], "qk")
        self.assertIn("udpxy", kwargs["json"]["query"])

    def test_hunter_parses_arr_and_encodes_query(self):
        payload = {"code": 200, "data": {"arr": [
            {"ip": "9.9.9.9", "port": 4022},
            {"ip": "8.8.8.8", "port": "80"},
        ]}}
        resp = mock.Mock()
        resp.json.return_value = payload
        with mock.patch.object(PS.httpx, "get", return_value=resp) as mg:
            res = PS.fetch_hunter_candidates(api_key="hk", max_pages=1)
        self.assertEqual(res, ["9.9.9.9:4022", "8.8.8.8:80"])
        params = mg.call_args.kwargs["params"]
        self.assertEqual(params["api-key"], "hk")
        self.assertEqual(base64.b64decode(params["search"]).decode(), PS.HUNTER_QUERY)

    def test_internetdb_returns_open_ports_and_skips_failures(self):
        def fake_get(url, timeout=None):
            ip = url.rsplit("/", 1)[-1]
            if ip == "1.2.3.4":
                resp = mock.Mock(status_code=200)
                resp.json.return_value = {"ip": ip, "ports": [4022, 80, 4022, 70000]}
                return resp
            if ip == "5.6.7.8":
                return mock.Mock(status_code=404)
            raise RuntimeError("boom")

        with mock.patch.object(PS.httpx, "get", side_effect=fake_get):
            out = PS.enrich_internetdb_ports(["1.2.3.4", "5.6.7.8", "9.9.9.9", "10.0.0.1"], max_ips=10)
        self.assertEqual(out, {"1.2.3.4": [80, 4022]})

    def test_passive_cache_prevents_repeat_quota_use(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache_path = os.path.join(tmp.name, "passive_cache.json")
        env = {"QUAKE_API_KEY": "k", "HUNTER_API_KEY": ""}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(PS, "PASSIVE_CACHE_FILE", cache_path), \
             mock.patch.object(PS, "PASSIVE_CACHE_TTL", 3600), \
             mock.patch.object(PS, "fetch_quake_candidates", return_value=["1.2.3.4:4022"]) as mq:
            first = PS.fetch_passive_candidates()
            second = PS.fetch_passive_candidates()
        self.assertEqual(first, ["1.2.3.4:4022"])
        self.assertEqual(second, ["1.2.3.4:4022"])
        self.assertEqual(mq.call_count, 1)


class TestScanQuotaBudget(unittest.TestCase):
    def test_budget_caps_quota_when_ports_grow(self):
        self.assertEqual(M.compute_effective_scan_quota(800, 5, 1_500_000), 800)
        self.assertEqual(M.compute_effective_scan_quota(800, 17, 1_500_000), 347)
        self.assertEqual(M.compute_effective_scan_quota(800, 5, 0), 800)
        self.assertEqual(M.compute_effective_scan_quota(0, 5, 1_500_000), 0)
        self.assertEqual(M.compute_effective_scan_quota(800, 0, 1_500_000), 800)

    def test_select_scan_segments_accepts_explicit_quota(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        valid = [f"10.0.{i}" for i in range(10)]
        with mock.patch.object(M, "SCAN_STATE_FILE", os.path.join(tmp.name, "state.json")):
            sel, msg = M.select_scan_segments(valid, [], quota=2)
        self.assertEqual(len(sel), 2)
        self.assertIsNone(msg)


if __name__ == "__main__":
    unittest.main()
