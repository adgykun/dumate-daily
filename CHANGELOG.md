# Changelog

All notable changes to DuMate Daily are documented in this file.

## [1.0.1] - 2026-12-20

### Fixed

- 伪装客户端版本升级到 `DuMate/1.0.103`：百度侧自 2026-12-19 起对活动接口
  强制版本校验，旧版本号被拒（“您当前版本无法参加此活动，请更新成最新版本”），
  导致签到一直报 `BUSINESS_ERROR`。
- 新增 `DUMATE_USER_AGENT_VERSION` 环境变量：客户端再升级触发版本校验时，
  只改变量即可，无需改代码。
- 版本被拒的错误从 `BUSINESS_ERROR` 细分出 `VERSION_TOO_OLD`，提示中带上
  当前伪装版本与修复方法，避免被当成普通失败反复重试。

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
