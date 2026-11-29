# rex-lebang

让本机不同 Rex pane 里的终端 agent 互相派活和回信。例如，你可以在 Pi 中让 Codex 用指定模型审查代码，自己继续工作，等结论回到原来的 Pi 对话。已经手动打开的 agent 也能直接收信，包括其他 Rex session 中的对话。

运行需要 **macOS 或 Linux、Python 3.9+、Rex CLI**，以及你要启动的客户端 CLI。Python 部分只用标准库。

## 第一次派活

在本仓库的 Rex pane 中，支持项目级 skill 的客户端可以直接发现 `.agents/skills/rex-lebang`。例如，在 Pi 对话中输入：

> 在右侧开一个 Codex pane，用 gpt-5.4 和 high 思考等级审查当前改动。审完把最需要修的那一项发回这个对话。

同一个任务也可以用 CLI 完成。以下命令可在仓库根目录直接运行，模型名换成你的账户可用的模型。**需要收回信时，让发起任务的 agent 执行 `start`**，这样回信地址就是它所在的对话 pane。

```sh
./rex-lebang/scripts/rex-lebang start codex \
  --model gpt-5.4 --effort high --label reviewer \
  --task '审查当前改动，把最需要修的一项和修复建议发回给我。'
```

`start` 返回一个 JSON 对象，其中的 `block_id` 是新 pane 的地址。

```json
{"block_id": "block:12345678-1234-1234-1234-123456789abc", "client": "codex"}
```

等对方回信后，使用这个 `block_id` 就能在同一对话里追问。要联系**已经打开的 agent**，先运行 `list`，按 `session`、`label` 和 `cwd` 找到目标。`self: true` 标记发起方所在的 pane。

```sh
./rex-lebang/scripts/rex-lebang list

# 替换为 start 或 list 返回的完整 block_id
reviewer='block:12345678-1234-1234-1234-123456789abc'
./rex-lebang/scripts/rex-lebang send "$reviewer" '这条问题可以用哪个测试复现？'
```

## 跨项目安装

在仓库根目录执行一次，并确保 `~/.local/bin` 在 `PATH` 中。之后可以在任意项目使用 `rex-lebang`。如果客户端使用其他 skills 目录，把同一个 `rex-lebang/` 链接到它的目录即可。[Skill 使用说明](rex-lebang/SKILL.md)

```sh
mkdir -p ~/.local/bin ~/.agents/skills
ln -s "$PWD/rex-lebang/scripts/rex-lebang" ~/.local/bin/rex-lebang
ln -s "$PWD/rex-lebang" ~/.agents/skills/rex-lebang
```

## 命令速查

| 命令 | 用法 |
| --- | --- |
| `rex-lebang list` | 列出本机前台可识别的 agent。用 `--session SESSION` 限定到某个 session 的 ID 或名称。 |
| `rex-lebang start CLIENT` | 默认在当前 pane 右侧分屏，沿用当前工作目录，焦点留在原 pane。`--anchor BLOCK` 指定相邻 pane，`--split below` 改为向下分屏，`--cwd DIR` 和 `--label LABEL` 设置目录和名称。 |
| `rex-lebang send BLOCK TEXT` | 向另一个 pane 异步发信。消息自带发件方地址和回信命令；首条 `--task` 要求完成后回传结果，普通消息按需回复。 |

`list`、`start` 和 `send` 成功时都输出 JSON。从 **Rex 外部终端**也可以运行 `list`，或用 `start CLIENT --anchor BLOCK` 打开空闲 agent。发信和带 `--task` 的启动需要从可识别的 Rex pane 执行，并能访问本机 Rex Unix socket。沙箱中的客户端需要相应的 socket 访问权限。

多行任务用 `--task -`，多行消息用 `send BLOCK -`。用带引号的 `EOF` 可以原样发送换行、反引号和 `$`。

```sh
rex-lebang send "$reviewer" - <<'EOF'
请检查 `clients.py` 在 `$XDG_CONFIG_HOME` 为空时的行为。
回信时附上相关测试名称。
EOF
```

