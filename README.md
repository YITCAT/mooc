# YITCAT 刷课助手

面向个人自用的刷课工具：每个平台一个账号、串行执行、多平台适配器架构。
内置英华学堂平台，后续接其他平台只需新增一个适配器模块，核心引擎和终端不用改。

作者：**Jay** · 仅供学习与交流，请勿用于代刷或二次售卖。

## 依赖

- Python 3.10+
- `requests`、`rich`（运行依赖）
- `pytest`（仅开发测试）
- `pyinstaller`（仅打包 exe 时用）

## 安装

用 uv（推荐）：

```bash
uv sync
uv run mooc --help
```

或传统方式：

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt   # Windows
# source .venv/bin/activate && pip install -r requirements-dev.txt   # Linux/macOS
```

## 使用

### 双击 exe（给不会用终端的用户）

把 `dist\mooc.exe` 拷到任意位置，**双击即可**：会自动弹出一个终端窗口。

- 首次双击：进入账号配置向导，按提示输入学号、姓名、密码（密码不回显），保存后**自动开始刷课**。
- 以后双击：检测到已配置账号后直接开始刷课（无确认步骤）。
- 刷课结束或按 `Ctrl+C` 中断后，窗口会停在「按回车键退出」，不会一闪而过。

### 命令行（进阶）

首次先配置账号（每平台一个）：

```bash
uv run mooc account add -p yinghua --username 学号 --password 密码 --name 姓名
uv run mooc account list                  # 查看已配置账号
uv run mooc account remove -p yinghua     # 移除某平台账号
```

运行刷课：

```bash
uv run mooc run                           # 运行默认平台（yinghua）
uv run mooc run -p yinghua                # 指定平台
uv run mooc run -d                        # 试运行：不登录、不刷课、不写数据
uv run mooc run --no-resume               # 忽略断点，全部重刷
uv run mooc run -u 站点 -s 学校ID -i 10 -t 10   # 覆盖站点/学校/心跳参数
```

查看统计：

```bash
uv run mooc stats                         # 最近一轮的状态统计与结果明细
uv run mooc stats -p yinghua              # 只看某平台
```

直接 `python main.py ...` 也可以，子命令与参数完全一致。

> 命令行必须写子命令（`run` / `account` / `stats`）。单独 `mooc -d` 或 `mooc -p yinghua` 这类省略 `run` 的写法不受支持；不带任何参数时进入双击启动器向导。

> 安全提示：`account add --password` 会把密码留在 shell 历史/进程列表里；省略 `--password` 可改用交互式输入（不回显）。

## 数据文件

所有数据统一存一个文件 `.mooc-data.json`（在 exe 同目录），包含：

- `accounts`：每个平台的账号（学号、密码、姓名、站点参数）
- `progress`：节点级断点记录（TTL 内已完成的节点自动跳过）
- `runs` / `results`：运行历史与每轮结果明细

该文件含明文密码，**不要提交到 git、不要分享**。删掉它即可清空全部数据。
文件新建时权限为 `0600`（仅当前用户可读）；损坏时会自动备份为 `.mooc-data.json.corrupt-<时间戳>` 再重置，不会静默清空。

英华学堂登录若触发图形验证码，会把验证码图片 POST 到第三方打码平台 `https://api.opop.vip/captcha/recognize` 识别（超时 20 秒）；介意的话请知悉这一外部数据传输。

## 打包 exe

```bat
build.bat
```

或 `.venv\Scripts\python.exe build.py`。产物 `dist\mooc.exe` 是单文件，
拷贝到任意机器即可运行（需先 `account add` 配置账号）。打包不会包含数据文件。

## 扩展新平台

1. 在 `mooc/platforms/` 新建模块，实现 `PlatformAdapter` 协议：
   `login / get_courses / get_nodes / get_progress / resume_point / study_node / close`，
   统一返回 `models.py` 里的 `Course / Node / Progress` 等类型；
   失败时抛 `errors.py` 里的统一异常。
2. 在 `mooc/platforms/__init__.py` 的注册区 import 并 `platforms.register(...)`。
3. 用 `mooc account add -p 新平台 ...` 配好账号，`mooc run -p 新平台` 即可。

引擎、终端、存储都不用改。
