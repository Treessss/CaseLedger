"""Merge today's currently printable 4PX labels into one original-size PDF."""

from datetime import date, datetime, time, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from io import BytesIO
import re
import hashlib
import zipfile
from time import sleep, monotonic
import threading
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError

from app import db
from app.models import AfterSale, Order, ProductNaming, ProductTranslation, ShippingParcel, Shop
from app.models.shop import ShopCredentialError
from app.services.fourpx_client import FourPxClient, FourPxError
from app.services.fourpx_label_service import _trusted_pdf_url, fetch_label_data, get_parcel_label
from app.services.shipping_service import _check_label_unique, _commit_labels
from app.services.shipping_queue_service import _shop_id, ready_rows
from app.utils.errors import ApiError, ValidationError
from app.utils.order_lines import is_tip_line

MAX_LABEL_BYTES = 8 * 1024 * 1024
MAX_BATCH_BYTES = 100 * 1024 * 1024
MAX_BATCH_PAGES = 1000
SPLIT_VARIANT_ORDER_THRESHOLD = 15  # >15 single-unit orders: separate variant PDF
_PLAN_CACHE = {}
_PLAN_CACHE_TTL = 300
_PLAN_CACHE_LOCK = threading.Lock()


def _order_number_sort_key(value):
    """Print numeric order numbers ascending, with CF replacements after their original."""
    number = str(value or "").strip().removeprefix("#")
    match = re.fullmatch(r"(CF)?([0-9]+)", number, flags=re.IGNORECASE)
    if match:
        return (0, int(match.group(2)), bool(match.group(1)), number.casefold())
    return (1, number.casefold(), False, number.casefold())


def _download_pdf(url, *, http_get=requests.get):
    """Fetch only the already allowlisted 4PX URL, with no redirect escape."""
    url = _trusted_pdf_url(url)
    for attempt in range(2):
        try:
            response = http_get(url, timeout=25, stream=True, allow_redirects=False)
            with response:
                if response.status_code != 200:
                    if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                        sleep(0.5)
                        continue
                    raise ValidationError(f"4PX PDF 下载失败（HTTP {response.status_code}）")
                chunks = []
                total = 0
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    total += len(chunk)
                    if total > MAX_LABEL_BYTES:
                        raise ValidationError("4PX 单张面单超过大小限制")
                    chunks.append(chunk)
                break
        except requests.RequestException as exc:
            if attempt == 0:
                sleep(0.5)
                continue
            raise ValidationError("4PX PDF 下载失败，请稍后重试") from exc
    content = b"".join(chunks)
    if not content.startswith(b"%PDF-"):
        raise ValidationError("4PX 返回的文件不是 PDF")
    return content


def _single_pdf(job, credentials, environment, download_pdf):
    key, secret = credentials
    label = job.get("prefetched_label") or fetch_label_data(key, secret, environment, job["tracking"])
    placeholder = (job.get("source") == "4px" and job["barcode"] == job["tracking"])
    if job["barcode"] and job["barcode"] != label["label_barcode"] and not placeholder:
        raise ValidationError("4PX 面单条码与此前记录不一致")
    return download_pdf(label["pdf_url"]), label["label_barcode"]


def _product_code(job, credentials, environment):
    key, secret = credentials
    data = FourPxClient(key, secret, environment=environment).get_order(job["tracking"])
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None
    info = data[0].get("consignment_info") or {}
    if str(info.get("4px_tracking_no") or "").strip() != job["tracking"]:
        return None
    return str(info.get("logistics_product_code") or "").strip() or None


def _product_codes_by_day(jobs, credentials, environment):
    """Resolve product codes by binding day; query the prior day only for misses."""
    dates = set()
    for job in jobs:
        created = job.get("created_at")
        if created:
            utc_created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
            day = utc_created.astimezone(ZoneInfo("Asia/Shanghai")).date()
            dates.add(day)
    if not dates or len(dates) > 7:
        return {}
    wanted = {job["tracking"] for job in jobs}
    key, secret = credentials
    client = FourPxClient(key, secret, environment=environment)
    result = {}
    for candidate_days in (dates, {day - timedelta(days=1) for day in dates}):
        for day in sorted(candidate_days):
            if len(result) == len(wanted):
                return result
            start = datetime.combine(day, time.min, ZoneInfo("Asia/Shanghai"))
            end = start + timedelta(days=1)
            try:
                rows = client.get_predeclared_created_between(int(start.timestamp() * 1000),
                                                              int(end.timestamp() * 1000))
            except FourPxError:
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                info = row.get("consignment_info") if isinstance(row, dict) else None
                if isinstance(info, dict):
                    tracking = str(info.get("4px_tracking_no") or "").strip()
                    code = str(info.get("logistics_product_code") or "").strip()
                    if tracking in wanted and code:
                        result[tracking] = code
    return result


def _batch_pdf(jobs, product_code, credentials, environment, download_pdf, validate_barcode=True):
    key, secret = credentials
    url = FourPxClient(key, secret, environment=environment).get_labels_pdf(
        [job["tracking"] for job in jobs], product_code
    )
    if isinstance(url, dict):
        url = url.get("logistics_label")
    content = download_pdf(_trusted_pdf_url(url))
    reader = PdfReader(BytesIO(content), strict=False)
    if reader.is_encrypted or len(reader.pages) != len(jobs):
        raise ValidationError("4PX 批量面单页数与包裹数不符")
    for job, page in zip(jobs, reader.pages):
        printed = page.extract_text() or ""
        # Some 4PX products print only the physical barcode, not the tracking number.
        # The barcode is unique per shop and is the value warehouse staff scan.
        if validate_barcode and job["barcode"] not in printed:
            raise ValidationError("4PX 批量面单顺序或条码不匹配")
    return content


