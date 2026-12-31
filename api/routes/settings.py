"""账号设置路由（需求①：配置管理 + 热重载）：/api/settings 系列。

user_settings_db 经属主模块 ``database.user_settings_db`` 动态解析（而非
from-import 固定绑定）：tests 以 importlib.reload + 重绑模块属性的方式换库，
动态属主查找与其对齐（见 test_settings_api._fresh_settings）。
"""
from fastapi import APIRouter, Depends, Request

import database.user_settings_db as usd
from api import deps
from api.auth import require_auth
from api.errors import error_response
from model.factory import ModelConfigurationError, reload_model_config, validate_user_model_endpoint
from utils.logger_handler import logger

router = APIRouter()


@router.get("/api/settings/status")
async def get_settings_status(request: Request, user=Depends(require_auth)):
    """返回当前用户是否已配置。前端登录后据此决定是否弹提示。"""
    user_id = user["user_id"]
    return {"configured": usd.user_settings_db.has(user_id), "authed": True}


@router.get("/api/settings")
async def get_settings(request: Request, user=Depends(require_auth)):
    """返回当前用户配置（API Key 掩码）。未登录 401，未配置返回 null。"""
    user_id = user["user_id"]
    data = usd.user_settings_db.get_masked(user_id)
    if data is None:
        return {"configured": False, "settings": None}
    if data.get("local_db_conn"):
        data["local_db_conn"] = "****"
    return {"configured": True, "settings": data}


@router.post("/api/settings")
async def save_settings(request: Request, user=Depends(require_auth)):
    """保存用户配置并触发热重载。前端回传掩码值时不覆盖已存明文 key。"""
    user_id = user["user_id"]
    try:
        body = await request.json()
    except Exception:
        return error_response("请求体不是有效 JSON", 400)
    if not isinstance(body, dict):
        return error_response("请求体必须是 JSON 对象", 400)
    allowed = {"llm_api_key", "llm_model_name", "embedding_model_name", "llm_base_url",
               "llm_enable_thinking",
               "vector_db_host", "vector_db_port", "vector_db_collection",
               "vector_db_tenant", "local_db_conn"}
    cleaned = {k: v for k, v in body.items() if k in allowed}
    # 思考模式开关：宽松布尔归一为真布尔存储（前端可能回传字符串）
    if "llm_enable_thinking" in cleaned:
        v = cleaned["llm_enable_thinking"]
        cleaned["llm_enable_thinking"] = v if isinstance(v, bool) else \
            str(v).strip().lower() in ("true", "1", "yes", "on")
    try:
        existing = usd.user_settings_db.get(user_id) or {}
        # upsert 替换整行，合并已存配置以维持地址和凭据的绑定。
        if "llm_base_url" in cleaned and not isinstance(cleaned["llm_base_url"], str):
            return error_response("模型服务地址格式无效", 400)
        new_key = cleaned.get("llm_api_key")
        if isinstance(new_key, str) and "****" in new_key:
            cleaned.pop("llm_api_key")
            new_key = None
        if new_key is not None and not isinstance(new_key, str):
            return error_response("API Key 格式无效", 400)

        if cleaned.get("local_db_conn") == "****":
            cleaned.pop("local_db_conn")
        settings = {**existing, **cleaned}
        if "llm_base_url" in cleaned or "llm_api_key" in cleaned:
            old_endpoint = (existing.get("llm_base_url") or "").strip().rstrip("/")
            endpoint = validate_user_model_endpoint(settings.get("llm_base_url") or "")
            if endpoint != old_endpoint and existing.get("llm_api_key") and "llm_api_key" not in cleaned:
                return error_response("更换模型服务地址时，请重新填写 API Key", 400)
            if endpoint and not (settings.get("llm_api_key") or "").strip():
                return error_response("用户自定义模型地址需要自己的 API Key", 400)
            settings["llm_base_url"] = endpoint
        usd.user_settings_db.upsert(user_id, settings)
        reload_model_config(user_id)
        deps._invalidate_user_agents(user_id)
        return {"ok": True}
    except ModelConfigurationError as exc:
        return error_response(str(exc), 400)
    except Exception as exc:
        logger.error("保存配置失败 (%s)", type(exc).__name__)
        return error_response("保存配置失败", 500)
