import os, subprocess, time, json, asyncio
import httpx
from datetime import datetime, timezone
from utils import live_print, write_summary, atomic_write, log_section, parse_rtp_entries, build_m3u

# ===============================
# 1. 配置区 (目录结构优化)
# ===============================
SOURCE_IP_FILE = "output/source-ip.txt"
SOURCE_M3U_FILE = "output/source-m3u.txt"
SOURCE_NONCHECK_FILE = "output/source-m3u-noncheck.txt"
LOG_FILE = "output/log.txt"
RTP_FILE = "data/rtp/ChinaTelecom-Guangdong.txt"
SNAPSHOT_DIR = "data/.last_snapshot" # 变动比对快照目录
SOURCE_SCORE_FILE = "data/source_scores.json"

# 下游仓库联动触发已统一移至 .github/workflows/main.yml（通过 gh CLI 触发），
# 避免与 Python 内触发重复，并集中错误处理与 Job Summary 汇报。
# 下游仓库：JE668/m3u-checker-max (update.yml)（iptv-api 已隔离，不再触发）

def load_source_scores() -> dict:
    """加载源质量评分数据"""
    if os.path.exists(SOURCE_SCORE_FILE):
        try:
            with open(SOURCE_SCORE_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}

def save_source_scores(scores: dict):
    """保存源质量评分数据"""
    try:
        os.makedirs(os.path.dirname(SOURCE_SCORE_FILE), exist_ok=True)
        with open(SOURCE_SCORE_FILE, 'w', encoding='utf-8') as f:
            json.dump(scores, f, ensure_ascii=False, indent=2)
    except OSError:
        pass

def update_source_score(scores: dict, host_port: str, success: bool, bandwidth_mbps: float = 0.0):
    """更新单个源的质量评分"""
    if host_port not in scores:
        scores[host_port] = {
            "total_tests": 0,
            "successes": 0,
            "consecutive_fails": 0,
            "total_bandwidth": 0.0,
            "last_success": None,
            "score": 50.0
        }
    
    entry = scores[host_port]
    entry["total_tests"] += 1
    
    if success:
        entry["successes"] += 1
        entry["consecutive_fails"] = 0
        entry["total_bandwidth"] += bandwidth_mbps
        entry["last_success"] = datetime.now().isoformat()
    else:
        entry["consecutive_fails"] += 1
    
    # 计算评分: 成功率(60%) + 带宽稳定性(30%) + 连续性(10%)
    success_rate = entry["successes"] / entry["total_tests"] if entry["total_tests"] > 0 else 0
    avg_bw = entry["total_bandwidth"] / entry["successes"] if entry["successes"] > 0 else 0
    bw_score = min(avg_bw / 50.0, 1.0)  # 50Mbps 为满分
    
    streak_bonus = min(entry["successes"] / 10.0, 1.0)  # 10次连续成功为满分
    
    entry["score"] = round(success_rate * 60 + bw_score * 30 + streak_bonus * 10, 1)
    entry["avg_bandwidth"] = round(avg_bw, 1)

def filter_by_score(scores: dict, min_score: float = 10.0) -> set:
    """过滤掉评分过低的源"""
    if not scores:
        return set()
    return {hp for hp, s in scores.items() if s.get("score", 0) >= min_score}


# ===============================
# 3. 比对与联动逻辑
# ===============================
def has_data_changed(filename):
    live_print(f"━━━ 🕵️ 变动检测 ━━━━━━━━━━━━━━━━━━━━━━━━━━  📂 {filename}")
    if not os.path.exists(filename): return False
    with open(filename, 'r', encoding='utf-8') as f:
        current = sorted([l.strip() for l in f if l.strip()])

    # 策略1: 与本地 Git HEAD 对比
    try:
        cmd = ['git', 'show', f'HEAD:{filename}']
        res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8')
        if res.returncode == 0:
            old = sorted([l.strip() for l in res.stdout.splitlines() if l.strip()])
            live_print(f" 📊 历史: {len(old)}行 | 当前: {len(current)}行")
            if current == old:
                live_print(" ℹ️ 结论: 无变动"); return False
            live_print(" 🆕 结论: 有变动")
        else:
            live_print(" 🆕 结论: 无 Git 历史（首次或 shallow clone）")
    except (OSError, subprocess.SubprocessError) as e:
        live_print(f" ⚠️ Git 比对异常: {e}，回退到快照比对")

    # 策略2: 快照比对（shallow clone 容错）
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    snapshot_path = os.path.join(SNAPSHOT_DIR, os.path.basename(filename))
    if os.path.exists(snapshot_path):
        with open(snapshot_path, 'r', encoding='utf-8') as f:
            snap = sorted([l.strip() for l in f if l.strip()])
        if current == snap:
            live_print(" ℹ️ 快照比对: 无变动"); return False
        live_print(" 🆕 快照比对: 有变动")

    # 更新快照
    with open(snapshot_path, 'w', encoding='utf-8') as f:
        f.write("\n".join(current))
    return True

