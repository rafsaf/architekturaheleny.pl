import http.client
import json
import os
import pathlib
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request

from dotenv import load_dotenv
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)


CMS_BASE_URL = "https://cms.rafsaf.pl"
CMS_OAS_PATH = "/server/specs/oas"
COLLECTIONS = [
    "architekturahelenypl_post",
    "architekturahelenypl_post_files",
    "architekturahelenypl_post_files_1",
    "architekturahelenypl_post_files_2",
    "architekturahelenypl_data",
    "architekturahelenypl_data_files",
]


ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
CMS_DATA_DIR = ROOT_DIR / "cms_data"
ITEMS_DIR = CMS_DATA_DIR / "items"
FILES_META_DIR = CMS_DATA_DIR / "files"
ASSETS_DIR = CMS_DATA_DIR / "assets"

load_dotenv(ROOT_DIR / ".env")
CMS_TOKEN = os.getenv("CMS_TOKEN")

if not CMS_TOKEN:
    raise RuntimeError("Missing CMS_TOKEN. Add it to .env file.")

REQUEST_HEADERS = {
    "Accept": "application/json",
    "Authorization": f"Bearer {CMS_TOKEN}",
}

PLACEHOLDER_VARIANT = {"width": 24, "quality": 1, "format": "avif"}
RESPONSIVE_IMAGE_WIDTHS_QUALITY = [
    (480, 65),
    (800, 65),
    (1000, 65),
    (1200, 85),
    (1600, 85),
    (2000, 85),
]
LARGE_ASSET_WARNING_BYTES = 1 * 1024 * 1024


UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def sanitize_filename_stem(stem: str) -> str:
    cleaned = re.sub(r"\s+", "-", (stem or "").strip())
    cleaned = re.sub(r"[^0-9A-Za-z._-]", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned)
    cleaned = cleaned.strip("-._")
    return cleaned or "file"


def sanitize_download_filename(filename_download: str) -> str:
    safe_name = pathlib.Path(filename_download).name
    parsed = pathlib.Path(safe_name)
    stem = sanitize_filename_stem(parsed.stem)
    suffix = re.sub(r"[^0-9A-Za-z.]", "", parsed.suffix.lower())
    return f"{stem}{suffix}"


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((urllib.error.URLError, urllib.error.HTTPError)),
    reraise=True,
)
def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers=REQUEST_HEADERS)
    with urllib.request.urlopen(request) as response:
        payload = response.read().decode("utf-8")
    return json.loads(payload)


def is_valid_avif(content: bytes) -> bool:
    # top-level ISOBMFF boxes must tile the file exactly, so truncation is detected
    if content[4:8] != b"ftyp":
        return False
    pos = 0
    while pos < len(content):
        if pos + 8 > len(content):
            return False
        size = int.from_bytes(content[pos : pos + 4], "big")
        if size == 1:
            if pos + 16 > len(content):
                return False
            size = int.from_bytes(content[pos + 8 : pos + 16], "big")
        elif size == 0:
            return True
        if size < 8:
            return False
        pos += size
    return pos == len(content)


def is_valid_asset(destination: pathlib.Path, content: bytes) -> bool:
    if not content:
        return False
    if destination.suffix == ".avif":
        return is_valid_avif(content)
    return True


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type(
        (urllib.error.URLError, http.client.HTTPException, ConnectionError)
    ),
    reraise=True,
)
def download_binary(url: str, destination: pathlib.Path) -> None:
    request = urllib.request.Request(url, headers=REQUEST_HEADERS)
    with urllib.request.urlopen(request) as response:
        content = response.read()
    # Directus can send 200 with an empty body when a transform times out mid-stream
    if not is_valid_asset(destination, content):
        raise urllib.error.URLError(f"empty or truncated response for {url}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)


def ensure_directories() -> None:
    CMS_DATA_DIR.mkdir(parents=True, exist_ok=True)

    if ITEMS_DIR.exists():
        shutil.rmtree(ITEMS_DIR)
    if FILES_META_DIR.exists():
        shutil.rmtree(FILES_META_DIR)

    ITEMS_DIR.mkdir(parents=True, exist_ok=True)
    FILES_META_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)


def download_oas_spec() -> None:
    oas_url = f"{CMS_BASE_URL}{CMS_OAS_PATH}"
    oas_payload = fetch_json(oas_url)
    (CMS_DATA_DIR / "server_specs_oas.json").write_text(
        json.dumps(oas_payload, indent=2, ensure_ascii=False)
    )


