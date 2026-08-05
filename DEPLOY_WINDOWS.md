# Windows Server 部署文档

客户信息收集网站（FastAPI后端 + 静态前端）在Windows Server上的完整部署步骤。假设通过SSH远程操作（Windows Server 2019/2022自带OpenSSH Server）。

---

## 0. 前置确认

SSH连上服务器后，先确认这几件事：

```powershell
# 确认系统版本
systeminfo | findstr /B /C:"OS Name" /C:"OS Version"

# 确认有没有装Python
python --version

# 确认防火墙状态
Get-NetFirewallProfile
```

---

## 1. 安装 Python

如果没装Python，去官网下安装包（`https://www.python.org/downloads/windows/`，选3.11或更高版本），或者用winget：

```powershell
winget install Python.Python.3.11
```

安装时务必勾选 **"Add python.exe to PATH"**。装完重开一个终端窗口，确认：

```powershell
python --version
pip --version
```

---

## 2. 把项目代码传到服务器

在本机（Mac）用 `scp` 把整个 `webapp/` 目录传过去（假设服务器用户是 `Administrator`，装到 `C:\apps\intake-webapp`）：

```bash
scp -r "/Users/stefanwang/Desktop/客户信息收集/webapp" Administrator@<服务器IP>:/C:/apps/intake-webapp
```

（如果 `scp` 对 Windows 路径处理有问题，也可以先传到用户目录 `~`，再在服务器上用 `Move-Item` 挪到 `C:\apps\intake-webapp`。）

---

## 3. 创建虚拟环境 + 装依赖

SSH进服务器后：

```powershell
cd C:\apps\intake-webapp\backend
python -m venv .venv
.venv\Scripts\activate
pip install --upgrade pip
pip install -r requirements.txt
```

`requirements.txt` 里的包（fastapi、uvicorn、openai、pymupdf、openpyxl、pillow-heif等）在Windows上都有现成的预编译wheel，正常不会遇到本机Mac那次pillow-heif编译失败的问题。

---

## 4. 配置 `.env`

复制模板并填真实值：

```powershell
cd C:\apps\intake-webapp
Copy-Item .env.example .env
notepad .env
```

需要填的值（对照 `.env.example` 里的说明）：

| 变量 | 怎么填 |
|---|---|
| `ADMIN_PASSWORD` | 正式的后台管理密码，不能用测试用的`testpass123` |
| `SESSION_SECRET_KEY` | 随机生成一个：`python -c "import secrets; print(secrets.token_hex(32))"` |
| `DASHSCOPE_API_KEY` | 阿里云百炼的API Key（OpenAI compatible那个） |
| `DASHSCOPE_MODEL` | 保持默认 `qwen3-vl-plus` |
| `DASHSCOPE_BASE_URL` | 保持默认 |
| `DATA_DIR` | 建议改成绝对路径，比如 `C:\apps\intake-webapp\data` |
| `TEMPLATE_PATH` | 绝对路径，比如 `C:\apps\intake-webapp\template\Annex I - New forms(1).xlsx` |
| `COOKIE_SECURE` | 生产环境（配好HTTPS后）必须设为 `true` |

---

## 5. 手动启动测试（先不做成服务，确认能跑通）

```powershell
cd C:\apps\intake-webapp\backend
.venv\Scripts\activate
uvicorn main:app --host 127.0.0.1 --port 8123
```

另开一个PowerShell窗口测试：

```powershell
curl http://127.0.0.1:8123/
```

返回200说明跑通了。`Ctrl+C` 停掉，准备做成常驻服务。

---

## 6. 用 NSSM 做成 Windows 服务（保证开机自启、崩溃自动重启）

Windows没有systemd，最常用的替代方案是 **NSSM**（Non-Sucking Service Manager）。

```powershell
# 下载NSSM（https://nssm.cc/download），解压后把nssm.exe放到方便的路径，比如 C:\tools\nssm.exe

# 安装服务
C:\tools\nssm.exe install IntakeWebapp

# 会弹出一个图形界面，填：
#   Path:             C:\apps\intake-webapp\backend\.venv\Scripts\uvicorn.exe
#   Startup directory: C:\apps\intake-webapp\backend
#   Arguments:        main:app --host 127.0.0.1 --port 8123
# Details 标签页里的 Startup type 选 "Automatic"

# 也可以全用命令行不弹界面：
C:\tools\nssm.exe install IntakeWebapp "C:\apps\intake-webapp\backend\.venv\Scripts\uvicorn.exe" "main:app --host 127.0.0.1 --port 8123"
C:\tools\nssm.exe set IntakeWebapp AppDirectory "C:\apps\intake-webapp\backend"
C:\tools\nssm.exe set IntakeWebapp Start SERVICE_AUTO_START

# 启动服务
C:\tools\nssm.exe start IntakeWebapp

# 查看状态
Get-Service IntakeWebapp
```