# ===============================
# 4. 抽样测速逻辑（量化版：512KB + 带宽计算）
# ===============================
# 采样口径与 m3u-checker-max 的 DOWNLOAD_TARGET_BYTES（1MB）对齐，避免同一台服务器两边带宽口径不一致
PROBE_DOWNLOAD_TARGET = 1024 * 1024
PROBE_TIMEOUT_PER_URL = 10          # 单URL最多10秒（采样目标1MB，2Mbps 流约需4s，留足余量）
SOURCE_META_FILE = "output/source-meta.json"

async def async_fast_ip_probe(client, host_port, url_list):
    """
    异步测试IP:port的流质量（同IP的多个URL并发测试）
    返回: (is_alive, host_port, bandwidth_mbps, log_message)
    """
    # 同IP的多个URL并发测试（最多3个）
    async def _probe_single_url(test_url):
        start = time.time()
        try:
            async with client.stream("GET", test_url, timeout=httpx.Timeout(10, connect=4, read=6)) as r:
                if r.status_code == 200:
                    down = 0
                    async for chunk in r.aiter_bytes(chunk_size=64*1024):
                        down += len(chunk)
                        if down >= PROBE_DOWNLOAD_TARGET:
                            elapsed = time.time() - start
                            bw = round(down * 8 / elapsed / 1_000_000, 1)
                            return True, bw
                        if time.time() - start > PROBE_TIMEOUT_PER_URL:
                            break
                    # 下载不足但拿到了一些数据
                    elapsed = time.time() - start
                    bw = round(down * 8 / elapsed / 1_000_000, 1) if down > 4096 else 0
                    if bw > 0:
                        return True, bw
        except (httpx.RequestError, httpx.TimeoutException):
            pass
        return False, 0.0
    
    async def _probe_with_retry(test_url):
        for attempt in range(3):
            try:
                result = await _probe_single_url(test_url)
                if result[0]:
                    return result
            except Exception:
                pass
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
        return False, 0.0

    # 并发测试最多3个URL（带重试）
    tasks = [_probe_with_retry(url) for url in url_list[:3]]
    results = await asyncio.gather(*tasks)
    
    # 取最佳结果
    best_bw = 0
    for is_alive, bw in results:
        if is_alive and bw > best_bw:
            best_bw = bw
    
    if best_bw > 0:
        return True, host_port, best_bw, f" 🟢 [存活] {host_port:<21} | {best_bw:.1f}Mbps"
    elif any(r[0] for r in results):
        return True, host_port, best_bw, f" 🟡 [弱流] {host_port:<21} | {best_bw:.1f}Mbps"
    else:
        return False, host_port, 0.0, f" 🔴 [无流] {host_port:<21}"