def collect_file_ids_for_published_posts(payloads: dict[str, dict]) -> set[str]:
    file_ids: set[str] = set()

    posts = payloads.get("architekturahelenypl_post", {}).get("data", [])
    published_post_ids = {post["id"] for post in posts if post["status"] == "published"}

    for post in posts:
        post_id = post["id"]
        if post_id not in published_post_ids:
            continue
        main_page_image = post.get("main_page_image")
        if main_page_image and UUID_PATTERN.match(main_page_image):
            file_ids.add(main_page_image)

    for collection_name in (
        "architekturahelenypl_post_files",
        "architekturahelenypl_post_files_1",
        "architekturahelenypl_post_files_2",
    ):
        relations = payloads.get(collection_name, {}).get("data", [])
        for relation in relations:
            post_id = relation.get("architekturahelenypl_post_id")
            if post_id not in published_post_ids:
                continue

            directus_file_id = relation.get("directus_files_id")
            if directus_file_id and UUID_PATTERN.match(directus_file_id):
                file_ids.add(directus_file_id)

    site_data = payloads.get("architekturahelenypl_data", {}).get("data", {})
    if isinstance(site_data, dict):
        about_image_id = site_data.get("image")
        if about_image_id and UUID_PATTERN.match(about_image_id):
            file_ids.add(about_image_id)

        site_data_id = site_data.get("id")
        data_file_relations = payloads.get("architekturahelenypl_data_files", {}).get(
            "data", []
        )
        for relation in data_file_relations:
            if relation.get("architekturahelenypl_data_id") != site_data_id:
                continue

            directus_file_id = relation.get("directus_files_id")
            if directus_file_id and UUID_PATTERN.match(directus_file_id):
                file_ids.add(directus_file_id)

    return file_ids


def get_base_asset_name(file_id: str, file_meta: dict) -> str:
    filesize = file_meta["filesize"]
    filename_download = file_meta["filename_download"]
    safe_filename = sanitize_download_filename(filename_download)
    return f"{file_id}__{filesize}__{safe_filename}"


def get_asset_filename(file_id: str, file_meta: dict) -> str:
    base_name = get_base_asset_name(file_id, file_meta)
    filename_download = file_meta["filename_download"]
    safe_filename = sanitize_download_filename(filename_download)
    extension = pathlib.Path(safe_filename).suffix
    if extension:
        return base_name

    mime_type = file_meta.get("type") or ""
    mime_extension = ""
    if "/" in mime_type:
        mime_extension = mime_type.split("/", 1)[1].lower()

    if not mime_extension:
        return base_name
    return f"{base_name}.{mime_extension}"


def get_variant_filename(
    file_id: str, file_meta: dict, variant: str, extension: str
) -> str:
    base_name = get_base_asset_name(file_id, file_meta)
    return f"{base_name}__{variant}.{extension}"


def ensure_asset_downloaded(url: str, destination: pathlib.Path) -> bool:
    if destination.exists() and is_valid_asset(destination, destination.read_bytes()):
        return False

    download_binary(url, destination)
    return True


def prune_unused_assets(used_asset_names: set[str]) -> None:
    for asset_path in ASSETS_DIR.iterdir():
        if not asset_path.is_file():
            continue
        if asset_path.name in used_asset_names:
            continue
        asset_path.unlink()


def pick_variant_path(variants: dict[int, str], target_width: int) -> str:
    if not variants:
        return ""

    eligible = [width for width in variants if width <= target_width]
    if eligible:
        return variants[max(eligible)]

    return variants[min(variants)]


def build_asset_url(file_id: str, params: dict | None = None) -> str:
    if not params:
        return f"{CMS_BASE_URL}/assets/{file_id}"

    query = urllib.parse.urlencode(params)
    return f"{CMS_BASE_URL}/assets/{file_id}?{query}"


def get_effective_variant_params(variant_params: dict, file_meta: dict) -> dict:
    params = dict(variant_params)
    original_width = file_meta["width"]

    if "width" in params and params["width"] > original_width:
        params["width"] = original_width

    return params


def warn_large_assets_in_dir() -> None:
    large_assets: list[tuple[int, pathlib.Path]] = []

    for asset_path in ASSETS_DIR.iterdir():
        if not asset_path.is_file():
            continue

        filesize_bytes = asset_path.stat().st_size
        if filesize_bytes <= LARGE_ASSET_WARNING_BYTES:
            continue

        large_assets.append((filesize_bytes, asset_path))

    for filesize_bytes, asset_path in sorted(
        large_assets, key=lambda item: item[0], reverse=True
    ):
        filesize_mb = filesize_bytes / (1024 * 1024)
        print(f"WARNING: large asset {asset_path.name} size={filesize_mb:.2f}MB")


