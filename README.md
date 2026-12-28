# EVE 官员怪监控 (EVE Officer Monitor)

监控 EVE Online 定时截图，OCR 识别总览中出现的指定 NPC（官员怪等），发现后弹窗 / 提示音 / QQ 群强提醒，直到目标消失。

配套自动截图软件：[eve-online-auto-screenshot](https://github.com/yyyhf-6148/eve-online-auto-screenshot)（定时截取游戏画面并按角色分文件夹保存）。

纯本地识别（RapidOCR），无需联网上传截图。

## 功能

- **自动扫描新截图**：监听截图文件夹（含各角色子文件夹），新图出现即识别；watchdog + 轮询双通道不丢帧
- **自定义监控名单**：任意增删 NPC 名，可先填普通怪名验证识别是否正常
- **OCR 容错匹配**：容忍中间点丢失、列宽截断、个别错字（归一化 + 前缀 + 模糊匹配）
- **框选扫描区域**：一键取最新截图，鼠标左键拖框指定识别区域，只扫框内画面
- **角色状态面板**：有截图更新的角色自动列出，绿色 = 正在扫描，黑色 = 空闲
- **单 / 多线程识别**：多线程每角色并行；单线程按角色轮转，始终扫各角色最新一张图
- **性能可调**：OCR 节流间隔、OCR 线程数（核数上限）均可自定义
- **强提醒**：目标在视野期间每 3 秒提醒一次（蜂鸣 + QQ 群消息），消失后自动停止；弹窗在出现瞬间弹一次
- **QQ 群提醒**：支持**直连模式**（本地直发官方 QQ 机器人接口，免服务器）和**服务器模式**（经 [eve_qq_alert_server](https://github.com/yyyhf-6148/eve_qq_alert_server) 转发），消息格式 `角色：xxx / 检测到指定NPC：xxx`

## 快速开始（免安装，直接用 exe）

1. 从 [Releases](https://github.com/yyyhf-6148/eve_officer_monitor/releases) 下载 `EVE_officer_monitor.exe`
2. 放到任意普通目录（**不要放 `C:\Program Files` 等需要管理员权限的目录**，否则配置无法保存）
3. 双击运行，无需安装 Python 或任何依赖（OCR 模型已内置）
4. 首次启动稍慢（单文件自解压，属正常现象）

> 杀毒软件可能对 PyInstaller 单文件 exe 误报，添加白名单即可。

## 使用步骤

### 1. 截图文件夹

先用配套截图软件 [eve-online-auto-screenshot](https://github.com/yyyhf-6148/eve-online-auto-screenshot) 开启定时截图，再点「浏览」选择你的截图目录（如 `D:\evescreenshots`）。
目录结构支持按角色分子文件夹：

```
D:\evescreenshots\
├─ MaoSama\        ← 角色名自动取自子文件夹名
├─ AnotherChar\
└─ ...
```

只监控启动后**新产生**的截图；旧角色旧截图不会触发识别。

### 2. 框选扫描区域（建议配置）

点「框选扫描区域」→ 自动打开最新一张截图 → **按住鼠标左键拖框**框住总览（Overview）面板 → 确认。
之后所有 OCR 只在此区域进行，框得越小越快越省 CPU。不设置则使用默认右侧总览区。监控运行中修改即时生效。

### 3. 监控名单

输入 NPC 名字点「添加」，选中后点「删除选中」移除。
**建议先填一个当前总览里就有的普通怪名**（如 `加达里海军金`）验证识别链路，再换成目标名单。

默认名单（小行星天蛇集团军官）：布瑞恩·杰尔朵拉、图万·奥斯、塞特勒·斯察兰、科尔马克·瓦加。

### 4. 提醒方式

- **弹窗**：目标出现瞬间系统级置顶弹窗一次
- **提示音**：视野期间每 3 秒蜂鸣
- **发送到 QQ 服务器**：视野期间每 3 秒向服务端 POST 告警，由服务端转发 QQ 群

### 5. QQ 群提醒（可选，两种模式）

**直连模式（推荐，免服务器）**：本地软件直接连接官方 QQ 机器人接口，不需要部署任何服务端。

1. 在 [QQ 开放平台](https://q.qq.com) 创建机器人，拿到 AppID / AppSecret，并添加到目标 QQ 群
2. 群机器人资料卡开启「机器人主动在群聊内发言」
3. 本地 UI 选「直连模式」，填 AppID、AppSecret，点「测试连接」验证上线
4. 群里 `@机器人 whoami` 获取 group_openid，填入「群组 ID」

> 注意：直连模式的 AppSecret 明文保存在本地 `ui_config.json`，分享配置文件时注意。

**服务器模式**：通过独立服务端 [eve_qq_alert_server](https://github.com/yyyhf-6148/eve_qq_alert_server) 转发（Docker Compose 部署），适合多个人共用一个机器人、或不想在本地保存凭证的场景。填服务器 IP、端口、群组 ID 即可。

> 官方主动消息有频控（单群约 20 条/分钟），3 秒强提醒可能触发限流，属平台限制。

### 6. 识别模式与性能设置

| 选项 | 说明 |
|---|---|
| 多线程 | 每个角色一个识别线程并行（默认） |
| 单线程 | 一个线程轮转各角色，扫完一个再扫下一个的最新图，更省资源 |
| OCR 节流间隔（秒） | 默认 2。多线程=每角色最小识别间隔；单线程=两次识别间隔（等待不丢帧），**填 0 = 不限速** |
| OCR 线程数 | 每个 OCR 实例最大核数，默认 2。多角色并行时建议调小 |

**建议**：1~2 角色 → 单线程 + 间隔 0 + 线程数 2（延迟最低）；十几个角色 → 单线程 + 间隔 1~2 + 线程数 1（最省 CPU）。

## 配置文件

所有设置保存在 **exe 同目录的 `ui_config.json`**，自动生成、自动保存，删除后恢复默认。
名单、扫描区域、性能参数、服务器信息均在其中，可直接编辑。

## 从源码运行 / 打包

```bash
pip install -r requirements.txt
python monitor_ui.py            # 需要本机 Python 带 tkinter

# 本地打包 exe
pip install pyinstaller
pyinstaller EVE_officer_monitor.spec
```

## 自动构建

- push 到 `main`：GitHub Actions 自动打包，exe 在 Actions 页 **Artifacts** 下载
- 打 `v*` 标签（如 `git tag v1.1 && git push origin v1.1`）：自动发布 **Release** 并附 exe

## 技术说明

- 识别：RapidOCR（ONNX，纯 CPU 本地推理，已限制线程数避免占满整机）
- 匹配：文本归一化（去标点/中间点）+ 截断前缀匹配 + difflib 模糊匹配（阈值 0.72）
- 监听：watchdog 实时事件 + 5 秒轮询兜底（启动时建立基线，不处理历史截图）
- 界面：tkinter，配置存 exe 同目录
