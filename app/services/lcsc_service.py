"""
LCSC 查询服务
优先通过立创 EDA 公开接口获取零件信息（免登录、毫秒级），
失败时降级到持久化 HTTP 浏览器服务（BOM 抓取）与本地缓存。
"""

import subprocess
import json
import os
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Dict, Any, List, Tuple

logger = logging.getLogger("partshelf.lcsc")

SCRAPER_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "lcsc-playwright-scraper.mjs",
)
SCRAPER_PORT = 3001
SCRAPER_BASE_URL = f"http://localhost:{SCRAPER_PORT}"
_scraper_process = None

# 立创 EDA 公开商品接口（返回型号/品牌/封装/阶梯价/库存/参数/数据手册，无需登录）
LCEDA_SEARCH_URL = "https://pro.lceda.cn/api/eda/product/search"
EASYEDA_COMPONENT_URLS = (
    "https://lceda.cn/api/products/{code}/components?version=6.4.19.5",
    "https://easyeda.com/api/products/{code}/components?version=6.4.19.5",
)
SZLCSC_ITEM_URL = "https://item.szlcsc.com/{item_id}.html"
_LCEDA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://pro.lceda.cn/",
}
# 本地缓存有效期（秒），过期后重新拉取价格/库存；可通过环境变量覆盖
CACHE_TTL_SECONDS = int(os.getenv("LCSC_CACHE_TTL", str(12 * 3600)))

# 本地缓存：LC 编号 → 查询结果
_cache: Dict[str, Dict[str, Any]] = {}
_cache_lock = threading.RLock()
_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "db", "lcsc_cache.json",
)


def _load_cache():
    """从文件加载缓存"""
    global _cache
    with _cache_lock:
        try:
            if os.path.exists(_CACHE_FILE):
                with open(_CACHE_FILE, "r", encoding="utf-8") as f:
                    _cache = json.load(f)
                logger.info("Loaded %d cached LCSC entries", len(_cache))
        except Exception as e:
            logger.warning("Failed to load LCSC cache: %s", e)
            _cache = {}


def _save_cache():
    """原子保存缓存到文件（先写临时文件再替换，避免并发读到半截 JSON）"""
    with _cache_lock:
        try:
            os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
            tmp_file = f"{_CACHE_FILE}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(_cache, f, ensure_ascii=False, indent=2)
            os.replace(tmp_file, _CACHE_FILE)
        except Exception as e:
            logger.warning("Failed to save LCSC cache: %s", e)


# 启动时加载缓存
_load_cache()


def _public_view(entry: Dict[str, Any]) -> Dict[str, Any]:
    """返回对外结果（去掉内部缓存元数据）"""
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def _cache_is_fresh(entry: Optional[Dict[str, Any]]) -> bool:
    """缓存条目是否仍在有效期内（旧版无时间戳条目视为过期，按需刷新）"""
    if not entry:
        return False
    ts = entry.get("_cached_at")
    if not isinstance(ts, (int, float)):
        return False
    return (time.time() - ts) < CACHE_TTL_SECONDS


