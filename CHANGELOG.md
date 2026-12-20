# Changelog

All notable changes to DuMate Daily are documented in this file.

## [1.0.1] - 2026-12-20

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
