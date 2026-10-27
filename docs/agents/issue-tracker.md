---
doc-type: reference
---


# Issue tracker: GitHub

> **职责范围**：本仓库 Issue/PRD 管理约定的唯一权威——用 GitHub Issues + `gh` CLI 的创建/读取/流转方式。
> **边界**：标签语义看 [triage-labels.md](./triage-labels.md)；任务拆分流程看 [AGENTS.md](../../AGENTS.md) §3 与 ask-matt 技能。

Issues and PRDs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --comments`, filtering comments by `jq` and also fetching labels.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v` —`gh` does this automatically when run inside a clone.

## 无 gh CLI 时的回退

`gh` 未安装或不可用时，可用 git 凭证管理器里的 token 走 REST API（token 不回显到输出）：

```bash
CRED=$(printf "protocol=https\nhost=github.com\n" | git credential fill 2>/dev/null)
export GH_TOKEN=$(echo "$CRED" | grep '^password=' | cut -d= -f2)
# 之后用 python urllib 或 curl 调 https://api.github.com/repos/<owner>/<repo>/...
```

安装 gh（Windows）：`winget install --id GitHub.cli -e`。本机已于 2026-10-24 安装；新开的 shell 中 `gh --version` 可用。

## When a skill says "publish to the issue tracker"

Create a GitHub issue.

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> --comments`.

