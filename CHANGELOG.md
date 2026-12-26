# Changelog

All notable changes to DuMate Daily are documented in this file.

## [1.0.2] - 2026-12-26

### Changed

- 告警从短周期心跳改为日级业务结果判断：移除 `heartbeat.yml`、失败 `/fail` ping
  与重复 ping；仅在成功领取后 ping 一次 Healthchecks 正常 URL（4h Period + 12h
  Grace），避免绕过宽限期立即触发 DOWN 告警。
- 新增 `health_guard.py`：依据 `last-run.json` 判断「北京时间当天是否成功领取」，
  成功静默，真实失败或漏领由 `FEISHU_WEBHOOK` 每日最多推一条，状态持久化在
  `.guard-state.json`；脚本自身的直接推送在 workflow 中关闭，避免重复轰炸。

### Fixed

- 消除 GitHub Actions 免费版 schedule 延迟/丢弃导致的 Healthchecks
  DOWN/UP 震荡与飞书反复误报（业务每日领取实际全部成功）。

## [1.0.1] - 2026-12-20

### Added

- 客户端版本自动同步：每次运行先抓百度官方「个人版更新动态」页解析最新版本号，
  让 `dumate-version` 头与 UA 自动跟随百度发版，无需再人工改版本号。
  新增 `DUMATE_APP_CHANGELOG_URL`（自定义来源）与 `DUMATE_APP_AUTO_VERSION`
  （关闭自动跟随）；`DUMATE_APP_VERSION` 仍可显式锁定版本（锁定后不发网络请求）。
  抓取失败自动回退内置默认版本，绝不劣于修复前。

### Fixed

- 补齐 DuMate 客户端指纹请求头：签到/活动接口按 `dumate-version` 请求头
  （而非 User-Agent）做版本校验，此前缺失该头，自 2026-12-19 起一直被拒
  （“您当前版本无法参加此活动，请更新成最新版本”）。现在随请求发送
  `dumate-version` / `X-Dumate-Client-Type: desktop` / `X-Dumate-Channel`。
- 客户端版本默认升级到 `1.0.103`，UA 的 Chrome/Electron 指纹同步对齐当前
  桌面客户端。
- 新增 `DUMATE_APP_VERSION` 环境变量：同时驱动 UA 与 `dumate-version` 头，
  客户端再升级触发版本校验时只改变量即可，无需改代码。
- 版本被拒的错误从 `BUSINESS_ERROR` 细分出 `VERSION_TOO_OLD`，提示中带上
  当前版本与修复方法，避免被当成普通失败反复重试。

## [1.0.0] - 2026-11-24

### Added

- Standalone Baidu DuMate daily login-bonus runner.
- Multi-account Cookie parsing with isolated requests sessions.
- Strict `loginBonusInfo -> loginBonus -> loginBonusInfo` readback.
- Positive `totalPoints` delta requirement before reporting a new claim.
- Distinction between already claimed, newly claimed, not applied, and credit
  not confirmed.
- Desktop `auth.json` reader with AES-256-GCM decryption and domain filtering.
- Ignored local cookie-file workflow via `DUMATE_COOKIE_FILE`.
- Query mode, single-account selection, JSON Lines output, and aggregate report.
- PushPlus, Bark, WxPusher, ServerChan, WeCom, DingTalk, and generic webhook
  notifications.
- Windows, Linux, Qinglong, and GitHub Actions documentation.
- Chinese README, five translated guides, donation QR assets, and tests.
