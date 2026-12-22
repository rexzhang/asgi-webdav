# 性能测量与兼容性验证指南（GIL / FT）

本项目附带一套测量工具（`tools/perf`，入口 `python -m tools.perf`），用于检查两个方向的问题：

1. 不同解释器的兼容性：GIL/FT(free-threaded)
2. 性能优化参考：热点在哪里、哪些优化方向值得投入。

工具优先使用 Python 3.15 引入的机制：`profiling.sampling`（Tachyon 采样剖析器，PEP 799，唯一支持 FT 构建的采样器）、默认帧指针（PEP 831，利好 Linux perf）。Windows 不在测量范围内。

## 1. 环境模型

| 环境                  | 目标               |
| --------------------- | ------------------ |
| macOS                 | 日常开发快速检测   |
| Linux（lima VM 载体） | 类生产环境完整检测 |

- lima 能否替代 macOS：出最终测量数字可以（Linux 无采样权限摩擦、与未来 CI 口径一致）；日常诊断迭代不建议（开发热循环每次进 VM 摩擦大，且 guest 与宿主争抢资源）。
- 代表性缺口：lima 是 Debian glibc + virtio 磁盘，生产镜像是 Alpine musl——lima 的绝对值是"Linux-glibc-VM 风味"；需要生产风味绝对值时，用生产 Docker 镜像在 Linux 上测。热点分布跨 OS 稳定，相对结论可迁移。
- lima VM 内测量时 fixtures 拷入 VM 本地磁盘（不走共享挂载），VM CPU/内存配额固定。

## 2. 解释器矩阵

滚动版本窗口：始终只覆盖最新的两个 Python 版本（当前 3.14 + 3.15），随项目年度升级滚动。

| flavor                     | 标签        | macOS 来源                    | lima 来源                                                 |
| -------------------------- | ----------- | ----------------------------- | --------------------------------------------------------- |
| GIL 3.14（滚动第二版本）   | `py314`     | `.venv314/bin/python`         | 不默认构建                                                |
| GIL 3.15                   | `py315`     | `.venv/bin/python`            | 源码构建                                                  |
| FT 3.15（`--disable-gil`） | `py315t`    | 暂缺（brew 无 FT 构建，跳过） | 源码构建                                                  |

- FT 下 uvloop/httptools 可能无 wheel：安装走三级递进（wheel → 源码编译 → 跳过，回退 asyncio）；`compat` 会记录实际事件循环（解析 uvicorn banner），跨 flavor 对比时注意 loop 口径。
- pytest 在 FT venv 下用 `-o addopts=` 剥离 `--cov`（coverage 的 C 扩展可能不可用）。

## 3. 工具使用

所有测量命令（`bench`、`compat`、`micro`、`inproc`、`profile`、`run`、`vm setup`、`vm compat`、`vm bench`、`vm perf`）在 macOS 运行时会自动启动 `caffeinate -dims` 保持唤醒；`caffeinate` 不能阻止合盖触发的 clamshell sleep，测量时应接通电源并保持开盖或外接显示。每次测试开始前，工具会按 `pyproject.toml` 与 requirements 声明的依赖指纹检查并同步宿主机或 VM 的选定 venv，缺失依赖会先安装，安装或导入检查失败则直接中止而不进入测试；首次同步或依赖变更后的同步可能较慢。

