# 植物囊泡与肠脑轴文献监测

GitHub Actions 托管定时任务。每天北京时间 08:30 检索 PubMed 与 Europe PMC，周五 18:15 启动当期检索和汇总，完成后将中文周报发送到 `yloz7815@126.com`。每期按论文发表日期回看最近 30 天，含周五当天及之前 29 天。报告含重点摘要原文节录、研究类型、发表日期和原始链接。云端工作流使用 GitHub 托管的 Ubuntu 运行器。电脑可以关机。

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

周五工作流调用随仓库部署的原版 **nature-paper-card** 技能。每期从滚动发表窗口内选至多 3 篇精读，并优先覆盖植物来源囊泡、目标疾病及肠脑轴的直接交叉。周报和基础清单使用同一发表窗口，具体日期印在报告页首。连续两期的窗口会重叠，同一篇论文可能再次入选。

## 启用论文精读模型

1. 在 **Settings → Secrets and variables → Actions → Secrets** 新建 `PLANTEV_LLM_API_KEY`，填写模型服务的 API Key。
2. 在 **Variables** 配置服务文档给出的 `PLANTEV_LLM_BASE_URL`、`PLANTEV_LLM_MODEL` 和 `PLANTEV_LLM_REASONING_EFFORT`。Responses 接口填 `PLANTEV_LLM_PROTOCOL=responses`，Chat Completions 接口填 `PLANTEV_LLM_PROTOCOL=chat`。可选 `PLANTEV_CARD_LIMIT` 为 1 至 5。
3. 在 **Actions → Plant EV literature watch** 运行 `check-agent` 确认模型可用，再运行 `preview-agent` 生成预览。`period_end` 可指定较早的周五，便于用已经入库的论文验收。两种操作均无邮件投递。

当前部署使用梭子蟹 API 的 Responses 接口、`gpt-6.2-sol` 和 `max`。精读请求先等待五分钟。已开始输出正文且持续有新文本的请求可延长至最多八分钟，收到完整响应后再审计。周五 18:15 启动任务，邮件在生成和归档完成后投递。 [服务文档](https://suoxie.codes/docs)

开启后，工作流通过 PubMed Central 或 Europe PMC 查找开放全文，使用技能原始规则、文献类型模板和审计脚本，逐篇保存 16 节精读卡和审计。原图、补充材料或全文不可用时，按能访问的实际范围标注。只取可验证开放许可证的正文。若已确认研究和模型服务适用于非商业许可，可将 `PLANTEV_PAPER_ALLOW_NONCOMMERCIAL` 设为 `true` 以纳入对应开放材料。云端模型接收选中文献的可用文本及证据片段。

周报对每篇入选文章按 **nature-figure** 的机制示意图规则生成中文图。图沿原文证据展示短路径，标明实验支持、观察关联、待验证的解释及对应章节或图表。只有摘要或原文缺少机制证据时，图显示可用证据范围。图由程序渲染为 PNG，可在邮件里逐篇阅读。Markdown 附件保留完整精读结果，图文 ZIP 保留报告和可单独打开的 PNG。模型未配置或精读未通过审计时，仍提供基础监测结果。

精读和图片归档在 `watch-state` 分支的 `reports/agent/YYYY-MM-DD/`，手动预览在 `reports/agent-previews/`。云端运行器安装 Pillow 和 Noto CJK 字体。Windows 本地预览可使用系统中文字体。

## 基础监测归档

- 仓库的 **watch-state** 分支由工作流自动创建。滚动报告位于 `reports/latest.md`，周五邮件的同一份报告位于 `reports/friday/YYYY-MM-DD.md`。如果想回顾周五报告，直接打开该分支对应文件。
- 归档包含压缩的 SQLite 数据库 `literature.sqlite3.gz`、各期报告及 `sent` 中的投递记录。邮件包含可读正文及 Markdown 全文附件。普通重跑读取投递记录，以跳过已发送的那一周。
- 数据源异常时报告列明检索缺口，抓取异常和邮件错误可在 **Actions** 日志查看。若 SMTP 登录被服务商拒绝，可复核授权码或改用支持云端访问的 SMTP 发件账号。
- 云端首次运行按配置回溯，默认 30 天。迟入库的论文会参与其发表日期所属窗口的筛选。归档保留更早的论文和报告。

## 修改主题和查看检索式

`watch-config.json` 保存植物囊泡、疾病和肠道机制词表。每天按发表日期或入库日期检索，至少覆盖 `publication_window_days` 指定的天数（默认 30 天）。停跑后还会补抓中断期间的记录，并覆盖上次成功检索当天及之前 13 天。记录按 DOI、PMID、PMCID 或记录 ID 去重。周五报告只纳入有明确发表年月日、且发表日期落在当期窗口内的论文。工具按题名和摘要初筛相关性，并标注研究类型、预印本及摘要缺失情况。

检索和邮件支持 Python 3.11+ 标准库。以下命令可用于排查问题或离线预览。

```text
python -X utf8 watch.py queries
python -X utf8 watch.py status
python -X utf8 watch.py friday-report
python -X utf8 mail_report.py preview data/reports/friday/YYYY-MM-DD.md
```

