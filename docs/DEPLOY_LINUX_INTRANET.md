# Linux 纯内网 Python 部署指南

本服务为纯 Python 应用（基于 FastAPI + PyMuPDF），**不依赖 Docker、Node.js、Tesseract 或 LibreOffice**。只要内网 Linux 机器具备 **Python >= 3.10** 且能访问内网大模型 OpenAI 兼容接口即可运行。

---

## 一、生成精简发布包

在开发机执行打包脚本（默认仅包含运行必需文件：`app/`、`rules/`、`var/compiled_rules/`、`static/`、`deploy/`、`requirements.txt`、`.env.example`，自动排除 `var/tasks/`、`var/pdf_markdown/`、`.env` 等本地缓存与密钥）：

```bash
bash scripts/package_release.sh
```

若目标内网服务器**完全无外网且无私有 PyPI 镜像**，需把 Linux 离线依赖包（`.whl`）一并打入发布包（在联网的同类 Linux 机器或带 pip 的环境中下载）：

```bash
# 方式 A：在打包机跨平台下载 x86_64 Linux wheels（示例 Python 3.11）
bash scripts/package_release.sh --with-linux-wheels --python-version 3.11 --platform manylinux2014_x86_64

# 方式 B：在有网的同架构 Linux 跳板机拉取 wheels 后拷贝进发布包
python3 -m pip download -r requirements.txt -d wheels
```

---

## 二、内网服务器安装步骤

```bash
mkdir -p /opt
tar -xzf prospectus-checker-*.tar.gz -C /opt
cd /opt/prospectus-checker

# 创建虚拟环境并安装依赖
python3 -m venv .venv
source .venv/bin/activate

# 离线安装（带 wheels 目录时）：
pip install --no-index --find-links=wheels -r requirements.txt
# 或使用内网 PyPI 镜像安装：
# pip install -r requirements.txt -i http://<内网pypi地址>/simple --trusted-host <内网pypi地址>
```

> **重要**：请确认 `/opt/prospectus-checker/var/compiled_rules/` 随发布包一并解压到位，否则启动后需通过规则管理页重新解释编译规则。

---

## 三、配置 `.env` 与内网大模型

复制模板并填写真实配置：

```bash
cp .env.example .env
chmod 600 .env
```

核心必填项：

```env
PROSPECTUS_LLM_PROVIDER=langchain
LLM_BASE_URL=http://<内网模型网关地址>/v1
LLM_API_KEY=<内网模型API_KEY>
LLM_MODEL=<模型名称>
```

常用运维与磁盘保护可选项：

```env
PROSPECTUS_PDF_WORKERS=2
PROSPECTUS_MODEL_CONCURRENCY=3
# 启动时自动清理超过 30 天的历史任务（0 表示不自动清理）
PROSPECTUS_TASK_RETENTION_DAYS=30
# 启动时将 var/pdf_markdown 解析缓存控制在 2048 MB 以内（0 表示不限制）
PROSPECTUS_PDF_CACHE_MAX_MB=2048
```

如需手动执行磁盘清理：

```bash
# 先干跑预览
.venv/bin/python -m app.retention --task-days 30 --pdf-cache-max-mb 2048 --dry-run
# 确认后实际清理
.venv/bin/python -m app.retention --task-days 30 --pdf-cache-max-mb 2048
```

---

## 四、启动与守护（务必单 Worker）

因为上传批次缓存（`INTAKE_BATCHES`）和异步核对队列保存在进程内存中，**必须保持 `--workers 1`**。

### 1. 手动测试启动与健康检查

```bash
PORT=8833 bash deploy/start.sh
# 另开终端检查
curl http://127.0.0.1:8833/api/health
```

### 2. 配置 `systemd` 开机自启（推荐）

```bash
sudo cp deploy/prospectus-checker.service /etc/systemd/system/
# 如安装路径或端口不同，按需编辑 WorkingDirectory / ExecStart / PORT
sudo systemctl daemon-reload
sudo systemctl enable --now prospectus-checker
sudo systemctl status prospectus-checker
```

如使用 Nginx 前置代理与静态资源缓存，可参考 `deploy/nginx.conf.example`。

---

## 五、后续集成 `ann-reform-vue`

1. **跨域联调**：在 `.env` 配置允许的前端域名（逗号分隔）：
   ```env
   PROSPECTUS_CORS_ORIGINS=http://ann-reform.internal,http://localhost:8080
   ```
2. **统一网关子路径挂载**：若通过网关子路径（如 `/prospectus-checker/api/...`）访问，在 `.env` 设置 `PROSPECTUS_ROOT_PATH=/prospectus-checker`，并参考 `deploy/nginx.conf.example` 中的子路径转发示例。
