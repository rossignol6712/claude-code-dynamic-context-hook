# 不要把运行时状态塞进用户消息

## 用 Claude Code `UserPromptSubmit` Hook 构建动态上下文注入层

很多 Claude Code 集成最初都会这样做：

```python
prompt = runtime_context + "\n\n" + user_message
```

它能工作，但运行时状态因此伪装成了用户说的话。来源、生命周期和消费规则全部混在一个字符串里；当系统同时存在交互请求、定时任务和后台命令时，问题会更明显。

一个更干净的结构是：

> 编排层决定本轮应该注入什么，Hook 只负责把它运输到 Claude Code。

本文给出一个最小实现。它使用 Claude Code 原生 HTTP Hook，不引入数据库、消息队列或额外框架。

## 问题不只是 prompt 太长

直接拼接动态上下文通常会带来四类问题：

1. **角色污染**：模型难以稳定区分用户原话和外部系统提供的事实。
2. **归因混乱**：日志和回放里看起来像是用户亲口提交了这些内容。
3. **生命周期失控**：一次性规则可能被定时任务提前消费，或者被重复注入。
4. **维护分散**：每个消息入口各自拼字符串，新增入口时很容易漏掉或重复。

静态项目规范仍然适合写进 `CLAUDE.md`。这里要解决的是另一类信息：当前分支、CI 结果、部署目标、工单状态，或者只对下一次交互有效的临时规则。

## 最小架构

```text
用户或调度器
    │
    ▼
Orchestrator
  1. 给本轮分类
  2. 保存本轮动态上下文
  3. 启动 Claude Code
    │
    ▼
Claude Code ── UserPromptSubmit HTTP Hook ──► Context Server
    │                                           │
    │          additionalContext               │
    ◄───────────────────────────────────────────┘
    │
    ▼
模型看到：原始用户消息 + 独立的动态上下文
```

Claude Code 的 `UserPromptSubmit` 在用户 prompt 被模型处理前触发。HTTP endpoint 返回：

```json
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "Current branch: feature/auth\nCI: passing"
  }
}
```

