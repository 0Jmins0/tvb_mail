# Mac + Vercel 注册工作台

Mac 持有 SQLite 邮箱凭据、自动检查队列与激活任务。Vercel 提供无需密钥的主面板、成员手动注册页和浏览器验证页；Cloudflare Tunnel 将 API 请求转发到 Mac。手动注册页仍使用独立成员账号登录；浏览器验证页无需登录。Mac 休眠、关机或断网时，网页无法领取或完成任务。

| 入口 | 地址 | 用途 |
| --- | --- | --- |
| 远程手动工作台 | https://tvbmail.vercel.app/manual | 多名 LKS 董事会成员各自登录，一次领取一个账号；在自己设备的浏览器完成注册。 |
| 公网主面板 | https://tvbmail.vercel.app/ | 无需密钥即可导入邮箱、管理批次、创建成员、查看状态。 |
| 本机管理面板 | `http://127.0.0.1:64198/` 或 `scripts/open_admin.sh` | Mac 本地直接访问，仅监听 `127.0.0.1:64198`。 |
| 公网浏览器验证 | https://tvbmail.vercel.app/human | 点击进入验证即可选定邮箱，无需成员登录；服务器直接打开 TVB 注册页，间隔随机 2–4 秒填好资料，再由成员完成人机验证。 |
| 公网 API | `api.haster.sbs` → `127.0.0.1:8766` | 提供主面板 API 和成员验证会话 API；关闭服务接口返回 404。 |

## LKS 董事会成员流程

1. 管理员在本机控制面板创建每位 LKS 董事会成员的用户名及任意非空登录密码。
2. LKS 董事会成员打开 `https://tvbmail.vercel.app/manual` 并登录。系统自动分配一个待处理邮箱，同一邮箱不会同时分给两人；任务保留 30 分钟，刷新或重新登录可找回。
3. 复制注册邮箱及统一 TVB 密码。密码须填入 TVB 表单的密码和确认密码两处；页面不提供邮箱密码、Client ID 或刷新令牌。
4. 点击“打开 TVB 注册页”，在自己设备的浏览器完成条款勾选、人机验证与 TVB 提交。看到 TVB 提示“验证电邮已发送到”当前邮箱后，再点击“已完成注册申请，领取下一个”。该按钮原子记录人工确认、阻止重复提交，并把激活检查加入 Mac 后台队列。
5. 暂时无法处理时点“暂不处理，放回队列”；该操作不会记录注册完成。超时的任务也会回到待处理队列。

LKS 董事会成员点击完成是人工确认 TVB 已接受注册申请，服务不会代替他们重新提交。后台激活检查发现邮件后才打开对应激活链接。手动领取记录在 Mac 服务重启后保留；本机浏览器会话在重启后返回待验证队列。

## 当前部署

Vercel 项目为 `hi-hi-s-projects1/tvb_mail`，正式地址为 `https://tvbmail.vercel.app/`。`/human` 和 `/human/session/...` 提供远程浏览器验证。`scripts/prepare_vercel.py` 生成只含主面板、成员页面及其静态资源的部署目录；项目根目录、`data/` 和浏览器缓存不会上传。

Cloudflare Tunnel `HiHi's mac` 的 Published application route 使用 `api.haster.sbs` → `http://127.0.0.1:8766`，HTTP Host Header 为 `tvbmail.vercel.app`。`scripts/run_tunnel.sh` 绑定 Mac 网卡 `en0` 并连接两个 Cloudflare Edge 地址，以避开当前 Clash 全局代理的假 IP。换用其他网卡时设置 `TVB_TUNNEL_INTERFACE` 并重启脚本。Tunnel 令牌保存在被 Git 忽略且权限受限的 `.tools/cloudflared.token`。

当前本机服务以 `app.py --no-open --port 64198 --human-port 8766 --human-origin https://tvbmail.vercel.app` 运行。管理面板的本机地址保存在 `data/current-dashboard.url`，可运行 `scripts/open_admin.sh` 打开。若要在 Mac 上弹出可直接操作的本地浏览器，先正常结束当前服务，再从 Mac 终端双击 `server.command`；该脚本以 `TVB_HUMAN_HEADLESS=0` 启动同一套本地和公网接口。不要同时启动两个使用同一 `data/` 目录的服务进程。

## 验证与限制

- 本地自动化测试通过，包括手动领取的并发隔离、LKS 董事会成员归属、重复完成保护、重启恢复和公网接口限制。
- 独立演示数据库中，浏览器已验证登录、自动领取、手机布局与“完成并领取下一个”；演示没有提交真实 TVB 账号。
- 正式 Vercel 页面返回 200；主面板接口无需密钥；未登录的手动注册接口返回 401；浏览器验证入口自动签发独立临时会话。临时 LKS 董事会成员的公网登录、读取当前任务和退出已通过，测试账号已清理。
- `api.haster.sbs` 新建后，Vercel 部分节点曾偶发 DNS 解析 502。网页只针对 Vercel 明确报告的 DNS 错误短暂重试。
- 真实 TVB 页面上的手动提交与随后的激活邮件仍需用一个实际任务联调。点击“已完成”前必须以 TVB 的成功提示为准。

数据库迁移前已在 `data/backups/` 建立权限为 `600` 的本机备份。相关服务文档：[Vercel rewrites](https://vercel.com/docs/routing/rewrites) · [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/)。

## 检查与超时

阶段检查按邮箱 → 注册 → 激活 → 登录执行。前一阶段未确认成功时，后一阶段不会启动。已确认注册的账号持续处于激活检查队列；默认等待 30 分钟，每 5 分钟重试。仍未收到匹配的激活邮件时，账号返回手动注册队列，备注提示成员先核对 TVB 页面。可用 `TVB_ACTIVATION_WAIT_SECONDS` 和 `TVB_ACTIVATION_RETRY_SECONDS` 调整。

主面板账号旁的“进入验证”进入 `/human`，无需登录成员账号。浏览器只打开 TVB 注册页，以随机 2–4 秒间隔填写邮箱、密码与条款；成员在远程画面完成人机验证后，工具才提交注册。各浏览器的临时会话相互隔离，超时后任务回到待验证队列。

## 主面板与容量

主面板名称为“LKS财务报表”。导入区上方的运行队列按固定邮箱编号显示正在执行和正在等待的检查、注册及成员领取任务；主表支持按编号搜索、三类总筛选和各状态列筛选。单次最多导入 10,000 个邮箱，表格每页显示 200 行并提供更高的滚动区域。
