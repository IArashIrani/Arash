#!/usr/bin/env python3
"""
CodexR component archiver.

Captures CodexR component pages and their resources for offline inspection.
Supports resumable capture without deleting previously archived files.
"""

import asyncio
import hashlib
import json
import mimetypes
import re
import time
import argparse
import shutil
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote
from posixpath import relpath

from playwright.async_api import async_playwright
from bs4 import BeautifulSoup


BASE = "https://codexrui.com"
INDEX = BASE + "/components"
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
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, ""))


def filename(url: str, ctype: str) -> str:
    p = urlsplit(url)
    name = re.sub(
        r"[^a-zA-Z0-9._-]",
        "_",
        unquote(Path(p.path).name or "resource"),
    )
    if "." not in name:
        name += mimetypes.guess_extension(ctype.split(";")[0].strip()) or ".bin"
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return digest + "_" + name[:90]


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
        r"""@import\s+(?:url\(\s*)?(['"])(.*?)\1\s*\)?""",
        re.I,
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
        # src/poster/data-src are resource references.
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

        # Only resource-bearing <link> elements count as dependencies.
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

        # Anchor hrefs and form actions are navigation, not archive assets.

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
                rewrite_css(str(tag.string), base, current_file, mapping, unresolved)
            )

    return str(soup)


