#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CodexR component archiver.
Captures component pages and same-origin assets for offline inspection.
Existing archive files are preserved; completed components can be resumed.
"""

import argparse
import asyncio
import hashlib
import json
import mimetypes
import re
import time
from pathlib import Path
from posixpath import relpath
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright


BASE = "https://codexrui.com"
INDEX = f"{BASE}/components"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT = PROJECT_ROOT / "codexr-archive"

MAX_SIZE = 60 * 1024 * 1024
NAVIGATION_TIMEOUT_MS = 45_000
SCREENSHOT_TIMEOUT_MS = 15_000
CAPTURE_WAIT_SECONDS = 35
SCROLL_PAUSE_MS = 300
SCROLL_STEPS = (0.25, 0.50, 0.75, 1.0)

FATAL_STAGES = {
    "capture", "capture-wait", "page-load", "navigation",
    "html-rewrite", "css-rewrite",
}
ASSET_LINK_RELS = {
    "stylesheet", "icon", "shortcut", "apple-touch-icon",
    "apple-touch-icon-precomposed", "preload", "modulepreload",
    "manifest", "mask-icon",
}


def normalize(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((
        parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""
    ))


def filename(url: str, content_type: str) -> str:
    parsed = urlsplit(url)
    name = re.sub(
        r"[^a-zA-Z0-9._-]",
        "_",
        unquote(Path(parsed.path).name or "resource"),
    )
    if "." not in name:
        extension = mimetypes.guess_extension(
            content_type.split(";")[0].strip()
        ) or ".bin"
        name += extension
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return f"{digest}_{name[:90]}"


def is_same_origin(reference: str, source_url: str = BASE) -> bool:
    try:
        target = urlsplit(urljoin(source_url, reference))
        origin = urlsplit(BASE)
        return (
            target.scheme in ("http", "https")
            and target.netloc.lower() == origin.netloc.lower()
        )
    except Exception:
        return False


def local_url(value, base, current_file, mapping):
    absolute = normalize(urljoin(base, value))
    target = mapping.get(absolute)
    if not target:
        return None
    return relpath(target, str(Path(current_file).parent))


def add_unresolved(unresolved, source, reference, kind):
    item = {
        "source": source,
        "reference": reference,
        "type": kind,
    }
    key = (item["source"], item["reference"], item["type"])
    if key not in unresolved["_keys"]:
        unresolved["_keys"].add(key)
        unresolved["items"].append(item)


def rewrite_css(css, base, current_file, mapping, unresolved):
    url_pattern = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I)

    def replace_url(match):
        value = match.group(2).strip()
        if not value or value.startswith(("data:", "blob:", "#")):
            return match.group(0)
        local = local_url(value, base, current_file, mapping)
        if local:
            return f'url("{local}")'
        add_unresolved(unresolved, base, value, "css")
        return match.group(0)

    css = url_pattern.sub(replace_url, css)
    import_pattern = re.compile(
        r"""@import\s+(?:url\(\s*)?(['"])(.*?)\1\s*\)?""", re.I
    )

    def replace_import(match):
        value = match.group(2).strip()
        local = local_url(value, base, current_file, mapping)
        if local:
            return match.group(0).replace(value, local)
        add_unresolved(unresolved, base, value, "css-import")
        return match.group(0)

    return import_pattern.sub(replace_import, css)


def rewrite_html(html, base, current_file, mapping, unresolved):
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.find_all(True):
        for attr in ("src", "poster", "data-src"):
            value = tag.get(attr)
            if not isinstance(value, str) or not value.strip():
                continue
            value = value.strip()
            if value.startswith((
                "data:", "blob:", "javascript:", "#", "mailto:", "tel:"
            )):
                continue
            local = local_url(value, base, current_file, mapping)
            if local:
                tag[attr] = local
            elif value.startswith(("http://", "https://", "/", "//")):
                add_unresolved(unresolved, base, value, attr)

        if tag.name == "link":
            rel = tag.get("rel") or []
            if isinstance(rel, str):
                rel = rel.lower().split()
            else:
                rel = [str(item).lower() for item in rel]
            href = tag.get("href")
            if href and set(rel).intersection(ASSET_LINK_RELS):
                value = str(href).strip()
                if value and not value.startswith((
                    "data:", "blob:", "javascript:", "#", "mailto:", "tel:"
                )):
                    local = local_url(value, base, current_file, mapping)
                    if local:
                        tag["href"] = local
                    elif value.startswith(("http://", "https://", "/", "//")):
                        add_unresolved(unresolved, base, value, "link-asset")

        srcset = tag.get("srcset")
        if isinstance(srcset, str):
            rewritten = []
            for entry in srcset.split(","):
                parts = entry.strip().split()
                if not parts:
                    continue
                value = parts[0]
                local = local_url(value, base, current_file, mapping)
                if local:
                    parts[0] = local
                elif value.startswith(("http://", "https://", "/", "//")):
                    add_unresolved(unresolved, base, value, "srcset")
                rewritten.append(" ".join(parts))
            tag["srcset"] = ", ".join(rewritten)

        style = tag.get("style")
        if isinstance(style, str):
            tag["style"] = rewrite_css(
                style, base, current_file, mapping, unresolved
            )

    for tag in soup.find_all("style"):
        if tag.string:
            tag.string.replace_with(
                rewrite_css(
                    str(tag.string), base, current_file, mapping, unresolved
                )
            )

    return str(soup)


def css_references(css, base):
    pattern = re.compile(
        r"""url\(\s*(['"]?)(.*?)\1\s*\)|@import\s+(?:url\(\s*)?(['"])(.*?)\3\s*\)?""",
        re.I,
    )
    found = []
    for match in pattern.finditer(css):
        value = (match.group(2) or match.group(4) or "").strip()
        if not value or value.startswith(("data:", "blob:", "#")):
            continue
        absolute = normalize(urljoin(base, value))
        if absolute.startswith(("http://", "https://")):
            found.append(absolute)
    return list(dict.fromkeys(found))


async def fetch_dependency(context, url, folder, assets, resources, mapping):
    """Download a same-origin dependency using the shared Playwright context."""
    if not is_same_origin(url, BASE):
        return None

    response = await context.request.get(
        url, timeout=25_000, fail_on_status_code=False
    )
    if response.status < 200 or response.status >= 300:
        return None

    body = await response.body()
    if len(body) > MAX_SIZE:
        return None

    content_type = response.headers.get(
        "content-type", "application/octet-stream"
    )
    name = filename(url, content_type)
    target = assets / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)

    relative = str(Path("assets") / name)
    normalized = normalize(url)
    mapping[normalized] = relative
    resources[normalized] = {
        "url": normalized,
        "content_type": content_type,
        "size": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        "file": relative,
        "fetched_recursively": True,
    }
    return body, content_type, target


def load_manifest(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def critical_unresolved_items(items):
    critical_types = {
        "src", "poster", "data-src", "srcset",
        "css", "css-import", "link-asset",
    }
    critical = []
    for item in items or []:
        kind = item.get("type", "")
        reference = item.get("reference", "")
        source = item.get("source", BASE)
        if kind not in critical_types or not is_same_origin(reference, source):
            continue
        path_name = Path(urlsplit(reference).path).name.lower()
        if (
            path_name in {
                "favicon.ico", "manifest.webmanifest", "site.webmanifest",
                "icon.png", "icon.svg",
            }
            or "apple-icon" in path_name
        ):
            continue
        critical.append(item)
    return critical


def is_completed(folder):
    manifest = load_manifest(folder / "reports" / "manifest.json")
    if not manifest or manifest.get("status") not in (
        "completed", "completed_with_warnings"
    ):
        return False
    if not (folder / "index.html").is_file():
        return False
    if any(
        item.get("stage") in FATAL_STAGES
        for item in manifest.get("errors", [])
    ):
        return False
    if critical_unresolved_items(manifest.get("unresolved", [])):
        return False
    for resource in manifest.get("resources", []):
        relative = resource.get("file")
        if relative and not (folder / relative).is_file():
            return False
    return True


def seed_previous_resources(folder, manifest, resources, mapping):
    if not manifest:
        return
    for record in manifest.get("resources", []):
        relative = record.get("file")
        url = record.get("url")
        if not relative or not url:
            continue
        if not (folder / relative).is_file():
            continue
        normalized = normalize(url)
        resources[normalized] = dict(record)
        mapping[normalized] = relative


async def wait_for_capture_tasks(tasks, timeout=CAPTURE_WAIT_SECONDS):
    if not tasks:
        return 0
    done, pending = await asyncio.wait(
        list(tasks), timeout=timeout, return_when=asyncio.ALL_COMPLETED
    )
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    if done:
        await asyncio.gather(*done, return_exceptions=True)
    return len(pending)


async def discover_routes(context):
    page = await context.new_page()
    try:
        response = await page.goto(
            INDEX, wait_until="domcontentloaded",
            timeout=NAVIGATION_TIMEOUT_MS,
        )
        if response and response.status >= 400:
            raise RuntimeError(f"Component index returned HTTP {response.status}")
        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:
            pass
        hrefs = await page.locator(
            'a[href^="/components/"]'
        ).evaluate_all("(els) => els.map(a => a.getAttribute('href'))")

        routes = {}
        for href in hrefs:
            path = urlsplit(urljoin(BASE, href)).path.rstrip("/")
            parts = path.split("/")
            if len(parts) == 3 and parts[1] == "components":
                routes[parts[2]] = BASE + path
        return routes
    finally:
        await page.close()


async def archive_component(context, slug, url, resume=True):
    folder = OUT / slug
    assets = folder / "assets"
    reports = folder / "reports"
    assets.mkdir(parents=True, exist_ok=True)
    reports.mkdir(parents=True, exist_ok=True)

    manifest_path = reports / "manifest.json"
    old_manifest = load_manifest(manifest_path) if resume else None
    if resume and is_completed(folder):
        old = old_manifest or {}
        return {
            "slug": slug,
            "resources": old.get("resources_count", 0),
            "bytes": old.get("resources_bytes", 0),
            "unresolved": len(old.get("unresolved", [])),
            "critical_unresolved": len(
                critical_unresolved_items(old.get("unresolved", []))
            ),
            "errors": len(old.get("errors", [])),
            "status": "resumed-skip",
        }

    resources = {}
    mapping = {}
    seed_previous_resources(folder, old_manifest, resources, mapping)
    errors = []
    unresolved = {"items": [], "_keys": set()}
    tasks = []
    in_progress = set()
    page_errors = []
    page = await context.new_page()

    async def capture(response):
        response_url = response.url
        resource_url = normalize(response_url)
        try:
            if response.status >= 300 or response.request.method != "GET":
                return
            if resource_url in resources or resource_url in in_progress:
                return
            in_progress.add(resource_url)
            headers = await response.all_headers()
            content_type = headers.get(
                "content-type", "application/octet-stream"
            )
            try:
                body = await response.body()
            except Exception as body_error:
                try:
                    fallback = await context.request.get(
                        response_url, timeout=25_000,
                        fail_on_status_code=False,
                    )
                    if fallback.status < 200 or fallback.status >= 300:
                        raise RuntimeError(f"fallback HTTP {fallback.status}")
                    body = await fallback.body()
                    content_type = fallback.headers.get(
                        "content-type", content_type
                    )
                except Exception as fallback_error:
                    raise RuntimeError(
                        f"response body failed ({body_error}); "
                        f"fallback failed ({fallback_error})"
                    ) from fallback_error

            if len(body) > MAX_SIZE:
                resources[resource_url] = {
                    "url": resource_url,
                    "content_type": content_type,
                    "skipped": "size-limit",
                    "size": len(body),
                }
                return

            name = filename(resource_url, content_type)
            target = assets / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            relative = str(Path("assets") / name)
            mapping[resource_url] = relative
            resources[resource_url] = {
                "url": resource_url,
                "content_type": content_type,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
                "file": relative,
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors.append({
                "stage": "capture",
                "url": response_url,
                "error": str(exc),
            })
        finally:
            in_progress.discard(resource_url)

    def on_response(response):
        task = asyncio.create_task(capture(response))
        tasks.append(task)

    def on_page_error(exc):
        page_errors.append(str(exc))

    page.on("response", on_response)
    page.on("pageerror", on_page_error)

    title = slug
    html = ""
    screenshot_ok = False
    try:
        response = await page.goto(
            url, wait_until="domcontentloaded",
            timeout=NAVIGATION_TIMEOUT_MS,
        )
        if response and response.status >= 400:
            errors.append({
                "stage": "navigation",
                "error": f"HTTP {response.status}",
            })
        try:
            await page.wait_for_load_state("networkidle", timeout=4_000)
        except Exception:
            pass
        await page.wait_for_timeout(1_000)

        for fraction in SCROLL_STEPS:
            await page.evaluate(
                "(f) => window.scrollTo(0, "
                "(document.documentElement.scrollHeight - innerHeight) * f)",
                fraction,
            )
            await page.wait_for_timeout(SCROLL_PAUSE_MS)

        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(250)
        html = await page.content()
        title = await page.title()
        (folder / "index.original.html").write_text(
            html, encoding="utf-8"
        )
    except Exception as exc:
        errors.append({"stage": "page-load", "error": str(exc)})
        try:
            html = await page.content()
            title = await page.title()
            if html:
                (folder / "index.original.html").write_text(
                    html, encoding="utf-8"
                )
        except Exception:
            pass

    try:
        await page.screenshot(
            path=str(reports / "preview.png"),
            full_page=True,
            timeout=SCREENSHOT_TIMEOUT_MS,
            animations="disabled",
        )
        screenshot_ok = True
    except Exception as full_error:
        try:
            await page.screenshot(
                path=str(reports / "preview.png"),
                full_page=False,
                timeout=8_000,
                animations="disabled",
            )
            screenshot_ok = True
        except Exception as viewport_error:
            errors.append({
                "stage": "screenshot",
                "error": (
                    f"full-page: {full_error}; viewport: {viewport_error}"
                ),
            })

    page.remove_listener("response", on_response)
    pending_count = await wait_for_capture_tasks(tasks)
    if pending_count:
        errors.append({
            "stage": "capture-wait",
            "error": (
                f"{pending_count} response capture task(s) "
                "did not finish before timeout"
            ),
        })

    try:
        if not html:
            html = await page.content()

        rewrite_html(html, url, "index.html", mapping, unresolved)
        queue = []
        for item in list(unresolved["items"]):
            reference = item.get("reference", "")
            source = item.get("source", url)
            if is_same_origin(reference, source):
                queue.append(normalize(urljoin(source, reference)))

        for source_url, record in list(resources.items()):
            relative = record.get("file")
            if not relative:
                continue
            css_path = folder / relative
            content_type = record.get("content_type", "")
            if "text/css" in content_type or css_path.suffix.lower() == ".css":
                try:
                    css_text = css_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                    queue.extend(css_references(css_text, source_url))
                except OSError:
                    pass

        seen = set()
        dependency_limit = 1500
        downloaded = 0
        while queue and downloaded < dependency_limit:
            dependency_url = normalize(queue.pop(0))
            if dependency_url in seen or dependency_url in resources:
                continue
            seen.add(dependency_url)
            if not is_same_origin(dependency_url, BASE):
                continue
            try:
                # context is explicitly passed into fetch_dependency.
                result = await fetch_dependency(
                    context, dependency_url, folder, assets, resources, mapping
                )
                if result is None:
                    continue
                body, content_type, local_path = result
                downloaded += 1
                if (
                    "text/css" in content_type
                    or local_path.suffix.lower() == ".css"
                ):
                    css_text = body.decode("utf-8", errors="replace")
                    for nested in css_references(css_text, dependency_url):
                        if nested not in seen and nested not in resources:
                            queue.append(nested)
            except Exception as exc:
                errors.append({
                    "stage": "dependency-fetch",
                    "url": dependency_url,
                    "error": str(exc),
                })

        if queue:
            errors.append({
                "stage": "dependency-fetch",
                "error": (
                    f"Dependency limit {dependency_limit} reached; "
                    f"{len(queue)} dependencies remain."
                ),
            })

        unresolved = {"items": [], "_keys": set()}
        offline_html = rewrite_html(
            html, url, "index.html", mapping, unresolved
        )
        (folder / "index.html").write_text(
            offline_html, encoding="utf-8"
        )

        for source_url, record in list(resources.items()):
            relative = record.get("file")
            if not relative:
                continue
            css_path = folder / relative
            content_type = record.get("content_type", "")
            if (
                "text/css" in content_type
                or css_path.suffix.lower() == ".css"
            ):
                try:
                    css_text = css_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                    rewritten = rewrite_css(
                        css_text, source_url, relative, mapping, unresolved
                    )
                    css_path.write_text(rewritten, encoding="utf-8")
                except Exception as exc:
                    errors.append({
                        "stage": "css-rewrite",
                        "url": source_url,
                        "error": str(exc),
                    })
    except Exception as exc:
        errors.append({"stage": "html-rewrite", "error": str(exc)})
    finally:
        page.remove_listener("pageerror", on_page_error)
        await page.close()

    all_errors = list(errors) + [
        {"stage": "pageerror", "error": item} for item in page_errors
    ]
    critical_items = critical_unresolved_items(unresolved["items"])
    has_fatal_errors = any(
        item.get("stage") in FATAL_STAGES for item in all_errors
    )
    if has_fatal_errors or critical_items:
        status = "partial"
    elif all_errors or unresolved["items"]:
        status = "completed_with_warnings"
    else:
        status = "completed"

    manifest = {
        "component": slug,
        "title": title,
        "source": url,
        "created": time.time(),
        "status": status,
        "screenshot": {
            "created": screenshot_ok,
            "file": "reports/preview.png" if screenshot_ok else None,
        },
        "resources_count": len(resources),
        "resources_bytes": sum(
            item.get("size", 0) for item in resources.values()
        ),
        "resources": list(resources.values()),
        "unresolved": unresolved["items"],
        "critical_unresolved_count": len(critical_items),
        "critical_unresolved": critical_items,
        "errors": all_errors,
        "offline_status": "requires-validation",
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    result = {
        "slug": slug,
        "resources": len(resources),
        "bytes": manifest["resources_bytes"],
        "unresolved": len(unresolved["items"]),
        "critical_unresolved": len(critical_items),
        "errors": len(all_errors),
        "status": status,
    }
    print(
        f"  Resources: {result['resources']} | "
        f"Bytes: {result['bytes']:,} | "
        f"Unresolved: {result['unresolved']} "
        f"(critical: {result['critical_unresolved']}) | "
        f"Errors: {result['errors']} | Status: {status}"
    )
    return result


async def main():
    parser = argparse.ArgumentParser(
        description="Capture CodexR components for offline inspection."
    )
    parser.add_argument(
        "--only",
        help="Capture only the specified component slug.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Capture at most this many components.",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Recapture components even if their manifests say completed.",
    )
    args = parser.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    report = {
        "site": BASE,
        "started": time.time(),
        "discovered": 0,
        "components": [],
        "skipped": [],
    }

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1440, "height": 1000},
            ignore_https_errors=True,
        )
        context.set_default_timeout(15_000)
        context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)

        try:
            print("[1] Loading component directory...")
            routes = await discover_routes(context)
            report["discovered"] = len(routes)
            print(f"[2] Discovered {len(routes)} component routes.")

            if args.only:
                if args.only not in routes:
                    raise RuntimeError(
                        f"Component slug not found: {args.only}"
                    )
                routes = {args.only: routes[args.only]}

            selected = sorted(routes.items())
            if args.limit is not None:
                selected = selected[:max(0, args.limit)]

            for number, (slug, url) in enumerate(selected, 1):
                print(f"\n[{number}/{len(selected)}] {slug}")
                result = await archive_component(
                    context, slug, url, resume=not args.no_resume
                )
                report["components"].append(result)
                if result["status"] == "resumed-skip":
                    report["skipped"].append(slug)

                report["finished"] = time.time()
                report["processed"] = len(report["components"])
                (OUT / "archive-report.json").write_text(
                    json.dumps(report, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
        finally:
            await browser.close()

    report["finished"] = time.time()
    report["processed"] = len(report["components"])
    report["successful"] = sum(
        1 for item in report["components"]
        if item.get("status") in (
            "completed", "completed_with_warnings", "resumed-skip"
        )
    )
    report["partial"] = sum(
        1 for item in report["components"]
        if item.get("status") == "partial"
    )
    (OUT / "archive-report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("\n========== COMPLETE ==========")
    print("Discovered:", report["discovered"])
    print("Processed:", report["processed"])
    print("Successful:", report["successful"])
    print("Partial:", report["partial"])
    print("Skipped (resume):", len(report["skipped"]))
    print("Output:", OUT.resolve())


if __name__ == "__main__":
    asyncio.run(main())