def _cache_store(lc_code: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """写入缓存并落盘，返回对外结果"""
    entry = _public_view(data)
    entry["_cached_at"] = time.time()
    with _cache_lock:
        _cache[lc_code] = entry
        _save_cache()
    return _public_view(entry)


def _normalize_params(raw: Any) -> str:
    """将参数文本统一为「键：值; 键：值」格式（与前端/库存参数解析一致）"""
    if not raw:
        return ""
    if isinstance(raw, dict):
        pairs = [(str(k).strip(), str(v).strip()) for k, v in raw.items()]
    else:
        pairs = []
        for part in str(raw).replace("\n", ";").replace("；", ";").split(";"):
            part = part.strip()
            if not part:
                continue
            pos_en = part.find(":")
            pos_cn = part.find("：")
            positions = [p for p in (pos_en, pos_cn) if p > 0]
            if not positions:
                continue
            pos = min(positions)
            pairs.append((part[:pos].strip(), part[pos + 1:].strip()))
    cleaned = [(k, v) for k, v in pairs if k and v and v != "-"]
    return "; ".join(f"{k}：{v}" for k, v in cleaned)


def _fetch_json(url: str, timeout: float = 10.0) -> Optional[dict]:
    """带浏览器请求头的 JSON GET（默认 urllib UA 会被立创 CDN 拦截）"""
    req = urllib.request.Request(url, headers=_LCEDA_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.debug("LCEDA GET %s failed: %s", url, e)
        return None


def _abs_url(url: Optional[str], base: str = "https://pro.lceda.cn") -> str:
    if not url:
        return ""
    return urllib.parse.urljoin(base, url)


def _normalize_lceda_product(p: Dict[str, Any]) -> Dict[str, Any]:
    """把 pro.lceda.cn 商品条目转为 PartShelf 统一的查询结果结构"""
    device = p.get("device_info") or {}
    attrs = device.get("attributes") or {}
    code = p.get("code") or ""

    raw_price_list = p.get("priceList") or []
    price_list = [
        {
            "startNumber": tier.get("startNumber"),
            "endNumber": tier.get("endNumber"),
            "price": tier.get("price"),
        }
        for tier in raw_price_list
        if isinstance(tier, dict) and tier.get("price") is not None
    ]
    price = None
    if price_list:
        price = price_list[0].get("price")
    if price is None:
        price = p.get("maxPrice")

    try:
        stock = int(float(p.get("stockNumber") or 0))
    except (TypeError, ValueError):
        stock = 0

    moq_raw = p.get("splitRatio") or p.get("minPacketNumber") or 1
    try:
        moq = int(moq_raw)
    except (TypeError, ValueError):
        moq = 1

    pdf_url = _abs_url(p.get("pdfFileUrl"))
    datasheet_url = pdf_url or attrs.get("Datasheet") or ""

    images = [u for u in str(p.get("image") or "").split("<$>") if u.strip()]
    # 优先保留商品图（jpg/png），过滤证书类图片之外的杂项也在首位
    image = images[0] if images else ""

    raw_device_desc = device.get("description") or device.get("Description") or ""
    params = _normalize_params(raw_device_desc)
    description = p.get("desc") or (raw_device_desc if not params else "") or p.get("catalogName") or ""

    return {
        "lcCode": code,
        "productName": p.get("name") or "",
        "productModel": p.get("model") or attrs.get("Manufacturer Part") or "",
        "brand": p.get("brandName") or attrs.get("Manufacturer") or "",
        "pack": p.get("standard") or attrs.get("Supplier Footprint") or "",
        "price": str(price) if price is not None else "",
        "priceList": price_list,
        "stock": stock,
        "stockStatus": "now" if stock > 0 else "unknown",
        "moq": moq,
        "params": params,
        "description": description,
        "category": p.get("catalogName") or "",
        "image": image,
        "datasheetUrl": datasheet_url,
        "productUrl": (
            f"https://item.szlcsc.com/{p.get('id')}.html" if p.get("id") else ""
        ),
        "jlcpcbPartClass": p.get("JLCPCB Part Class") or attrs.get("JLCPCB Part Class") or "",
        "source": "lceda",
    }


def _fetch_from_lceda(lc_code: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    """从立创 EDA 公开商品检索接口获取信息（无需登录）"""
    url = f"{LCEDA_SEARCH_URL}?keyword={urllib.parse.quote(lc_code)}"
    data = _fetch_json(url, timeout=timeout)
    if not data:
        return None
    result = data.get("result") or {}
    products = result.get("productList") or []
    target = None
    for p in products:
        if isinstance(p, dict) and p.get("code") == lc_code:
            target = p
            break
    if target is None:
        return None
    info = _normalize_lceda_product(target)
    if not info.get("productModel") and not info.get("productName"):
        return None
    # 商品无键值参数时，用立创商品详情页补全参数/库存/价格
    if not info.get("params") and target.get("id"):
        info = _enrich_from_szlcsc_item(info, target.get("id"))
    return info


def _normalize_easyeda_component(lc_code: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """备用：EasyEDA components 接口（仅含基础属性与库存/价格）"""
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    data_str = result.get("dataStr")
    if isinstance(data_str, str):
        try:
            data_str = json.loads(data_str)
        except Exception:
            data_str = {}
    head = (data_str or {}).get("head") or {}
    c_para = head.get("c_para") or {}
    sz = result.get("szlcsc") or {}
    lc = result.get("lcsc") or {}
    price_src = sz if sz.get("price") is not None else lc

    try:
        stock = int(float(price_src.get("stock") or 0))
    except (TypeError, ValueError):
        stock = 0
    moq_raw = price_src.get("min") or price_src.get("step") or 1
    try:
        moq = int(moq_raw)
    except (TypeError, ValueError):
        moq = 1

    thumb = result.get("thumb") or ""
    if thumb.startswith("//"):
        thumb = "https:" + thumb
    tags = result.get("tags") or []

    return {
        "lcCode": lc_code,
        "productName": result.get("description") or result.get("title") or "",
        "productModel": c_para.get("Manufacturer Part") or result.get("title") or "",
        "brand": c_para.get("Manufacturer") or "",
        "pack": c_para.get("package") or "",
        "price": str(price_src.get("price")) if price_src.get("price") is not None else "",
        "priceList": [],
        "stock": stock,
        "stockStatus": "now" if stock > 0 else "unknown",
        "moq": moq,
        "params": "",
        "description": result.get("description") or "",
        "category": tags[0] if tags else "",
        "image": thumb,
        "datasheetUrl": "",
        "productUrl": lc.get("url") or sz.get("url") or "",
        "jlcpcbPartClass": c_para.get("JLCPCB Part Class") or "",
        "source": "easyeda",
        "_szlcsc_id": sz.get("id") or lc.get("id"),
    }


def _fetch_from_easyeda(lc_code: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    for url_tpl in EASYEDA_COMPONENT_URLS:
        url = url_tpl.format(code=urllib.parse.quote(lc_code))
        payload = _fetch_json(url, timeout=timeout)
        if not payload or not payload.get("success"):
            continue
        info = _normalize_easyeda_component(lc_code, payload)
        if info and (info.get("productModel") or info.get("productName")):
            return info
    return None


def _fetch_from_szlcsc_item(item_id: Any, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    """商品详情页兜底：解析 __NEXT_DATA__（参数表/库存/封装）与 JSON-LD（价格/分类）"""
    if not item_id:
        return None
    url = SZLCSC_ITEM_URL.format(item_id=item_id)
    req = urllib.request.Request(url, headers=_LCEDA_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        logger.debug("SZLCSC item GET %s failed: %s", url, e)
        return None

    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        web = ((json.loads(m.group(1)).get("props") or {}).get("pageProps") or {}).get("webData") or {}
    except Exception:
        return None
    pr = web.get("productRecord") or {}
    brand = (web.get("brandVO") or {}).get("brandName") or pr.get("ePlateName") or ""

    pairs = []
    for item in web.get("paramList") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("parameterName") or "").strip()
        val = str(item.get("parameterValue") or item.get("parameterDetailValue") or "").strip()
        if name and val and val != "-":
            pairs.append(f"{name}：{val}")
    params = "; ".join(pairs)

    price = ""
    pm = re.search(r'"priceCurrency"\s*:\s*"CNY"\s*,\s*"price"\s*:\s*([0-9.]+)', html)
    if pm:
        price = pm.group(1)
    category = ""
    cm = re.search(r'"category"\s*:\s*"([^"]+)"', html)
    if cm:
        category = cm.group(1)

    try:
        stock = int(pr.get("stockNumber") or 0)
    except (TypeError, ValueError):
        stock = 0
    try:
        moq = int(pr.get("theRatio") or pr.get("minBuyNumber") or 1)
    except (TypeError, ValueError):
        moq = 1
    images = [u for u in str(pr.get("luceneBreviaryImageUrls") or "").split("<$>") if u.strip()]

    return {
        "lcCode": pr.get("sku") or "",
        "productName": pr.get("productName") or "",
        "productModel": pr.get("productModel") or "",
        "brand": brand,
        "pack": pr.get("encapsulationModel") or "",
        "price": price,
        "priceList": [],
        "stock": stock,
        "stockStatus": "now" if stock > 0 else "unknown",
        "moq": moq,
        "params": params,
        "description": category or pr.get("productName") or "",
        "category": category,
        "image": images[0] if images else "",
        "datasheetUrl": "",
        "productUrl": url,
        "jlcpcbPartClass": "",
        "source": "szlcsc",
    }


def _enrich_from_szlcsc_item(info: Dict[str, Any], item_id: Any) -> Dict[str, Any]:
    item = _fetch_from_szlcsc_item(item_id)
    if not item:
        return info
    merged = dict(info)
    for key in ("productModel", "brand", "pack", "params", "category", "image"):
        if item.get(key):
            merged[key] = item[key]
    if (item.get("category") or not merged.get("description")) and item.get("description"):
        merged["description"] = item["description"]
    if not merged.get("price") and item.get("price"):
        merged["price"] = item["price"]
    if not merged.get("stock") and item.get("stock"):
        merged["stock"] = item["stock"]
    merged["stockStatus"] = "now" if (merged.get("stock") or 0) > 0 else "unknown"
    merged["moq"] = item.get("moq") or merged.get("moq")
    merged["productUrl"] = item.get("productUrl") or merged.get("productUrl") or ""
    merged["source"] = "szlcsc"
    return merged


def _fetch_public_product(lc_code: str, timeout: float = 10.0) -> Optional[Dict[str, Any]]:
    """公开接口通道：pro.lceda.cn 优先，EasyEDA components + 立创商品页兜底"""
    info = _fetch_from_lceda(lc_code, timeout=timeout)
    if info:
        return info
    info = _fetch_from_easyeda(lc_code, timeout=timeout)
    if info:
        item_id = info.pop("_szlcsc_id", None)
        if item_id:
            info = _enrich_from_szlcsc_item(info, item_id)
        return info
    return None


def _http_get(path: str, params: dict = None, timeout: float = 30.0) -> Optional[dict]:
    """向 scraper HTTP 服务发 GET 请求"""
    try:
        import httpx
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(f"{SCRAPER_BASE_URL}{path}", params=params)
            if resp.status_code == 200:
                return resp.json()
            logger.warning("LCSC HTTP %s returned %d", path, resp.status_code)
    except Exception as e:
        logger.debug("LCSC HTTP %s failed: %s", path, e)
    return None


def _http_post(path: str, payload: dict = None, timeout: float = 30.0) -> Optional[dict]:
    """向 scraper HTTP 服务发 POST 请求（JSON body）"""
    try:
        import httpx
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.post(f"{SCRAPER_BASE_URL}{path}", json=payload or {})
            if resp.status_code == 200:
                return resp.json()
            logger.warning("LCSC HTTP POST %s returned %d: %s", path, resp.status_code, resp.text[:300])
    except Exception as e:
        logger.debug("LCSC HTTP POST %s failed: %s", path, e)
    return None


def start_scraper_server() -> bool:
    """启动 LCSC scraper HTTP 服务（如果未运行）"""
    global _scraper_process

    health = _http_get("/health", timeout=3.0)
    if health:
        logger.info("LCSC scraper server already running")
        return True

    # 检查 node 是否可用
    try:
        subprocess.run(["node", "--version"], capture_output=True, timeout=5)
    except FileNotFoundError:
        logger.warning("Node.js not found, LCSC query feature disabled. Install Node.js to enable.")
        return False
    except Exception as e:
        logger.warning("Node.js check failed: %s, LCSC query feature disabled", e)
        return False

    try:
        logger.info("Starting LCSC scraper server on port %d...", SCRAPER_PORT)
        # 不捕获输出，让 Node.js 日志直接出现在 Docker 日志中
        _scraper_process = subprocess.Popen(
            ["node", SCRAPER_SCRIPT, "serve", str(SCRAPER_PORT)],
            cwd=os.path.dirname(SCRAPER_SCRIPT),
        )

        for i in range(30):
            time.sleep(1)
            health = _http_get("/health", timeout=3.0)
            if health:
                logger.info("LCSC scraper server started (PID: %d), health: %s", _scraper_process.pid, health)
                return True
            # 每5秒记录一次等待状态
            if i % 5 == 4:
                logger.info("Waiting for LCSC scraper server... (%ds)", i + 1)

        logger.warning("LCSC scraper server failed to start within 30s")
        return False
    except Exception as e:
        logger.warning("Failed to start LCSC scraper server: %s", e)
        return False


def stop_scraper_server():
    """停止 LCSC scraper HTTP 服务"""
    global _scraper_process
    if _scraper_process:
        try:
            _http_get("/shutdown", timeout=5.0)
        except Exception:
            pass
        try:
            _scraper_process.terminate()
        except Exception:
            pass
        _scraper_process = None
        logger.info("LCSC scraper server stopped")


def query_lcsc_part(lc_code: str, bom_uuid: str = None, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    """
    查询 LCSC 零件信息

    查询顺序：
      1. 本地缓存（TTL 内直接返回）
      2. 立创 EDA 公开接口（免登录，含型号/品牌/封装/阶梯价/库存/参数/数据手册）
      3. scraper HTTP 服务（BOM 抓取，需登录，作为兜底）
      4. 过期缓存兜底 / subprocess 降级

    Args:
        lc_code: LC 编号，如 "C192666"
        bom_uuid: BOM 清单 UUID（仅 scraper 兜底路径使用）
        force_refresh: 忽略缓存强制刷新

    Returns:
        零件信息字典或 None
    """
    cached = _cache.get(lc_code)

    # 1. 检查本地缓存
    if cached and not force_refresh and _cache_is_fresh(cached):
        logger.debug("LCSC cache hit: %s", lc_code)
        return _public_view(cached)

    # 2. 公开接口快速通道（免登录）
    info = _fetch_public_product(lc_code)
    if info:
        logger.debug("LCSC public API hit: %s (%s)", lc_code, info.get("source"))
        return _cache_store(lc_code, info)

    # 3. 通过 scraper HTTP 服务查询（BOM 抓取兜底）
    params = {"lcCode": lc_code}
    if bom_uuid:
        params["bomUuid"] = bom_uuid

    data = _http_get("/query", params=params)
    if data is not None:
        if "error" in data:
            logger.error("LCSC query error: %s (lc_code=%s)", data["error"], lc_code)
            # 检查是否是登录问题，尝试获取更多诊断信息
            if "login" in data["error"].lower() or "session" in data["error"].lower():
                try:
                    health = _http_get("/health", timeout=3.0)
                    logger.error("LCSC health: %s", health)
                except:
                    pass
        else:
            return _cache_store(lc_code, data)

    # 4. 过期缓存兜底（外部接口异常时仍返回可用数据）
    if cached:
        logger.warning("LCSC refresh failed, returning stale cache: %s", lc_code)
        return _public_view(cached)

    # 5. 降级到 subprocess 模式
    logger.warning("HTTP query failed, falling back to subprocess")
    result = _query_lcsc_part_subprocess(lc_code, bom_uuid)
    if result:
        return _cache_store(lc_code, result)
    return None


def _query_lcsc_part_subprocess(lc_code: str, bom_uuid: str = None) -> Optional[Dict[str, Any]]:
    """subprocess 降级查询"""
    try:
        cmd = ["node", SCRAPER_SCRIPT, "query", lc_code]
        if bom_uuid:
            cmd.append(bom_uuid)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=os.path.dirname(SCRAPER_SCRIPT),
            encoding="utf-8",
            errors="replace",
        )

        if result.returncode != 0:
            logger.error("LCSC subprocess query failed: %s", result.stderr)
            return None

        output = result.stdout
        json_start = output.find("{")
        if json_start == -1:
            return None

        data = json.loads(output[json_start:])
        if "error" in data:
            return None
        return data
    except FileNotFoundError:
        logger.warning("Node.js not installed, LCSC query unavailable")
        return None
    except Exception as e:
        logger.error("LCSC subprocess query exception: %s", e)
        return None


def query_lcsc_list(bom_uuid: str = None) -> List[Dict[str, Any]]:
    """查询 BOM 清单所有物料"""
    params = {}
    if bom_uuid:
        params["bomUuid"] = bom_uuid

    data = _http_get("/list", params=params)
    if data is not None:
        return data.get("items", [])

    return []


def check_cookies() -> Dict[str, Any]:
    """检查 cookie 状态"""
    data = _http_get("/cookies", timeout=5.0)
    if data is not None:
        return {
            "status": "ok",
            "exists": data.get("exists", False),
            "count": data.get("count", 0),
            "sessionReady": data.get("sessionReady", False),
        }
    return {"status": "error", "exists": False, "count": 0, "sessionReady": False, "message": "Scraper server not running"}


def clear_lcsc_cache() -> Dict[str, Any]:
    """清空 LCSC 查询缓存"""
    global _cache
    count = len(_cache)
    _cache = {}
    _save_cache()
    return {"message": f"Cleared {count} cached entries", "cleared": count}


# 预加载状态
_preload_status = {
    "running": False,
    "total": 0,
    "done": 0,
    "cached": 0,
    "queried": 0,
    "failed": 0,
    "current": "",
}


def get_preload_status() -> Dict[str, Any]:
    """获取预加载状态"""
    return dict(_preload_status)


def preload_inventory_lc_codes():
    """预加载所有库存 LC 编号到缓存（后台线程运行，批量查询优化）"""
    global _preload_status

    if _preload_status["running"]:
        return

    _preload_status["running"] = True
    _preload_status["done"] = 0
    _preload_status["cached"] = 0
    _preload_status["queried"] = 0
    _preload_status["failed"] = 0

    try:
        from db.database import SessionLocal
        from sqlalchemy import text

        db = SessionLocal()
        try:
            rows = db.execute(text(
                "SELECT DISTINCT lc_number FROM parts "
                "WHERE lc_number IS NOT NULL AND lc_number != '' AND lc_number LIKE 'C%'"
            )).fetchall()
            lc_codes = [r[0] for r in rows]
        finally:
            db.close()

        # 过滤出未缓存或缓存已过期的编号
        uncached = [c for c in lc_codes if not _cache_is_fresh(_cache.get(c))]
        _preload_status["total"] = len(lc_codes)
        _preload_status["cached"] = len(lc_codes) - len(uncached)
        _preload_status["done"] = _preload_status["cached"]

        if not uncached:
            logger.info("All %d LC codes already cached", len(lc_codes))
            return

        logger.info("Preloading %d LC codes (%d cached, %d to query)...",
                     len(lc_codes), _preload_status["cached"], len(uncached))

        # 快速通道：公开 EDA 接口并发查询，无需浏览器/登录
        logger.info("Preload fast path: querying %d codes via public EDA API...", len(uncached))
        public_ok = 0
        remaining = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(_fetch_public_product, code, 8.0): code for code in uncached}
            for idx, fut in enumerate(as_completed(futures), 1):
                code = futures[fut]
                try:
                    info = fut.result()
                except Exception as e:
                    logger.debug("Public API preload failed for %s: %s", code, e)
                    info = None
                if info:
                    with _cache_lock:
                        _cache[code] = {**_public_view(info), "_cached_at": time.time()}
                    _preload_status["queried"] += 1
                    public_ok += 1
                else:
                    remaining.append(code)
                _preload_status["current"] = code
                _preload_status["done"] = _preload_status["cached"] + idx
                if idx % 20 == 0:
                    _save_cache()
        _save_cache()
        logger.info("Public API preload: %d ok, %d left for scraper fallback", public_ok, len(remaining))

        uncached = remaining
        if not uncached:
            logger.info("Preload complete via public API: %d total, %d cached, %d queried, %d failed",
                         _preload_status["total"], _preload_status["cached"],
                         _preload_status["queried"], _preload_status["failed"])
            return

        # 批量查询（每批 50 个，最优平衡点）
        BATCH_SIZE = 50
        all_failed = []
        import httpx

        for i in range(0, len(uncached), BATCH_SIZE):
            batch = uncached[i:i + BATCH_SIZE]
            _preload_status["current"] = batch[0] + '~' + batch[-1]

            try:
                with httpx.Client(timeout=120.0) as client:
                    resp = client.post(
                        f"{SCRAPER_BASE_URL}/batch_query",
                        json={"lcCodes": batch},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        batch_results = data.get("results", {})
                        batch_errors = data.get("errors", [])

                        for code, result in batch_results.items():
                            if result and "error" not in result:
                                with _cache_lock:
                                    _cache[code] = {**_public_view(result), "_cached_at": time.time()}
                                _preload_status["queried"] += 1
                            else:
                                all_failed.append(code)
                                _preload_status["failed"] += 1

                        all_failed.extend(batch_errors)
                        _preload_status["failed"] += len(batch_errors)
                        _save_cache()

                        logger.info("Batch %d/%d: %d found, %d errors",
                                     i // BATCH_SIZE + 1,
                                     (len(uncached) + BATCH_SIZE - 1) // BATCH_SIZE,
                                     len(batch_results), len(batch_errors))
                    else:
                        logger.warning("Batch query HTTP error: %d", resp.status_code)
                        all_failed.extend(batch)
                        _preload_status["failed"] += len(batch)
            except Exception as e:
                logger.warning("Batch query failed: %s", e)
                all_failed.extend(batch)
                _preload_status["failed"] += len(batch)

            _preload_status["done"] = _preload_status["cached"] + min(i + BATCH_SIZE, len(uncached))

        # 重试失败的编号（仅一次）
        if all_failed:
            logger.info("Retrying %d failed codes...", len(all_failed))
            _preload_status["current"] = "重试 %d 个" % len(all_failed)
            retry_batch = [c for c in all_failed if c not in _cache]
            if retry_batch:
                try:
                    with httpx.Client(timeout=120.0) as client:
                        resp = client.post(
                            f"{SCRAPER_BASE_URL}/batch_query",
                            json={"lcCodes": retry_batch},
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            retry_results = data.get("results", {})
                            for code, result in retry_results.items():
                                if result and "error" not in result:
                                    with _cache_lock:
                                        _cache[code] = {**_public_view(result), "_cached_at": time.time()}
                                    _preload_status["queried"] += 1
                                    _preload_status["failed"] -= 1
                            _save_cache()
                            logger.info("Retry: %d recovered", len(retry_results))
                except Exception as e:
                    logger.warning("Retry failed: %s", e)

        logger.info("Preload complete: %d total, %d cached, %d queried, %d failed",
                     _preload_status["total"], _preload_status["cached"],
                     _preload_status["queried"], _preload_status["failed"])
    except Exception as e:
        logger.error("Preload failed: %s", e)
    finally:
        _preload_status["running"] = False
        _preload_status["current"] = ""
