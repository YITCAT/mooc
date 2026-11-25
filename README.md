# 英华学堂网课助手（Python 版）

用 Python 重写的英华学堂网课助手：自动登录、拉取课程、按节点上报视频学时。
只处理视频节点，试题 / 作业 / 考试一律跳过。

作者：**Jay**
仅供学习与交流，禁止二次售卖；请勿用于代刷。

![演示](docs/preview_1.gif)

## 特性

* **只刷视频节点**：试题、作业、考试全部跳过
* **自动跳过**：已结课、已完成的课程不再重复刷
* **多账号并发**：账号之间可并行登录、并行刷课，同一账号只登录一次并复用会话
* **可控并发**：`global.threads` 控制同时刷课的账号数，`global.limit` 控制课程并发数
* **实时面板**：终端为每个并发账号显示两行——彩色进度条 + 最新心跳日志；重定向到文件/管道时自动退回普通日志
* **单文件配置**：账号、并发、白名单、自动剔除都在 `config.json` 中管理
* **白名单优先**：`global.whitelist` 中的学号优先刷课
* **自动剔除**：`global.prune_invalid` 开启后，账号/密码错误的账号会在检测到时从配置中移除（502、超时等网络错误不会误删）
* **Web 面板**：内置实时日志面板，默认只监听 `127.0.0.1`
* **健壮性**：网络请求带超时与重试上限，支持 `Ctrl+C` 优雅退出，日志按 5 MB × 3 份滚动

## 隐私与安全

这些内容**只应保存在本地**，已被 `.gitignore` 排除，不会进入仓库：

* `config.json`：包含真实学号与密码
* `logs/`、`*.log`：运行日志
* `whitelist*.txt`、`*.xlsx`、`*.xls`、`*.csv`：白名单与账号表格
* `.env`、`*.pem`、`*.key`：密钥与环境变量

提交前请确认 `git status` 中没有上述文件。仓库只保留脱敏的 `sample.config.json`。

## 环境要求

* Python 3.9 或更高版本
* 唯一的运行时依赖：`requests`

## 安装

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows
.venv\Scripts\activate

pip install -r requirements.txt
```

## 配置

复制示例配置并按需修改：

```bash
cp sample.config.json config.json
```

```json
{
  "global": {
    "server": "127.0.0.1:10086",
    "limit": 3,
    "threads": 6,
    "prune_invalid": false,
    "whitelist": ["20260021001", "20260021002"]
  },
  "users": [
    {
      "base_url": "https://mooc.example.com",
      "school_id": 0,
      "username": "username",
      "password": "password"
    }
  ]
}
```

### global

| 字段 | 说明 |
| --- | --- |
| `server` | Web 面板监听地址，只写 `:10086` 等价于 `127.0.0.1:10086` |
| `limit` | 课程并发数。未设置 `threads` 时是**所有账号共享**的课程 worker 数；设置 `threads` 后是**每个账号**的课程并发数（`<= 0` 时按 `3` 处理） |
| `threads` | 同时刷课的账号数，刷完一批自动换下一批；`0` 表示不分批 |
| `prune_invalid` | 是否自动剔除账号/密码错误的账号 |
| `whitelist` | 优先刷课的学号列表，支持数组、逗号分隔或换行分隔的字符串 |

> 提示：`threads` 不宜设置过大。登录阶段的并发约为 `max(limit, threads)`，一次放太多账号登录可能触发学校网关限流并返回 HTTP 502。

### users

| 字段 | 说明 |
| --- | --- |
| `base_url` | 学校平台域名，**不要带路径** |
| `school_id` | 学校 ID，一般填 `0` |
| `username` | 学号 / 登录名 |
| `password` | 密码 |

## 运行

```bash
python main.py
```

等价方式：

```bash
python -m moocpy
# 或安装后
pip install -e .
moocpy
```

启动后终端会显示每个并行账号的进度，浏览器打开 <http://127.0.0.1:10086> 可查看完整日志。

终端面板示例：

```text
● [20260021001] 《生成式人工智能前沿导论》          ▕█████░░░░░░░░░▏  35%
  ↳ 17:53:03 1.1大模型是什么[nodeId=604], 提交学时成功![studyId=416255], 当前进度: 15%
✓ [20260021002] 《大学英语》                        ▕██████████████▏ 100%
  ↳ 17:58:20 已完成
```

### 常用参数

| 参数 | 说明 |
| --- | --- |
| `-h, --help` | 显示帮助和常用示例 |
| `-c, --config PATH` | 配置文件路径，默认 `config.json` |
| `-t, --threads N` | 临时覆盖 `global.threads`；`0` 表示不分批 |
| `-v, --verbose` | 在终端显示详细日志（默认只显示警告，进度由账号面板展示） |
| `--no-web` | 不启动 Web 面板 |
| `--no-copyright` | 不打印启动横幅 |
| `--dry-run` | 只登录并列出待刷课程，不实际刷课 |
| `--prune-invalid` | 临时开启自动剔除账号/密码错误的账号 |
| `--interval SEC` | 心跳与进度轮询间隔，默认 `10` |
| `--max-restarts N` | 单个节点轮询失败后的最大重开次数，默认 `3` |
| `--log-dir DIR` | 日志目录，默认 `logs` |
| `--version` | 打印版本号 |

示例：

```bash
# 先干跑，确认账号和课程识别正常
python -m moocpy --dry-run

# 每批同时刷 10 个账号
python -m moocpy -t 10

# 自动剔除密码错误的账号
python -m moocpy --prune-invalid

# 在终端查看详细日志
python -m moocpy -v
```

> `--prune-invalid` 在**每一批**检测到凭证错误后立即写回 `config.json`，不必等整轮跑完；网络类错误（如 502）不会被剔除。

## Web 面板

默认监听 `127.0.0.1:10086`，只在本机可访问。需要关闭时加 `--no-web`。
监听地址在 `config.json` 的 `global.server` 中修改。

![Web 面板](docs/preview_2.png)

## 测试

测试不会访问真实服务器：`tests/fakes.py` 提供可编程的假会话，`tests/test_bootstrap.py` 还会启动本地 HTTP 服务模拟完整接口。

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## 目录结构

```text
main.py            项目入口，等价于 python -m moocpy
moocpy/
  __main__.py      python -m moocpy 入口
  bootstrap.py     CLI 参数、启动流程、信号处理
  config.py        config.json 解析、校验与写回
  dashboard.py     终端账号实时面板
  errors.py        异常层次
  http.py          requests 会话（超时、连接复用）
  logger.py        控制台 + 滚动文件 + 内存环形缓冲
  models.py        响应数据模型
  task.py          任务收集与线程池调度
  web.py           Web 日志面板
  yinghua.py       英华学堂接口客户端与刷课状态机
  captcha.py       验证码识别
view/index.html    Web 面板页面
sample.config.json 脱敏配置示例
tests/             单元测试与端到端测试
```

## 免责声明

本项目仅供学习与交流使用，请勿用于商业用途或代刷服务。使用本工具产生的任何后果由使用者自行承担。