def load_manifest(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def is_same_origin(reference, source_url):
    try:
        target = urlsplit(urljoin(source_url, reference))
        origin = urlsplit(BASE)
        return target.scheme in ("http", "https") and target.netloc.lower() == origin.netloc.lower()
    except Exception:
        return False


def is_ignored_metadata(reference):
    path = urlsplit(reference).path.lower()
    name = Path(path).name.lower()
    return (
        name in {"favicon.ico", "manifest.webmanifest", "site.webmanifest"}
        or "apple-icon" in name
        or name in {"icon.png", "icon.svg"}
    )


def critical_unresolved_items(items):
    critical = []
    critical_types = {
        "src", "poster", "data-src", "srcset",
        "css", "css-import", "link-asset",
    }
    for item in items or []:
        kind = item.get("type", "")
        reference = item.get("reference", "")
        source = item.get("source", BASE)
        # Legacy manifests used generic href for both navigation and assets.
        # Ignore those records because their meaning cannot be recovered.
        if kind not in critical_types:
            continue
        if not is_same_origin(reference, source):
            continue
        if is_ignored_metadata(reference):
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

    if any(item.get("stage") in FATAL_STAGES
           for item in manifest.get("errors", [])):
        return False

    if critical_unresolved_items(manifest.get("unresolved", [])):
        return False

    for resource in manifest.get("resources", []):
        relative = resource.get("file")
        if relative and not (folder / relative).is_file():
            return False

    return True


def seed_previous_resources(folder, manifest, resources, mapping):
    """Reuse valid files from an earlier run and recapture anything missing."""
    if not manifest:
        return
    for record in manifest.get("resources", []):
        relative = record.get("file")
        url = record.get("url")
        if not relative or not url:
            continue
        path = folder / relative
        if not path.is_file():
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


async def main():
    parser = argparse.ArgumentParser(
        description="Capture CodexR components for offline inspection."
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Delete only codexr-archive before starting a completely fresh run.",
    )
    args = parser.parse_args()

    if args.clean and OUT.exists():
        print(f"[CLEAN] Removing previous output: {OUT}")
        shutil.rmtree(OUT)

    resume = not args.clean
    OUT.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1440, "height": 1000},
            ignore_https_errors=True,
        )
        context.set_default_timeout(15_000)
        context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)

        index = await context.new_page()
        print("[1] Loading component directory...")
        await index.goto(INDEX, wait_until="domcontentloaded")
        try:
            await index.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:
            pass
        await index.wait_for_timeout(1_000)

        hrefs = await index.locator(
            'a[href^="/components/"]'
        ).evaluate_all("(els) => els.map(a => a.getAttribute('href'))")

        routes = {}
        for href in hrefs:
            path = urlsplit(urljoin(BASE, href)).path.rstrip("/")
            parts = path.split("/")
            if len(parts) == 3 and parts[1] == "components":
                routes[parts[2]] = BASE + path

        print(f"[2] Discovered {len(routes)} component routes.")
        if not routes:
            raise RuntimeError(
                "No component routes were discovered. The source site may be unavailable "
                "or its component directory structure may have changed."
            )

        report = {
            "site": BASE,
            "started": time.time(),
            "discovered": len(routes),
            "components": [],
            "skipped": [],
        }

        page = await context.new_page()

        for number, (slug, url) in enumerate(sorted(routes.items()), 1):
            print(f"\n[{number}/{len(routes)}] {slug}")

            folder = OUT / slug
            assets = folder / "assets"
            reports = folder / "reports"
            assets.mkdir(parents=True, exist_ok=True)
            reports.mkdir(parents=True, exist_ok=True)

            old_manifest = load_manifest(reports / "manifest.json") if resume else None
            if resume and is_completed(folder):
                old = old_manifest or {}
                report["skipped"].append(slug)
                report["components"].append({
                    "slug": slug,
                    "resources": old.get("resources_count", 0),
                    "bytes": old.get("resources_bytes", 0),
                    "unresolved": len(old.get("unresolved", [])),
                    "critical_unresolved": len(
                        critical_unresolved_items(old.get("unresolved", []))
                    ),
                    "errors": len(old.get("errors", [])),
                    "status": "resumed-skip",
                })
                print("  SKIP: already completed (validated resume)")
                continue

            resources = {}
            mapping = {}
            seed_previous_resources(folder, old_manifest, resources, mapping)

            errors = []
            unresolved = {"items": [], "_keys": set()}
            tasks = []
            in_progress = set()
            page_errors = []

            async def capture(response):
                response_url = response.url
                resource_url = normalize(response_url)
                try:
                    status = response.status
                    if 300 <= status < 400 or status >= 400:
                        return
                    if response.request.method != "GET":
                        return
                    if resource_url in resources or resource_url in in_progress:
                        return
                    in_progress.add(resource_url)

                    headers = await response.all_headers()
                    ctype = headers.get(
                        "content-type", "application/octet-stream"
                    )

                    try:
                        body = await response.body()
                    except Exception as body_error:
                        try:
                            fallback = await context.request.get(
                                response_url,
                                timeout=25_000,
                                fail_on_status_code=False,
                            )
                            if fallback.status >= 400 or 300 <= fallback.status < 400:
                                raise RuntimeError(f"fallback HTTP {fallback.status}")
                            body = await fallback.body()
                            # APIResponse exposes headers as a property, not all_headers().
                            fallback_headers = fallback.headers
                            ctype = fallback_headers.get("content-type", ctype)
                        except Exception as fallback_error:
                            raise RuntimeError(
                                f"response body failed ({body_error}); "
                                f"fallback failed ({fallback_error})"
                            ) from fallback_error

                    if len(body) > MAX_SIZE:
                        resources[resource_url] = {
                            "url": resource_url,
                            "content_type": ctype,
                            "skipped": "size-limit",
                            "size": len(body),
                        }
                        return

                    name = filename(resource_url, ctype)
                    target = assets / name
                    target.write_bytes(body)
                    relative = str(Path("assets") / name)
                    mapping[resource_url] = relative
                    resources[resource_url] = {
                        "url": resource_url,
                        "content_type": ctype,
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
                    url,
                    wait_until="domcontentloaded",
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

            # Screenshot is optional and never makes an otherwise valid archive partial.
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
                        "error": f"full-page: {full_error}; viewport: {viewport_error}",
                    })
                    print(
                        "  Screenshot skipped:",
                        str(viewport_error).splitlines()[0][:180],
                    )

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
                offline_html = rewrite_html(
                    html, url, "index.html", mapping, unresolved
                )
                (folder / "index.html").write_text(
                    offline_html, encoding="utf-8"
                )
            except Exception as exc:
                errors.append({"stage": "html-rewrite", "error": str(exc)})

            for source_url, record in list(resources.items()):
                file_name = record.get("file")
                if not file_name:
                    continue
                file_path = folder / file_name
                ctype = record.get("content_type", "")
                if "text/css" in ctype or file_path.suffix.lower() == ".css":
                    try:
                        css = file_path.read_text(
                            encoding="utf-8", errors="replace"
                        )
                        css = rewrite_css(
                            css, source_url, file_name, mapping, unresolved
                        )
                        file_path.write_text(css, encoding="utf-8")
                    except Exception as exc:
                        errors.append({
                            "stage": "css-rewrite",
                            "url": source_url,
                            "error": str(exc),
                        })

            all_errors = list(errors) + [
                {"stage": "pageerror", "error": item}
                for item in page_errors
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

            unresolved_items = unresolved["items"]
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
                "unresolved": unresolved_items,
                "critical_unresolved_count": len(critical_items),
                "critical_unresolved": critical_items,
                "errors": all_errors,
                "offline_status": "requires-validation",
            }

            (reports / "manifest.json").write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

            component_result = {
                "slug": slug,
                "resources": len(resources),
                "bytes": manifest["resources_bytes"],
                "unresolved": len(unresolved_items),
                "critical_unresolved": len(critical_items),
                "errors": len(all_errors),
                "status": status,
            }
            report["components"].append(component_result)

            print(
                f"  Resources: {len(resources)} | "
                f"Bytes: {manifest['resources_bytes']:,} | "
                f"Unresolved: {len(unresolved_items)} "
                f"(critical: {len(critical_items)}) | "
                f"Errors: {len(all_errors)} | Status: {status}"
            )

            page.remove_listener("pageerror", on_page_error)

            report["finished"] = time.time()
            report["processed"] = len(report["components"])
            (OUT / "archive-report.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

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