```bash
# 前置检查（解释器矩阵 / oha / lima / Tachyon 权限）
.venv/bin/python -m tools.perf preflight

# 生成固定数据（含 4k/64m 文本、HTML/JSON、阈值边界样本与不可压缩样本；按清单补齐缺失文件）
.venv/bin/python -m tools.perf fixtures

# 兼容性：pytest 全套 + 冒烟负载 + 环境采集
.venv/bin/python -m tools.perf compat -p py315

# 吞吐矩阵（默认 9 个 workload × 并发 1/4/16 × 5 重复）
.venv/bin/python -m tools.perf bench -p py315 -p py314
.venv/bin/python -m tools.perf bench --quick            # 冒烟
.venv/bin/python -m tools.perf bench --stall            # + asyncio 阻塞检测

# 压缩专项（默认 9 项矩阵不变；显式使用 stdlib driver）
.venv/bin/python -m tools.perf bench --suite compression --loadgen driver -p py315
.venv/bin/python -m tools.perf bench --suite compression-boundary --loadgen driver -p py315
.venv/bin/python -m tools.perf bench --suite compression-threshold --loadgen driver -p py315 --compression-min-length 1024
.venv/bin/python -m tools.perf vm bench --suite compression --duration 5 --repeats 3 --warmup 1

# 阶段扫描可用显式 -w 选择子集；--suite 与 -w 或 --quick 互斥
.venv/bin/python -m tools.perf bench --loadgen driver -p py315 \
  -w get-64m-text-gzip-stream -w propfind-1-1000-gzip -w get-4k-text-gzip \
  --compression-worker-count 2 --compression-level recommend --compression-min-length 1024

# 采样剖析（Tachyon run 模式，输出 collapsed/flamegraph/pstats）
.venv/bin/python -m tools.perf profile -p py315 -w propfind-1-1000 --mode wall

# 微基准 / 进程内基准
.venv/bin/python -m tools.perf micro -p py315 -p py314
.venv/bin/python -m tools.perf inproc -p py315 --requests 1000

# 两次 run 对比（可作未来 CI 门禁）
.venv/bin/python -m tools.perf compare output/perf/run-A output/perf/run-B

# 基线管理（详见 §4 经典用例）
.venv/bin/python -m tools.perf baseline list                                    # / save / promote / show / remove / plot
.venv/bin/python -m tools.perf baseline save output/perf/run-A --name pre-opt   # 手动命名保存
.venv/bin/python -m tools.perf baseline promote output/perf/run-A               # 保存进代码库
.venv/bin/python -m tools.perf compare --baseline pre-opt output/perf/run-B --output report.md

# 历史日志压缩（递归扫描宿主 output/perf；先 dry-run 查看候选）
.venv/bin/python -m tools.perf logs compress --dry-run
.venv/bin/python -m tools.perf logs compress
.venv/bin/python -m tools.perf logs compress --min-size 4096 --force

# 一键 macOS 战役（compat → bench → micro → inproc → profile）
.venv/bin/python -m tools.perf run

# Linux 腿（lima VM：自动创建、源码构建三个解释器、跑完整矩阵）
.venv/bin/python -m tools.perf vm create
.venv/bin/python -m tools.perf vm sync-repo
.venv/bin/python -m tools.perf vm setup        # ~30-60 分钟（源码构建）
.venv/bin/python -m tools.perf vm compat
.venv/bin/python -m tools.perf vm bench
.venv/bin/python -m tools.perf vm perf         # perf record + PYTHONPERFSUPPORT=1（产物自动取回宿主 output/perf/vm-perf-*/）

# Python 版本/执行模式对比图表（读既有基线渲染，不发新测量）
.venv/bin/python -m tools.perf py-versions

# 集成趋势报告（trend-<版本号>[-<hash>]-<日期>-<时间>.html + 同名 -res/）
.venv/bin/python -m tools.perf report
```

固定 fixture 清单：4k.bin、64m.bin、put-4k.bin、4k.txt、64m.txt、4k.html、1m-incompressible.txt 与 dir-{10,100,1000}。默认按清单逐项校验字节数和 SHA-256，只补齐/修复缺失或损坏的受管文件，不删除 /fs 下的运行期产物；`fixtures --recreate` 重建清单内文件并保留未知文件。

服务器日志在被测进程退出后自动归档为 `.log.gz` 并删除原始 `.log`；`.log.gz` 可直接用 `gzip -dc` 或 `zcat` 查看，`bench` 的 stall 解析等读取路径透明支持两种格式。`logs compress` 递归压缩宿主 `output/perf` 下的历史 `.log`（可传 `PATH` 指定目录），默认跳过最近 60 秒内修改的文件以防碰到活跃任务，`--force` 关闭该保护，`--min-size` 按字节过滤小文件，`--dry-run` 只报告候选数量和原始字节；命令不进入 Lima VM guest，且应在确认无性能任务运行时执行。

`vm compat` / `vm bench` 的结果经 `limactl cp` 取回并以二进制方式合并进同一 run 目录（标签带 `-lima` 后缀），`--run-dir` 可把多腿结果合并到一次 run；`.log.gz` 原样保留，合并后残留的原始 `.log` 会兜底归档为 `.log.gz`。本地 `vm-fetch` 目录与临时 `vm-fetch-*.tgz` 在成功和失败路径都会清理，guest 的 `vm-results` 由下一轮覆盖。`vm compat`、`vm bench`、`vm perf` 开始前会在 guest 检查并同步所需 venv，依赖缺失或同步失败会中止测试；VM 代码来源仍需先执行 `vm sync-repo`。

