"""本地开发用启动脚本：从 ../.env 读取环境变量后启动uvicorn，
避免把密钥暴露在shell命令行/历史记录里。"""

import os
from pathlib import Path

env_path = Path(__file__).resolve().parent.parent / ".env"
for line in env_path.read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    os.environ[k.strip()] = v.strip()

import uvicorn

if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8123, reload=True)