根据[官方 Hooks reference](https://code.claude.com/docs/en/hooks#userpromptsubmit)，`additionalContext` 会作为 system reminder 加入当前上下文，不会被替换成新的用户消息。不要进一步假设所有模型供应方最终都使用完全相同的底层 API role；公开接口保证的是 Claude Code 的 system-reminder 语义。

## 先分类，再组合上下文

Hook 不应该根据 prompt 内容猜测业务类型。分类应由真正知道调用来源的编排层完成。

这个示例使用五种轮次：

| 轮次 | 例子 | 注入内容 |
|---|---|---|
| `interactive` | 用户主动提问 | 运行时状态 + 待消费的一次性规则 |
| `scheduled` | 定时巡检 | 运行时状态 + 本轮任务事实 |
| `continuation` | 工作流后续步骤 | 运行时状态 + 本轮任务事实 |
| `internal` | 内部维护任务 | 不注入 |
| `command` | 本地控制命令 | 不注入 |

资格判断集中在一个 context builder 中。消息入口只负责给出 `kind`，不各自拼装文本。

## 一次性上下文不是一个布尔开关

“只给下一次真实交互使用”至少包含三个条件：

```text
pending
  ├─ scheduled / continuation / internal → 保留 pending
  └─ interactive
       ├─ context 构建失败 → 保留 pending
       └─ context 构建成功 → delivered → 清空
```

关键点是：**先成功构建返回内容，再消费状态**。如果在 Hook 请求到达前就清空，一次网络错误就可能永久丢失这条规则。

示例中的一次性规则是“下一次交互启用严格安全审查”，但同样的机制也适用于临时部署约束、单次用户偏好或上游系统刚生成的分析结果。

## 为什么这个示例只保存一个 active turn

示例里的 orchestrator 串行调用 Claude Code，所以任一时刻只有一个正在提交的 turn。此时保存一个 `active_turn`，并在 Hook 到达时做 prompt 精确匹配，已经足够可靠。

如果你的系统允许并发，不要继续共享一个全局槽位。应改为按 session/request correlation 保存多条记录，并为并发、超时和清理建立明确协议。不要在没有并发需求时预先造一套 lease 和队列状态机。

## 故障策略：上下文可以缺席，原消息不能丢

官方 HTTP Hook 的非 2xx、连接失败和超时都是非阻塞错误，Claude Code 会继续处理原 prompt。这个默认行为很适合动态上下文：

- Hook 服务不可用：原消息继续发送。
- 没有 active turn：返回 `200 {}`。
- prompt 与准备中的 turn 不一致：返回 `200 {}`，并保留一次性状态。
- token 不正确：返回 `401`，Claude Code 非阻塞放行。

这是一种 fail-open 选择。它适合“补充上下文”，不适合必须强制执行的安全门禁。安全门禁应使用明确的阻断决策，并单独评估失败策略。

## 安全边界

最小示例仍然做了这些约束：

- HTTP 服务只监听 `127.0.0.1`。
- token 通过环境变量进入 Authorization header，不写进仓库。
- `allowedEnvVars` 只开放需要的变量。
- Hook 输入做类型和大小校验。
- 不把完整 prompt 写入服务日志。
- 使用精确 prompt 匹配，避免无关请求拿到正在准备的上下文。

生产实现还应按自己的信任边界处理敏感字段、日志脱敏、并发隔离和密钥轮换。

## 运行示例

要求：Python 3.10+，以及已安装的 Claude Code。Python 示例只使用标准库。

### 1. 设置本地 token

在准备运行服务和 Claude Code 的终端中设置同一个值：

```bash
export DEMO_HOOK_TOKEN="replace-with-a-long-random-value"
```

仓库中的 [`.claude/settings.json`](.claude/settings.json) 会让 Claude Code 把这个变量插入 HTTP Hook 的 Authorization header。

### 2. 启动 Context Server

```bash
python3 demo/context_hook.py
```

### 3. 运行普通交互

另开一个同样设置了 token 的终端，在仓库根目录运行：

```bash
python3 demo/run_turn.py ask interactive \
  "Review the authentication changes." \
  --runtime "branch=feature/auth; ci=passing"
```

用户 prompt 仍然只有 `Review the authentication changes.`；分支和 CI 状态由 Hook 独立注入。

### 4. 安排一条一次性规则

```bash
python3 demo/run_turn.py arm-once \
  "For the next interactive turn, review trust boundaries before style issues."
```

定时轮次不会消费它：

```bash
python3 demo/run_turn.py ask scheduled \
  "Run the scheduled repository check." \
  --runtime "branch=main; ci=passing" \
  --turn-context "trigger=hourly"
```

下一次 `interactive` 会收到并消费这条规则。

### 5. 运行测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖：轮次资格、一次性消费、非交互轮次不误消费、prompt 不匹配时不消费，以及 active turn 串行约束。

## 生产检查清单

- [ ] 动态信息与静态 `CLAUDE.md` 规则已分开。
- [ ] 每个调用入口都有明确的 turn kind。
- [ ] 一次性状态只在成功生成上下文后消费。
- [ ] Hook 服务故障不会吞掉原始 prompt。
- [ ] endpoint 只暴露在需要的网络边界内并启用鉴权。
- [ ] 日志不会记录 prompt、token 或敏感上下文。
- [ ] 并发模型与 active-turn 存储方式一致。
- [ ] 验收使用隔离测试会话，不在生产长会话中切模型或反复 resume。

## 什么时候不需要这套结构

- 信息是静态项目规范：写 `CLAUDE.md`。
- 只在会话启动时读取一次：考虑 `SessionStart` Hook。
- 没有外部 orchestrator，也不需要区分轮次：一个简单的 command hook 可能就够了。
- 上下文缺失必须阻止执行：不要照搬本文的 fail-open 策略。

## 结论

Hook 的价值不只是“在 prompt 前再塞一段文字”。真正值得维护的是清楚的职责边界：

```text
Orchestrator 决定什么有资格进入本轮
Context Builder 统一组合内容和消费一次性状态
Hook 只负责运输
Claude Code 继续保留原始用户消息
```

当动态上下文开始拥有不同来源、不同生命周期和不同消费资格时，把它从用户消息中分离出来，会比继续扩展字符串模板更简单，也更容易排障。

## 参考

- [Claude Code Hooks reference](https://code.claude.com/docs/en/hooks)
- [Automate actions with hooks](https://code.claude.com/docs/en/hooks-guide)

## License

本文与示例代码均以 [MIT License](LICENSE) 发布。Copyright (c) 2026 Berlin.
