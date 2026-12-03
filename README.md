# FPS.ms 多账号防风控自动续期（GitHub Actions 版）

基于 **Patchright + Xvfb + sing-box** 的 `fps.ms` 免费服务器多账号保活工具，支持每个账号绑定独立出口节点（`VLESS` / `VMess` / `Hysteria2` / `AnyTLS`），自动续期并将结果截图推送至 Telegram。

---

## 核心防风控机制

- **严格一账号一节点（Fail-Closed）**：代理未就绪直接中止，绝不降级直连；自动检测真实出口 IP，若不同账号碰撞同一 IP 会自动拦截并告警。
- **防 DNS / WebRTC 泄漏**：浏览器强制走本地 SOCKS5 代理，禁用非代理 WebRTC UDP 与本地 DNS 解析。
- **浏览器环境持久化**：利用 GitHub Actions Cache 为每个账号保存独立的 Chromium Profile（Cookie/本地存储）与固定分辨率，并根据代理 IP 自动同步浏览器时区。
- **拟人化调度**：每次运行随机打乱账号顺序、附带启动随机抖动（Jitter）、账号间冷却停顿、逐字输入与拟人化点击。

---

## 快速部署步骤

1. 在 GitHub 新建一个 **Private（私有）仓库**，将本项目 7 个文件上传至仓库。
2. 进入仓库页面：**Settings → Secrets and variables → Actions**。
3. 在 **Secrets（密钥）** 标签页添加必填环境变量（见下表）。
4. 进入仓库 **Actions** 页面，选中 `FPS.ms Multi-Account Auto Renew`，点击 **Run workflow** 进行首次手动测试（默认勾选跳过随机延迟）。
5. 确认 Telegram 收到截图后，后续会按工作流每天自动执行两次（北京时间 10:15 和 22:15）。

---

## 环境变量配置说明

### 一、必填项（添加在 Repository Secrets）

路径：`Settings → Secrets and variables → Actions → Secrets → New repository secret`

| 变量名 | 是否必填 | 说明 |
| :--- | :---: | :--- |
| `ACCOUNTS_JSON` | 必填 | 多账号与独立出口节点的 JSON 数组（格式见下方示例） |
| `TG_BOT_TOKEN` | 必填 | Telegram 机器人 Token（通过 `@BotFather` 获取） |
| `TG_CHAT_ID` | 必填 | 接收截图通知的 Telegram 用户 ID 或群组 ID |

#### `ACCOUNTS_JSON` 格式示例

直接复制以下 JSON，替换为你自己的账号和节点后填入 `ACCOUNTS_JSON` Secret：

```json
[
  {
    "name": "Account-NL-1",
    "email": "user1@example.com",
    "password": "your_password_1",
    "server_ids": ["4ee7b7b5"],
    "proxy_uri": "anytls://password@nl.example.com:443?sni=nl.example.com&fp=chrome#NL",
    "timezone": ""
  },
  {
    "name": "Account-DE-2",
    "email": "user2@example.com",
    "password": "your_password_2",
    "server_ids": [],
    "proxy_uri": "vless://uuid@de.example.com:443?security=reality&sni=[www.microsoft.com](https://www.microsoft.com)&fp=chrome&pbk=YOUR_PBK&sid=1234&type=tcp&flow=xtls-rprx-vision#DE",
    "timezone": ""
  }
]