解释器探测会在导入启动期可选依赖之后读取最终 GIL 状态；LDAP 的 `bonsai` 仅检查模块可用性而不执行导入（应用在首次 LDAP 认证时才延迟加载，且该扩展首次加载时可能重新启用 GIL）。若 FT 构建在导入后 GIL 被重新启用，`compat` 汇总会在 `gil_enabled` 列标记 `GIL-REOPENED`，`preflight` 也会输出该标记。被测服务启动时会记录一行 `Runtime: python=... free_threaded=... gil_enabled=...`，`compat` 从 `.log` 或归档后的 `.log.gz` 采集，并仅将 `gil_enabled` 与探针结果交叉校验；不一致时错误详情同时包含服务端与探针的 `free_threaded`/`gil_enabled` 值，日志缺少 Runtime 行时按未知处理且不判失败。PUT 冒烟会对写入后的 `/fs/put-4k.bin` 与 `/fs/put-stress.bin` 回读校验状态码、`Content-Length` 头（结果中的 `content_length` 记录该头值）和响应内容，非 `2xx` 状态类或内容校验失败按 workload 合计只增加 1 个 error。服务器就绪探测要求带 Basic 认证的 `OPTIONS /` 返回 200、包含 `DAV: 1` 与 `Allow: ...OPTIONS...` 且响应体为空。

### `TOOLS_PERF_*` 环境变量（repo 根 `.env` > 进程环境 > 默认值）

| 变量                                                      | 默认                                                 | 说明                                   |
| --------------------------------------------------------- | ---------------------------------------------------- | -------------------------------------- |
| `TOOLS_PERF_PYTHON_314 / 315 / 315T`                      | `.venv314/bin/python`、`.venv/bin/python`、空        | 解释器路径，空=跳过该腿                |
| `TOOLS_PERF_LOADGEN`                                      | `auto`                                               | `oha`、`driver` 或自动；压缩专项固定 driver，显式 oha 会被拒绝 |
| `TOOLS_PERF_DURATION / REPEATS / WARMUP`                  | `10 / 5 / 1`                                         | 统计参数                               |
| `TOOLS_PERF_CONCURRENCIES`                                | `1,4,16`                                             | 并发档位                               |
| `TOOLS_PERF_COOLDOWN`                                     | `2.0`                                                | 组合间隔秒                             |
| `TOOLS_PERF_FIXTURES_DIR / LOG_DIR`                       | `output/perf/fixtures`、`output/perf`                | 目录                                   |
| `TOOLS_PERF_SAMPLING_RATE / PROFILE_DURATION`             | `10khz / 20`                                         | profile 参数                           |
| `TOOLS_PERF_VM_NAME / VM_TEMPLATE / VM_DISK / APT_MIRROR` | `asgi-webdav-tools-d13`、`template:debian`、`40`、空 | lima VM                                |

## 4. 经典用例

### 4.1 基线比对：回归检测 / 优化收益

改动代码后，把新测量结果与既有基线比对，判定回归或量化优化收益。两种对照源：

场景 A——对照库内基线（`tools/perf/baselines/current/`，随代码提交），适合改动后回归检测：

```bash
.venv/bin/python -m tools.perf run                                   # 完整战役，结束时自动另存 output 基线
.venv/bin/python -m tools.perf compare output/perf/run-<时间戳> --fail-threshold 0.15
```

`compare` 单参数即对照库内 `current`；阈值使用比例差的小数形式（`0.15` 表示 15%），只有 regressed 方向且超过阈值的行会以非零码退出（CI 门禁预留）；缺失指标显示 n/a 且不参与门禁。

场景 B——对照本地命名基线，适合量化某次优化的前后收益：

```bash
.venv/bin/python -m tools.perf bench                                 # 优化前
.venv/bin/python -m tools.perf baseline save output/perf/run-<时间戳> --name pre-opt
# ……实施优化……
.venv/bin/python -m tools.perf bench                                 # 优化后
.venv/bin/python -m tools.perf compare --baseline pre-opt output/perf/run-<时间戳> --output report.md
```