def main() -> None:
    ensure_directories()
    download_oas_spec()

    payloads: dict[str, dict] = {}
    for collection in COLLECTIONS:
        query = urllib.parse.urlencode({"limit": -1, "fields": "*"})
        items_url = f"{CMS_BASE_URL}/items/{collection}?{query}"
        items_payload = fetch_json(items_url)
        payloads[collection] = items_payload

        (ITEMS_DIR / f"{collection}.json").write_text(
            json.dumps(items_payload, indent=2, ensure_ascii=False)
        )

    all_file_ids = collect_file_ids_for_published_posts(payloads)
    used_asset_names: set[str] = set()

    files_index = {}
    for file_id in sorted(all_file_ids):
        meta_url = f"{CMS_BASE_URL}/files/{file_id}"
        meta_payload = fetch_json(meta_url)
        meta_data = meta_payload["data"]

        (FILES_META_DIR / f"{file_id}.json").write_text(
            json.dumps(meta_payload, indent=2, ensure_ascii=False)
        )

        file_type = meta_data["type"]
        original_filename = get_asset_filename(file_id=file_id, file_meta=meta_data)

        variant_paths: dict[str, str] = {}
        variant_formats: dict[str, str] = {}
        responsive_asset_paths: dict[int, str] = {}
        original_width = meta_data["width"]

        if file_type.startswith("image/"):
            placeholder_params = get_effective_variant_params(
                PLACEHOLDER_VARIANT, meta_data
            )
            placeholder_filename = get_variant_filename(
                file_id=file_id,
                file_meta=meta_data,
                variant="placeholder",
                extension="avif",
            )
            placeholder_path = CMS_DATA_DIR / "assets" / placeholder_filename
            ensure_asset_downloaded(
                build_asset_url(file_id=file_id, params=placeholder_params),
                placeholder_path,
            )
            used_asset_names.add(placeholder_filename)
            variant_paths["placeholder"] = f"/cms_assets/{placeholder_filename}"
            variant_formats["placeholder"] = "avif"

            for width, quality in RESPONSIVE_IMAGE_WIDTHS_QUALITY:
                if width > original_width:
                    continue

                variant_name = f"{width}w"
                variant_params = {
                    "width": width,
                    "quality": quality,
                    "format": "avif",
                }
                effective_params = get_effective_variant_params(
                    variant_params, meta_data
                )

                avif_filename = get_variant_filename(
                    file_id=file_id,
                    file_meta=meta_data,
                    variant=variant_name,
                    extension="avif",
                )
                avif_path = CMS_DATA_DIR / "assets" / avif_filename
                ensure_asset_downloaded(
                    build_asset_url(file_id=file_id, params=effective_params),
                    avif_path,
                )
                used_asset_names.add(avif_filename)
                responsive_asset_paths[width] = f"/cms_assets/{avif_filename}"
                variant_formats[variant_name] = "avif"
        else:
            fallback_relative = pathlib.Path("assets") / original_filename
            fallback_path = CMS_DATA_DIR / fallback_relative
            ensure_asset_downloaded(build_asset_url(file_id=file_id), fallback_path)
            used_asset_names.add(original_filename)

            fallback_url = f"/cms_assets/{original_filename}"
            variant_paths = {
                "placeholder": fallback_url,
            }
            responsive_asset_paths = {800: fallback_url}
            variant_formats = {
                "placeholder": "original",
                "800w": "original",
            }

        unique_formats = set(variant_formats.values())
        if unique_formats == {"avif"}:
            asset_format = "avif"
        elif unique_formats == {"original"}:
            asset_format = "original"
        else:
            asset_format = "mixed"

        sorted_widths = sorted(responsive_asset_paths)
        largest_width = sorted_widths[-1]
        largest_asset_path = responsive_asset_paths[largest_width]
        filename = pathlib.Path(largest_asset_path).name

        mobile_asset_path = pick_variant_path(responsive_asset_paths, 800)
        desktop_asset_path = largest_asset_path

        files_index[file_id] = {
            "id": file_id,
            "filename": filename,
            "filename_download": meta_data["filename_download"],
            "title": meta_data["title"],
            "width": meta_data["width"],
            "height": meta_data["height"],
            "type": meta_data["type"],
            "filesize": meta_data["filesize"],
            "asset_format": asset_format,
            "asset_path": largest_asset_path,
            "placeholder_asset_path": variant_paths["placeholder"],
            "mobile_asset_path": mobile_asset_path,
            "desktop_asset_path": desktop_asset_path,
            "largest_asset_path": largest_asset_path,
            "responsive_asset_paths": {
                str(width): path
                for width, path in sorted(responsive_asset_paths.items())
            },
        }

    (CMS_DATA_DIR / "files_index.json").write_text(
        json.dumps(files_index, indent=2, ensure_ascii=False)
    )

    prune_unused_assets(used_asset_names)
    warn_large_assets_in_dir()


if __name__ == "__main__":
    main()
