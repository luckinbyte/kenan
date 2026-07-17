# Kenan — SVN/xlsx 错配破案 Agent

真相只有一个。你把一份「配置生成时的报错日志」贴进来，柯南启动一个 agent，**结合源码取证、查阅 SVN 卷宗、逐版本比对 xlsx/csv**，锁定**哪一次提交**改坏了配置。整个过程**流式输出**、可**实时中断**、最终给出**破案报告**（凶手=提交者，凶器=坏值单元格）或**案件悬而未决**。

形态：**局域网网页 app**（FastAPI + SSE），可 PyInstaller 打成单 exe。

部署方在服务端 `.env` 统一配置**案发现场**（源码根、svn.exe、SVN 工作副本、diff exe）与**模型 provider**；团队成员打开网页**只需填自己的 API Key**，即可共用同一套配置破同一类案子。这是相对原 skill 的核心改进：路径、消耗、流程全在服务端受控。

## 道具（工具）
- 🔬 **手表型麻醉枪 `get_source`**：按文件名在 `SOURCE_ROOT` 取 C++ 源码，分析报错行逻辑、反推配置表名。
- 📋 **查阅卷宗 `svn_log`**：在配置的工作副本时间窗内查提交，定位嫌疑。
- 🏷 **取证表头 `svn_schema`**：取 xlsx 前两行，建立列字母↔字段名映射。
- 🔍 **蝴蝶结变声器 `svn_xlsx_diff`**：对比两版本 xlsx/csv 单元格差异（支持按值 search）。

## 安全模型
- **路径受控**：`get_source` 只在 `SOURCE_ROOT` 内搜索；`svn_*` 工具的 `wc_path` 必须落在配置的 `WC_*` 根内，越界即拒。模型无法触达部署未授权的目录。
- **源码对前端 file:line**：`get_source` 的源码正文只在服务端内存供推理，前端只见 `文件名:行号`（结构性脱敏）。
- **结论可展示**：与扁鹊不同，配置名推导、diff 结果、结案报告**会**展示给用户（这正是破案的价值）。
- **apikey** 仅服务端内存按会话持有，绝不落盘/打日志；浏览器侧存 localStorage（可在设置清除）。

## 快速开始
```bash
python -m venv .venv
. .venv/Scripts/activate     # Windows
pip install -e .[dev]

cp .env.example .env         # 至少改 SOURCE_ROOT / SVN_PATH / WC_* / MODEL
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```
浏览器打开 `http://<本机IP>:8000/`，在「侦探凭证」里**只填你的 API Key**（其余由服务端 `.env` 统一提供），粘贴报错日志即可报案。

## 打包成 exe
```bash
# 先确保 scripts/svn-xlsx-diff.exe 存在(会被内嵌)
pip install pyinstaller
pyinstaller kenan.spec --clean
# 产物:dist/kenan.exe —— 同目录放一份 .env 即可分发
```

## 目录结构
```
app/
  main.py            FastAPI 路由(会话/消息/SSE/追问/取消/配置/校验案发现场)
  config.py          .env 加载(SOURCE_ROOT/SVN_PATH/WC_*/DIFF_EXE + provider)
  sessions.py        内存会话存储(并发上限 + 空闲回收)
  agent/
    loop.py          侦探 agent 引擎(模型↔工具循环 + ask_user + 预算)
    prompts.py       柯南系统提示词(转写自 kn-cfg SKILL.md)+ 注入案发现场
    tools.py         道具:get_source/svn_log/svn_schema/svn_xlsx_diff(subprocess)
    a2ui.py          A2UI 适配器(侦探皮肤卡片)
    redact.py        混合脱敏(源码 file:line,其余展示)
  providers/         openai_compat / anthropic 适配
static/              悬疑破案主题前端(html/css/js/favicon)
scripts/             svn-xlsx-diff.exe(内嵌)
```