比对报告头部展示双方的版本与 git 标识（每次 run 的 `meta.json` 自动携带 `project` 字段），报告自包含，可归档或贴进 PR；markdown 报告含逐组合 verdict（improved/regressed/flat，按指标方向判定：rps 越高越好，p99/cpu 越低越好）。

### 4.2 将当前基线保存进代码库

`tools/perf/baselines/current/` 是随代码库提交的滚动单份基线：开发改动或年度依赖/解释器升级后，在同一台机器上重跑矩阵做回归对照；历史即 git 历史（`git log -- tools/perf/baselines` 可回查任意时点）。

```bash
.venv/bin/python -m tools.perf baseline promote output/perf/run-<时间戳>
git diff tools/perf/baselines/current                                # 审阅数值变化
git add tools/perf/baselines && git commit                           # 提交
```

- 前提：git 工作树干净（脏树拒绝 promote——防止覆盖未提交的上次快照、防止基线无法钉定到 commit；`--force` 可越过）。
- 只进测量数据，且全部按排序键规范化重写（两次 promote 间 diff 只含真实数值变化）；server 日志、渲染产物（`summary.md` 等）一律排除。
- 每次 promote 整体覆盖 `current`（滚动策略，正常路径无需 `--force`）。
- 与 4.1 场景 A 构成库内基线的生命周期：检测 → 对照 → 无回归 → promote 更新。

### 4.3 热点剖析

```bash
.venv/bin/python -m tools.perf profile -p py315 -w propfind-1-1000 --mode wall
```

Tachyon run 模式把被测服务器拉起为子进程，规避 macOS 对 attach 的 `task_for_pid` 权限限制；若仍被拒，火焰图改在 lima 出（`vm perf`），Linux 无此问题。

### 4.4 FT 解释器兼容性检查

```bash
.venv/bin/python -m tools.perf vm setup        # 首次：源码构建两个解释器，~30-60 分钟
.venv/bin/python -m tools.perf vm compat       # pytest 全套 + 冒烟负载 + 环境采集
```

macOS 上 brew 无 FT 构建，FT 腿只在 lima VM 内检查。

FT 压缩卸载/并行优化验证要点：