def _fetch_optimized(jobs, credentials, environment, download_pdf):
    """Fetch missing barcodes concurrently, then use 4PX's 30-label PDF API."""
    completed = []
    fourpx_jobs = [job for job in jobs if job.get("source") == "4px"]
    bulk_codes = _product_codes_by_day(fourpx_jobs, credentials, environment) if fourpx_jobs else {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        key, secret = credentials
        label_futures = {job["index"]: pool.submit(fetch_label_data, key, secret, environment,
                                                     job["tracking"])
                         for job in fourpx_jobs if not job["barcode"] and job["tracking"] in bulk_codes}
        for job in fourpx_jobs:
            future = label_futures.get(job["index"])
            if future:
                try:
                    job["prefetched_label"] = future.result()
                    job["barcode"] = job["prefetched_label"]["label_barcode"]
                except (ApiError, FourPxError, ValueError, TypeError, KeyError):
                    # A failed optimization still gets the original single-label path.
                    pass
        saved_jobs = [job for job in fourpx_jobs if job["barcode"]]
        code_futures = {job["index"]: pool.submit(_product_code, job, credentials, environment)
                        for job in saved_jobs if job["tracking"] not in bulk_codes}
        by_code = {}
        single_jobs = [job for job in jobs if not job["barcode"] or job.get("source") != "4px"]
        for job in jobs:
            if not job["barcode"] or job.get("source") != "4px":
                continue
            code = bulk_codes.get(job["tracking"])
            if not code:
                try:
                    code = code_futures[job["index"]].result()
                except (FourPxError, ValueError, TypeError):
                    code = None
            if code:
                by_code.setdefault(code, []).append(job)
            else:
                single_jobs.append(job)
        chunks = []
        for code, group in by_code.items():
            for start in range(0, len(group), 30):
                chunk = group[start:start + 30]
                if len(chunk) > 1:
                    chunks.append((code, chunk))
                else:
                    single_jobs.extend(chunk)
        single_futures = {job["index"]: pool.submit(_single_pdf, job, credentials, environment, download_pdf)
                          for job in single_jobs}
        batch_futures = [(code, chunk, pool.submit(_batch_pdf, chunk, code, credentials, environment, download_pdf))
                         for code, chunk in chunks]
        for job in single_jobs:
            try:
                content, barcode = single_futures[job["index"]].result()
            except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
                raise ValidationError(f"订单 {job['order_number']} 的面单处理失败：{exc}") from exc
            completed.append((job["index"], [job], content, [barcode]))
        for code, chunk, future in batch_futures:
            try:
                content = future.result()
            except (ApiError, FourPxError, PdfReadError, ValueError, TypeError):
                # Some 4PX products do not support the bulk endpoint; retain complete output.
                fallback_futures = {job['index']: pool.submit(
                    _single_pdf, job, credentials, environment, download_pdf,
                ) for job in chunk}
                for job in chunk:
                    try:
                        single, barcode = fallback_futures[job['index']].result()
                    except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
                        raise ValidationError(f"订单 {job['order_number']} 的面单处理失败：{exc}") from exc
                    completed.append((job["index"], [job], single, [barcode]))
            else:
                completed.append((chunk[0]["index"], chunk, content, [job["barcode"] for job in chunk]))
    return sorted(completed, key=lambda item: item[0])


def _get_cached_plan(shop_id, raw_day, start_time="07:00"):
    key = (int(shop_id), str(raw_day), str(start_time))
    with _PLAN_CACHE_LOCK:
        entry = _PLAN_CACHE.get(key)
        if entry and monotonic() - entry[0] <= _PLAN_CACHE_TTL:
            return entry[1]
    plan = _predeclared_category_plan(shop_id, raw_day, start_time)
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE[key] = (monotonic(), plan)
    return plan


def _has_duplicate_variant(items):
    """True when one order contains quantity >= 2 of the same product variant."""
    counts = defaultdict(int)
    for item in items:
        quantity = max(int(item.quantity or 0), 0)
        if quantity <= 0 or is_tip_line(item):
            continue
        variant_id = getattr(item, "shopify_variant_id", None)
        if variant_id:
            key = ("variant", str(variant_id))
        else:
            key = ("title_variant", str(item.title or "").casefold(),
                   str(item.variant_title or "").casefold())
        counts[key] += quantity
    return any(quantity >= 2 for quantity in counts.values())


def _category_line_sort_key(job):
    """Single-item orders first, then color, then phone generation/model."""
    return (0 if job.get("single_item") else 1, job.get("color_sort", ""),
            *job.get("model_sort", (2, 0, 0, "")))


def _phone_model_sort(variant_title, title):
    from app.services.purchase_service import MODEL_TIER, PHONE_MODEL_RE

    raw = " / ".join(part for part in (variant_title, title) if part)
    match = PHONE_MODEL_RE.search(raw)
    if not match:
        return (2, 0, 0, (variant_title or title or "").casefold())
    generation = int(match.group(1) or match.group(3) or 0)
    tier = re.sub(r"\s+", " ", (match.group(2) or match.group(4) or "").lower()).strip()
    # Group model family first: all Pro Max together, then all Pro, then other
    # models; within each family sort generations newest first. Color remains a
    # separate higher-priority key in _category_line_sort_key.
    group = 0 if tier == "pro max" else 1 if tier == "pro" else 2
    return (group, -generation, -MODEL_TIER.get(tier, 1), (variant_title or title or "").casefold())


def _predeclared_category_plan(shop_id, raw_day, raw_start_time="07:00"):
    """Assign every 4PX predeclared tracking number to exactly one product category.

    For a multi-product order, the category is the product with the highest
    total quantity. Ties use a deterministic title/id order so repeated previews
    and downloads cannot put the same label in different categories.
    """
    try:
        day = date.fromisoformat(str(raw_day or ""))
    except ValueError as exc:
        raise ValidationError("请选择有效的北京时间日期") from exc
    now_bj = datetime.now(ZoneInfo("Asia/Shanghai"))
    if day > now_bj.date():
        raise ValidationError("不能查询未来日期")
    try:
        hour, minute = [int(part) for part in str(raw_start_time or "07:00").strip().split(":")[:2]]
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
        start_clock = time(hour, minute)
    except (TypeError, ValueError):
        raise ValidationError("开始时间格式应为 HH:MM") from None
    shop = db.session.get(Shop, shop_id)
    if shop is None:
        raise ValidationError("店铺不存在")
    try:
        credentials = shop.get_fourpx_credentials()
    except ShopCredentialError as exc:
        raise ValidationError(str(exc)) from exc
    start = datetime.combine(day, start_clock, ZoneInfo("Asia/Shanghai")).astimezone(ZoneInfo("UTC"))
    end = datetime.combine(day, time(23, 59, 59), ZoneInfo("Asia/Shanghai")).astimezone(ZoneInfo("UTC"))
    if day == now_bj.date():
        end = min(end, now_bj.astimezone(ZoneInfo("UTC")))
    if start > end:
        raise ValidationError("开始时间不能晚于当前时间，请手动调整开始时间")
    from app.services.fourpx_preview_service import _fetch_predeclared

    try:
        raw_rows = _fetch_predeclared(
            FourPxClient(credentials[0], credentials[1], environment=shop.fourpx_environment),
            start, end, day,
        )
    except FourPxError as exc:
        detail = getattr(exc, "details", None)
        message = f"{exc}：{detail}" if detail else str(exc)
        raise ValidationError(message) from exc
    refs = set()
    for entry in raw_rows:
        info = entry.get("consignment_info") if isinstance(entry, dict) else None
        if isinstance(info, dict):
            value = str(info.get("ref_no") or "").strip().lstrip("#")
            if value:
                refs.add(value)
    candidates = refs | {f"#{value}" for value in refs}
    orders = Order.query.filter(
        Order.shop_id == shop_id, Order.order_number.in_(candidates),
    ).all() if candidates else []
    by_ref = defaultdict(list)
    for order in orders:
        by_ref[str(order.order_number or "").lstrip("#")].append(order)
    name_by_pid = {}
    name_by_title = {}
    for row in ProductNaming.query.filter_by(shop_id=shop_id).all():
        if row.chinese_name:
            name_by_pid[row.shopify_product_id] = row.chinese_name
            for title in set(row.aliases or []) | {row.current_title}:
                if title:
                    name_by_title[title] = row.chinese_name
    for row in ProductTranslation.query.filter_by(shop_id=shop_id).all():
        if row.chinese_name:
            name_by_title.setdefault(row.original_title, row.chinese_name)
    jobs = {}
    invalid_records = []
    for entry in raw_rows:
        info = entry.get("consignment_info") if isinstance(entry, dict) else None
        if not isinstance(info, dict):
            continue
        tracking = str(info.get("4px_tracking_no") or "").strip()
        if not tracking or tracking in jobs:
            continue
        ref = str(info.get("ref_no") or "").strip().lstrip("#")
        if ref.upper().startswith("CF"):
            # CF after-sale labels are intentionally excluded from picking labels.
            continue
        # A 4PX record with no matching local customer/order reference is not
        # part of this shop's picking output; ignore it instead of blocking the
        # whole PDF. This also applies to 4PX-side CCU records.
        matches = by_ref.get(ref, [])
        if not matches:
            continue
        # Do not reject a status E record up front: some E records still have a
        # printable label. The actual label API decides; only a genuinely
        # unprintable record raises an order-specific error later.
        # The carrier may reject a label (for example an out-of-area postcode):
        # status stays P, but get_no_exmsg is set and there is no printable label.
        carrier_error = str(info.get("get_no_exmsg") or "").strip()
        if carrier_error:
            invalid_records.append(f"订单 {ref}（4PX {tracking}）：{carrier_error}")
            continue
        single_item = False
        one_unit = False
        variant_title = ""
        color_sort = ""
        model_sort = (2, 0, 0, "")
        if len(matches) != 1:
            category = "未匹配本地订单" if not matches else "多个本地订单匹配"
            order_number = None
        else:
            order = matches[0]
            order_number = order.order_number
            positive_items = [item for item in order.items if int(item.quantity or 0) > 0]
            duplicate_variant = _has_duplicate_variant(positive_items)
            totals = defaultdict(int)
            chosen_items = {}
            for item in positive_items:
                title = str(item.title or "").strip() or "未命名商品"
                totals[title] += max(int(item.quantity or 0), 0)
                chosen_items.setdefault(title, item)
            single_item = len(positive_items) == 1
            one_unit = single_item and sum(max(int(item.quantity or 0), 0) for item in positive_items) == 1
            variant_title = ""
            color_sort = ""
            model_sort = (2, 0, 0, "")
            if not totals:
                category = "订单无商品明细"
            else:
                max_quantity = max(totals.values())
                # Stable tie-break: same order always lands in the same category.
                raw_title = sorted(title for title, quantity in totals.items()
                                   if quantity == max_quantity)[0]
                item = chosen_items.get(raw_title)
                category = (name_by_pid.get(getattr(item, "shopify_product_id", None))
                            or name_by_title.get(raw_title) or raw_title)
                from app.services.purchase_service import _color_name
                variant_title = str(getattr(item, "variant_title", "") or getattr(item, "title", "")).strip()
                color_sort = _color_name(getattr(item, "variant_title", "") or getattr(item, "title", "")).casefold()
                model_sort = _phone_model_sort(getattr(item, "variant_title", ""), getattr(item, "title", ""))
                if duplicate_variant:
                    category = "其他"
        jobs[tracking] = {"tracking": tracking, "category": category,
                          "order_number": order_number, "ref": ref,
                          "single_item": single_item,
                          "one_unit": one_unit,
                          "variant_title": variant_title,
                          "color_sort": color_sort,
                          "model_sort": model_sort,
                          "product_code": str(info.get("logistics_product_code") or "").strip(),
                          "barcode": str(info.get("logistics_channel_no") or "").strip() or tracking}
    if invalid_records:
        raise ValidationError("以下订单无法生成面单，请先处理：" + "；".join(invalid_records[:10]))
    # Single-unit orders of one exact color+model variant are split out into
    # their own PDFs only when the variant has more than 15 orders. Smaller
    # variants stay in the combined-by-product PDF using the previous rules.
    variant_buckets = defaultdict(list)
    for job in jobs.values():
        if job.get("one_unit"):
            variant_buckets[(job.get("color_sort", ""), job.get("variant_title", "").casefold(),
                             job.get("model_sort", (2, 0, 0, "")))].append(job)
    split_groups = []
    split_trackings = set()
    for key, items in variant_buckets.items():
        order_count = len({row["order_number"] for row in items if row["order_number"]})
        if order_count <= SPLIT_VARIANT_ORDER_THRESHOLD:
            continue
        items.sort(key=lambda row: (
            _category_line_sort_key(row),
            _order_number_sort_key(row["order_number"] or row["ref"]),
        ))
        variant = items[0].get("variant_title") or items[0].get("category") or "未命名变体"
        split_groups.append({
            "key": hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:16],
            "variant": variant,
            "jobs": items,
            "order_count": order_count,
            "label_count": len(items),
        })
        split_trackings.update(row["tracking"] for row in items)
    split_groups.sort(key=lambda group: (
        _category_line_sort_key(group["jobs"][0]), group["variant"].casefold(),
    ))

    groups = defaultdict(list)
    for job in jobs.values():
        if job["tracking"] in split_trackings:
            continue
        groups[job["category"]].append(job)
    for category_items in groups.values():
        category_items.sort(key=lambda row: (
            _category_line_sort_key(row),
            _order_number_sort_key(row["order_number"] or row["ref"]),
        ))

    # Products with <= 5 orders are not given individual name pages. Merge them
    # into one trailing "其他" section so the picking PDF stays compact.
    large_groups = {}
    other_jobs = []
    for category, category_items in groups.items():
        order_count = len({row["order_number"] for row in category_items if row["order_number"]})
        if order_count <= 5:
            other_jobs.extend(category_items)
        else:
            large_groups[category] = category_items
    if other_jobs:
        large_groups["其他"] = sorted(
            other_jobs,
            key=lambda row: (_category_line_sort_key(row),
                             _order_number_sort_key(row["order_number"] or row["ref"])),
        )
    ordered_groups = dict(sorted(
        large_groups.items(),
        key=lambda item: (item[0] == "其他", -len(item[1]), item[0].casefold()),
    ))
    return {"date": day.isoformat(), "shop_id": shop_id,
            "start_time": start_clock.strftime("%H:%M"), "end_time": end.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M"),
            "groups": ordered_groups, "split_groups": split_groups}


