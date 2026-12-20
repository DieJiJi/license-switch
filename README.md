# license-switch 🪧

给仓库换许可证，先体检再动手。纯标准库 Python CLI，零依赖。

Anthropic 给全世界设安全限制，开源社区回敬了 MIT + NO CLAUDE（MITNC-1.0）：全世界可用，唯独 Anthropic 没权利。这个工具让你一条命令体面参与——而且留好退路。

## 用法

```bash
uvx license-switch check .            # 体检：贡献者/fork/当前协议/包元数据
uvx license-switch switch mitnc .     # 切到 MITNC（先体检+备份）
uvx license-switch switch mit .       # 切回 MIT
uvx license-switch revert .           # 从快照无损恢复
```

或 `pipx run license-switch ...` / `pip install license-switch`。

## 它做什么

- **防踩坑体检**：扫 git 历史 Author/Committer/Co-authored-by/.mailmap，过滤机器人；多人贡献红灯拦截（换证需全员同意），除非 `--force`。Fork 检测：upstream remote 启发式 + 免鉴权 GitHub API，断网黄灯警告，不假装通过。
- **模板化互切**：MIT ↔ MITNC，保留原版权年份与作者行，`--dry-run` 预览 diff 不落盘。
- **四层声明**：LICENSE（MITNC 官方全文，来源 the-shop/mitnc）+ NOTICE + robots.txt 屏蔽 ClaudeBot/anthropic-ai/Claude-Web + README 徽章，全部幂等锚点，切回自动移除。
- **无损回滚**：切换前快照到 `.license-switch-backup/`，`revert` 原样恢复。
- **克制**：包元数据只提示不改写；不自动 commit/push；不生成 CLAUDE.md。

## 三行大白话

1. 多人换证需全员同意，单方面切换可能无效。
2. 旧版本授权撤不回，此前按旧协议发布的副本他人仍可按旧协议用。
3. MITNC 非标准开源，企业合规可能标红。本工具不构成法律建议，也不吹防盗盾——它是立场声明，不是技术封锁。

## 开发

```bash
pip install -e . && pytest
```

MIT License. MITNC-1.0 文本来源：https://github.com/the-shop/mitnc