- `compression.worker_count` 默认 `2`，把大响应压缩移出事件循环并允许不同响应并行压缩；`0` 表示事件循环同步压缩，`1` 只卸载不并行，`2` 及以上允许并发压缩任务。用户可按可用 CPU 核数调整（建议为事件循环和其他工作预留余量，可参考 `CPU 核数 - 1`）。性能测试未显式指定 `--compression-worker-count` 时统一按 `min(4, CPU 核数 - 1)` 计算：host 取宿主核数，VM 取 guest 核数。单并发只验证压缩通路，不能验证跨响应并行。
- `bench` 与 `vm bench` 支持 `--suite compression|compression-boundary|compression-threshold`，套件在宿主侧展开为具体 workload 名称并记录到 `matrix.json`；`--suite` 与 `-w/--workload` 或 `--quick` 互斥。完整专项用套件运行，阶段扫描可用显式 `-w` 选择子集；无套件时 `-w`/`-c` 会覆盖 `--quick` 默认，且并发必须为正整数。host `bench` 压缩 run 需显式传 `--loadgen driver`；VM `bench` 固定使用 driver。host `bench` 用 `--repeat` 指定重复次数并通过 `TOOLS_PERF_WARMUP` 或 Settings 固定 warmup，VM `bench` 用 `--repeats` 与 `--warmup` 覆盖时长、重复次数和预热次数（与 `--quick` 同时传入时按用法错误拒绝）。
- 压缩参数调优实验用 `--compression-level`（`fast`/`recommend`/`best`）与 `--compression-min-length`（映射到 `content_minimum_length`，非负整数）记录每次 run 的生效参数到 `matrix.json` 与 `config-*.toml`。三种编码（gzip/deflate/zstd）的专项 workload 均可显式选择；`get-*-threshold` workload 不固定预期编码，用于阈值扫描时同时覆盖压缩与 identity 响应。固定边界由 `get-512b-text-identity`（默认 1024 B 下预期 identity）、`get-512b-text-forced-{gzip,deflate,zstd}`（`identity;q=0` 强制压缩）与 `get-1k-text-{gzip,deflate,zstd}`（1024 B 等阈值压缩）确认；`head-4k-text-{gzip,deflate,zstd}` 验证 HEAD 压缩元数据，`get-4k-text-refused` 验证 406 拒绝，`get-4k-text-identity`、`get-64m-text-identity-stream`、`propfind-1-1000-identity` 与 `get-64m-bypass-identity-stream` 提供 identity 对照；`get-1m-incompressible-{gzip,deflate,zstd}-stream` 与 `get-1m-incompressible-identity` 用于低收益对照。调优时显式固定 `--compression-worker-count 2`，每档使用独立 `--run-dir`，默认不保存基线；VM 同步实验代码用 `vm sync-repo --tracked-only`，只归档当前跟踪文件并排除私有路径。
- 每个组合结束时在 `bench/<label>/<variant>/<workload>/c<N>/resources.json` 写入服务器 RSS 与线程数快照（Linux VM 取 `VmHWM` 峰值 RSS，macOS host 取当前 RSS）；资源采集失败不会中断基准，也不扩展 `summary.json` schema。对比指标 `rps`、`p99`、`cpu_per_req`、`compression_ratio` 可由 `compare --highlight-threshold 0.05` 输出；`first_byte_ms`、`first_body_ms`、`decodable_ms` 从 `summary.json` 读取 p50/p99，`cpu_per_req` 单位为毫秒/请求（`server_cpu_s / requests × 1000`，近似值）。
- 并发压缩对照应使用持续负载 `get-64m-text-gzip-stream`，配合 `propfind-1-1000-gzip`（PROPFIND 返回 207）与 `get-4k-text-gzip`（小响应对照）。每档使用独立 `--run-dir`，串行执行并分别检查 `py315-lima`（GIL）与 `py315t-lima`（FT）两条 VM 腿；zlib 在 GIL 构建下也会释放 GIL，因此应比较两腿随 `worker_count` 变化的增量，而不是只看 GIL 与 FT 的绝对值。专项矩阵默认不自动保存基线，需要保存时加 `--save-baseline`。
- 结果中 `errors` 与 `mismatches` 必须为 0；`vm bench` 任一不满足会以非零退出。run 目录内 `bench/<label>/matrix.json` 记录生效参数（含 `compression_level`、`compression_min_length`）与 `generated_at`（生成时间），`bench/<label>/config-*.toml` 保存本次服务器配置，用于核对。`errors`/`mismatches` 是全部有效 repeats 的总数，`requests` 与延迟取代表性的中位吞吐 repeat，不能用两者相除计算错误率；`server_cpu_s` 是平均每轮 CPU，换算 CPU/请求时使用代表轮 `requests` 并标注为近似值。

```bash
# 示例：GIL/FT 两腿在 VM 内分别跑 worker_count=0/1/2（每档独立 run-dir，严格串行）
.venv/bin/python -m tools.perf vm bench \
  -w get-64m-text-gzip-stream -w propfind-1-1000-gzip -w get-4k-text-gzip \
  -c 4 -c 16 --compression-worker-count 0 --run-dir output/perf/run-compress-w0
.venv/bin/python -m tools.perf vm bench \
  -w get-64m-text-gzip-stream -w propfind-1-1000-gzip -w get-4k-text-gzip \
  -c 4 -c 16 --compression-worker-count 1 --run-dir output/perf/run-compress-w1
.venv/bin/python -m tools.perf vm bench \
  -w get-64m-text-gzip-stream -w propfind-1-1000-gzip -w get-4k-text-gzip \
  -c 4 -c 16 --compression-worker-count 2 --run-dir output/perf/run-compress-w2
```

### 4.5 性能趋势回看

```bash
.venv/bin/python -m tools.perf report                           # 集成趋势报告（主推）
.venv/bin/python -m tools.perf baseline plot                    # 临时指标切片（默认 rps）
.venv/bin/python -m tools.perf baseline plot --metric p99 -w get-4k -w propfind-1-1000 -c 16
```

`report` 把所有已存基线（output 库）串成集成趋势报告写入 `output/perf/report/trend/`（命名与保留规则见 §10）：KPI 磁贴（首基线 → 最新基线）+ 每视图图表（html 内嵌 + svg/md 附属）。`baseline plot` 保留用于临时切一个指标/子集看折线。零绘图依赖（纯 stdlib SVG）。

## 5. 版本发布完整性能测试流程

