# 源码：https://github.com/a9086/aws-lightsail

# AWS Lightsail 管理平台

通过 Docker 一键部署的多用户 Lightsail 管理网站。

## 功能

- 多用户登录（默认管理员可创建其他用户）
- **每用户可绑定多组 AWS Access Key**（加密存储，可设默认、按凭证筛选实例）
- 自动扫描各区域已有 Lightsail 实例（可跨多组 Key 汇总）
- **服务抵扣券同步**：通过 AWS Billing API 一键刷新券余额、预计剩余、状态与到期日（需 `billing:GetCredits`）
- **EC2 实例管理**：跨账号所有已启用区域查看 EC2 实例（名称、状态、规格、公私网 IP、可用区、平台、启动时间），并支持一键终止（删除）实例（只读 + 删除，不提供创建/启停）
- 开通实例：地区 / 套餐 / 系统镜像（Ubuntu、Debian、Windows 等）/ 名称 / **自定义密码** / **默认开放全部防火墙端口** / 自动静态 IP / 选择凭证
- 开机、关机、重启
- **一键换 IP**（分配新静态 IP → 解绑旧 IP → 绑定新 IP → 释放旧 IP）
- **删除实例并释放关联静态 IP**（避免残留计费）
- 实例流量监控（NetworkIn + NetworkOut）
- 实例月流量限额 + **可选「超限自动关机」勾选**（默认关闭，仅告警）
- **按地区汇总流量**：同区 2 台各 1024 GB → 显示 2048 GB

> 流量基于 Lightsail 指标估算，与官方账单可能存在差异。月份按 **UTC 自然月** 统计。

## 快速开始

### 1. 准备环境变量

```bash
cd lightsail-manager
cp .env.example .env
```

编辑 `.env`，**务必修改**：

```env
SECRET_KEY=随机长字符串
ENCRYPTION_KEY=用下面命令生成
ADMIN_USERNAME=admin
ADMIN_PASSWORD=请改成强密码
```

生成 `ENCRYPTION_KEY`：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

> 更换 `ENCRYPTION_KEY` 后，已绑定的 AWS Key 将无法解密，需要用户重新绑定。

### 2. 启动

```bash
docker compose up -d --build
```

浏览器打开：http://localhost:8080

默认账号（若用户表为空时自动创建）：

- 用户名：`admin`（或 `.env` 中配置）
- 密码：`admin123`（或 `.env` 中配置）

### 3. 数据存放位置（可选）

默认使用 Docker 命名卷 `ls_data`（挂载到后端容器 `/data`）。需要持久化的只有一个文件：`/data/app.db`（SQLite），其中包含用户、加密后的 AWS 凭证、实例限额、流量记录、抵扣券和操作日志；前端是无状态静态文件。

- Linux：`/var/lib/docker/volumes/<项目名>_ls_data/_data/app.db`
- Windows（Docker Desktop）：位于 WSL2 虚拟磁盘内，路径形如 `\\wsl$\docker-desktop-data\data\docker\volumes\<项目名>_ls_data\_data`，不建议直接在虚拟机内改动。

想把数据放到本机指定目录，编辑 `.env`（路径用正斜杠）：

```env
# Windows
DATA_DIR=E:/LightsailData
# Linux 示例
# DATA_DIR=/opt/lightsail-data
```

然后重新启动即可：

```bash
docker compose up -d
```

Docker 会自动创建目录，容器内的 `/data` 会指向它。已有命名卷的数据可先迁移（停服务后执行）：

```bash
docker compose down
docker volume ls   # 确认卷名，通常为 aws-lightsail_ls_data
docker run --rm -v aws-lightsail_ls_data:/from -v E:/LightsailData:/to alpine sh -c "cp -av /from/. /to/"
docker compose up -d
```

注意：

- 迁移后不要再写旧卷，否则两份数据会分叉；
- `ENCRYPTION_KEY` 必须保持不变，否则已保存的 AWS Key 无法解密；
- 备份只需在停止容器后复制整个数据目录（或 `app.db`）。

### 4. 使用流程

