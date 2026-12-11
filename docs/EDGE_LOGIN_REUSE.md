# Edge 登录态复用使用说明

> 文档依据：`docs/第14期开发/MediaCrawler_Edge登录态复用_设计与执行计划_20261211.md`(MC-EDGE-AUTH-20261211-01)
> 适用：MediaCrawler 小红书 / 抖音 / 快手 / B 站的登录预检、人工登录与生产搜索。

---

## 1. 一句话结论

MediaCrawler 现在**明确使用 Microsoft Edge**，并在**专用 Edge Profile** 里保存登录状态：
在该窗口登录一次，之后登录预检、人工登录、生产搜索都复用同一个 Profile，不需要每次扫码。

它**不会**去读、复制或覆盖你日常使用的 Edge 默认 Profile。

---

## 2. 配置

`config/base_config.py`：

```python
BROWSER_TYPE = "edge"            # edge | chrome | auto(默认 edge)
EDGE_SESSION_MODE = "managed"    # managed | attach | isolated(默认 managed)
EDGE_USER_DATA_DIR = ""          # 留空 = %LOCALAPPDATA%\MediaCrawler\Edge\User Data
EDGE_PROFILE_DIRECTORY = "Default"
EDGE_CDP_HOST = "127.0.0.1"      # 只允许回环;写 0.0.0.0 会被强制收敛
EDGE_CDP_PORT = 9222
EDGE_AUTO_CLOSE_BROWSER = True
EDGE_PROFILE_LOCK_TIMEOUT = 30
```

三种模式:

| 模式 | 浏览器由谁启动 | 是否复用登录态 | 退出时 |
|---|---|---|---|
| `managed`(默认/推荐) | MediaCrawler 用专用 Edge User Data 根启动 | 复用该专用 Profile | 关闭自己启动的 Edge |
| `attach`(可选) | 用户自己按支持方式带远程调试启动 Edge | 复用该调试会话 | 只断开 CDP,**不关浏览器** |
| `isolated`(回退) | MediaCrawler 按平台建独立 Profile | 沿用旧行为 | 关闭自己启动的 Edge |

旧配置兼容：`ENABLE_CDP_MODE`、`CDP_DEBUG_PORT`、`CDP_CONNECT_EXISTING`、`AUTO_CLOSE_BROWSER`、`USER_DATA_DIR` 全部保留；
`CDP_CONNECT_EXISTING=True` 等价于 `EDGE_SESSION_MODE=attach`，`EDGE_SESSION_MODE=isolated` 等价于旧的分平台 Profile。

---

## 3. 首次登录(一次即可)

1. 正常跑一次需要登录的任务(登录闸门 `required`)。
2. MediaCrawler 会用专用 Profile 打开 Edge;小红书 / 抖音按业务需要扫码登录。
3. 登录成功后**正常关闭窗口**(不要直接 kill 进程),让 Profile 落盘。
4. 之后再跑任务:预检直接 `LOGGED_IN`,不再扫码。

专用 Profile 目录结构(默认不在仓库内):

```text
%LOCALAPPDATA%\MediaCrawler\Edge\User Data\
├── Local State
├── .web_topic_profile_migration_v2.json   # 迁移/认证状态(脱敏)
└── Default\
    ├── Network\Cookies
    ├── Local Storage\
    └── Preferences
```

### 已有的旧 Profile 会自动迁移

旧的分平台 Profile(`browser_data/cdp_xhs_user_data_dir` 等)会在会话启动时被读取 Cookie/LocalStorage,
导入当前专用 Profile。迁移只做一次,并按平台独立记录状态:

- `snapshot_status`：快照是否导入(`snapshot_imported`)，**不代表登录成功**；
- `auth_status`：由平台探针写(`auth_verified` / `auth_required` / `check_error` / `unknown`)。

只有 `auth_verified` 才会在下次启动时跳过迁移；历史上"0 Cookie 也算迁移成功"的 v1 marker 一律当未验证处理，
会自动重新检查。

---

## 4. 验收与自查

