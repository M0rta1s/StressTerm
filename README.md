# <img src="assets/stressterm.png" width="48" height="48" align="center" alt="Icon" /> StressTerm

一个面向自动化脚本压测、嵌入式串口调试与长时间稳定性测试的现代桌面终端工具。**V2.0.0 全新升级为原生 Windows Edge WebView2 桌面端（Apple / Claude / Obsidian 三套工作室主题实时热切换）**，在保留全部经过验证的 Python 底层引擎（脚本压测 CMD + 原生 Win32 重叠 I/O 串口 TERMINAL、1 GB 分段环形日志、进程树挂起断点续跑）的基础上，带来「白瓷外壳 × 黑曜石精密终端舞台」的高对比视觉体验、实时 SVG 词条趋势微折线图、圆角胶囊进度条与精密计时器；同时仍支持通过 `--legacy-tk` 回退至零依赖 Tkinter 界面。

[GitHub Releases 下载最新版](https://github.com/sekior11/StressTerm/releases)

![StressTerm Screenshot](assets/screenshot-main.png)

## 简介

StressTerm 专为嵌入式联调、App 自动化压测（如 ADB/UiAutomator 稳定性脚本）、接口压力测试与长耗时批量脚本场景打造。常规终端在高速输出日志时，关键报错极易被瞬间刷屏淹没，且缺少指标统计与断点暂停能力。StressTerm 在同一界面中集成：

- 左侧主终端实时流式输出与 STDIN / 串口 TX 交互
- **原生串口终端（V1.0.1 新增）**：零第三方依赖枚举 COM 口与串口读写，支持波特率、数据位、校验位、停止位、流控、DTR/RTS、UTF-8/GBK 编码与 HEX 收发显示
- **定时发送指令（V1.0.1 新增）**：支持单指令按毫秒周期/次数定时发送，以及多指令「独立周期」与「顺序轮询」定时队列
- **现代 WebView2 桌面架构与三套工作室主题（V2.0.0 全新重构）**：基于 `pywebview` 原生调用 Windows 11 内置 Edge WebView2，采用「白瓷建筑感外壳 × 黑曜石精密终端舞台」高对比视觉语言，顶部支持一键实时热切换 **`Apple` / `Claude` / `Obsidian`** 三套主题，并新增词条监控实时内联 SVG 趋势折线图与圆角胶囊进度条
- **1 GB 大日志分段储存（V1.0.4 新增）**：脚本压测与串口终端各自独立享有 1 GB（可配置）分段环形日志存储，默认不限行数、超限时按大小自动滚动淘汰并支持流式导出
- 词条实时包含 / 排除过滤与视图快捷切换
- 右上角异常自动保留区（支持双击定位到主终端对应行）
- 右中部自定义词条监控面板（自动提取后置数值与阈值告警）
- 右下角实时运行计时器、进度条与 ETA 预估
- 系统级进程树暂停 / 恢复与退出断点续跑
- 独立设置窗口（含个人 GitHub 主页入口）

## 当前功能

### 异常自动保留

- 内置 `ERROR` / `EXCEPTION` / `TIMEOUT` / `CRASH` 及中文 `致命/异常` 等默认规则，并自动跟踪 Python 多行 `Traceback` 上下文及进程非零退出码（`EXIT_CODE`）
- 命中异常的日志自动携带时间戳、行号与规则标签保留至右侧「异常自动保留」面板，不被主终端高频滚屏冲走
- 双击右侧任意异常条目，左侧主终端自动跳转并高亮定位到对应行（即使该行当前被过滤隐藏，也会自动切回全部日志并定位）
- 支持通过「规则设置」弹窗增删、启用/禁用自定义文本或正则异常规则

### 实时运行时间与执行进度

- 右下角固定 `RUNTIME` 状态卡片，实时显示状态徽章、`HH:MM:SS.d` 高精度计时器、进度条、百分比与剩余时间预估（ETA）
- 自动解析脚本标准输出 / 错误输出中的多种进度标记，例如：
  - `[12/40]`、`(12/40)`、`[    1/50 | 总运行 00:00:05]`
  - `Step 3 of 10`、`Progress: 45.5%`、`75%|██████| 15/20`
- 支持顶部设置「循环轮次」，按已完成轮次与当前轮次进度实时汇总多轮压测总进度

### 自定义词条监控值

- 可在运行前或运行中动态添加监控词条（普通关键字或带捕获组的正则表达式）
- 添加普通关键字（如 `latency`、`qps`、`平均进入`）时，自动提取词条后的数值（兼容 `=`、`:` 或空格分隔）
- 实时统计每个词条的：**当前值、命中次数、最小值 / 最大值 / 均值**
- 支持配置告警阈值（如 `>150`、`<=10`、`!=0`），超限时自动标红提示
- 支持从左侧主终端划词右键直接「添加到词条监控」，也支持双击监控行快速过滤相关日志

### 词条过滤与终端交互

- 支持实时**包含过滤**与**排除过滤**（例如排除高频 `[DEBUG]` / `heartbeat` 心跳），支持正则表达式与忽略大小写
- 顶部提供分段视图切换：**全部日志 / 仅看异常 / 仅看监控**；过滤仅作用于视图层，不会丢弃底层日志缓冲区
- 支持「自动滚屏」开关、行号与实时储存占用统计（如 `储存 0 B / 1.00 GB`）、选中文本右键复制或快捷过滤，以及底部 `STDIN ›` 向运行中的交互脚本发送输入

### 退出自动暂停与断点续跑

- 基于文件流尾随读取（`.stressterm_session/stdout.log`、`stderr.log`）与系统级进程树挂起（Windows `NtSuspendProcess` / `NtResumeProcess`）
- 顶部提供「⏸ 暂停 / ▶ 继续」控制；开启设置中的「退出应用时自动暂停」后，任务运行中直接关闭窗口会自动冻结整个子进程树并保存断点会话（`stressterm_session.json`）
- 下次重新打开应用时，自动恢复历史日志、异常保留记录、词条统计、已用时间与进度条，并唤醒原挂起进程继续执行
- 点击「⏹ 停止」可彻底终止运行中或暂停中的进程树并清理会话断点

### 串口终端与定时发送指令（V1.0.1）

- 顶部一键切换 **脚本压测 CMD** 与 **串口终端 SERIAL** 模式，串口日志无缝接入异常自动保留、词条监控与过滤引擎
- 基于 Windows 原生 Win32 API（`SetupAPI` + `Win32 Overlapped I/O`）实现零依赖串口枚举与高并发读写，自动识别 USB 转串口设备友好名称（如 CH340/CH343/CP210x）
- 完整串口参数配置：波特率（支持自定义）、数据位（5/6/7/8）、校验位（None/Odd/Even/Mark/Space）、停止位（1/1.5/2）、流控（None/RTS-CTS/XON-XOFF）、编码（UTF-8/GBK/ASCII）、DTR/RTS 实时控制、HEX 收发与暂停显示
- **快捷定时发送**：底部发送区支持设置 `间隔(ms)` 与 `次数(0=无限)` 一键周期发送，并支持 `↑/↓` 翻阅发送历史
- **多指令定时队列**：展开「多指令定时」抽屉可维护多条 ASCII/HEX 指令，支持**独立周期**（各指令按自身间隔独立触发）与**顺序轮询**（按列表顺序依次发送并支持指定轮次）两种压测调度模式
- **关闭串口自动保存日志**：默认开启；无论手动关闭、异常断连还是直接退出应用，都会自动将当前串口日志、词条统计与异常记录保存至 `serial_logs/`（可在「设置」中开关或自定义保存目录）

### 1 GB 日志储存上限与设置/报告导出（V1.0.4）

- **单模式 1 GB 分段环形存储**：脚本压测（CMD）与串口终端（SERIAL）各自拥有独立的分段磁盘日志存储（单段 64 MB，默认上限 `1024 MB = 1 GB`），后台进程输出流文件同样受 1 GB 上限约束；超出上限时按 FIFO 自动淘汰最早分段并同步裁剪终端视图，退出应用时自动清理临时分段文件
- **默认不限保留行数**：`最大内存日志保留行数` 默认设为 `0`（不限行数，完全按单模式 1 GB 大小上限自动淘汰），也可在设置中手动指定 `>= 1000` 的固定行数上限
- **独立设置窗口**（`设置` 按钮或 `Ctrl + ,`）：支持配置退出自动暂停开关、关闭串口自动保存日志及保存目录、最大内存日志保留行数（`0` 为不限）、单模式日志储存上限（MB，默认 `1024`），以及展示 GitHub 图标与个人主页链接（支持浏览器跳转、一键复制与自定义链接）
- **流式报告导出**：支持「保存配置」与「导出报告」（64 KB 分块流式写出运行时间、进度、词条监控汇总、异常保留列表与完整终端日志，导出百兆至 1 GB 大日志不占内存）

## 项目结构

```text
StressTerm/
├── main.py                  # 程序入口（支持 --cmd / --cwd / --autorun）
├── demo_stress_test.py      # 演示压测脚本（模拟进度、指标波动、高频心跳与异常）
├── build_exe.bat            # Windows 单文件 EXE 打包脚本
├── start_stressterm.bat     # Windows 快捷启动脚本
├── assets/
│   ├── stressterm.ico       # 应用图标
│   ├── stressterm.png       # README 展示图标
│   ├── github-icon.svg      # 设置窗口 GitHub 矢量图标
│   └── screenshot-main.png  # 主界面预览截图
├── stressterm/
│   ├── __init__.py          # 版本信息（V2.0.0）
│   ├── engine.py            # 日志引擎、异常检测、词条监控、过滤与进程流控制
│   ├── proc_utils.py        # Windows 进程树挂起、恢复、句柄保活与终止工具
│   ├── serial_utils.py      # 零依赖 Win32 串口驱动、枚举与定时指令调度器
│   ├── themes.py            # Apple / Claude / Obsidian 多主题色板定义
│   ├── web_app.py           # V2.0.0 原生 WebView2 桌面端与引擎桥接层
│   ├── web_ui/
│   │   └── index.html       # V2.0.0 现代 Apple / Claude / Obsidian 前端界面
│   └── ui.py                # 经典 Tkinter 桌面界面（支持 --legacy-tk 回退）
└── tests/
    ├── test_engine.py       # 核心引擎、进程挂起续跑与 UI 冒烟测试
    ├── test_serial.py       # 串口收发、HEX 编解码、定时调度与 UI 集成测试
    ├── test_themes.py       # 多主题切换与配置持久化测试
    └── test_web_bridge.py   # V2.0.0 WebView2 桥接层端到端测试
```

## 本地运行

环境要求：Python 3.10+（推荐 Python 3.12+ / 3.15），安装 `pywebview` 即可运行 V2.0.0 现代 WebView2 桌面端（Windows 10/11 已内置 Edge WebView2）：

```bash
pip install pywebview
python main.py
```

支持通过命令行参数指定主题、模式或回退至经典零依赖 Tkinter 界面：

```bash
python main.py --theme claude        # 支持 apple / claude / obsidian
python main.py --legacy-tk           # 使用经典 Tkinter 界面（零第三方依赖）
```

也支持通过命令行参数预填并自动启动目标脚本：

```bash
python main.py --cwd "C:\path\to\scripts" --cmd "python .\app_stress_test.py" --autorun
```

也可直接以串口模式启动并预填端口：

```bash
python main.py --mode serial --port COM11
```

## 打包为 EXE

安装打包依赖：

```bash
pip install pyinstaller
```

运行打包脚本：

```bash
build_exe.bat
```

构建完成后会在 `dist/` 目录生成独立单文件可执行程序 `dist\StressTerm.exe`。

## 配置说明

程序会在同级目录自动读写配置与断点文件：

- `stressterm_config.json`：命令历史、工作目录、异常规则、自定义词条、过滤条件、日志储存上限（`max_log_size_mb` / `max_log_entries`）与个人设置
- `serial_logs/`：关闭串口时自动保存的历史串口日志目录（可通过设置自定义路径）
- `stressterm_session.json` & `.stressterm_session/`：暂停断点会话快照、输出流缓存与分段日志临时存储（正常停止或关闭应用时自动清理）

## 测试

运行全套单元测试与 UI 生命周期测试：

```bash
python -m unittest discover -s tests -v
```

## 适用场景

- Android / 嵌入式设备自动化稳定性压测（如 `adb` 长稳脚本）
- 需要从大量冗余日志中实时拎出 `ERROR` / `Traceback` 的脚本调试
- 需持续监控耗时、QPS、温度、内存等数值指标并设阈值告警的场景
- 需要临时退出终端并在之后无缝继续压测进度的长耗时任务

## License

MIT
