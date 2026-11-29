---
name: rex-lebang
description: 在本机 Rex session 和 pane 之间派发任务、收发消息、回复 agent，或按客户端（pi、codex、claude、antigravity、grok、cursor、opencode）和模型/思考等级新开 pane 时使用。
compatibility: Local Rex terminal on macOS or Linux, Python 3.9+, and the requested agent CLI.
---

在 Rex pane 中执行本 skill 的 `scripts/rex-lebang`。下例以 `rex-lebang` 表示该脚本（未加入 PATH 时用绝对路径）。运行在沙箱中的 agent 需放行对本机 Rex Unix socket 的访问。每次成功调用都输出 JSON。

## 找到已有对话

运行 `rex-lebang list`，按 `session`、`client`、`cwd`、`label` 定位接收方；当前调用方所在 pane 会标出 `"self": true`。已知 session 时加 `--session SESSION`。有多个符合描述的 pane 时请用户选择，后续调用使用完整 `block_id`。

## 启动并派活

内置客户端名：`pi`、`codex`、`claude`、`grok`、`antigravity`（命令行 `agy`）、`cursor`、`opencode`。

```sh
rex-lebang start codex --model gpt-5.4 --effort high --label reviewer --task '审查当前改动，把结论发回给我。'
```

- 按用户指定的客户端、模型和等级传参；省略的选项沿用客户端默认设置。
- `cursor` 和 `opencode`（2.4 `mini`）指定 `--effort` 时必须同时传 `--model`（`opencode` 使用 `provider/model`）。
- 默认在当前 pane 右侧分屏并用当前工作目录；需要其他位置时传 `--anchor BLOCK` 或 `--cwd DIR`。仅当同时传入 `--anchor` 且不传 `--task` 时，可在未设置 `REX_BLOCK` 的外部终端运行。
- 保存返回的 `block_id` 即可继续自己的工作，`--task` 已携带回信地址。开 pane 超时或启动报错时，先查 `list` 与目标 pane 再决定是否重试。

## 发消息和回信

```sh
rex-lebang send "$target_block" '请再检查一次兼容性。'
```

正文含换行、反引号或 `$` 时使用单引号或 `send "$target_block" - <<'EOF'` 从 stdin 读取。收到 `[Rex task from …]` 时，完成后按消息头中的命令回传结论；收到 `[Rex message from …]` 时仅在需要继续推进时回复，避免礼貌性互相确认。

`transport` 表示投递路径。`terminal` 仅表示 Rex 已向前台粘贴并提交输入，需对方回信确认处理结果。只对已进入可输入状态且启用粘贴模式的对话 pane 发信；遇到登录、权限弹窗或草稿未发送时请先处理，状态不明的报错先核对目标 pane。