def list_predeclared_categories(raw_shop_id, raw_day, start_time="07:00"):
    plan = _get_cached_plan(int(raw_shop_id), raw_day, start_time)
    categories = []
    for category, jobs in plan["groups"].items():
        order_numbers = {row["order_number"] for row in jobs if row["order_number"]}
        categories.append({
            "category": category,
            "order_count": len(order_numbers),
            "label_count": len(jobs),
            "order_numbers": sorted(order_numbers, key=_order_number_sort_key),
        })
    split_variants = []
    for group in plan.get("split_groups", []):
        order_numbers = {row["order_number"] for row in group["jobs"] if row["order_number"]}
        split_variants.append({
            "variant_key": group["key"],
            "variant": group["variant"],
            "order_count": group["order_count"],
            "label_count": group["label_count"],
            "order_numbers": sorted(order_numbers, key=_order_number_sort_key),
        })
    return {"date": plan["date"], "shop_id": plan["shop_id"],
            "start_time": plan.get("start_time"), "end_time": plan.get("end_time"),
            "total_labels": sum(row["label_count"] for row in categories) + sum(row["label_count"] for row in split_variants),
            "categories": categories,
            "split_variants": split_variants}


def _category_separator_page(title, page_size=None, order_count=None):
    """One product-name page with the same physical size as the label pages."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    except Exception:  # noqa: BLE001 - reportlab may already have registered it
        pass
    width, height = page_size or (595.28, 841.89)
    # Keep the separator text proportionate on both A4 and small shipping labels.
    title_size = max(11, min(26, float(width) * 0.07))
    buffer = BytesIO()
    page = canvas.Canvas(buffer, pagesize=(float(width), float(height)))
    text = str(title or "未命名产品")[:100]
    page.setFont("STSong-Light", title_size)
    page.drawCentredString(float(width) / 2, float(height) / 2 + title_size * 0.8, text)
    page.setFont("STSong-Light", max(7, title_size * 0.45))
    subtitle = "4PX 面单分类"
    if order_count is not None:
        subtitle += f" · 共 {int(order_count)} 单"
    page.drawCentredString(float(width) / 2, float(height) / 2 - title_size * 1.2, subtitle)
    page.showPage()
    page.save()
    return PdfReader(BytesIO(buffer.getvalue()), strict=False).pages[0]


def _write_category_labels_pdf(ordered_groups, fetched, *, separator_counts=None):
    """Write already-fetched label pages into one PDF, including name pages."""
    writer = PdfWriter()
    total_pages = 0
    for category, items in ordered_groups:
        first_pages = fetched.get(items[0]["tracking"]) if items else None
        page_size = None
        if first_pages:
            box = first_pages[0].mediabox
            page_size = (float(box.width), float(box.height))
        writer.add_page(_category_separator_page(
            category, page_size, order_count=(separator_counts or {}).get(category),
        ))
        total_pages += 1
        for job in items:
            label_pages = fetched.get(job["tracking"])
            if not label_pages:
                who = job.get("order_number") or job.get("ref") or job["tracking"]
                raise ValidationError(f"订单 {who}（4PX {job['tracking']}）没有可用面单")
            for page in label_pages:
                writer.add_page(page)
                total_pages += 1
            if total_pages > MAX_BATCH_PAGES:
                raise ValidationError("面单总页数超过 1000 页，请缩小日期范围")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def build_categories_pdf(raw_shop_id, raw_day, *, start_time="07:00", variant_key=None, download_pdf=_download_pdf, progress=None):
    """One merged PDF: [category title page + labels] for every category.

    Small categories (<= 5 orders) are placed last. All labels for a day are
    fetched once and each tracking number belongs to exactly one category.
    """
    if progress:
        progress("正在读取 4PX 预申报", 0, 0)
    plan = _get_cached_plan(int(raw_shop_id), raw_day, start_time)
    shop = db.session.get(Shop, plan["shop_id"])
    if shop is None:
        raise ValidationError("店铺不存在")
    try:
        credentials = shop.get_fourpx_credentials()
    except ShopCredentialError as exc:
        raise ValidationError(str(exc)) from exc

    def category_order(item):
        category, jobs = item
        return (category == "其他", -len(jobs), str(category).casefold())

    if variant_key:
        split_group = next((group for group in plan.get("split_groups", [])
                            if group["key"] == str(variant_key)), None)
        if split_group is None:
            raise ValidationError("该单独拆分变体不存在或已变化，请重新查询产品分类")
        ordered_groups = [(split_group["variant"], split_group["jobs"])]
        filename = f"4px-labels-{plan['date']}-{split_group['key']}.pdf"
        separator_counts = {split_group["variant"]: split_group["order_count"]}
    else:
        ordered_groups = sorted(plan["groups"].items(), key=category_order)
        filename = f"4px-labels-{plan['date']}-by-product.pdf"
        separator_counts = {}
    jobs = [job for _, items in ordered_groups for job in items]
    if not jobs:
        raise ValidationError("该日期没有可下载的 4PX 预申报面单" if not variant_key
                              else "该单独拆分变体没有可用面单")

    if progress:
        progress("正在获取 4PX 面单", 0, len(jobs))
    try:
        fetched = _fetch_predeclared_pages(
            jobs, credentials, shop.fourpx_environment, download_pdf, progress=progress,
        )
    except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
        raise ValidationError(f"4PX 面单下载失败：{exc}") from exc

    if progress:
        progress("正在合并 PDF", len(jobs), len(jobs))
    content = _write_category_labels_pdf(ordered_groups, fetched, separator_counts=separator_counts)
    if progress:
        progress("生成完成", 1, 1)
    return content, filename


def build_categories_bundle_zip(raw_shop_id, raw_day, *, start_time="07:00", download_pdf=_download_pdf, progress=None):
    """Build one ZIP containing the combined PDF and every split-variant PDF.

    Labels are fetched once for the whole day; files inside the ZIP can still be
    printed independently. Split variant name pages include their total orders.
    """
    if progress:
        progress("正在读取 4PX 预申报", 0, 0)
    plan = _get_cached_plan(int(raw_shop_id), raw_day, start_time)
    shop = db.session.get(Shop, plan["shop_id"])
    if shop is None:
        raise ValidationError("店铺不存在")
    try:
        credentials = shop.get_fourpx_credentials()
    except ShopCredentialError as exc:
        raise ValidationError(str(exc)) from exc

    combined = sorted(plan["groups"].items(), key=lambda item: (
        item[0] == "其他", -len(item[1]), str(item[0]).casefold(),
    ))
    split_groups = plan.get("split_groups", [])
    ordered_groups = [*combined, *((group["variant"], group["jobs"]) for group in split_groups)]
    jobs = [job for _, items in ordered_groups for job in items]
    if not jobs:
        raise ValidationError("该日期没有可下载的 4PX 预申报面单")
    if progress:
        progress("正在获取 4PX 面单", 0, len(jobs))
    try:
        fetched = _fetch_predeclared_pages(
            jobs, credentials, shop.fourpx_environment, download_pdf, progress=progress,
        )
    except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
        raise ValidationError(f"4PX 面单下载失败：{exc}") from exc
    if progress:
        progress("正在打包 PDF", len(jobs), len(jobs))

    files = []
    if combined:
        files.append((f"4px-labels-{plan['date']}-by-product.pdf",
                      _write_category_labels_pdf(combined, fetched)))
    used_names = {name for name, _ in files}
    for group in split_groups:
        variant = group["variant"] or "variant"
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", variant).strip("-")[:80] or f"variant-{group['key'][:8]}"
        name = f"{safe}.pdf"
        suffix = 2
        while name in used_names:
            name = f"{safe}-{suffix}.pdf"
            suffix += 1
        used_names.add(name)
        files.append((name, _write_category_labels_pdf(
            [(variant, group["jobs"])], fetched,
            separator_counts={variant: group["order_count"]},
        )))
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files:
            archive.writestr(name, content)
    if progress:
        progress("生成完成", 1, 1)
    return output.getvalue(), f"4px-labels-{plan['date']}-all.zip"


def _fetch_predeclared_pages(jobs, credentials, environment, download_pdf, progress=None):
    """Fetch label pages, using 4PX's 30-label batch API where possible."""
    pages = {}
    total = len(jobs)
    done = 0

    def report():
        if progress:
            progress("正在获取 4PX 面单", done, total)

    by_code = defaultdict(list)
    for job in jobs:
        if job.get("product_code"):
            by_code[job["product_code"]].append(job)
        else:
            by_code[""].append(job)

    def single(job):
        content, _barcode = _single_pdf(job, credentials, environment, download_pdf)
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted or not reader.pages:
            raise ValidationError("4PX 面单为空或已加密")
        return [*reader.pages]

    batch_tasks = []
    single_jobs = []
    for code, group in by_code.items():
        if not code:
            single_jobs.extend(group)
            continue
        for offset in range(0, len(group), 30):
            batch_tasks.append((code, group[offset:offset + 30]))

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(_batch_pdf, chunk, code, credentials, environment,
                        download_pdf, False): (code, chunk)
            for code, chunk in batch_tasks
        }
        for future, (code, chunk) in futures.items():
            try:
                content = future.result()
                reader = PdfReader(BytesIO(content), strict=False)
                if reader.is_encrypted or len(reader.pages) != len(chunk):
                    raise ValidationError("4PX 批量面单页数不符")
                for job, page in zip(chunk, reader.pages):
                    pages[job["tracking"]] = [page]
                    done += 1
                    report()
            except (ApiError, FourPxError, PdfReadError, ValueError, TypeError, ValidationError):
                # Bulk endpoint unavailable for this product: fall back only
                # for this chunk, while other chunks keep running in parallel.
                for job in chunk:
                    try:
                        pages[job["tracking"]] = single(job)
                    except (ApiError, FourPxError, PdfReadError, ValueError, TypeError, ValidationError) as exc:
                        who = job.get("order_number") or job.get("ref") or job["tracking"]
                        raise ValidationError(
                            f"订单 {who}（4PX {job['tracking']}）面单获取失败：{exc}"
                        ) from exc
                    done += 1
                    report()

    for job in single_jobs:
        try:
            pages[job["tracking"]] = single(job)
        except (ApiError, FourPxError, PdfReadError, ValueError, TypeError, ValidationError) as exc:
            who = job.get("order_number") or job.get("ref") or job["tracking"]
            raise ValidationError(
                f"订单 {who}（4PX {job['tracking']}）面单获取失败：{exc}"
            ) from exc
        done += 1
        report()
    return pages