```powershell
# 只看登录态(不弹扫码)
.venv\Scripts\python.exe check_login.py --platform xhs --no-interactive

# 需要时允许扫码登录
.venv\Scripts\python.exe check_login.py --platform dy

# 相关回归
.venv\Scripts\python.exe -m pytest tests/test_cdp_browser.py tests/test_edge_browser.py `
  tests/test_edge_login_reuse.py tests/test_profile_lock.py `
  test/test_web_topic_profile_migration.py test/test_web_topic_session.py -q
```

`check_login.py` 的 `result` / `browser_launched` 消息里带脱敏身份字段，可直接核对预检与生产是否同一个 Profile:

```json
{"type":"result","platform":"xhs","state":"LOGGED_IN",
 "profile_id":"edge-managed","session_mode":"managed","profile_path_label":"Edge/User Data#a1b2c3d4"}
```

生产会话 `web_topic_session.py` 的 `ready` 消息同名字段必须一致；不一致说明有人把 `EDGE_SESSION_MODE`
改成了 `isolated`，或 `EDGE_USER_DATA_DIR` 被改到了别的地方。

---

## 5. 故障处理

| 现象 | 原因 | 处理 |
|---|---|---|
| `BROWSER_TYPE=edge 但未检测到 Microsoft Edge` | 没装 Edge 或路径非标准 | 装 Edge；或临时 `BROWSER_TYPE=auto`(此时不复用 Edge 登录态) |
| `EDGE_USER_DATA_DIR 指向用户日常 Edge 默认 Profile` | 配置指向了 `%LOCALAPPDATA%\Microsoft\Edge\User Data` | 改回留空(用专用 Profile)，日常 Profile 不支持直接复用 |
| `另一个 MediaCrawler 会话正在使用该 Profile` | 另一个进程持锁(或上次崩溃留下活进程) | 先停另一个任务；锁信息含 PID/session，进程已退出会自动回收 |
| 登录态隔一段时间失效 | 平台服务端会话过期 / Session Cookie 未持久化 | 重新扫码一次；不要伪造成功 |
| 预检 `CHECK_ERROR` | 网络、页面或探针异常 | fail-closed，**不会**弹二维码；先修网络再重试 |
| 停机后窗口还开着 | 分离启动的 Edge 与进程树脱钩 | `stop_production.ps1` Phase 2.6 会按 `--user-data-dir` 精确回收 |

锁文件位置：Profile 目录**旁边**(`<name>.mcprofile.lock`)，内容是 PID/会话 ID/主机，不含任何凭据。
进程已退出 → 自动回收；进程仍活 → 第二个会话被拒绝。不会"看到文件就删"。

---

## 6. 安全边界(必须遵守)

- 不复制、不解密、不上传 Cookie 数据库；不把日常默认 Profile 当专用 Profile。
- 日志只写 `browser_type / session_mode / profile_id / profile_path(脱敏) / edge_version / cdp_host / cdp_port / auth_state`。
- 禁止记录 Cookie 值、`sessionid` / `web_session`、Authorization、二维码凭据、完整 CDP WebSocket URL。
- `browser_data/`、`**/User Data/`、`**/Default/Network/Cookies`、迁移 marker 已在 `.gitignore`。
- CDP 只绑 `127.0.0.1`，不会暴露到局域网。

---

## 7. 回滚

```python
EDGE_SESSION_MODE = "isolated"   # 或 CDP_CONNECT_EXISTING = True(attach)
```

- `CDPBrowserManager` 保留可用，`web_topic_profile.py` 仍能读 v1 marker(按"未认证"处理)；
- 不会删除历史 Profile、不会清空 `cdp_web_topic_user_data_dir`、不会改用户日常 Edge 数据；
- 新增模块 `tools/edge_profile.py`、`tools/edge_browser.py`、`tools/profile_lock.py` 可整体停用，
  业务入口(`check_login.py` / `web_topic_session.py`)在 `isolated` 模式下行为与改造前一致。

---

## 8. 能力边界(不要过度承诺)

- 迁移的是 Cookie + LocalStorage 快照，**不是**完整浏览器 Profile：IndexedDB、Service Worker、设备绑定/风控状态不保证。
- 因此"快照导入成功"≠"平台仍认可该会话"；最终判据永远是平台 client 的 `probe_login_state()`。
- `attach` 模式要求 Edge 以当前版本支持的方式开启远程调试；Chromium 136+ 对默认 Profile 的调试限制未绕过，
  不满足条件时请用 `managed`。
