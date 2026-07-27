# Forge-Reload

给 Claude Code 长会话做「换窗」的工具:不让 auto-compact 把会话的语气压成一段摘要,而是**在你选定的位置裁切原文**,可选剥离工具体积和系统噪音,校验合格后原地重启会话——对话带着原有的记忆和语气继续。

## 它做什么

- **原文裁切**:从你指定的切点起保留原始对话事件,一字不改写、不摘要。
- **锚点切分**(`--head`):切点钉在某条消息上,不随会话继续增长而漂移。
- **可选剥离**:工具调用的读入/写入/命令、系统提醒、思考链——按开关剥,给行李瘦身。写入类剥离时留一行动作注记;正文永远一字不动。
- **温度名单**:标记过的轮不受剥离影响,整轮完整带走。
- **切后体检**:uuid 链完整性、工具调用配对、首条必须是用户消息等,任何一条不过就不写盘、不重启,原会话分毫无损。
- **确定性重启**:等当前轮落盘稳定后裁切,再通过 tmux 用新 session 重启(`claude --resume`)。

## 依赖

Python 3.9+、tmux、Claude Code CLI。无第三方库。

## 用法

```bash
# 1. 只算不动(最安全,养成习惯):看会保留多少、切点落在哪
python3 forge_reload.py --transcript ~/.claude/projects/<proj>/<sid>.jsonl \
    --head "切点那条消息的原文" --dry-run

# 命中多条时按提示加 --head-pick N 选一条;也可用 uuid 钉死:
#   --head "uuid:<消息uuid>"
# 或者不用锚点,按 token 数保留尾部:
#   --retain 150000

# 2. 加剥离开关再试算(--json 出结构化结果——自带的面板吃的就是它,见文末「面板」一节)
python3 forge_reload.py --transcript <jsonl> --head "..." --dry-run --json \
    --strip-commands --strip-reminders

# 剥离开关一览:
#   --strip-commands   纯命令调用,剥掉不留痕(含写文件动作的命令会自动归入"写入"类,不会被误吞)
#   --strip-reads      读/搜/抓网页,剥成一行动作注记
#   --strip-writes     写入类,剥成动作注记(正文块永不改动)
#   --strip-thinking   思考链整块剥(默认保留)
#   --strip-reminders  系统提醒等噪音,整轮剥
#   --strip-all-tools  总闸:全部工具一键剥掉且不留痕

# 3. 真切:同参数去掉 --dry-run,加 tmux 会话名
python3 forge_reload.py --transcript <jsonl> --head "..." --session <tmux名> \
    --strip-commands
# 流程:等当前轮写盘稳定 → 裁切 → 体检 → 写新 jsonl → tmux 里 respawn 新会话
# --no-restart 只写新 jsonl 不重启,想手动 claude --resume 也行
```

## 安全设计

- dry-run 与真切走同一套参数和代码路径,试算所见即真切所得。
- 源 jsonl 永不修改、永不删除——切坏了,旧文件永远可以 `claude --resume` 回去。
- 切点会自动避开被打断的半截工具调用(孤儿事件),避免新会话被 API 拒收。
- 体检不过 = 中止,不写盘不重启。

## 原理与致谢

用「裁切原文 + 重写事件链 + resume」替代摘要式压缩的思路,由小红书 **@离落** 提出;剥离瘦身与切后体检的流程参考了 **@衔尾狗** 的教程,特此致谢。教程系按保留 token 数/轮数从尾部裁,本工具另加了 `--head` 锚点切分(切点钉在你选的那条消息上,不随会话增长漂移),这一处是本工具自己的做法。代码为独立实现。

## 风险声明

本工具会重写 Claude Code 的会话记录文件并重启 tmux 面板。它不删源文件、写盘前有校验,但你操作的是一个正在运行的会话的记忆——先读一遍代码、保持 `--dry-run` 习惯,风险自负。

## 面板(可选)

不想敲命令行,可以起本地面板:窗列表带上下文水位、点选切点(点你自己说过的某句话)、
温度标记(整轮保护不被剥离)、剥离开关、试算预览行李、确认真切,全在浏览器里。

```bash
cp config.example.json config.json   # 改 project_dir 指向你的 ~/.claude/projects/<项目目录>
python3 panel_server.py              # 默认 http://127.0.0.1:8798
```

真切(respawn)需要在 config.json 的 `tmux` 里给会话配上 tmux session 名;
只试算不真切的话,什么都不用配。面板只监听 127.0.0.1,不对外。