完整性能测试 = **所有环境**（macOS host + lima VM）× **所有解释器**（host：py314、py315；VM：py315-lima、py315t-lima）× 默认 workload（9 项）× 并发（1/4/16）× 5 次取中位；压缩专项 workload 是显式选择项，不计入默认 9 项。仅跑 host 腿不算完整测试。

所有腿通过 `--run-dir` 合并进同一 run 目录；**严格串行执行**（lima VM 与宿主共享 CPU，并行互污）：

```bash
RUN=output/perf/run-<时间戳>

# ① host bench（全 workload × c1/4/16）
.venv/bin/python -m tools.perf bench      --run-dir $RUN
# ② host compat（pytest 全套 + 冒烟）
.venv/bin/python -m tools.perf compat     --run-dir $RUN
# ③ 同步源码到 VM
.venv/bin/python -m tools.perf vm sync-repo
# ④ VM 三解释器 compat
.venv/bin/python -m tools.perf vm compat  --run-dir $RUN
# ⑤ VM bench（结束自动 save 一份 output 库基线）
.venv/bin/python -m tools.perf vm bench   --run-dir $RUN
# ⑥ 版本对比——必须在 promote 之前（A 默认 = 代码库 current 基线）
.venv/bin/python -m tools.perf compare $RUN --output output/perf/report/releases/<名>-res/<名>.md
# ⑦ 入输出仓（趋势数据源；⑤ 已自动 save 时跳过）
.venv/bin/python -m tools.perf baseline save $RUN
# ⑧ 更新代码库滚动基线（工作树脏时需 --force，meta 如实记录 git_dirty）
.venv/bin/python -m tools.perf baseline promote $RUN [--force]
# ⑨ 三报告（releases 图文 / py-versions / trend），命名与布局见 §10
.venv/bin/python -m tools.perf report
.venv/bin/python -m tools.perf py-versions
```

releases html 的图文由 `render_release_metric_svgs`（每解释器×变体一张 A/B 分组柱状图）+ `render_compare_html` 组装，编排方式见 tools/perf 内三报告的生成调用。

判定要点：

| 项 | 规则 |
| --- | --- |
| compare 高亮 | 比例差 ±0.10 外记 improved/regressed；`--fail-threshold` 使用小数（0.15=15%），仅 regressed 且超过阈值失败；n/a 不参与门禁 |
| trend KPI 回退判定 | 比值 ≤ 0.95（rps） |
| 结论优先级 | **宿主腿为准**（KPI 所在） |
| lima FT 腿方差 | 共享 VM 跨日波动可达 ±50%，读路径均匀回退先疑环境，静默日重跑复核 |
| 噪声水位 | 同 HEAD 连跑两次差 ≥5% 或样本带 unstable MAD 标记即噪声；跨月绝对值仅定性参考 |
| 等待策略 | 事件驱动优先（后台任务完成通知）；不可用才 60s 有意义轮询 |

## 6. 兼容性判定标准（`compat`）

每个 flavor 一行结论（`compat/summary.md`）：

1. pytest 全套通过（在目标解释器下子进程运行）；
2. 冒烟负载零错误：OPTIONS / GET / PUT / PROPFIND 各 ~5s、并发 4，外加 FT 并发写压力（同路径多 PUT）；
3. 环境采集：`sysconfig Py_GIL_DISABLED`、`sys._is_gil_enabled()`（FT 构建下必须为 False，否则标记"FT 构建无效"）、uvicorn 实际事件循环、启动期依赖可用性（aiofiles/uvloop/httptools/profiling.sampling）。

## 7. 剖析输出解读

- `profile` 子命令使用 Tachyon run 模式（见 4.3）。
- 输出：`collapsed.txt`（可导入 speedscope）、`flamegraph.html`、`pstats.txt`、`profile.bin`（可用 `python -m profiling.sampling replay` 事后转任意格式）。
- 关注：`<GC>` 帧（GC 开销）、`--async-aware` 的任务栈重建、`--native` 的 C 扩展帧；`--opcodes` 可看自适应解释器特化。
- Linux 腿另有 `vm perf`：`perf record -g` + `PYTHONPERFSUPPORT=1`（3.15 默认帧指针使原生栈回溯可靠），输出 `perf.script`。

## 8. baseline 与 compare 机制

