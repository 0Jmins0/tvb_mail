# Mac + Vercel 手动注册工作台

Mac 持有 SQLite 邮箱凭据、自动检查队列与激活任务。Vercel 只提供操作员手动注册页面，Cloudflare Tunnel 将该页面的少量 API 请求转发到 Mac。Mac 休眠、关机或断网时，网页无法领取或完成任务。

| 入口 | 地址 | 用途 |
| --- | --- | --- |
| 远程手动工作台 | https://tvbmail.vercel.app/manual | 多名操作员各自登录，一次领取一个账号；复制注册邮箱和统一 TVB 密码，在自己设备的浏览器完成注册。 |
| 本机管理面板 | `scripts/open_admin.sh` | 导入邮箱、管理批次、创建操作员、查看状态。仅监听 `127.0.0.1:64198`。 |
| 本机浏览器验证 | 本机管理面板的 `/human` | 保留服务器浏览器自动填表流程；从 Mac 终端运行 `start.command` 时默认显示浏览器窗口。 |
| 公网 API | `api.haster.sbs` → `127.0.0.1:8766` | 仅提供操作员登录、退出及手动任务接口；管理和远程浏览器控制接口返回 404。 |

## 操作员流程

1. 管理员在本机控制面板创建每位操作员的用户名及任意非空登录密码。
2. 操作员打开 `https://tvbmail.vercel.app/manual` 并登录。系统自动分配一个待处理邮箱，同一邮箱不会同时分给两人；任务保留 30 分钟，刷新或重新登录可找回。
3. 复制注册邮箱及统一 TVB 密码。密码须填入 TVB 表单的密码和确认密码两处；页面不提供邮箱密码、Client ID 或刷新令牌。
4. 点击“打开 TVB 注册页”，在自己设备的浏览器完成条款勾选、人机验证与 TVB 提交。看到 TVB 提示“验证电邮已发送到”当前邮箱后，再点击“已完成注册申请，领取下一个”。该按钮原子记录人工确认、阻止重复提交，并把激活检查加入 Mac 后台队列。
5. 暂时无法处理时点“暂不处理，放回队列”；该操作不会记录注册完成。超时的任务也会回到待处理队列。

操作员点击完成是人工确认 TVB 已接受注册申请，服务不会代替他们重新提交。后台激活检查发现邮件后才打开对应激活链接。手动领取记录在 Mac 服务重启后保留；本机浏览器会话在重启后返回待验证队列。

## 当前部署

Vercel 项目为 `hi-hi-s-projects1/tvb_mail`，正式地址为 `https://tvbmail.vercel.app/manual`。旧 `/human` 与 `/human/session/...` 公网链接重定向到该页面。`scripts/prepare_vercel.py` 生成只含 `manual.html`、`manual.js`、`manual.css` 和 `human.css` 的部署目录；项目根目录、`data/` 和浏览器缓存不会上传。

Cloudflare Tunnel `HiHi's mac` 的 Published application route 使用 `api.haster.sbs` → `http://127.0.0.1:8766`，HTTP Host Header 为 `tvbmail.vercel.app`。`scripts/run_tunnel.sh` 绑定 Mac 网卡 `en0` 并连接两个 Cloudflare Edge 地址，以避开当前 Clash 全局代理的假 IP。换用其他网卡时设置 `TVB_TUNNEL_INTERFACE` 并重启脚本。Tunnel 令牌保存在被 Git 忽略且权限受限的 `.tools/cloudflared.token`。

当前本机服务以 `app.py --no-open --port 64198 --human-port 8766 --human-origin https://tvbmail.vercel.app` 运行。管理面板的临时地址保存在权限为 `600` 的 `data/current-dashboard.url`，可运行 `scripts/open_admin.sh` 打开。若要在 Mac 上弹出可直接操作的本地浏览器，先正常结束当前服务，再从 Mac 终端双击 `server.command`；该脚本以 `TVB_HUMAN_HEADLESS=0` 启动同一套本地和公网接口。不要同时启动两个使用同一 `data/` 目录的服务进程。

## 验证与限制

- 46 项本地测试通过，包括手动领取的并发隔离、操作员归属、重复完成保护、重启恢复和公网接口限制。
- 独立演示数据库中，浏览器已验证登录、自动领取、手机布局与“完成并领取下一个”；演示没有提交真实 TVB 账号。
- 正式 Vercel 页面返回 200；未登录的手动接口返回 401，远程浏览器和管理接口返回 404。临时操作员的公网登录、读取当前任务和退出已通过，测试账号已清理。
- `api.haster.sbs` 新建后，Vercel 部分节点曾偶发 DNS 解析 502。网页只针对 Vercel 明确报告的 DNS 错误短暂重试。
- 真实 TVB 页面上的手动提交与随后的激活邮件仍需用一个实际任务联调。点击“已完成”前必须以 TVB 的成功提示为准。

数据库迁移前已在 `data/backups/` 建立权限为 `600` 的本机备份。相关服务文档：[Vercel rewrites](https://vercel.com/docs/routing/rewrites) · [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/)。
