# get-m3u

全自动 IPTV（udpxy）源发现与质量探测流水线。在广东电信网络内发现可用的 udpxy 代理服务器，探测其流媒体带宽，并生成标准 M3U 播放列表，自动触发下游仓库更新。

## 工作原理

```
GitHub Actions（每 3 小时）
  ├─ main.py   源发现：APNIC 全量广东电信段 + 公开源候选 + 可选被动源(Quake/Hunter/InternetDB) + FOFA → 端口轮换扫描 → 离线归属地校验 → 异步 UDPXY 指纹探测
  └─ probe.py  质量探测：变动检测 → 异步带宽测速 → 重组纯净 M3U
        ↓（CI 统一触发）
  └─ JE668/m3u-checker-max
```

## 目录结构

| 路径 | 说明 |
|------|------|
| `main.py` | 源发现主程序 |
| `probe.py` | 质量探测与数据重组 |
| `utils.py` | 公共工具（日志 / 原子写入） |
| `ip2region/` | 离线 IP 归属地查询库（vendored，非 pip 安装） |
| `data/` | 发现库、APNIC 全量段缓存、端口统计、被动源缓存（`passive_cache.json`）、RTP 模板、ip2region 数据库 |
| `output/` | 成品：`source-ip.txt` / `source-m3u.txt` / `source-m3u-noncheck.txt` / `source-meta.json` / `log.txt` |
| `.github/workflows/main.yml` | CI 调度与编排 |

## 配置（GitHub Secrets）

| Secret | 用途 |
|--------|------|
| `FOFA_COOKIE` | FOFA 情报平台登录 Cookie，用于抓取初始 IP 段。未配置则跳过 FOFA 刮取 |
| `QUAKE_API_KEY` | 可选：360 Quake API Key，按 udpxy 响应特征补充候选（结果缓存 24h） |
| `HUNTER_API_KEY` | 可选：奇安信 Hunter（鹰图）API Key，按 udpxy 页面特征补充候选（结果缓存 24h） |
| `PAT_TOKEN` | 具有 `workflow` 权限的 GitHub Personal Access Token，用于触发下游仓库 workflow |

## 本地运行

```bash
pip install -r requirements.txt
export FOFA_COOKIE="..."   # 可选
python main.py             # 源发现
python probe.py            # 质量探测
```

## 发现扩展与调优（环境变量）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `APNIC_MAX_24_PER_BLOCK` | `0` | 每个 APNIC 块最多展开的 /24 数；`0`=全量枚举广东电信段（约 8.5 万个） |
| `SCAN_SEGMENT_QUOTA` | `800` | 每轮最多扫描的段数（生产中段必扫 + 其余按未扫优先轮换） |
| `SCAN_TASK_BUDGET` | `1500000` | 单轮扫描总任务预算；active 端口变多时按预算自动收敛配额，`0`=不限 |
| `DORMANT_PORT_REVIVAL_PER_RUN` | `3` | 每轮从历史高产但已休眠的端口中轮换复活试扫的个数，`0`=关闭 |
| `FOFA_API_PAGES` | `3` | FOFA API 翻页数（需要 `FOFA_EMAIL`+`FOFA_API_KEY`；免费账号无 API 权限） |
| `CRAWLER_PROBE_ENABLED` / `CRAWLER_PROBE_LIMIT` | `1` / `300` | 是否直接验证公开源里抓到的 `ip:port`，以及最多验证多少个广东电信候选 |
| `PASSIVE_PROBE_LIMIT` | `300` | 被动源候选经广东电信过滤后最多验证多少个 |
| `PASSIVE_MAX_PAGES` / `PASSIVE_CACHE_TTL` | `1` / `86400` | 每个被动平台最多翻页数 / 结果缓存秒数（省免费额度） |
| `INTERNETDB_ENABLED` / `INTERNETDB_MAX_IPS` | `1` / `100` | 是否用 Shodan InternetDB（免费、无需 Key）对存活 IP 做开放端口富化，及单轮最多查询 IP 数 |

## 输出文件

- `output/source-ip.txt`：存活服务器清单（`ip:port`）
- `output/source-m3u.txt`：标准 M3U，仅包含测速有流的纯净链接
- `output/source-m3u-noncheck.txt`：兼容格式（未做带宽校验）
- `output/source-meta.json`：每台服务器的测速带宽（Mbps）
- `output/log.txt`：本次抽测明细日志

## 依赖说明

- 运行时依赖仅 `httpx`（`requirements.txt`）。
- `ip2region` 为 **vendored** 依赖（源码在 `./ip2region`，数据库为 `data/ip2region.xdb`）。**请勿单独升级 `ip2region.xdb` 而不同步升级 Python 代码**，否则返回结构变化可能导致解析错误。CI 会自动更新 `.xdb` 数据文件。

## 下游联动

源发现与测速完成后，由 `.github/workflows/main.yml` 通过 `gh` CLI **统一触发**下游仓库（避免重复触发）：

- `JE668/m3u-checker-max`（`update.yml`，分支 `main`）

> iptv-api 已作为独立项目隔离，本仓库不再触发它。

## 数据契约

- **出站 `output/source-meta.json`（v2）**：`_version` / `_generated_at` / `_method`（采样口径：`sample_bytes=1MB`、`timeout_seconds`、`metric=bandwidth_mbps`）+ 每台服务器的 `bandwidth_mbps`。采样大小已与 m3u-checker-max 的 `DOWNLOAD_TARGET_BYTES` 对齐。
- **入站反馈**：读取 `JE668/m3u-checker-max` 的 `output/feedback.json`（优先 `gh-pages` 分支，失败回退 `main`）。v2 中 `best_bw` 为真实带宽（Mbps），`dead_ips` 用于把全挂服务器降权。

## License

见 `LICENSE`。