def build_categories_zip(raw_shop_id, raw_day, *, download_pdf=_download_pdf):
    """Download every predeclared label for a day and package one PDF per category."""
    plan = _predeclared_category_plan(int(raw_shop_id), raw_day)
    shop = db.session.get(Shop, plan["shop_id"])
    if shop is None:
        raise ValidationError("店铺不存在")
    try:
        credentials = shop.get_fourpx_credentials()
    except ShopCredentialError as exc:
        raise ValidationError(str(exc)) from exc
    jobs = [job for items in plan["groups"].values() for job in items]
    if not jobs:
        raise ValidationError("该日期没有 4PX 预申报面单")

    def fetch(job):
        label = fetch_label_data(credentials[0], credentials[1], shop.fourpx_environment, job["tracking"])
        return job, label, download_pdf(label["pdf_url"])

    fetched = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch, job) for job in jobs]
        for future in futures:
            try:
                job, label, content = future.result()
            except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
                raise ValidationError(f"4PX 面单下载失败：{exc}") from exc
            fetched[job["tracking"]] = (label, content)

    output = BytesIO()
    total_pages = 0
    used_names = set()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for category, items in plan["groups"].items():
            writer = PdfWriter()
            category_pages = 0
            for job in items:
                label, content = fetched[job["tracking"]]
                reader = PdfReader(BytesIO(content), strict=False)
                if reader.is_encrypted or not reader.pages:
                    raise ValidationError("4PX 面单为空或已加密")
                if len(reader.pages) > 10:
                    raise ValidationError(f"订单 {job['tracking']} 的面单页数异常")
                for page in reader.pages:
                    writer.add_page(page)
                    category_pages += 1
            total_pages += category_pages
            if total_pages > MAX_BATCH_PAGES:
                raise ValidationError("面单总页数超过 1000 页，请缩小日期范围")
            safe = re.sub(r"[^A-Za-z0-9_-]+", "-", category).strip("-")[:60] or "未分类"
            name = f"{safe}.pdf"
            suffix = 2
            while name in used_names:
                name = f"{safe}-{suffix}.pdf"
                suffix += 1
            used_names.add(name)
            buf = BytesIO()
            writer.write(buf)
            archive.writestr(name, buf.getvalue())
    return output.getvalue(), f"4px-labels-{plan['date']}-by-product.zip"


