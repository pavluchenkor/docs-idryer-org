"""SEO-постобработка sitemap.xml и языковых ссылок в HTML.

Material генерирует sitemap с двумя дефектами, из-за которых Google
недооценивает сайт (проверено по Search Console 2026-09-07):

1. lastmod у ВСЕХ страниц = дата сборки. Сборка идёт на каждый пуш в любой
   из продуктовых репо, то есть сайт сообщает «все 2245 страниц изменились
   сегодня» по нескольку раз в день. Google использует lastmod, только если
   он «consistently and verifiably accurate», иначе перестаёт ему доверять.
   Берём mtime исходного .md: rebuild.sh обновляет sparse-клоны через
   `git reset --hard` и копирует их `cp -a`, поэтому mtime меняется только
   у реально изменившихся файлов.

2. changefreq=daily на всех страницах — Google этот тег игнорирует
   (документировано), лишний шум в 2245 строк.

Плюс из sitemap убираются служебные страницы (404, not-found, img):
в sitemap кладут только канонические URL, которые нужны в выдаче.

Отдельно чинятся hreflang в HTML: mkdocs-static-i18n пишет их
относительными (`href="/en/"`), а спецификация Google требует
полных URL — «including the transport method», иначе аннотации
игнорируются. В sitemap они уже абсолютные, HTML приводим к тому же виду
и добавляем x-default.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
from datetime import date, datetime, timezone

log = logging.getLogger("mkdocs.hooks.seo_sitemap")

# url страницы (как в mkdocs, без ведущего слэша) -> абсолютный путь исходника.
# Копится по всем языкам: i18n вызывает on_files для каждой локали отдельно.
_URL_TO_SRC: dict[str, str] = {}

# Служебные страницы, которым нечего делать в поиске.
_EXCLUDE_RE = re.compile(r"(?:^|/)(?:404|not-found|img)/$")

_LANGS = ("en", "de", "fr", "es", "cs", "ja", "pt", "pt-BR", "zh", "zh-Hant")


def on_files(files, config):
    for f in files:
        if f.is_documentation_page() and f.abs_src_path:
            _URL_TO_SRC[f.url] = f.abs_src_path
    return files


def _lastmod_for(url_path: str, fallback: str) -> str:
    """Дата последнего изменения исходника страницы (YYYY-MM-DD)."""
    src = _URL_TO_SRC.get(url_path)
    if not src:
        return fallback
    try:
        ts = os.path.getmtime(src)
    except OSError:
        return fallback
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _rewrite_sitemap(site_dir: str, site_url: str) -> None:
    path = os.path.join(site_dir, "sitemap.xml")
    if not os.path.exists(path):
        log.warning("seo_sitemap: %s не найден, пропуск", path)
        return

    with open(path, encoding="utf-8") as fh:
        xml = fh.read()

    today = date.today().strftime("%Y-%m-%d")
    base = site_url.rstrip("/") + "/"
    kept, dropped, dated = [], 0, 0

    for block in re.findall(r"[ \t]*<url>.*?</url>\s*", xml, re.S):
        loc_match = re.search(r"<loc>\s*([^<]+?)\s*</loc>", block)
        if not loc_match:
            continue
        loc = loc_match.group(1)
        url_path = loc[len(base):] if loc.startswith(base) else loc

        if _EXCLUDE_RE.search("/" + url_path):
            dropped += 1
            continue

        # changefreq Google игнорирует — выкидываем вместе с пустой строкой.
        block = re.sub(r"[ \t]*<changefreq>[^<]*</changefreq>[ \t]*\n?", "", block)

        lastmod = _lastmod_for(url_path, today)
        if lastmod != today:
            dated += 1
        block = re.sub(
            r"<lastmod>[^<]*</lastmod>",
            f"<lastmod>{lastmod}</lastmod>",
            block,
        )

        # x-default — запасная версия для нераспознанных языков.
        # Ведёт на русскую (дефолтную) версию из уже готовых аннотаций.
        if "x-default" not in block:
            ru = re.search(
                r'<xhtml:link rel="alternate" hreflang="ru" href="([^"]+)"\s*/>',
                block,
            )
            if ru:
                xdef = (
                    '<xhtml:link rel="alternate" hreflang="x-default" '
                    f'href="{ru.group(1)}"/>'
                )
                block = block.replace("</url>", f"    {xdef}\n    </url>")

        kept.append(block)

    header = xml.split("<url>", 1)[0].rstrip() if "<url>" in xml else xml
    new_xml = header + "\n" + "".join(kept) + "</urlset>"

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new_xml)

    gz = path + ".gz"
    if os.path.exists(gz):
        # mtime=0 — чтобы .gz не менялся при каждой сборке без изменений.
        with gzip.GzipFile(gz, "wb", mtime=0) as fh:
            fh.write(new_xml.encode("utf-8"))

    log.info(
        "seo_sitemap: %d URL в sitemap, %d служебных убрано, "
        "%d получили реальную дату изменения",
        len(kept), dropped, dated,
    )


def _fix_html_hreflang(site_dir: str, site_url: str) -> None:
    base = site_url.rstrip("/")
    link_re = re.compile(
        r'<link rel="alternate" href="(/[^"]*)" hreflang="([^"]+)"\s*/?>'
    )
    ru_re = re.compile(
        r'<link rel="alternate" href="([^"]+)" hreflang="ru"\s*/?>'
    )
    patched = 0

    for root, _dirs, names in os.walk(site_dir):
        for name in names:
            if not name.endswith(".html"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8") as fh:
                html = fh.read()
            if 'rel="alternate"' not in html or "hreflang" not in html:
                continue

            new_html = link_re.sub(
                lambda m: f'<link rel="alternate" href="{base}{m.group(1)}" '
                          f'hreflang="{m.group(2)}">',
                html,
            )
            if "x-default" not in new_html:
                ru = ru_re.search(new_html)
                if ru:
                    new_html = new_html.replace(
                        ru.group(0),
                        ru.group(0)
                        + f'\n    <link rel="alternate" href="{ru.group(1)}" '
                          'hreflang="x-default">',
                        1,
                    )
            if new_html != html:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(new_html)
                patched += 1

    log.info("seo_sitemap: hreflang приведён к абсолютным URL в %d файлах", patched)


def on_post_build(config):
    site_dir = config["site_dir"]
    site_url = config.get("site_url") or ""
    if not site_url:
        log.warning("seo_sitemap: site_url не задан, пропуск")
        return
    _rewrite_sitemap(site_dir, site_url)
    _fix_html_hreflang(site_dir, site_url)