- 基线自动保存：`run` 与 `vm bench` 结束时自动把该时刻的 run 目录快照存为基线，命名规则为 `时间-短githash`（如 `20261011-162148-3b150a7`）；`baseline save --name` 可手动命名。`vm bench` 仅在 VM 执行成功、结果取回成功且期望样本键完整时才自动保存；失败或样本不完整时仍写出可诊断的 summary，但不保存基线并以非零码退出。`try_auto_save_baseline` 遇到零样本也会跳过。
- output 库基线只存轻量 JSON/md 工件（不含 raw 采样和 `.log`/`.log.gz` 日志），完整数据保留在原 run 目录；`baseline save` 重名需 `--force`。
- 名字解析 repo 优先：`compare --baseline current` 与 `baseline show current` 都指向库内基线，output 库同名条目被遮蔽（`baseline list` 以 origin 列区分两者）。
- `baseline remove` 拒绝库内基线（删除是 git 操作）；`baseline plot` 趋势只统计 output 库（库内 current 本是某条 output 基线的副本，重复计点无意义）。
- `compare` 按（interpreter, variant, workload, concurrency）四元组对齐；比对报告默认写入新一侧 run 目录（`compare-report.md` + `.json`），`--output` 可指定路径；阈值使用比例差小数，只有 regressed 且超过 `--fail-threshold` 才以非零码退出，n/a 行不计入判定。

## 9. 指标与解读口径

- 指标：RPS（吞吐）、p99 延迟、cpu_per_req（服务器每请求 CPU 秒，由 `ps` 读取子进程 CPU 时间差得出）；driver 另记录 first_byte_ms、first_body_ms、decodable_ms、mismatches、bytes_read 与 uncompressed_bytes，并根据 `X-Uncompressed-Content-Length`（identity 响应以响应体字节计）算出 `compression_ratio`；无成功样本、无响应体、未知未压缩长度或解码器不可用时对应指标为 null，摘要与 compare 显示 n/a；`compare --metric compression_ratio` 可用于压缩率对比。
- 统计：每个组合先跑 1 次预热（丢弃），再跑 N 次重复（默认 5），取 median；MAD/median > 5% 在 summary 标记 `unstable`；组合之间强制 cooldown（默认 2s）。
- 解读规则：
    - 以 median 为准；`unstable` 标记的样本不要用来下结论（增大 repeat 重测）。
    - `server cpu/sample` 是服务器子进程在该组合全部重复中的 CPU 时间均值——乘以请求数可得 cpu_per_req。
    - 负载器类型（oha vs stdlib driver）记录在每个样本里；跨解释器对比必须同一负载器。
    - FT 构建若回退 asyncio loop，与 uvloop 数字不可直接对比；对比前先对齐（在 FT venv 卸载 uvloop）。
    - run 目录 `summary.json` 带 `schema_version`。
    - 比对结论只在同机、同负载、同机器状态下有效。

## 10. 代码库中基线环境

- Macbook Air M4(4P6E)

## 11. 报告体系与产物布局

三类报告，每类一个目录（`output/perf/report/<类别>/`），文件名格式
`<类别>-<项目版本号>[-<短 hash>]-<YYYYMMDD>-<HHMMSS>.html` + 同名 `-res/` 资源目录：

| 类别        | 内容                                                                 | 生成                     |
| ----------- | -------------------------------------------------------------------- | ------------------------ |
| `releases`  | 发布对（如 v2.2.1 vs v2.2.0）：结论磁贴 + 逐平面 A/B 柱状图 + 逐键判定表 | compare + 渲染组装       |
| `py-versions` | Python 版本/执行模式平面对比（{3.14,3.15}×{gil,nogil}） | `py-versions` 子命令     |
| `trend`     | 跨全部已存基线的趋势（KPI 磁贴 + 每视图图表）                           | `report` 子命令          |

- 短 hash 仅在基线快照非干净发布态时插入（工作树脏，或 HEAD 与版本 tag 有距离）。
- **逐代保留**：每次成功生成的报告全部留存（时间戳命名），新一代不清理旧代。
- 数据本体始终在 run 目录与 baseline 存储中；报告只是渲染层，可随时重生成。
- 结论磁贴与逐键表全部由对比数据推导（KPI 键 put-4k py315 c1、逐平面中位数与升/降/平计数、最大提升/回退），无人工判断注入。
- 样式共享自 `tools/perf/trend.py` 的 `REPORT_CSS`（浅色/深色双色板）。