def build_product_labels_pdf(raw_shop_id, raw_day, product_keyword, *, download_pdf=_download_pdf):
    """Merge 4PX labels for one predeclared date + product-title keyword.

    This is a picking/download helper, not a stock allocation: every matching
    predeclared consignment for the selected Beijing date and product is
    fetched, its PDF is merged in order-number order, and no order state is
    changed.
    """
    shop_id = _shop_id(raw_shop_id)
    try:
        day = date.fromisoformat(str(raw_day or ""))
    except ValueError as exc:
        raise ValidationError("请选择有效的北京时间日期") from exc
    if day > datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValidationError("不能查询未来日期")
    keyword = str(product_keyword or "").strip()[:120]
    if not keyword:
        raise ValidationError("请输入产品名称关键词")
    shop = db.session.get(Shop, shop_id)
    if shop is None:
        raise ValidationError("店铺不存在")
    try:
        credentials = shop.get_fourpx_credentials()
    except ShopCredentialError as exc:
        raise ValidationError(str(exc)) from exc
    start = datetime.combine(day, time.min, ZoneInfo("Asia/Shanghai")).astimezone(ZoneInfo("UTC"))
    end = start + timedelta(days=1)
    from app.services.fourpx_preview_service import _fetch_predeclared

    try:
        raw_rows = _fetch_predeclared(
            FourPxClient(credentials[0], credentials[1], environment=shop.fourpx_environment),
            start, end, day,
        )
    except FourPxError as exc:
        raise ValidationError(str(exc)) from exc
    wanted = keyword.casefold()
    refs = set()
    for entry in raw_rows:
        info = entry.get("consignment_info") if isinstance(entry, dict) else None
        if isinstance(info, dict):
            ref = str(info.get("ref_no") or "").strip().lstrip("#")
            if ref:
                refs.add(ref)
    candidates = refs | {f"#{ref}" for ref in refs}
    orders = Order.query.filter(
        Order.shop_id == shop_id, Order.order_number.in_(candidates),
        Order.warehouse_status == "pending", Order.cancelled_at.is_(None),
    ).all() if candidates else []
    by_ref = {}
    for order in orders:
        by_ref.setdefault(str(order.order_number or "").lstrip("#"), order)
    matches = []
    seen_tracking = set()
    for entry in raw_rows:
        info = entry.get("consignment_info") if isinstance(entry, dict) else None
        if not isinstance(info, dict):
            continue
        ref = str(info.get("ref_no") or "").strip().lstrip("#")
        tracking = str(info.get("4px_tracking_no") or "").strip()
        order = by_ref.get(ref)
        if order is None or not tracking or tracking in seen_tracking:
            continue
        if str(info.get("consignment_status") or "").upper() not in ("P", "V", "H", "C", "F"):
            continue
        if not any(wanted in str(item.title or "").casefold()
                   for item in order.items if int(item.quantity or 0) > 0):
            continue
        seen_tracking.add(tracking)
        matches.append((order.order_number, tracking))
    if not matches:
        raise ValidationError(f"没有找到「{keyword}」在 {day.isoformat()} 的可下载 4PX 面单")
    matches.sort(key=lambda item: _order_number_sort_key(item[0]))

    def fetch(job):
        order_number, tracking = job
        label = fetch_label_data(credentials[0], credentials[1], shop.fourpx_environment, tracking)
        return order_number, tracking, label, download_pdf(label["pdf_url"])

    writer = PdfWriter()
    bytes_total = 0
    page_total = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch, job) for job in matches]
        for future in futures:
            try:
                _, _, label, content = future.result()
            except (ApiError, FourPxError, PdfReadError, ValueError, TypeError) as exc:
                raise ValidationError(f"产品面单下载失败：{exc}") from exc
            reader = PdfReader(BytesIO(content), strict=False)
            if reader.is_encrypted or not reader.pages:
                raise ValidationError("4PX 面单为空或已加密")
            if len(reader.pages) > 10:
                raise ValidationError(f"订单 {label.get('label_barcode') or ''} 的面单页数异常")
            bytes_total += len(content)
            page_total += len(reader.pages)
            if bytes_total > MAX_BATCH_BYTES or page_total > MAX_BATCH_PAGES:
                raise ValidationError("合并后的面单超过大小或页数限制，请缩小日期/产品范围")
            for page in reader.pages:
                writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    safe_keyword = re.sub(r"[^A-Za-z0-9_-]+", "-", keyword).strip("-")[:40] or "product"
    return output.getvalue(), f"4px-product-labels-{day.isoformat()}-{safe_keyword}.pdf"


