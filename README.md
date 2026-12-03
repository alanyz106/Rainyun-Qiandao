# Rainyun-Qiandao (纯请求版)

**🐳 容器化部署，内置定时任务**

**雨云签到工具 —— 每日自动签到，全程不启动浏览器。**

## 这个分支做了什么

上游版本用 **Selenium + ddddocr** 模拟真人过腾讯 TCaptcha 点选验证码，
识别率约 48%，靠反复重试通过。

2026-11 雨云把验证码换成了自建的 **CapCaptcha**（[tiagozip/cap](https://github.com/tiagozip/cap)，
Apache-2.0 开源），于是本分支把整条链路重写成了纯 HTTP 请求：

- **签到**：一次 `POST` 请求，亚秒级完成
- **验证码**：Cap 的 PoW 用官方 WASM 本地求解，环境探针（instrumentation）
  反混淆后在本地复算出 `state` —— 全程不需要浏览器
- **登录**：同样是纯请求，触发人机验证时也用上面的 Cap 求解器
- **抽奖 / 背包 / 抽奖券查询**：也都有对应的纯请求 CLI

效果对比：

| | 旧版（Selenium） | 本版（纯请求） |
| --- | --- | --- |
| 单次签到耗时 | 数十秒 | 亚秒级（PoW 另需 10~30s） |
| 内存占用 | Chrome 需 500M+ | 几十 MB |
| 验证码通过率 | ~48%（靠重试） | 稳定 |
| 是否启动浏览器 | 是 | **否**（仅手动兜底可选） |

**本分支特色功能：**

1. ✅ Docker 一键部署 —— 提供 `Dockerfile` 与 `docker-compose`，开箱即用，无需配置环境
2. ✅ GitHub Actions —— 支持利用 GitHub Actions 免费资源进行每日自动签到，无需服务器
3. ✅ 宝塔面板 (BT Panel) / Linux 特殊虚拟主机运行 —— 提供 `script/run_bt.sh` 脚本，无需配置环境
4. ✅ 多账号支持 —— 支持配置无限个账号并发签到（使用 `|` 分隔），各账号随机浏览器指纹，并发执行
5. ✅ 多通道通知 —— 支持 PushPlus、WXPusher、钉钉、邮件等多种通知方式
6. ✅ 验证码破解 —— CapCaptcha 纯本地求解（WASM PoW + instrumentation 复算），无需打码服务
7. ✅ 智能截图 —— 签到成功/失败自动截图并压缩上传，不仅有图有真相，还节省流量

## 食用方法

### 1.拉取项目
```bash
git clone --depth 1 https://github.com/LeapYa/Rainyun-Qiandao.git
cd Rainyun-Qiandao
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env` 文件，并填入你的账号信息：

Windows (PowerShell):
```powershell
copy .env.example .env
```

Linux/Mac:
```bash
cp .env.example .env
```

编辑 `.env` 文件，根据里面的提示填入你的雨云账号和密码，多个账号/密码之间请使用竖线 | 分隔

<details>
<summary>📋 <b>完整参数列表（点击展开）</b></summary>

#### 🔐 雨云登录凭据（必填）

| 变量名 | 说明 | 示例 |
|--------|------|------|
| `RAINYUN_USERNAME` | 雨云账号，多账号用 `\|` 分隔 | `user1@qq.com\|user2@163.com` |
| `RAINYUN_PASSWORD` | 对应密码，多账号用 `\|` 分隔 | `pass1\|pass2` |

#### 📢 通知渠道配置（可选，至少配一个才能收到推送）

| 变量名 | 说明 | 备注 |
|--------|------|------|
| `PUSHPLUS_TOKEN` | [PushPlus](http://www.pushplus.plus/) Token | 实名用户 2 万字 / 会员 10 万字 |
| `WXPUSHER_APP_TOKEN` | [WXPusher](http://wxpusher.zjiecode.com/admin/) App Token | 限制 4 万字 |
| `WXPUSHER_UIDS` | WXPusher 接收者 UID，多个用 `,` 分隔 | 个人标识 |
| `WXPUSHER_TOPIC_IDS` | WXPusher 主题 ID，多个用 `,` 分隔 | 群发标识 |
| `DINGTALK_ACCESS_TOKEN` | 钉钉机器人 Access Token | 限制约 2 万字 |
| `DINGTALK_SECRET` | 钉钉机器人加签密钥 | 可选 |
| `SMTP_HOST` | SMTP 服务器地址 | 如 `smtp.qq.com` |
| `SMTP_PORT` | SMTP 端口 | `465`(SSL) 或 `587`(TLS) |
| `SMTP_USER` | SMTP 登录用户名 | |
| `SMTP_PASS` | SMTP 授权码 | 不是登录密码 |
| `SMTP_TO` | 收件人邮箱 | 不填则默认发给第一个签到账号 |

> **关于推送内容超长**：当推送内容超过渠道字符限制时，程序会自动降级：完整报告 → 无截图报告 → 精简摘要，**无需手动处理**。PushPlus 还会先按 10 万字（会员）尝试，失败后自动降级到 2 万字（实名）重试。

#### ⚙️ 运行参数（可选）

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `SCHEDULE_TIME` | 定时执行时间（仅 schedule 模式） | `08:00` |
| `DEBUG` | 开启调试日志 | `false` |
| `MAX_DELAY` | 多账号错峰启动最大随机延时（秒） | `15` |
| `MAX_WORKERS` | 最大并发线程数 | `3` |
| `TIMEOUT` | 请求超时时间（毫秒） | `30000` |
| `CHECKIN_MAX_RETRIES` | 签到失败最大重试次数 | `2` |

#### 🧩 验证码（无需配置）

验证码由代码本地求解，**无需任何配置**。仅有一个可选调优项：

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `CAP_NODE_BIN` | 指定 Node 路径（PoW 求解器） | 自动 `which node` |
| `CAP_POW_WORKERS` | PoW 并行 worker 数 | `1`（多核才有收益） |

> 本机部署后为国内网络直连雨云，已移除全部代理相关逻辑（原 `PROXY_API_URL` 与免费代理抓取不再存在）。
> `TWOCAPTCHA_*`、`CAPTCHA_API_*`、`CAPTCHA_ARCHIVE` 等旧变量已失效（2026-12-03 移除）。

#### 📸 截图与压缩（可选）

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `SCREENSHOT_MODE` | 截图嵌入策略：`all` 全部 / `failed_only` 仅失败 / `none` 无截图 | `failed_only` |
| `TINYPNG_API_KEY` | [TinyPNG](https://tinypng.com/developers) API Key（每月免费 500 次） | 不填则本地压缩 |

</details>


### 3. 启动服务（选择一种模式）

根据你的不同场景和使用需求，从以下三种模式中**选择一种**运行

#### 模式一：使用Docker定时运行（推荐）

适合长期部署，程序会持续运行，并在每天指定时间（默认08:00）自动执行签到。

```bash
# 启动定时服务
sudo docker compose up -d rainyun-schedule

# 查看实时日志
sudo docker compose logs -f rainyun-schedule

# 停止服务
sudo docker compose down
```

#### 模式二：使用Docker单次运行

适合测试账号配置是否正确，或者临时手动执行一次签到。运行结束后容器会自动退出。

```bash
# 立即执行一次签到（前台运行，可看到实时日志）
sudo docker compose --profile once up rainyun-once

# 或者后台运行
sudo docker compose --profile once up -d rainyun-once
```



#### 模式三：在宝塔面板 (BT Panel) / Linux 虚拟主机运行

适用于不方便使用 Docker，希望直接在 Linux 服务器（如宝塔面板环境）上运行本工具的用户，如果需要再虚拟主机上运行，请确保您的虚拟主机支持 Python 3.8+ 和 Chromium 浏览器，或者购买和使用**特殊虚拟主机**（任意使用所有函数/完全ROOT权限的虚拟主机）。

> **注意**：完整安装（Python环境 + Chromium浏览器）需要约 **200MB - 300MB** 的磁盘空间。如果您的主机空间不足 300MB，请勿尝试安装。

##### (1) 环境准备

确保您的服务器安装了 **Python 3.8+**。如果是宝塔面板：
1.  在“软件商店”搜索并安装 **“Python管理器”**。
2.  在 Python管理器 中安装 Python 3.9 或更高版本。

##### (2) 安装 Chromium 浏览器 

如果您拥有 root 权限或特殊虚拟主机，请务必执行此步骤以安装系统级依赖和浏览器。
(如果无法安装Chromium，只能尝试跳过此步直接运行，但极大率会因为缺失系统库而报错)

```bash
# 给予脚本执行权限
chmod +x script/install_chromium.sh

# 运行安装脚本（需要 root 权限）
sudo ./script/install_chromium.sh
```

如果脚本执行成功，会显示 Chromium 和 ChromeDriver 的版本号。

##### (3) 安装 Python 依赖

建议使用虚拟环境（防止污染系统库）：

```bash
# 创建虚拟环境 (venv)
python3 -m venv venv

# 激活虚拟环境
source venv/bin/activate

# 安装依赖
pip install -r requirements.txt
```

##### (4) 配置定时任务（Crontab）

我们提供了一个专门用于配合 Crontab 的启动脚本 `script/run_bt.sh`。

**在宝塔面板中添加计划任务：**

-   **任务类型**：Shell 脚本
-   **任务名称**：雨云每日签到
-   **执行周期**：每天 08:00 (或其他您想要的时间)
-   **脚本内容**：

```bash
# 请修改为实际的Rainyun-Qiandao项目所在路径
bash /www/wwwroot/Rainyun-Qiandao/script/run_bt.sh
```

## 验证码（无需任何配置）

雨云现在的验证码是自建 **CapCaptcha**，由 `rainyun/cap/` 在本地求解：

1. `POST {sitekey}/challenge` 拿到 token 和题目
2. 本地解题
   - **hashwx**（工作量证明，4 道）：跑官方 `hashwx.wasm` 暴力搜索 nonce
   - **instrumentation**（环境探针，1 道）：反混淆脚本、复算出 `state`
3. `POST {sitekey}/redeem` 换回最终 token

全程纯 HTTP，**不需要浏览器、不需要打码平台、不需要 API Key**。

### 依赖说明

运行时只有 4 个依赖：`requests`（业务请求）、`wasmtime`（PoW 兜底）、
`selenium`（登录兜底）、`schedule`（进程内调度）。完整安装约 92M。

PoW 求解优先交给 Node 子进程（本机实测约 41k hash/s，一道题 1~15 秒）；
如果没有 Node，会自动退回进程内 `wasmtime`（慢一些但功能一致）。

```bash
# 可选：显式指定 node 路径
CAP_NODE_BIN=/usr/bin/node
```

### 旧的 tcaptcha 方案

已于 2026-12-03 整体移除（`rainyun/captcha/`、打码平台调用、本地 CV/Siamese、
`captcha_samples/` 样本归档）。`TWOCAPTCHA_*`、`CAPTCHA_API_*` 等环境变量不再有任何作用。


## 命令行工具

除了每日自动签到，还提供了几个纯请求的小工具（都不启动浏览器）：

```bash
cd Rainyun-Qiandao
set -a; . ./.env; set +a

# 检查 Cookie 是否还有效（不登录、不签到）
venv/bin/python -m rainyun.login --check

# 手动登录并回写 Cookie（触发人机验证时自动解 Cap）
venv/bin/python -m rainyun.login
venv/bin/python -m rainyun.login cocotea      # 指定账号（子串匹配）

# 查看抽奖券 / 背包
venv/bin/python -m rainyun.tickets

# 抽奖（有券就抽，没券跳过，不会误扣积分）
venv/bin/python -m rainyun.gacha --dry-run    # 先看会扣什么
venv/bin/python -m rainyun.gacha
```

退出码统一为：`0` 成功 / `2` 有账号失败 / `1` 配置或参数问题。

### 登录兜底（可选）

正常情况纯请求登录就够了。如果哪天 Cap 求解或接口发生变化导致登录失败，
可以开启浏览器兜底：

```bash
LOGIN_ALLOW_BROWSER=1 venv/bin/python -m rainyun.login
```

注意本机内存小的环境（<2G）不要并发执行，Chrome 需要 500M+。

## 其他注意事项

### 1. 账号安全

- 请不要将账号密码硬编码在脚本中，而是通过环境变量传递。
- 建议使用单独的账号进行签到，避免因为主账号异常而导致的影响。

### 2. 找不到元素或等待超时，报错 `NoSuchElementException`/`TimeoutException`

#### 网页加载缓慢，尝试延长超时等待时间或更换连接性更好的国内主机。

## 项目结构

```
Rainyun-Qiandao/
├── rainyun.py                 # 入口文件
├── rainyun/                   # 功能模块包
│   ├── config.py              # 配置、日志、时区、进程管理
│   ├── notifications.py       # 通知渠道（PushPlus/WXPusher/钉钉/邮件）
│   ├── api.py                 # 雨云业务接口客户端（纯请求）
│   ├── checkin.py             # 签到主流程（纯请求 + 多账号 + 重试）
│   ├── login.py               # 纯请求登录（触发式 Cap 验证码）
│   ├── cap/                   # CapCaptcha 本地求解
│   │   ├── client.py          #   challenge / redeem
│   │   ├── pow.py             #   hashwx 工作量证明（Node 桥 + wasmtime 兜底）
│   │   ├── hashwx_solver.js   #   Node 版 PoW 求解器
│   │   ├── hashwx.wasm        #   官方 PoW wasm
│   │   └── instr.py           #   instrumentation 反混淆 + state 复算
│   ├── tickets.py             # 抽奖券 / 背包查询
│   ├── gacha.py               # 抽奖（有券就抽）
│   ├── report.py              # 签到报告生成、截图处理
│   ├── account.py             # 账号解析、Cookie管理
│   ├── browser.py             # 浏览器初始化（仅登录兜底用）
│   └── checkin_legacy.py      # Selenium 登录兜底（可选）
├── .github/workflows/         # GitHub Actions 工作流配置
├── Dockerfile                 # Docker 镜像构建
├── docker-compose.yml         # Docker Compose 编排
├── requirements.txt           # Python 依赖
```

## 更新日志

### 2026-12-03
- **移除 tcaptcha 遗留**：删除 `rainyun/captcha/`（13 个模块）、12 个打码相关脚本、
  `captcha_samples/` 样本归档、`archive-captcha-monthly.yml` workflow。
- `checkin_legacy.py` 从 1105 行精简到约 160 行，只保留 Selenium 登录兜底。
- `requirements.txt` 去掉 `ddddocr`、`opencv-python-headless`、`onnxruntime`。

### 2026-11-27
- **签到改为纯请求**：雨云验证码换成自建 CapCaptcha，新增 `rainyun/cap/` 本地求解
  （hashwx PoW 跑官方 WASM + instrumentation 反混淆复算），不再启动浏览器。
- 新增 `rainyun/api.py`（业务接口）、`rainyun/tickets.py`（抽奖券查询）、
  `rainyun/gacha.py`（抽奖）、`rainyun/login.py`（纯请求登录）。


### 2026-06-02
- 重构项目结构，按功能模块拆分为 `rainyun/` 子包，提高代码可维护性。
- 原 `rainyun.py` 从 3907 行精简为入口文件，核心逻辑分散到 7 个独立模块中。
- 更新 GitHub Actions 配置，同步跟踪包文件变更。

### 2026-01-29
- 修复因前端弹窗导致的签到失败问题，优化自动化交互逻辑。
- 增强安全性与易用性，支持通过 `.env` 配置账号密码及运行参数，并完善文档说明。

### 2026-01-30
- 增加通知功能，支持PushPlus、WXPusher、钉钉、邮件通知。

### 2026-01-31
- 根据账号随机浏览器指纹，增加反爬虫机制。
- 增加Cookie持久化功能，避免重复登录。
- 无图模式，减少资源占用。
- 新增代理IP支持，每个账号可独立使用不同代理IP。

### 2026-02-03
- 优化点击逻辑，避免重复签到时报错显示异常
- 支持截图发送到通知功能中
- 压缩图片，减少通知大小

### 2026-02-04
- 支持多账号并发执行
- 优化日志输出，增加用户标识，提升多账号管理的可读性
- 关闭无图模式
- 调整Action默认执行时间

### 2026-03-30
- CI环境下隐藏积分信息
- 修复通知内容超长被截断问题，自动降级报告格式
- 增加截图嵌入策略配置（all / failed_only / none）

## 致谢

本项目基于 [Rainyun-Qiandao](https://github.com/SerendipityR-2022/Rainyun-Qiandao) 开发，感谢原作者的开源贡献。

> [!NOTE]
> **免责声明与致谢**
> 
> - ⚠️ 本项目仅供技术交流与学习参考，请严格遵守相关法律法规，切勿将其用于任何商业或非法用途。
> - 🚫 将本项目分享到任何雨云官方相关讨论社区/群组是极其不明智的行为，请不要这么做！
> - 💡 开源不易，在您进行分发、搬运或二次开源时，请务必保留原项目出处及致谢信息，感谢您的理解与尊重！
