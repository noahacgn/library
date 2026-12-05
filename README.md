# JAVLibrary 演员排行榜邮件通知

这个仓库每天检查 JAVLibrary 演员排行榜：

https://www.javlibrary.com/cn/star_mostfav.php

脚本通过 ScraperAPI 抓取页面，维护历史已上榜记录 `seen_ids`。只有出现新进榜演员时，才会用 QQ 邮箱给自己发送图文邮件（顶部展示新进榜演员的 CID 内嵌头像卡片并区分「首次上榜 / 重回榜单」，底部保留完整 Top 20 纯文字列表）；若仅内部名次变动则只更新状态文件不发邮件，完全无变化时不提交。

## GitHub Secrets

在 GitHub 仓库的 `Settings -> Secrets and variables -> Actions` 里配置：

| Secret | 说明 |
| --- | --- |
| `SCRAPERAPI_KEY` | ScraperAPI API key |
| `QQ_EMAIL` | QQ 邮箱地址，例如 `123456@qq.com` |
| `QQ_SMTP_AUTH_CODE` | QQ 邮箱 SMTP 授权码，不是网页登录密码 |

QQ 邮箱需要先在网页端开启 SMTP/IMAP 服务，并生成授权码。脚本使用 `smtp.qq.com:465` 和 SSL 登录，同一个 `QQ_EMAIL` 自发自收。

## 运行方式

GitHub Actions 会在每天北京时间 09:37 自动运行，并在 21:37 补跑一次（如果当天 UTC 已有成功运行则自动跳过，避免重复消耗 ScraperAPI 额度），也可以在 Actions 页面手动触发 `Daily JAVLibrary ranking check`。

首次运行没有 `data/latest.json` 时，只会初始化基线状态文件，不会发送邮件。之后仅在出现新进榜演员时发送图文邮件，并在手动触发时支持勾选 `test_email` 发送一封不改动状态文件的测试邮件。

## 本地验证

运行单元测试：

```bash
python -m unittest discover -s tests
```

本地真实抓取验证需要设置环境变量：

```bash
python scripts/check_ranking.py --no-email --state-path data/local-test.json
```

`--no-email` 只跳过邮件发送；仍然会检查环境变量和抓取解析。不要把真实密钥写进仓库文件。

## 设计说明

- 不使用第三方 Python 依赖，网络请求、HTML 解析、JSON 和邮件发送都使用标准库。
- ScraperAPI 依次尝试 `render+wait_for_starbox`、`render`、`render+premium` 绕过 Cloudflare，并在短时失败时最多重试 4 轮。
- 页面上的 `▲`、`▼` 标记和头像链接变化不会触发邮件；头像仅在发送新进榜邮件时实时下载并作为 CID 图片内嵌，下载失败自动降级为无图卡片，不阻塞发信。
- 公开仓库如果长期没有活动，GitHub 可能停用定时 workflow；当前方案不做无变化心跳提交，保持提交历史干净。
