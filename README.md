# license-switch 🪧

<!-- license-switch:badge:start -->
![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-black.svg)
<!-- license-switch:badge:end -->

[English](README.en.md) | 中文

给仓库换许可证，先体检再动手。纯标准库 Python CLI，零依赖。

Anthropic 给全世界设安全限制，开源社区回敬了 MIT + NO CLAUDE（MITNC-1.0）：全世界可用，唯独 Anthropic 没权利。这个工具让你一条命令体面参与——而且留好退路。

## 用法

```bash
uvx license-switch check .            # 体检：贡献者/fork/当前协议/包元数据
uvx license-switch switch mitnc .     # 切到 MITNC（先体检+备份）
uvx license-switch switch mit .       # 切回 MIT
uvx license-switch revert .           # 从快照无损恢复

# v0.2.0 批量模式
uvx license-switch batch --local ./repos          # 扫描目录下一级 git 仓库并三色体检
uvx license-switch batch --local ./repos --dry-run # 仅预览不写入
uvx license-switch batch --local ./repos -y       # 跳过确认，仅切换绿灯仓库
uvx license-switch batch --github <username>      # 体检指定 GitHub 用户仓库（免鉴权 REST API）
uvx license-switch batch --github                 # 省略用户名时读取环境变量 GITHUB_TOKEN 调 /user
uvx license-switch undo                           # 撤回最近一次 batch 执行
uvx license-switch undo --batch <id>              # 撤回指定 batch 执行
```

### 批量模式安全说明

- **三色体检**：
  - **绿灯**：原创非 fork、MIT、单人（可执行）。
  - **黄灯**：无 LICENSE、含 bot 提交/贡献者、或已是 MITNC（需人工确认，默认跳过，永不自动执行）。
  - **红灯**：fork、多人贡献、非 MIT、或 archived（强制跳过）。
- **交互与降级**：默认打印三色表后需输入 `y` 确认；`--dry-run` 只预览永不写入；非 TTY 且未传 `-y/--yes` 自动降级为 `--dry-run` 并提示。
- **GitHub 直推需 token**：`GITHUB_TOKEN` 仅从环境变量读取，绝不硬编码、不打印、不写入克隆 URL（通过 `GIT_CONFIG_*` `http.extraheader` 注入）；无 token 时仅做体检，不克隆不推送。
- **本地克制**：`batch --local` 仅调用现有单仓切换引擎写入文件与快照，不自动 `git commit` / `git push`。
- **撤回不用 force push**：每次 batch 执行会在 `~/.license-switch/batches/<batch_id>.json` 写入 manifest。本地撤回复用 `.license-switch-backup` 快照；GitHub 撤回通过浅克隆、剥离徽章与 `robots.txt` 锚点块、恢复 manifest 记录的 `LICENSE` 原文、移除 `NOTICE`，生成**反向提交**并普通 `git push`，绝不使用 `force push`。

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