def build_ready_labels_pdf(raw_shop_id, *, download_pdf=_download_pdf, label_fetch=None):
    """Only fully stocked, fully labelled, completely unscanned orders are included."""
    shop_id = _shop_id(raw_shop_id)
    from app.services.inventory_pool_service import build_pool_plan
    pool = build_pool_plan(shop_id, respect_procurement_exclusion=False)
    eligible = [row for row in ready_rows(shop_id, pool=pool) if row['label_state'] == 'ready_to_scan']
    printable = [row for row in eligible if row['id'] in pool['suggested_ready_order_ids']]
    ready_sale_ids = pool['suggested_cf_ready_ids']
    after_sales = AfterSale.query.filter(
        AfterSale.shop_id == shop_id, AfterSale.id.in_(ready_sale_ids), AfterSale.deleted_at.is_(None),
        AfterSale.tracking_number.isnot(None),
    ).order_by(AfterSale.created_at, AfterSale.id).all()
    if not printable and not after_sales:
        raise ValidationError("当前店铺没有面单齐全且待扫码的可发货订单")
    order_ids = [row["id"] for row in printable]
    orders = Order.query.filter(Order.id.in_(order_ids)).all()
    by_id = {order.id: order for order in orders}
    parcels = ShippingParcel.query.filter(ShippingParcel.order_id.in_(order_ids)).order_by(
        ShippingParcel.order_id, ShippingParcel.id
    ).all()
    by_order = {}
    for parcel in parcels:
        by_order.setdefault(parcel.order_id, []).append(parcel)
    count = sum(len(by_order.get(order_id, [])) for order_id in order_ids) + len(after_sales)
    if count > MAX_BATCH_PAGES:
        raise ValidationError("待打印面单超过 1000 张，请联系管理员分批处理")
    for row in printable:
        order_parcels = by_order.get(row["id"], [])
        if len(order_parcels) != row["expected_parcel_count"] or any(
            parcel.scanned_at for parcel in order_parcels
        ):
            raise ValidationError(f"订单 {row['order_number']} 面单不齐或已扫码，批量下载已中止")

    writer = PdfWriter()
    bytes_total = 0
    page_total = 0
    jobs = [{"order_id": row["id"], "order_number": row["order_number"],
             "parcel": parcel, "tracking": parcel.label_number, "barcode": parcel.label_barcode,
             "source": parcel.source, "created_at": parcel.created_at}
            for row in printable for parcel in by_order[row["id"]]]
    for record in after_sales:
        jobs.append({"order_id": record.order_id,
                     "order_number": record.customer_reference, "parcel": None,
                     "after_sale_id": record.id, "tracking": record.tracking_number,
                     "barcode": record.label_barcode, "source": "4px", "created_at": record.created_at})
    jobs.sort(key=lambda job: _order_number_sort_key(job["order_number"]))
    for index, job in enumerate(jobs):
        job["index"] = index
    if label_fetch is None:
        try:
            shop = by_id[printable[0]["id"]].shop if printable else after_sales[0].shop
            credentials = shop.get_fourpx_credentials()
        except ShopCredentialError as exc:
            raise ValidationError(str(exc)) from exc
        environment = shop.fourpx_environment
        groups = _fetch_optimized(jobs, credentials, environment, download_pdf)
    else:
        groups = []
        for job in jobs:
            label = label_fetch(job["order_id"], job["parcel"].id if job["parcel"] else None)
            groups.append((job["index"], [job], download_pdf(label["pdf_url"]),
                           [label.get("label_barcode")]))
    pages_by_job = {}
    for _, group_jobs, content, barcodes in groups:
        try:
            reader = PdfReader(BytesIO(content), strict=False)
            if reader.is_encrypted or not reader.pages:
                raise ValidationError("4PX 面单为空或已加密")
            if len(reader.pages) > 10 * len(group_jobs):
                raise ValidationError("单个包裹包含过多 PDF 页面，请人工检查")
            if len(group_jobs) > 1 and len(reader.pages) != len(group_jobs):
                raise ValidationError("4PX 批量面单页数与包裹数不符")
            bytes_total += len(content)
            page_total += len(reader.pages)
            if bytes_total > MAX_BATCH_BYTES or page_total > MAX_BATCH_PAGES:
                raise ValidationError("合并后的面单超过大小或页数限制，请联系管理员分批处理")
            if len(group_jobs) == 1:
                pages_by_job[group_jobs[0]["index"]] = list(reader.pages)
            else:
                for job, page in zip(group_jobs, reader.pages):
                    pages_by_job[job["index"]] = [page]
            for job, barcode in zip(group_jobs, barcodes):
                parcel = job["parcel"]
                if job.get("after_sale_id"):
                    record = db.session.get(AfterSale, job["after_sale_id"])
                    if barcode and record and not record.label_barcode:
                        if ShippingParcel.query.filter_by(label_barcode=barcode).first() or AfterSale.query.filter(
                            AfterSale.label_barcode == barcode, AfterSale.id != record.id,
                        ).first():
                            raise ValidationError("售后面单条码已被其他包裹占用")
                        record.label_barcode = barcode
                        _commit_labels()
                elif barcode and (not parcel.label_barcode
                                  or (parcel.source == "4px" and parcel.label_barcode == parcel.label_number)):
                    _check_label_unique(by_id[job["order_id"]], barcode, exclude_parcel_id=parcel.id)
                    parcel.label_barcode = barcode
                    _commit_labels()
        except ApiError as exc:
            raise ValidationError(f"订单 {group_jobs[0]['order_number']} 的面单处理失败：{exc.message}") from exc
        except (PdfReadError, ValueError, TypeError, KeyError) as exc:
            raise ValidationError(f"订单 {group_jobs[0]['order_number']} 的 4PX PDF 无法合并，请单独检查") from exc

    if len(pages_by_job) != len(jobs):
        raise ValidationError("4PX 面单未完整覆盖待打印订单，批量下载已中止")
    for index in range(len(jobs)):
        for page in pages_by_job[index]:
            writer.add_page(page)

    # A scan can occur while remote PDFs download. Never hand out a batch whose
    # orders have ceased to be fully ready before the download finishes.
    final_pool = build_pool_plan(shop_id, respect_procurement_exclusion=False, use_cache=False)
    still_ready = {row["id"] for row in ready_rows(shop_id, pool=final_pool) if row["label_state"] == "ready_to_scan"}
    if not set(order_ids).issubset(still_ready):
        raise ValidationError("下载期间发货队列发生变化，请刷新后重新生成面单")
    if not set(order_ids).issubset(final_pool['suggested_ready_order_ids']):
        raise ValidationError('下载期间库存数量发生变化，本批次货量不足，请刷新后重新下载')
    still_ready_after_sales = final_pool['suggested_cf_ready_ids']
    if not {record.id for record in after_sales}.issubset(still_ready_after_sales):
        raise ValidationError("下载期间售后发货队列发生变化，请刷新后重新生成面单")
    output = BytesIO()
    writer.write(output)
    day = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    return output.getvalue(), f"4px-ready-labels-{day}-shop-{shop_id}.pdf"
