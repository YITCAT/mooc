# 英华学堂网课助手（精简版 mooc）

用 Python 重写的英华学堂刷课工具：**只处理视频节点**，试题/作业/考试一律跳过。

作者：**Jay** · 仅供学习与交流，禁止二次售卖，请勿用于代刷。

## 为什么重写

旧版把账号来源拆成 4 份、并发叠了 4 层、终端有三条输出链，还带着动画和 Web 面板，太臃肿。精简版只保留一件事：把账号表的视频刷完。

| 环节 | 旧版 | 现在 |
| --- | --- | --- |
| 账号来源 | config.json + xlsx + 花名册 + 示例，多份数据要同步 | 运行时直接读 `账号密码.xlsx`，不再生成 config.json |
| 并发 | 批次 / 登录池 / 课程池 / 节点轮询 4 层，约 7N 线程 | 一个账号 = 一个线程，账号内彻底串行，账号之间并行 |
| 终端 | rich 面板 + 日志监听 + 假 TID 前缀 3 条输出链 | tqdm 进度条 + ANSI 光标控制：每账号一条彩色 `-=` 进度条真原地刷新（不堆叠），按状态着色，显示学号/姓名/节点/速率/ETA/重试次数，完成即移出；非 TTY 自动降级为普通日志 |
| 启动动画 | pyfiglet + rich Live 淡入 | 自绘 ANSI：YITCAT 大字逐字母弹出 + 抖动，青蓝渐变，约 2 秒 |
| 附加功能 | 动画、Web 面板、报告导入、自动剔除账号 | 只保留启动动画，其余全部删除 |

保留的能力：白名单优先、跳过已完成节点、24h 断点续传、登录失败账号落盘。

## 环境要求与安装

- Python 3.9+
- 依赖：`requests`、`openpyxl`、`tqdm`

```bash
python -m venv .venv
# Windows
.venv\Scripts\pip install -r requirements.txt
# Linux / macOS
source .venv/bin/activate && pip install -r requirements.txt
```

## 构建 exe（无需开发环境的机器也能运行）

项目自带构建脚本，使用**项目虚拟环境 .venv** 里的 Python 和依赖打包，产物是单文件 exe，目标机器不需要装 Python 或任何库。

```bat
:: Windows：双击 build.bat，或命令行执行
build.bat
```

```bash
# 等同于
.venv\Scripts\python.exe build.py
```

- 构建依赖：`.venv` 里需装 `pyinstaller`（一次即可）：`.venv\Scripts\python.exe -m pip install pyinstaller`
- 产物：`dist\mooc.exe`（约 12 MB），已内含 requests / openpyxl / tqdm
- 使用：把 `dist\mooc.exe` 和 `账号密码.xlsx` 放到**同一目录**直接运行，例如 `mooc.exe -w 10`
- 账号表含隐私数据，**不会**被打进 exe，需自行放到 exe 旁边
- 脚本会自动检查虚拟环境、拒绝用系统 Python 构建；中间产物在 `build\`，均在 git 忽略列表中

## 账号表

默认读取仓库根目录的 `账号密码.xlsx`（隐私文件，不会进 git）。表头需要包含：

| 序号 | 学号 | 姓名 | 登录密码 |
| --- | --- | --- | --- |
| 1 | 20260021001 | 王梓涵 | a111220 |

- 列名支持常见别名（学号/账号/用户名、姓名、登录密码/密码）。
- 也支持 CSV（自动尝试 UTF-8 / GBK 编码）。
- 密码就是表中的「登录密码」列，程序不会自行拼接。

## 用法

命令行以**短选项为主**，长选项与中文别名都兼容（例如 `-w` = `--workers` = `--并行`）。

```bash
# 全部账号开刷（默认最多 20 个账号并行）
python main.py

# 指定并行账号数（账号内始终单线程）
python main.py -w 30

# 优先刷指定学号（逗号或中文逗号分隔）
python main.py -l 20260021001,20260021002

# 只列账号，不登录不刷课
python main.py -d

# 换账号表 + 自定义节奏（短选项组合）
python main.py -f 名单.csv -w 10 -i 8 -t 10
```

Windows 用户也可以直接双击 `scripts/run.bat`。

### 参数

| 短选项 | 长选项 / 中文别名 | 说明 |
| --- | --- | --- |
| `-f` | `--file` / `--账号表` | 账号表路径，默认 `账号密码.xlsx` |
| `-w` | `--workers` / `--并行` | 并行账号数，默认自动（最多 32） |
| `-l` | `--whitelist` / `--白名单` | 优先刷课的学号，逗号分隔 |
| `-u` | `--url` / `--base-url` / `--站点` | 站点地址，默认 `https://yit.xinghanjjkj.com` |
| `-s` | `--school` / `--school-id` / `--学校` | 学校 ID，默认 0 |
| `-i` | `--interval` / `--间隔` | 心跳间隔秒数，默认 3（与步长保持 1:1 最安全） |
| `-t` | `--step` / `--步长` | 每次心跳的 studyTime 增量，默认 3（与间隔 1:1） |
| `-r` | `--restarts` / `--max-restarts` / `--重试` | 单节点失败重试次数，默认 3 |
| `-S` | `--state` / `--状态` | 断点续传文件，默认 `.moocpy-state.json` |
| `-n` | `--no-resume` / `--重刷` | 忽略断点续传记录，全部重刷 |
| `-d` | `--dry-run` / `--试运行` | 只列账号，不登录不刷课 |
| `-V` | `--version` | 显示版本号并退出 |

`python main.py -h` 可查看完整帮助。

## 终端显示与结果文件

- 启动时播放 **YITCAT** 启动动画：pyfiglet standard 大字逐字母弹出 + 轻微抖动，青蓝真彩渐变，约 2 秒；全程不可跳过，播完保留画面，进度显示在下方。非 TTY（重定向/管道）退化为静态大字，不写 ANSI 序列。
- 终端只显示**当前正在并行运行**的账号（不超过 `-w` 的数量）：每个账号一条 tqdm 进度条（彩色 `=` 已刷 / `-` 未刷，按状态变色），显示学号、姓名、节点、速率、ETA、重试次数，每秒原地刷新一次，账号一结束就从屏幕上移除，**不会**再打印已完成/失败的学生，也不会出现列表之外的学生。底部另有一条总进度条（完成人数 / 总人数 + ETA）。非 TTY（重定向/管道）自动降级为不带 ANSI 的普通日志行。
- 每个账号的明细（状态、节点数、说明）写入 `<state文件>.result.csv`（UTF-8 BOM，Excel 可直接打开），屏幕只在结束时输出一行总数汇总。
- 登录失败（账号密码错误）的账号另外保存到 `<state文件>.invalid.json`，便于单独核对。

## 断点续传与失败记录

- `.moocpy-state.json` 记录已完成的账号（键为 `站点|学号`），24 小时内不再重复刷；已完成的视频节点会自动跳过，未完成的从服务端进度继续。
- `Ctrl+C` 可靠退出：Ctrl+C 只置停止标志（不再抛异常打断线程池），正在刷的账号在当前心跳检查点退出，进度即时落盘；已中断的账号**不会**被误记为完成，下次运行从断点继续。连按两次 `Ctrl+C` 立即强制退出。

## 隐私

以下文件含真实学号/密码，均被 `.gitignore` 排除，不会进入仓库：

- `账号密码.xlsx`、`*.xlsx`、`*.csv`
- `config.json`
- `.moocpy-state.json` 及其 `.invalid.json`、`.result.csv`
- `logs/`、`*.log`

提交前请确认 `git status` 中没有上述文件。

## 开发

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```