## 模型和思考等级

用 `--model` 和 `--effort` 选择模型和思考等级，省略时沿用客户端默认值。rex-lebang 会把选项转换为目标客户端的语法，并在分屏前检查所需选项。模型访问权限和具体可用等级由客户端及服务商决定。

| 客户端 | 终端入口 | 模型和等级如何传入 |
| --- | --- | --- |
| `pi` | `pi` | `--model MODEL --thinking LEVEL` |
| `codex` | `codex` | `--model MODEL -c model_reasoning_effort="LEVEL"` |
| `claude` | `claude` | `--model MODEL --effort LEVEL` |
| `grok` | `grok`（Grok Build） | `--model MODEL --reasoning-effort LEVEL` |
| `antigravity` | `agy` | `--model MODEL --effort LEVEL` |
| `cursor` | `cursor-agent` 或已识别为 Cursor 的 `agent` | 提供等级时也要给模型。支持参数化模型的版本使用 `--model 'MODEL[effort=LEVEL]'`。 |
| `opencode` | `opencode` | 支持顶层选项的版本使用 `--model MODEL --variant LEVEL`。2.4 的交互式 `mini` 使用 `--model 'provider/model#variant'`，指定等级时需要同时给出模型。 |

### 接入其他客户端

在 `~/.config/rex-lebang/clients.json` 中添加一个条目。如果设置了 `XDG_CONFIG_HOME`，则使用 `$XDG_CONFIG_HOME/rex-lebang/clients.json`。

```json
{
  "my-agent": {
    "executable": "my-agent-cli",
    "model": "--model",
    "effort": "--effort",
    "task": "--prompt"
  }
}
```

配置后可运行 `rex-lebang start my-agent --task '审查当前改动'`。`executable` 应是 `PATH` 中能唯一标识该 agent 的程序名，省略时使用条目名。`model`、`effort`、`task` 各对应一个接收单个值的选项，可按需省略。`task` 省略或设为 `""` 时，首条任务作为位置参数传入。

## 怎样确认消息到了

`start` 返回 `block_id` 表示 Rex 已创建 pane。首次登录、模型权限和启动错误请查看新 pane。`send` 的 `transport` 字段说明消息送到了哪一步，任务的处理结果由接收方回信。

| `transport` | 成功含义 |
| --- | --- |
| `pi-caller` | 两端 Pi 的私有 socket 均匹配各自的前台进程，接收方 Pi Caller 已接受消息。对方忙时排入后续对话。 |
| `codex-queue` | 已通过本机 Unix endpoint 将消息加入指定的 Codex 线程。此方式需要 Rex 恢复记录中的线程 UUID 和支持 `queue --remote` 的客户端。 |
| `terminal` | Rex 已把正文粘贴到目标 agent 的输入框并提交。目标需要处于可输入状态且启用粘贴模式。 |

普通 shell、前台进程改变，或 agent 报告 `blocked` / `error` 时，终端投递会停止。若目标有登录提示、权限弹窗或未发送的草稿，先处理该 pane。原生通道在写入后未获确认时会报错；**重试前先查看目标对话**，以免重复派活。并发发往同一 pane 的消息会串行提交。如需自定义锁目录，所有发送方应将 `REX_LEBANG_LOCK_DIR` 指向同一个当前用户私有的目录。

## 验证

```sh
python3 -B -m unittest discover -s tests -v
python3 tests/rex_smoke.py
```

第一条检查客户端参数、进程识别和消息投递。第二条启动隔离的 Rex 服务，验证跨 session 双向发信、并发提交、拒绝向 shell 发信和指定 pane 分屏。

[Rex 官方文档](https://www.superlogical.com/rex/docs) · [Cursor CLI](https://cursor.com/docs/cli/reference/parameters) · [Grok CLI](https://docs.x.ai/build/cli/reference) · [Antigravity CLI](https://antigravity.google/docs/cli/reference) · [OpenCode mini v2.4.0](https://github.com/anomalyco/opencode/blob/v2.4.0/packages/cli/src/mini.ts)
