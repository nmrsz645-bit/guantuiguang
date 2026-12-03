# 自动关推广：维护与跨电脑交接

**1.3.18** 在专用 Chrome 连续无响应时尝试恢复对应的列表页，必要时重开该浏览器，当轮补扫。关闭请求发送前在运行状态文件保存待核对记录，后续按单元开关的实际状态核对。仍开启时沿用原二维码、账户及预览条件补关。代码仓库 `https://github.com/nmrsz645-bit/guantuiguang.git`，正式开发分支 main。上传、网站上架和客户端更新步骤见 [发布指南](docs/RELEASE-GUIDE.md)，其中的 1.3.0 是已发布示例。用户操作和本机数据规则见 [README](README.md)、[AGENTS](AGENTS.md)。

2026-11-19 已完成网站上架和产品更新清单发布，包来自 `16a3bb6ef1fc70ffb17150f13c5d4f11c4465f8f`，38 项离线测试与真实 EXE 隔离升级/回退通过；详见 [本次验收](docs/validation/2026-11-19-v1.3.0.md)。GitHub Release 暂无二进制附件（上传网络超时），正式下载走已回下载验哈希的国内包。

## 另一台 Codex 先做什么

1. 取得完整 main 源码；已有目录先检查 `git status --short`、暂存区、分支、HEAD 和远端，不覆盖原件。未进入远端 main 的本地候选改动需要原机另行交接。
2. 阅读本文件、README、发布指南和 AGENTS。不要凭旧电脑的绝对路径寻找源码或凭据。
3. 创建本机 `.venv`，装 requirements 和 requirements-build，执行离线单元测试/编译；新机器必须自己验证。
4. 开发使用 `tools/local_oceanengine_app.py`；打包使用 `tools/build_desktop_release.py`。普通用户从完整包根 Start-App.cmd 启动。
5. 各电脑独立配置、Chrome 登录和 OAuth 授权；不复制旧电脑私有配置、Token、浏览器/DPAPI 登录态、日志与运行资料。

## 用途、架构与关键模块

业务流：本机账户配置/授权 → 独立 Chrome 和账户分配 → 当日单元读取 → 打开状态/二维码预览判断 → 只检测或关闭该单元 → 本机状态与日志。

| 文件 | 修改入口 |
| --- | --- |
| tools/local_oceanengine_app.py | 源码管理窗口与 BAT 入口；源码数据根为自动关推广目录。 |
| tools/desktop_oceanengine_app.py | 无控制台 EXE、后台服务；EXE 位于 app，数据在安装根 data。 |
| tools/account_balance.py | 读取已配置的投放账户，使用对应账户的授权查询余额。 |
| tools/account_balance_ui.py | 桌面 EXE 和源码 GUI 共用的账户余额表、自动查询和手动刷新。 |
| 自动关推广/monitor_oceanengine_units.py | 巨量读取/二维码/关闭规则、状态、日志、授权失败处理。 |
| 自动关推广/dedicated_chrome_restart.py | 核对 Windows Chrome 进程的端口和资料目录，关闭对应专用浏览器以便监控重开。 |
| 自动关推广/main_accounts.py、import_account_texts.py | 主账户规范化、浏览器分配、文本账户/授权导入。 |
| tools/account_config_ui.py、config_validation.py | 配置界面及账户/端口/投放 ID 校验。 |
| tools/monitor_oceanengine_supervisor.py | 源码模式守护进程；业务异常重启与有限重试仍需持续审查。 |
| Start-App.cmd、tools/update_client.py | 启动前用户选择更新、固定产品清单、安全解包、自检、事务恢复、备份回退。 |
| tools/build_desktop_release.py | 构建桌面 EXE 和独立更新 EXE，组完整 ZIP、内部哈希清单、候选 JSON/JS。 |
| tools/verify_release.py | 离线核对精确安全文件集合、配置模板、ZIP/内部哈希和两种清单一致性。 |
| tools/publish_oss_release.py | 分阶段上传本产品不可变包和 JSON/JS，公网回下载核验；不改 ACL/其他产品。 |
| tests/test_update_client.py | 稍后/断网/坏哈希/错产品版本/恶意 ZIP/锁/失败回退/数据保留。 |

## v1.3.3 账户余额

「账户配置」中的「余额查询平台」按主账户保存，适用于该主账户下的投放账户 ID。选择与本机 App ID 所属业务线一致的巨量营销或巨量千川。旧配置缺少此项时按巨量千川处理，巨量营销账户需要明确选择巨量营销。

主窗口打开后立即查询，每轮结束约 30 秒后安排下一轮。账户查询约间隔 1 秒，查询中和平台限流暂停期间禁用手动刷新。监控停止时仍可查余额，关闭主窗口会停止安排后续查询。启用的账户使用各自的本机授权，禁用账户列出并跳过。

