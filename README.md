# 植物囊泡与肠脑轴文献监测

GitHub Actions 托管定时任务。每天北京时间 08:30 检索 PubMed 与 Europe PMC，周五 18:15 再检索一次并发送中文周报到 `yloz7815@126.com`。报告汇总上周六至当周五首次入库的论文，含重点摘要原文节录、研究类型、发表日期和原始链接。云端工作流使用 GitHub 托管的 Ubuntu 运行器。电脑可以关机。

## 启用云端监测

1. 创建一个 **私有** GitHub 仓库，例如 `plant-ev-gutbrain-watch`。把部署包解压后，把全部源码（含隐藏的 `.github/workflows/monitor.yml`）推送到该仓库的默认分支。工作流仅在私有仓库的默认分支运行。
2. 在发件邮箱的网页设置启用 SMTP 并生成客户端授权码。默认使用 `yloz7815@126.com` 通过 `smtp.126.com:465` 发给自己。可换成其他发件账号，修改 `mail-config.json` 的 `host`、`port`、`security`、`username` 和 `from_address`，保留收件地址 `to_address`。 [网易邮箱客户端协议与授权码](https://help.mail.126.com/faq.do?m=list&categoryID=90)
3. 在仓库 **Settings → Secrets and variables → Actions → New repository secret** 中新建 `PLANTEV_SMTP_PASSWORD`，把发件账号的客户端授权码直接填入其值。授权码保存在 GitHub Secret 中。 [GitHub Actions Secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)
4. 在 **Actions → Plant EV literature watch → Run workflow** 手动运行一次 `collect` 检查抓取与归档，再运行 `check-email` 检查云端 SMTP 登录。两种手动选项都不会发送邮件。完成后由周五的定时任务发送邮件。如果某期投递失败，可在该期工作流页面重跑。GitHub 定时任务可能延后执行。 [GitHub 定时规则](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

如果使用 Git 终端上传，请在解压后的目录中执行以下命令，把占位地址替换成你私有仓库的地址。建议新建仓库时保持为空。

```text
git init -b main
git add .
git commit -m "Add plant EV literature monitor"
git remote add origin https://github.com/YOUR-ACCOUNT/YOUR-PRIVATE-REPO.git
git push -u origin main
```

## 查看报告和运行状态

- 仓库的 **watch-state** 分支由工作流自动创建。滚动报告位于 `reports/latest.md`，周五邮件的同一份报告位于 `reports/friday/YYYY-MM-DD.md`。如果想回顾周五报告，直接打开该分支对应文件。
- 归档包含压缩的 SQLite 数据库 `literature.sqlite3.gz`、各期报告及 `sent` 中的投递记录。邮件包含可读正文及 Markdown 全文附件。普通重跑读取投递记录，以跳过已发送的那一周。
- 数据源异常时报告列明检索缺口，抓取异常和邮件错误可在 **Actions** 日志查看。若 SMTP 登录被服务商拒绝，可复核授权码或改用支持云端访问的 SMTP 发件账号。
- 云端部署从首次运行时建立初始档案。首轮回溯 90 天，首次同步的历史存量集中在首轮日期入库。本地已有的报告保存在原来的 data 目录。

## 修改主题和查看检索式

`watch-config.json` 保存植物囊泡、疾病和肠道机制词表。工具同时检索发表与入库日期，以 DOI、PMID、PMCID 或记录 ID 去重，采用 14 天重叠窗口回补。摘要和题名用于相关性初筛，研究类型沿用数据库标签。报告标明旧文补收、综述、预印本和摘要缺失。对于囊泡来源、临床有效性或肠脑轴介导，要回到来源论文核对。

检索和邮件支持 Python 3.11+ 标准库。以下命令可用于排查问题或离线预览。

```text
python -X utf8 watch.py queries
python -X utf8 watch.py status
python -X utf8 watch.py friday-report
python -X utf8 mail_report.py preview data/reports/friday/YYYY-MM-DD.md
```

