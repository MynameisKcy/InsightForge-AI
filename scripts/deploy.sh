#!/bin/bash
# InsightForge AI — 一键部署（Docker）
# 用法：chmod +x scripts/deploy.sh && ./scripts/deploy.sh
set -e

echo "🚀 部署 InsightForge AI..."

# ── 前置检查 ──
if ! command -v docker >/dev/null 2>&1; then
    echo "❌ 未安装 Docker，请先安装：curl -fsSL https://get.docker.com | bash"
    exit 1
fi

if [ ! -f .env ]; then
    echo "❌ 缺少 .env 文件：cp .env.example .env 并填入 DASHSCOPE_API_KEY"
    exit 1
fi

echo "首次注册在受信环境临时设置 INSIGHTFORGE_ALLOW_REGISTRATION=true，建号后关闭注册。"
echo "通过 /api/me 查看 user_id，填入 INSIGHTFORGE_MODEL_USER_IDS 后重启，以授权模型调用。"
if ! grep -Eq "^INSIGHTFORGE_SETTINGS_KEY=.+" .env && [ -z "${INSIGHTFORGE_SETTINGS_KEY:-}" ]; then
    echo "⚠️  未检测到 INSIGHTFORGE_SETTINGS_KEY：容器将自动生成该密钥。"
    echo "   为避免重建容器后无法解密已有用户配置，建议将密钥写入 .env 并妥善保管。"
fi

# ── 构建并启动应用──
if docker compose version >/dev/null 2>&1; then
    DC="docker compose"
else
    DC="docker-compose"
fi
$DC up -d --build

# ── 等待服务就绪（最多 60s，每 3s 探活）──
echo "⏳ 等待服务启动..."
elapsed=0
until curl -sf http://localhost:8502/api/health >/dev/null 2>&1; do
    sleep 3
    elapsed=$((elapsed + 3))
    if [ "$elapsed" -ge 60 ]; then
        echo "❌ 服务 60s 内未就绪，请查看日志：$DC logs insightforge"
        exit 1
    fi
done

echo "✅ 部署成功！"
echo ""
echo "📍 Demo:      http://localhost:8502"
