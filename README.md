# 缠论 Pro

系统从各市场已收盘 K 线计算分型、笔、线段、中枢和买卖点，供图表、选股与持仓监听共用。交易由用户执行。

## 启动

已配置的 Windows 环境可从项目根目录启动。

```powershell
.\windows_run.bat
```

默认访问 [本地图表](http://127.0.0.1:9900)。开发时可用 `poetry run python web/chanlun_chart/app.py` 直接启动。

更新规则后，运行 `ops/restart_web.ps1` 重新加载。若当天全市场批次已完成，可加 `-KeepCompletedScreeningSchedule` 保留下一次筛选的计划时刻。历史批次保留当时的规则版本，监听按新版本复核。

## 安装和配置

项目声明的 Python 版本为 3.10–3.13，Windows 本地依赖 wheel 位于 `package/`，构建标记 `1zh` 表示源码注释已中文化；原始包名和 SHA-256 记录在各包的 `LOCALIZATION-NOTICES.txt` 中。可运行 `windows_install.bat`，也可手动安装依赖和启动预检需要的 Chromium。

```powershell
python -m pip install poetry
poetry install
poetry run python -m playwright install chromium
if (-not (Test-Path src/chanlun/config.py)) {
    Copy-Item src/chanlun/config.py.demo src/chanlun/config.py
}
```

按行情源需要添加 `hk`、`usmart`、`cn-extra` 或 `futures`，例如 `poetry install --extras hk --extras usmart`。

| 配置 | 用途 |
| --- | --- |
| `.env` 中的 `CHANLUN_LOGIN_USERS` | 用户名到密码哈希的 JSON 对象。密码哈希可用下方命令交互生成。 |
| `CHANLUN_WEB_HOST`、`CHANLUN_WEB_PORT` | Web 监听地址和端口，默认 `127.0.0.1:9900`。 |
| `src/chanlun/config.py` | 通过 `EXCHANGE_A`、`EXCHANGE_US` 等选择行情源，通过 `DATA_PATH`、`DB_TYPE` 配置存储。 |
| `ops/qmt_exe_path.txt` | 使用 QMT 时创建此文件，首条非空、非 # 注释行填写桌面快捷方式所指向的 `bin.x64\XtItClient.exe` 绝对路径。路径可含空格，直接填写即可。 |
| 钉钉通知 | 在 `.env` 配置 `CHANLUN_DINGTALK_WEBHOOK`、`CHANLUN_DINGTALK_KEYWORD`，加签机器人另配 `CHANLUN_DINGTALK_SECRET`。在自动任务页开启推送。 |

在 PowerShell 中运行以下命令，两次输入同一密码。将输出的 scrypt 哈希填入对应账号的配置。

```powershell
poetry run python -c @'
from getpass import getpass
from werkzeug.security import generate_password_hash

password = getpass('登录密码：')
if not password or password != getpass('再次输入密码：'):
    raise SystemExit('密码为空或两次输入不同')
print(generate_password_hash(password, method='scrypt'))
'@
```

Windows 自启动由 `ops/install_app_autostart.ps1` 注册。默认安装 QMT 和 Web 看护。可用 `-QmtOnly`、`-WebOnly` 或 `-FrpOnly` 单独安装对应任务。FRP 模式支持 `-PoolSize` 和 `-PollSeconds`，默认值分别为 3 和 10。

QMT、长桥、盈立和富途等行情源需要相应客户端或凭证。可用周期、历史深度和实时权限以所选行情源为准。

## 使用入口

| 页面 | 可以做什么 |
| --- | --- |
| 图表 `/` | 查看分型、笔、线段、当前周期中枢和买卖点，在「指标 & 策略」搜索 `kdj`、AMA、ATR 等指标，也可用 `/?default_study=kdj` 直接打开 KDJ 副图，配合成交量、MACD、MACD_HTF 复核，保存布局和手动画线。 |
| 自选 | 管理跨市场关注组和持仓组，从自选标的切换到缠论图表。 |
| 选股工作台 `/screening` | 手动筛选买卖点，按板块归类查看已有候选，核对确认时间、证据和历史批次。 |
| 自动任务 `/monitor` | 配置定时筛选、盘中轮巡、持仓和候选监听，查看提醒与发送回执。 |

自动任务启用后，默认在交易日北京时间 11:35 和 15:10 筛选 A 股及人工关注组，实际范围和时刻以页面保存的设置为准。

### 缓存与恢复

图表磁盘缓存按完整键的 SHA-256 摘要命名，区分大小写、标点和带冒号的合约代码。升级后首次打开旧图会重新计算，无需手动清空缓存。历史接口和通知历史共用的压缩响应缓存最多保留 160 条、64 MiB。

监听状态分别原子写入 `state.json` 和 `state.backup.json`。主文件损坏时，系统尝试保留损坏副本，并用通过校验的备份恢复。若主文件缺失、只有备份，恢复后自动任务和推送均暂停，可在「自动任务」核对并重新启用。两个已有副本都无法读取时，系统保留文件并报错。

### 计算链路

图表、选股和监听使用同一套线段和中枢取价规则。可按计算顺序核对[笔的取舍](src/chanlun/core/stroke_resolver.py)、[线段的构建](src/chanlun/core/xd_calculator.py)、[一、二类点的转折与回试及三类点的离开与返回](src/chanlun/core/points.py)和[退出参考价](src/chanlun/cl_utils/point_exits.py)。

图表、选股和监听都经 `build_strict_chart_cd` 创建同一个 [CL](src/chanlun/core/cl.py)，再由 [图表快照](src/chanlun/cl_utils/strict_chart.py) 输出结构。盘中更新和历史回放使用相同的笔、线段及确认规则。

| 位置 | 责任 |
| --- | --- |
| `core/bi_calculator.py`、`core/xd_calculator.py` | 从合并 K 线、分型和特征序列确定笔和线段。 |
| `core/cl.py`、`segment_evidence.py`、`structure_analysis.py` | 主图、选股和监听使用 CL 已计算的确认线段。历史证据可从冻结笔核验相同的线段与 UTC 确认时刻。 |
| `core/center_scan.py`、`centers.py` | 从已确认的线段直接核验中枢及其延伸、离开和回试。 |
| `core/points.py`、`point_evidence.py`、`macd_htf.py` | 生成并复核买卖点。同向力度来自原始高周期 MACD。 |
| `screening/consolidation.py`、`interval_evidence.py` | 前者按本周期已确认线段核验盘整背驰，后者只校验旧批次冻结的区间证据。 |
| `screening/runner.py`、`rules.py`、`confirmation.py` | 手动选股、定时选股和监听共用图表的缠论结构。5m 和 30m 可单选或同时运行，各自用本周期的已确认买卖点入选。三买、三卖对称核验时间、价格与结构有效性，中枢序号可在结果中查看。 |
| `screening/markets.py`、`runtime_cache.py` | 核对交易时段、收盘和行情完整性。日常续算与独立冷回放分别管理。 |
| `screening/evidence.py`、`cache.py`、`worker_pool.py` | 分别负责冻结证据、可重算结果和后台批次执行。 |

## 开发验证

```powershell
poetry run pytest -q
$chartTests = Get-ChildItem web/chanlun_chart/cl_app/static/js/__tests__ -Filter *.test.js
node --test $chartTests.FullName
poetry run ruff check check_env.py src web tests ops
```

Python 离线用例覆盖行情适配、增量计算、选股证据、跨市场自选、登录和部署脚本。前端图表和选股回归使用 `tests/fixtures/` 中的固定样本。

用 `poetry run python ops/benchmark_offline.py` 复测 14 个离线场景。脚本使用固定合成行情、临时文件和 SQLite 数据库，逐项预热后输出采样次数和耗时中位数（毫秒）。其中图表 HTTP 编码只测响应生成，目录查询使用已准备好的索引，分批读取使用已写完的文件。各项不含外部行情下载、浏览器绘制或真实通知投递。

在相同环境下交替运行两个版本，比较同名场景。加 `--core-only` 可只运行原有的 8 项，覆盖完整计算、逐根回放、首屏预览、日线窗口、监听分页、批量写库和包含关系处理。

修改 TradingView 数据传输层后，在 `web/chanlun_chart/datafeed` 下执行 `npm install` 和 `npm run build`，并同步提交生成的 `cl_app/static/datafeeds/udf/dist/bundle.js`。详见[行情适配器构建说明](web/chanlun_chart/datafeed/README.md)。

源码注释和文档字符串使用中文。函数名、协议字段、工具指令和示例命令按原拼写保留。随包组件的原始署名见[第三方许可说明](THIRD_PARTY_NOTICES.txt)。