余额表显示所属主账户、可用余额、总余额和状态。查询时间对应当前显示的金额。刷新失败时，保留已有金额和时间并标记「上次余额」。未授权或没有可显示结果时，金额显示 `—`。遇到 HTTP `429` 或业务码 `40100`、`40110` 时暂停查询，按 `Retry-After` 指定的等待时间恢复，其缺失或不可用时默认等待 60 秒。平台当前账户权限、实际返回与限流行为仍待真实账户验收。[官方频控说明](https://open.oceanengine.com/docs/1699633682588749) · [平台返回码](https://open.oceanengine.com/docs/1699633774328846)

两种余额查询都使用 `Access-Token` 请求头，并传入具体的投放账户 `advertiser_id`。工作台授权覆盖的投放账户要使用各自的投放账户 ID。

| 平台 | 查询接口 | 可用余额 / 总余额 | 单位 | 权限 |
| --- | --- | --- | --- | --- |
| 巨量营销 | `GET https://ad.oceanengine.com/open_api/2/advertiser/fund/get/` | `data.valid_balance` / `data.balance` | 元 | 账号服务 → 资金和流水管理 → 查询资金与流水（130）。[接口](https://open.oceanengine.com/labels/7/docs/1696710526192652) · [权限](https://open.oceanengine.com/docs/1699352157034496) |
| 巨量千川 | `GET https://api.oceanengine.com/open_api/v1.0/qianchuan/account/balance/get/` | `data.account_valid` / `data.account_total` | 千分之一分，除以 `100000` 得到元 | 资金与流水查询 → 账户钱包 → 查询账户钱包（25101000）。[接口](https://open.oceanengine.com/docs/1783322092364800) · [权限](https://open.oceanengine.com/docs/1699625068225550) |

官方返回码 `40105` 表示 Access Token 无效。先检查该账户的余额查询平台、投放账户 ID 和应用权限。仍返回 `40105` 时，从同一应用的授权 URL 重新授权，选齐仍需保留的账户，并在本机用「写入授权码」获取和保存新凭证。重新授权会覆盖上次授权，旧凭证立即失效。[授权与凭证更新说明](https://open.oceanengine.com/docs/1697468248190020)

## 版本与安装合同

应用版本唯一位置：`tools/desktop_oceanengine_app.py` 的 APP_VERSION。构建脚本据此生成 app/version.json 与两个候选清单。元数据固定 `productId=guantuiguang`、`layout=app-v1`、`runtime_data=data`。更新只替换 app，根 Start-App.cmd/Update-Guantuiguang.exe 不自动升级。

1.2.1 的正式 tag 是 `v1.2.1`，对应 `7022e034e10dfbcf498caf5b6670c2b02a338e0f`；该版本无更新器。首次手工取得新完整包后才拥有后续更新能力，不能宣称 1.2.1 会自动接收 1.3.0。旧 Release 保留，禁止覆盖同版本不同字节。

## 开发、测试和构建

本轮兼容环境 Python 3.12.14、PyInstaller 6.22.3；运行依赖见 requirements.txt，构建/发布依赖见 requirements-build.txt。没有用户凭据也可运行离线测试。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m compileall -q tools tests 自动关推广
.\.venv\Scripts\python.exe tools\build_desktop_release.py
```

v1.3.3 候选输出为 `release/自动关推广-v1.3.3`、`release/guantuiguang-1.3.3-windows-x64.zip` 和 `release/guantuiguang-1.3.3-latest.json/.js`。不得在用户安装目录打包。目录或 ZIP 已存在时构建拒绝覆盖，保留旧产物并使用全新输出目录或副本。

## 发布和网站

网站为 download.luotuoqiluotuozhaoma.com；网站源仓库 nmrsz645-bit/software-download-center 的 main/index.html。本产品卡片 guantuiguang-version / guantuiguang-download，从 window.GUANTUIGUANG_LATEST 刷新。产品专属 OSS 路径与字段详见发布指南。

严格顺序：源码/测试固定 → 构建/隐私审查 → 上传不可变 ZIP → 公网完整回下载哈希 → 隔离升级/拒绝/失败回退验证 → 网站 JS → 客户端 JSON → 网站卡片 → 网页与下载读回。Git push、GitHub Release、OSS 清单、网站 Pages 是不同动作，不可互相替代。

CLI OAuth 临时凭据由操作者在官方 CLI 配置；脚本只读本机选定 profile 并在进程内使用，不能提交 .aliyun 配置或凭据值。GitHub 使用现有授权连接或 Git Credential Manager，不扩展权限、不强推。

## 安全数据和真实验收边界

实际 App ID/App Secret/回调地址来自用户自己的巨量应用页面，投放账户 ID 来自获授权账户，Token 在专用 Chrome 完成本机 OAuth。模板账户禁用，但 dry_run=false、allow_close=true；有账户测试要明确打开只检测，不能误认为模板默认关闭动作被永久禁止。

必须保护：真实 config、tokens、Chrome profiles、账号接口文本、data、日志/锁、installers、release/dist/build、app.previous、历史备份。更新器对 root/data 不读写，不做配置迁移；同机升级前备份原 data。源程序和发布 EXE 的数据根不同。

已有历史基线：2026-10-31 v1.2.1 的 18 项离线测试、GUI 子系统构建与无配置自检；2026-11-01 之后曾仅修订文档。1.3.0 新增更新模块后的测试和真实 EXE 隔离升级应单独记录在发布验收文件，不引用旧结果代替。

仍待实际账户验收的项目包括巨量登录、授权、账户余额、其他业务接口读取和实际关闭推广。无 Python 的另一台完整 Windows 客户机安装、代码签名、企业安全策略、真实业务网络异常仍待单独验证。配置自检不验证 Token 是否实际可用。更新日志位于根 `logs/Update-App.log`，业务日志位于 `data/rizhi`。分享日志前应去除账号与 Token。

本地测试/失败下载和旧备份保留会占用磁盘，不能默认删除它们。根更新器/启动器本身若需改版须手工替换完整包；app.previous 恢复只针对程序，不代表业务状态可跨版回退。