# ===============================
# 5. 运行主逻辑 (async)
# ===============================
async def main():
    start_time = time.time()
    changed = has_data_changed(SOURCE_IP_FILE)

    # 预初始化，确保即使数据为空也有定义，防止 summary 阶段 NameError
    ip_map, url_map = {}, {}
    valid_hostports = set()

    if os.path.exists(SOURCE_NONCHECK_FILE):
        with open(SOURCE_NONCHECK_FILE, encoding="utf-8") as f:
            lines = [l.strip() for l in f if "," in l]

        if lines:
            # 1. 归集要测试的 IP:port 和 URL
            ip_map, url_map = {}, {}
            for line in lines:
                try:
                    url = line.split(",", 1)[1]
                    host_port = url.split("/")[2]
                    ip_key = host_port.split(":")[0]
                    if ip_key not in ip_map: ip_map[ip_key] = []; url_map[ip_key] = []
                    ip_map[ip_key].append(host_port)
                    url_map[ip_key].append(url)
                except (ValueError, IndexError): continue

            live_print(f"━━━ 🎬 抽样测速 ━━━━━━━━━━━━━━━━━━━━━━━━  🌐 {len(ip_map)} IP (async)")
            valid_hostports, logs = set(), []
            meta_data = {}

            # 构建 IP -> [(host_port, url_list), ...] 映射（同IP多端口并发）
            ip_to_hostports = {}
            for ip_key, urls in url_map.items():
                ip_to_hostports[ip_key] = [(hp, urls) for hp in ip_map[ip_key]]

            # 异步并发测速（同IP多端口并发 + 提前满足）
            probe_workers = int(os.environ.get("PROBE_WORKERS", "50"))
            sem = asyncio.Semaphore(probe_workers)
            ip_found = set()  # 已找到有效端口的 IP，跳过剩余端口
            probe_results = {}  # hp -> (ok, bw) 用于批量更新评分
            
            async with httpx.AsyncClient(
                limits=httpx.Limits(max_keepalive_connections=300, max_connections=1000),
                timeout=httpx.Timeout(connect=4, read=6, write=5, pool=2)
            ) as client:
                async def bounded_probe(hp, urls):
                    async with sem:
                        return await async_fast_ip_probe(client, hp, urls)
                
                # 滚动窗口并发（同IP多端口并发，任意端口成功后跳过该IP剩余端口）
                pending = set()
                all_ips = list(ip_to_hostports.items())  # [(ip, [(hp, urls), ...]), ...]
                ip_idx = 0
                hp_idx_per_ip = {}  # ip -> 当前测到第几个端口
                
                # 初始化：每个 IP 先测第一个端口
                for ip, hps in all_ips[:probe_workers]:
                    if hps:
                        hp, urls = hps[0]
                        pending.add(asyncio.create_task(bounded_probe(hp, urls)))
                        hp_idx_per_ip[ip] = 1
                ip_idx = min(probe_workers, len(all_ips))
                
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        ok, hp, bw, msg = task.result()
                        ip = hp.split(":")[0]
                        live_print(msg)
                        logs.append(msg.strip())
                        probe_results[hp] = (ok, bw)
                        if ok:
                            valid_hostports.add(hp)
                            meta_data[hp] = {"bandwidth_mbps": bw}
                            ip_found.add(ip)  # 该 IP 已找到有效端口
                    
                    # 补充新任务（跳过已成功的 IP）
                    while len(pending) < probe_workers and ip_idx < len(all_ips):
                        ip, hps = all_ips[ip_idx]
                        # 如果该 IP 已成功，跳过剩余端口
                        if ip in ip_found:
                            ip_idx += 1
                            continue
                        # 测试该 IP 的下一个端口（如果还有）
                        hp_idx = hp_idx_per_ip.get(ip, 0)
                        if hp_idx < len(hps):
                            hp, urls = hps[hp_idx]
                            pending.add(asyncio.create_task(bounded_probe(hp, urls)))
                            hp_idx_per_ip[ip] = hp_idx + 1
                        else:
                            # 该 IP 所有端口都测完了，下一个 IP
                            ip_idx += 1

            # 保存所有评分更新
            if probe_results:
                all_scores = load_source_scores()
                for hp, (ok, bw) in probe_results.items():
                    update_source_score(all_scores, hp, ok, bw)
                save_source_scores(all_scores)

            # 写入元数据供下游 m3u-checker-max 使用（_version 字段用于跨项目接口版本控制）
            if meta_data:
                meta_json = {
                    "_version": 2,
                    "_generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "_method": {
                        "name": "sample_download",
                        "sample_bytes": PROBE_DOWNLOAD_TARGET,
                        "timeout_seconds": PROBE_TIMEOUT_PER_URL,
                        "metric": "bandwidth_mbps",
                    },
                    **meta_data,
                }
                await asyncio.to_thread(atomic_write, SOURCE_META_FILE, json.dumps(meta_json, ensure_ascii=False, indent=2))
                live_print(f" 📝 服务器元数据已写入: {SOURCE_META_FILE} ({len(meta_data)} 台, v{meta_json['_version']})")

            # ==========================================
            # 6. 重新拼装存活 IP 并写入 source-m3u.txt（标准 M3U 格式）
            # ==========================================
            live_print(f"━━━ 💾 数据重组与归档 ━━━━━━━━━━━━━━━━━━━━━")

            # 先写日志
            await asyncio.to_thread(
                atomic_write, LOG_FILE,
                f"服务器抽测报告 | 时间: {datetime.now()}\n" + "\n".join(sorted(logs))
            )
            live_print(f" 📝 成功覆写日志: {LOG_FILE}")

            # 读取 RTP 模板进行重新组装（RTP 解析与拼接改用 utils 公共函数）
            rtp_entries = parse_rtp_entries(RTP_FILE)
            if not valid_hostports:
                # 没有存活 IP，清空文件
                await asyncio.to_thread(atomic_write, SOURCE_M3U_FILE, "")
                live_print(f" 📝 存活 IP 为 0，已清空 {SOURCE_M3U_FILE}")
            elif rtp_entries:
                m3u_lines = build_m3u(rtp_entries, valid_hostports)
                await asyncio.to_thread(atomic_write, SOURCE_M3U_FILE, "\n".join(m3u_lines))
                live_print(f" 📝 成功重组纯净版: {SOURCE_M3U_FILE} (标准M3U)")
                live_print(f"✨ 测速结束: 存活 {len(valid_hostports)} 个 IP | 生成 {len(m3u_lines)-1} 条纯净链接")
            else:
                # 有存活 IP 但 RTP 模板缺失/为空：写入空 M3U 头，避免下游使用过期数据
                await asyncio.to_thread(atomic_write, SOURCE_M3U_FILE, "#EXTM3U\n")
                live_print(f" ⚠️ RTP 模板为空或缺失 {RTP_FILE}，已写入空 M3U 头")

    # ==========================================
    # 7. 数据变动小结
    #    （下游仓库联动触发已统一移至 .github/workflows/main.yml，
    #     此处仅汇报本次数据是否相较上次提交有变动）
    # ==========================================
    live_print("\n⚖️ ========== 数据变动 ==========")
    live_print(f"📌 source-ip.txt 相对上次提交: {'🆕 有变动' if changed else 'ℹ️ 无变动'}")
    live_print("🔗 下游触发(m3u-checker-max)由 CI 统一处理")

    elapsed = round(time.time() - start_time, 2)
    # 无流/失败 IP 数：按 IP 维度统计（避免 IP 与 hostport 维度混用导致负值）
    ip_found_count = len(set(hp.split(":")[0] for hp in valid_hostports))
    out_of_ip_count = max(0, len(ip_map) - ip_found_count)

    log_section("测速 — 阶段摘要", "🎬")
    live_print(f"  源发现结果 → 抽样测速 → 数据变动")
    live_print(f"")
    live_print(f"  ┌─ 阶段: 测速结果")
    live_print(f"  │  ├ 上游有效服务器 ..... {len(ip_map):>4} 个 (来自 source-ip.txt)")
    live_print(f"  │  ├ 有流响应 .......... {len(valid_hostports):>4} 个")
    live_print(f"  │  └ 无流/失败 ......... {out_of_ip_count:>4} 个")
    live_print(f"  │")
    live_print(f"  └─ 阶段: 数据变动")
    live_print(f"     ├ 本次数据: {'🆕 有变动' if changed else 'ℹ️ 无变动'}")
    live_print(f"     └ 耗时 ............. {elapsed:>7.2f}s")
    live_print(f"")

    # ── Job Summary ──
    write_summary("### 🎬 阶段摘要 — 测速\n")
    write_summary("| 阶段 | 指标 | 数值 |")
    write_summary("|------|------|------|")
    write_summary(f"| ① 测速 | 待测服务器 | {len(ip_map)} 个 |")
    write_summary(f"| ① 测速 | 有流响应 | {len(valid_hostports)} 个 |")
    write_summary(f"| ① 测速 | 无流/失败 | {out_of_ip_count} 个 |")
    write_summary(f"| ② 数据变动 | source-ip | {'🆕 有变动' if changed else 'ℹ️ 无变动'} |")

    write_summary(f"\n> ⏱️ 总耗时: {elapsed}s")
    write_summary(f"\n> 🔗 下游触发(m3u-checker-max)由 CI 统一处理")

    live_print("\n✅ 测速完成，下游联动由 GitHub Actions 统一触发。")

if __name__ == "__main__":
    asyncio.run(main())