日常管理：

```powershell
C:\tools\nssm.exe restart IntakeWebapp
C:\tools\nssm.exe stop IntakeWebapp
C:\tools\nssm.exe remove IntakeWebapp confirm   # 彻底删除服务
```

---

## 7. 反向代理：Nginx for Windows

下载 `https://nginx.org/en/download.html` 的Windows版，解压到比如 `C:\nginx`。

编辑 `C:\nginx\conf\nginx.conf`，在 `http {}` 块里加一个 `server` 配置：

```nginx
server {
    listen 80;
    server_name intake.amber9999.top;

    client_max_body_size 50m;   # 证件文件上传，默认1m太小

    location / {
        proxy_pass http://127.0.0.1:8123;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

启动/管理Nginx：

```powershell
cd C:\nginx
start nginx.exe          # 启动
nginx.exe -s reload      # 改配置后重新加载
nginx.exe -s stop        # 停止
```

建议也把Nginx做成Windows服务（同样用NSSM包装 `nginx.exe`），否则SSH断开或服务器重启后Nginx不会自动重新拉起。

---

## 8. HTTPS证书：win-acme

Windows上申请/续期Let's Encrypt证书，官方certbot对Windows支持有限，更推荐 **win-acme**：

```powershell
# 下载 https://www.win-acme.com/ ，解压后运行
cd C:\tools\win-acme
.\wacs.exe
```

跟着交互式向导走：
1. 选 "N: Create certificate (default settings)"
2. 域名填 `intake.amber9999.top`
3. 验证方式选HTTP验证（需要80端口能被Let's Encrypt访问到，也就是Nginx要先启动、DNS要先解析好）
4. 证书装好后，win-acme会问要不要自动配置IIS或者生成脚本——选生成脚本，然后手动把证书路径配进Nginx的 `server` 块（改成监听443，加 `ssl_certificate`/`ssl_certificate_key`）

win-acme默认会创建一个计划任务自动续期，不用手动管。

配好HTTPS后的Nginx `server` 块大致长这样（win-acme装完证书后会告诉你具体证书文件路径）：

```nginx
server {
    listen 443 ssl;
    server_name intake.amber9999.top;
    client_max_body_size 50m;

    ssl_certificate      C:/path/to/cert.pem;
    ssl_certificate_key  C:/path/to/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8123;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}

server {
    listen 80;
    server_name intake.amber9999.top;
    return 301 https://$host$request_uri;   # HTTP自动跳转HTTPS
}
```

证书装好、Nginx改成上面这样后，记得把 `.env` 里的 `COOKIE_SECURE` 改成 `true`，重启 `IntakeWebapp` 服务。

---

## 9. 防火墙

```powershell
New-NetFirewallRule -DisplayName "HTTP" -Direction Inbound -LocalPort 80 -Protocol TCP -Action Allow
New-NetFirewallRule -DisplayName "HTTPS" -Direction Inbound -LocalPort 443 -Protocol TCP -Action Allow
```

**8123端口不要对外开放**（只给Nginx本地转发用），SSH端口按需保留。如果服务器在云平台上，还要在云平台控制台的安全组里同步开放80/443。

---

## 10. DNS

去域名 `amber9999.top` 的DNS管理后台，加一条 `A` 记录：

```
主机记录: intake
记录类型: A
记录值:   <服务器公网IP>
```

---

## 11. 验证清单

- [ ] `http://<服务器IP>:8123/` 本地能访问（服务本身跑起来了）
- [ ] `Get-Service IntakeWebapp` 显示 Running
- [ ] `nginx -t` 配置检查通过，Nginx进程在跑
- [ ] DNS解析生效（`nslookup intake.amber9999.top` 能查到服务器IP）
- [ ] `https://intake.amber9999.top/` 外部能访问，证书有效（浏览器地址栏锁标志正常）
- [ ] `https://intake.amber9999.top/admin` 密码登录正常
- [ ] 上传一份真实证件测一遍完整提取流程，确认能调通DashScope
- [ ] 提交一次完整客户资料，确认Excel正常生成、admin后台能下载

---

## 日常运维命令速查

```powershell
# 重启应用
C:\tools\nssm.exe restart IntakeWebapp

# 看应用有没有在跑
Get-Service IntakeWebapp

# 改完代码后重新部署（比如又改了extract.py）
scp本地新文件覆盖过去 → nssm restart IntakeWebapp

# 看Nginx有没有在跑
Get-Process nginx

# 重新加载Nginx配置（改了server块之后）
C:\nginx\nginx.exe -s reload
```