1. 使用管理员登录
2. （可选）在「用户管理」创建普通用户
3. 在「AWS 凭证」添加一组或多组 Access Key，并可设默认
4. 在「服务抵扣券」页点击「同步 AWS」，从官方账单接口拉取券余额与预计剩余
5. 在「Lightsail 实例」查看已有机器（可按凭证筛选），或「开通实例」时选择使用哪组 Key
6. 在「EC2 实例」查看账号所有区域的 EC2 实例（可按凭证 / 地区筛选、关键字搜索），需要时可「删除」终止实例
7. 在实例「限额」中设置月流量上限，并**可选勾选「超限自动关机」**
8. 在「流量」页可手动同步当月用量，查看地区汇总与超限告警

## 架构

```
Browser → frontend(nginx:8080) → /api 反代 → backend(FastAPI/uvicorn)
                                         → SQLite (/data volume)
                                         → 用户各自的 AWS Lightsail / EC2 API
```

- 后端单 worker（适配 SQLite）
- 每小时自动采集流量（`COLLECT_INTERVAL_MINUTES`，可用「立即同步」手动触发）

## 本地开发（可选）

### 后端

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
pip install -r requirements.txt
set DATABASE_URL=sqlite:///./dev.db
set SECRET_KEY=dev
set ENCRYPTION_KEY=（Fernet key）
uvicorn app.main:app --reload --port 8000
```

### 前端

```bash
cd frontend
npm install
npm run dev
```

Vite 已将 `/api` 代理到 `http://127.0.0.1:8000`。

## API 概览

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/auth/login` | 登录 |
| GET | `/api/auth/me` | 当前用户 |
| GET/POST | `/api/credentials` | 列出 / 新增 AWS 凭证（可多组） |
| PUT/DELETE | `/api/credentials/{id}` | 更新 / 删除指定凭证 |
| POST | `/api/credentials/{id}/default` | 设为默认凭证 |
| GET | `/api/catalog/regions?credential_id=` | 区域（可指定凭证） |
| GET | `/api/instances?credential_id=` | 跨区实例列表（空=全部凭证） |
| POST | `/api/instances` | 创建（body 可带 credential_id） |
| POST | `/api/instances/{region}/{name}/start\|stop\|reboot\|change-ip?credential_id=` | 生命周期 |
| PATCH | `/api/instances/{region}/{name}/settings` | 限额 / **auto_stop_on_limit** / 备注 |
| DELETE | `/api/instances/{region}/{name}` | 删除+释放静态 IP |
| GET | `/api/ec2/instances?credential_id=` | 跨区 EC2 实例列表（空=全部凭证） |
| DELETE | `/api/ec2/instances/{region}/{instance_id}?credential_id=` | 终止（删除）EC2 实例 |
| GET | `/api/credentials/credits?credential_id=` | 抵扣券列表（含已用/预计剩余/预计月费用） |
| POST | `/api/credentials/credits` | 手动新增抵扣券 |
| PUT/DELETE | `/api/credentials/credits/{id}` | 更新 / 删除抵扣券 |
| POST | `/api/credentials/credits/sync?credential_id=` | 从 AWS 同步抵扣券（`billing:GetCredits`） |
| GET | `/api/traffic/summary` | 流量汇总 |
| POST | `/api/traffic/sync` | 手动同步流量（并执行已勾选的超限关机） |

## 安全建议

1. 修改默认管理员密码
2. 使用强随机 `SECRET_KEY` 与 `ENCRYPTION_KEY`
3. 生产环境建议置于反向代理 / HTTPS 之后
4. 为 AWS IAM 用户最小化 Lightsail 权限
5. 如需使用 EC2 管理页，IAM 用户至少需要：`ec2:DescribeRegions`、`ec2:DescribeInstances`、`ec2:DescribeInstanceAttribute`、`ec2:TerminateInstances`
6. 如需同步服务抵扣券，IAM 用户至少需要 `billing:GetCredits`（只读）；root 或 AdministratorAccess 默认具备
7. 不要将 `.env` 提交到公开仓库

## 目录结构

```
lightsail-manager/
├── docker-compose.yml
├── .env.example
├── backend/          # FastAPI + boto3
└── frontend/         # React + Vite + Ant Design
```

## 许可

仅供授权的账号管理与运维使用。请遵守 AWS 服务条款与当地法律法规。
