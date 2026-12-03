# 国寿e学刷课工具（els-course）

自动批量刷国寿e学课程：打开链接 → 自动学习（视频播放 / 文档滚动+计时 / 图片章节逐个切换）→ 按「应学习时长」时间轮轮询 → 达标即判定完成 → 下一门。无人值守，支持断点续跑。

> ⚠️ 仅用于完成个人学习任务。请遵守平台使用规范，自行承担使用后果。

## 快速开始

### 1. 环境准备（首次）

```powershell
# 在项目根目录
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m playwright install chromium
```

所有依赖、登录态、日志、进度数据全部在项目目录内，**不会写入系统盘**。

### 2. 登录（首次）

```powershell
python main.py --login
```

会打开浏览器，手动输入账号密码或扫码登录。登录成功后登录态保存到 `auth.json`（已 gitignore）。

### 3. 准备链接

把要刷的链接写入 `links.txt`，每行一个，专栏（`columnDetail`）和单课程（`courseDetail`）混用均可：

```
https://elearningbluefe.e-chinalife.com/els/learner-studentpc-fe/columnDetail/26384990057
https://elearningbluefe.e-chinalife.com/els/learner-studentpc-fe/courseDetail/MOBILE/26636569143
```

### 4. 开始刷课

```powershell
python main.py
```

无人值守运行：自动打开课程 → 播放视频 / 滚动文档 / 切换图片章节 → 轮询「已学习时长」达标 → 判定完成 → 下一门。

> 支持三种课程内容：**视频**（原生 video 播放器）、**文档**（PDF 阅读器，滚动+计时）、**图片**（jpg/png 章节，查看器打开即计时，多图片课程自动逐个切换章节）。API 域名按链接环境自动派生（bluefe→bluese、greenfe→greense），无需改配置。

## 常用参数

| 参数 | 说明 |
|---|---|
| `--links FILE` | 指定链接文件（默认 `links.txt`） |
| `--workers N` | 并发路数（默认 `10`，配置项可改） |
| `--headed` | 有头模式（默认无头） |
| `--login` | 仅登录并保存登录态 |
| `--probe URL` | 调试：dump 页面文本与链接结构 |
| `--config FILE` | 指定配置文件 |
| `--new-account NAME` | 生成账号配置模板（多账号模式） |
| `--account NAME` | 以账号 NAME 的配置刷课（多账号模式） |

## 多账号同时刷课（多实例）

每个账号一份独立配置、独立登录态、独立进度和日志，**开多个终端各跑一个实例**，互不干扰（一个实例崩溃不影响其它）。

### 1. 为每个账号生成配置

```powershell
python main.py --new-account alice
python main.py --new-account bob
```

生成 `config.alice.yaml` / `config.bob.yaml`（文件路径已自动隔离）+ 各自的链接文件 `links.alice.txt` / `links.bob.txt`。账号配置只覆盖四个文件路径，其余配置项（并发数、轮询间隔、无头模式等）自动继承 `config.yaml`。

### 2. 分别登录

```powershell
python main.py --account alice --login   # 弹窗里登录 alice
python main.py --account bob --login     # 弹窗里登录 bob
```

### 3. 各开一个终端同时刷课

```powershell
# 终端 1
python main.py --account alice
# 终端 2
python main.py --account bob
```

> ⚠️ 多实例同时运行时，各账号的 `auth_file` / `progress_file` / `links_file` / `log_dir` 必须互不相同（用 `--new-account` 生成即自动隔离）。若账号配置未覆盖这些路径，启动时会打印警告，请务必处理，否则实例之间会互相覆盖登录态和进度。

## 配置（config.yaml）

| 配置项 | 默认 | 说明 |
|---|---|---|
| `workers` | 10 | 并发刷课路数 |
| `poll_interval` | 30 | 时间轮轮询间隔（秒） |
| `headless` | true | 无头模式 |
| `confirm_rounds` | 2 | 完成判定的连续确认次数 |
| `login_wait` | 300 | 等待手动登录/扫码的最长时间（秒） |
| `fast_forward` | false | 视频快进：true = 跳到结尾触发 ended 快速刷满「内容进度」（学习时长仍需真实时间累计） |

## 断点续跑

- 每门课的状态实时写入 `progress.json`（gitignore）：`pending` / `learning` / `done` / `expired`
- 中途中断后重跑，自动跳过已完成的课程
- `expired`：课程学习期限已在平台「已结束」、没有学习入口（去学习/继续学习/开始学习），无法学习，自动跳过且不再重试
- 完成结果同时输出到控制台摘要和 `logs/run-<时间>.log`

## 目录结构

```
├── main.py            # 命令行入口
├── config.yaml        # 配置
├── links.txt          # 输入链接（每行一个）
├── elscourse/
│   ├── config.py      # 配置加载
│   ├── auth.py        # 登录态管理
│   ├── links.py       # 链接解析与专栏展开
│   ├── learner.py     # 课程学习逻辑
│   ├── scheduler.py   # 并发调度
│   ├── progress.py    # 断点进度存储
│   └── logger.py      # 控制台+文件日志
├── auth.json          # 登录态（gitignore）
├── progress.json      # 进度（gitignore）
└── logs/              # 运行日志（gitignore）
```
