# 初 LEGEND 外部决策与 GHL 实况联动 (`legend/ghl-live`)

本分支在原版 MaaGakumasu（AGPL-3.0）基础上新增了**信箱式外部决策与实况读屏链路**，用于配合以下两个独立仓库执行「初 LEGEND」自动培育：

- **[`yzhouwang/ghl`](https://github.com/yzhouwang/ghl)**（Apache-2.0）：无头模拟器、策略（`B1v2` / `B4v2` / `deckValue`）、决策视图与训练好的 2B 决策模型检查点（`ckpt-v6g-2b`、`ckpt-v5-2b`）。
- **[`yzhouwang/ghl-maa-bridge`](https://github.com/yzhouwang/ghl-maa-bridge)**（Apache-2.0）：将本仓库写入的屏幕读数（`ghl/readings.jsonl`）还原为 GHL 局面，并输出决策建议与计划（`ghl/answers.jsonl`、`ghl/plans.jsonl`）。

## 整体流程

一次实况培育通过一个共享信箱目录串联四个进程：

1. **客户端执行器**（`tools/headless/run.py`）：根据 Git 忽略的 `config/decider.json` 启用外部决策，在每个可决策界面写出 `requests/<id>.json` 与截图 `frames/`，等待 `responses/<id>.json`。
2. **屏幕读数器**（`tools/decider/ghl_readings.py --follow`）：实时读取战斗 HUD、手牌/角标/饮料、奖励候选、周数与成长加成、相谈/特别指导/饮料保留/卡牌编辑画面，追加到 `ghl/readings.jsonl`。
3. **GHL 实况桥**（`ghl-maa-bridge` 的 `./bin/ghl-maa live`）：根据 `ghl/readings.jsonl` 与已执行动作还原局面，调用 `strands-decider` 模型或 `B4v2`/`B1v2`/`deckValue` 写出 `ghl/answers.jsonl` 与 `ghl/plans.jsonl`。
4. **外部决策执行器**（`tools/decider/opus_decider.py --no-llm --ghl`）：
   - 在 `--no-llm` 严格模式下不调用任何外部 LLM（会在信箱写入 `mode.json`）；
   - 战斗、周行动、课程、选卡/选饮料等请求采用 GHL 的选择（优先 `override`，其次决策模型在可见候选中的最优项，再次 GHL 参照策略）；
   - 相谈、特别指导、饮料保留与卡牌编辑由本地规则决策者（`tools/decider/rule_decider.py`）按 GHL 计划与屏幕点击守卫逐步执行。

## 环境与使用前提

- **操作系统**：外部脚本与无界面工具链面向 **macOS / Linux**（`run.py` 看门狗依赖 `ps`，`ghl_readings.py` 锁检查依赖 POSIX `os.kill(pid, 0)`）。
- **分辨率**：所有 `ghl_frame.py` / `visit_screens.py` / `state.py` 的识别区域按 **720p 竖屏（720×1280）** 编写。
- **剧本与流派**：面向 **定期公演『初』 LEGEND**。`ghl` 公开检查点主要针对理性（尤其是 `ckpt-v6g-2b` 好印象）；其他流派可通过 `ghl-maa-bridge` 的 `B4v2` 搜索、`B1v2` 规则或 `rule_decider` 配合使用。
- **Python 依赖**：需要 Python 3.12 及 `maafw` 等仓库原有依赖（建议使用独立虚拟环境）。

## 配置与手动启动

推荐使用 `ghl-maa-bridge` 中的 [`scripts/run-live.sh`](https://github.com/yzhouwang/ghl-maa-bridge/blob/main/scripts/run-live.sh) 自动管理 `config/decider.json` 并一键拉起四端进程。如需手动启动：

### 1. 启用 `config/decider.json`

`tools/headless/run.py` 与 `agent/produce/decider.py` 从仓库根目录的 `config/decider.json` 读取信箱路径与启用种类（默认的 `["battle", "week"]` 不包含奖励与访问画面，完整实况需列出全部 8 种）。建议在 `mailbox` 中使用**绝对路径**，确保不同工作目录下各进程指向同一信箱：

```json
{
  "enabled": true,
  "kinds": ["battle", "week", "reward", "class_option", "consult", "customize", "drink_keep", "deck_edit"],
  "timeout_s": 600,
  "mailbox": "/abs/path/to/mailbox"
}
```

> [!NOTE]
> `opus_decider.py --no-llm` 会在信箱写入 `mode.json`（`{"strict": true}`）且退出时不删除；若同一信箱之后改用普通 LLM 模式，请先新建空信箱目录或删掉 `mode.json`。

### 2. 启动四端进程

```bash
# 1. 启动读屏跟随进程（建议在 MaaGakumasu 仓库根目录执行）
python tools/decider/ghl_readings.py --mailbox /abs/path/to/mailbox --follow

# 2. 启动 ghl-maa-bridge（见 ghl-maa-bridge README）
# ./bin/ghl-maa live --mailbox /abs/path/to/mailbox --profile ...

# 3. 启动无 LLM 外部决策者
python tools/decider/opus_decider.py --no-llm --ghl --mailbox /abs/path/to/mailbox

# 4. 启动无界面培育运行器（通过 --task 与 --option 指定初 LEGEND 与偶像）
python tools/headless/run.py \
  --serial 127.0.0.1:16384 \
  --task 开始培育 \
  --option 培育难度=初 \
  --option 「初」难度=LEGEND \
  --option 培育偶像=十王星南 \
  --option "十王星南卡片=十王星南(ガラクタロード)"
```

可用 `python tools/headless/run.py --list-options Produce` 查看所有可用选项，或加 `--dry-run` 仅检查生成的 `pipeline_override` 而不连接设备。

## 信箱目录结构

| 路径 | 写入方 | 作用 |
|---|---|---|
| `requests/<id>.json`、`frames/<id>.png` | Agent (`decider.py`) | 决策请求与当前帧截图 |
| `responses/<id>.json` | `opus_decider.py` | 最终采用的选择与理由 |
| `consumed/<id>.json` | Agent | 实际执行或回退结果记录 |
| `receipts/`、`guard/`、`changes/` | Agent | 逐步访问回执、点击守卫拦截与再抽選/除去经过 |
| `mode.json`、`stopped.json` | `opus_decider.py` / Agent | 严格模式标记与人为接管停止记录 |
| `decisions.jsonl` | `opus_decider.py` | 决策总日志 |
| `ghl/readings.jsonl` | `ghl_readings.py` | 画面结构化读数 |
| `ghl/answers.jsonl`、`plans.jsonl`、`outcomes.jsonl` | `ghl-maa-bridge` | GHL 计算的选型、访问计划与事后对照 |

## 可选：Hiro 饮料保留辅助读取（`HIRO_READERS`）

在饮料保留（`drink_keep`）画面中，除自带模板与 OCR 外，还可选接入外部 `hiro-gakumas-hero`（独立进程 sidecar，AGPL-3.0 / GPL-3.0，代码与数据均不包含在本仓库内）作为第二路交叉核对（`tools/decider/hiro_drinks.py`）。需要用户自行准备 `$HIRO_READERS` 目录布局：

- `hiro-gakumas-hero/`：`hiro-gakumas-hero` 克隆（`d167396`）
- `hiro-deps/`：`opencv-python-headless`
- `hiro-data/game.db`：对应的主数据库

未设置 `HIRO_READERS` 时完全跳过，仅使用本仓库自带识别。

## 验证说明

本发布分支已通过 `tools/ci/check_interface.py`、`tools/ci/check_resource.py` 与 `research/produce/test_*.py` 离线单元测试/特征测试；合并整理后的分支尚未在真机或模拟器上重新跑完一轮完整培育。
