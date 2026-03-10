"""
小红书用户主页数据采集模块

使用 async Playwright 自动化浏览器，采集用户主页资料、笔记列表、
笔记详情（含截图）、收藏内容等数据。

核心设计：
- 虚拟滚动场景下边滚边收集，通过注入 JS 收集器实现
- 所有截图保存到 data/{user_id}/ 目录，供后续多模态分析
- 自动处理登录弹窗干扰
"""

import asyncio
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import yaml
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn

console = Console()


def _load_config() -> dict:
    """从 config.yaml 加载配置，合并默认值。"""
    defaults = {
        "headless": False,
        "scroll_delay_ms": 400,
        "scroll_step_px": 500,
        "max_scroll_rounds": 500,
        "stale_threshold": 20,
        "sample_deep_read": 4,
        "screenshot_quality": 80,
    }
    config_path = Path(__file__).parent / "config.yaml"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        scraper_cfg = raw.get("scraper", {})
        defaults.update({k: v for k, v in scraper_cfg.items() if v is not None})
    return defaults


class XHSScraper:
    """小红书用户主页数据采集器。"""

    def __init__(self, config: Optional[dict] = None) -> None:
        cfg = _load_config()
        if config:
            cfg.update(config)

        self.headless: bool = cfg.get("headless", False)
        self.scroll_delay_ms: int = cfg.get("scroll_delay_ms", 400)
        self.scroll_step_px: int = cfg.get("scroll_step_px", 500)
        self.max_scroll_rounds: int = cfg.get("max_scroll_rounds", 500)
        self.stale_threshold: int = cfg.get("stale_threshold", 20)
        self.sample_deep_read: int = cfg.get("sample_deep_read", 4)
        self.screenshot_quality: int = cfg.get("screenshot_quality", 80)

        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

        self._user_id: str = "unknown"
        self._data_dir: Path = Path(__file__).parent / "data"
        self._user_dir: Path = self._data_dir

    # ------------------------------------------------------------------
    # 浏览器生命周期
    # ------------------------------------------------------------------

    async def _launch(self) -> None:
        """启动浏览器并创建页面。"""
        self._playwright = await async_playwright().start()

        user_data_dir = self._data_dir / "browser_profile"
        user_data_dir.mkdir(parents=True, exist_ok=True)

        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(user_data_dir),
            headless=self.headless,
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/123.0.0.0 Safari/537.36"
            ),
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
        )
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = await self._context.new_page()

    async def close(self) -> None:
        """关闭浏览器，释放资源。"""
        if self._context:
            await self._context.close()
        if self._playwright:
            await self._playwright.stop()
        self._context = None
        self._page = None
        self._playwright = None

    # ------------------------------------------------------------------
    # 辅助方法
    # ------------------------------------------------------------------

    def _ensure_user_dir(self) -> None:
        """确保用户数据目录存在。"""
        self._user_dir = self._data_dir / self._user_id
        self._user_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _extract_user_id(url: str) -> str:
        """从 URL 中提取用户 ID。"""
        # https://www.xiaohongshu.com/user/profile/xxxxx
        path = urlparse(url).path.rstrip("/")
        parts = path.split("/")
        for i, seg in enumerate(parts):
            if seg == "profile" and i + 1 < len(parts):
                return parts[i + 1]
        # fallback: 取最后一段
        return parts[-1] if parts else "unknown"

    async def _wait_for_load(self, timeout: int = 15000) -> None:
        """等待页面主要内容加载完成。"""
        page = self._page
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=timeout)
            # 等待常见的内容容器出现
            await page.wait_for_selector(
                "div.user-info, div[class*='user'], div.info-part, header",
                timeout=timeout,
            )
        except Exception:
            # 如果超时就继续，页面可能已经可用
            pass
        # 额外等一小段让动态内容渲染
        await asyncio.sleep(1.5)

    async def _dismiss_login_popup(self) -> None:
        """关闭小红书弹出的登录框。"""
        page = self._page
        try:
            # 尝试多种关闭按钮选择器
            close_selectors = [
                'div.login-container .close-button',
                'div[class*="login"] .close, div[class*="login"] button.close',
                'div[class*="modal"] .close-button, div[class*="modal"] [class*="close"]',
                '.overlay-close',
                'div[class*="popup"] [class*="close"]',
                'svg[class*="close"]',
                'button[aria-label="close"], button[aria-label="Close"]',
            ]
            for sel in close_selectors:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=500):
                    await btn.click()
                    console.print("[dim]  已关闭登录弹窗[/dim]")
                    await asyncio.sleep(0.5)
                    return
        except Exception:
            pass

        # fallback: 按 Escape
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
        except Exception:
            pass

    async def _take_screenshot(self, name: str, full_page: bool = False) -> str:
        """截图并保存到用户数据目录。返回文件路径。"""
        self._ensure_user_dir()
        safe_name = re.sub(r'[^\w\-.]', '_', name)
        path = self._user_dir / f"{safe_name}.png"
        await self._page.screenshot(
            path=str(path),
            full_page=full_page,
            type="png",
        )
        return str(path)

    async def _scroll_to_top(self) -> None:
        """滚动回页面顶部。"""
        await self._page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(0.5)

    async def _wait_for_manual_login(self) -> None:
        """在非 headless 模式下，若未登录则等待用户手动登录。"""
        if self.headless:
            return
        page = self._page
        # 检查是否需要登录（检测登录弹窗或重定向到登录页）
        try:
            login_indicator = page.locator(
                'div[class*="login-container"], div[class*="LoginModal"]'
            ).first
            is_visible = await login_indicator.is_visible(timeout=2000)
            if is_visible:
                console.print(
                    "\n[bold yellow]检测到需要登录，请在浏览器中手动完成登录...[/bold yellow]"
                )
                console.print("[dim]登录完成后将自动继续采集。[/dim]\n")
                # 等待登录弹窗消失，最多等 5 分钟
                for _ in range(300):
                    await asyncio.sleep(1)
                    try:
                        still_visible = await login_indicator.is_visible(timeout=500)
                        if not still_visible:
                            console.print("[green]登录成功，继续采集。[/green]\n")
                            await asyncio.sleep(2)
                            return
                    except Exception:
                        break
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 1. 采集用户资料
    # ------------------------------------------------------------------

    async def scrape_profile(self, url: str) -> dict:
        """导航到用户主页，采集基础资料信息。"""
        console.print(f"\n[bold cyan][ 采集用户资料 ][/bold cyan]  {url}")

        page = self._page
        self._user_id = self._extract_user_id(url)
        self._ensure_user_dir()

        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await self._wait_for_load()
        await self._dismiss_login_popup()
        await self._wait_for_manual_login()
        await self._dismiss_login_popup()

        # 通过 JS 一次性提取所有资料
        profile: dict = await page.evaluate(
            """
            () => {
                const getText = (selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el && el.textContent.trim()) return el.textContent.trim();
                    }
                    return '';
                };

                const getCount = (selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el) {
                            const txt = el.textContent.trim();
                            if (txt) return txt;
                        }
                    }
                    return '0';
                };

                const nickname = getText([
                    '.user-name', '.nickname', 'div[class*="name"] span',
                    'div.info-part .username', 'div[class*="user-info"] .name',
                ]);

                const xhsId = getText([
                    '.user-redId', '.red-id', 'span[class*="redId"]',
                    'div[class*="info"] .xhs-id', '.user-id',
                ]);

                const bio = getText([
                    '.user-desc', '.bio', 'div[class*="desc"]',
                    'div.info-part .desc', 'p[class*="bio"]',
                ]);

                const ipLocation = getText([
                    '.user-IP', '.ip-container', 'span[class*="location"]',
                    'span[class*="ip"]',
                ]);

                // 粉丝 / 关注 / 获赞
                const countEls = document.querySelectorAll(
                    '.data-info .count, .data-info .data-count, ' +
                    'div[class*="data"] .count, div[class*="info-part"] .count'
                );
                const counts = Array.from(countEls).map(e => e.textContent.trim());

                const labelEls = document.querySelectorAll(
                    '.data-info .label, .data-info .data-name, ' +
                    'div[class*="data"] .label, div[class*="info-part"] .label'
                );
                const labels = Array.from(labelEls).map(e => e.textContent.trim());

                let following = '0', followers = '0', likes = '0';
                for (let i = 0; i < labels.length; i++) {
                    const lb = labels[i];
                    const val = counts[i] || '0';
                    if (lb.includes('关注')) following = val;
                    else if (lb.includes('粉丝')) followers = val;
                    else if (lb.includes('赞') || lb.includes('收藏')) likes = val;
                }
                // 如果 label 没匹配上，按顺序猜测（关注 / 粉丝 / 获赞与收藏）
                if (following === '0' && followers === '0' && counts.length >= 3) {
                    following = counts[0];
                    followers = counts[1];
                    likes = counts[2];
                }

                return {
                    nickname, xhs_id: xhsId, bio, ip_location: ipLocation,
                    following, followers, likes_and_collects: likes,
                };
            }
            """
        )

        # 截取主页截图
        screenshot_path = await self._take_screenshot("profile_page", full_page=False)
        profile["screenshot"] = screenshot_path
        profile["url"] = url
        profile["user_id"] = self._user_id

        console.print(f"  昵称: [bold]{profile.get('nickname', '-')}[/bold]")
        console.print(
            f"  粉丝: {profile.get('followers', '-')}  "
            f"关注: {profile.get('following', '-')}  "
            f"获赞与收藏: {profile.get('likes_and_collects', '-')}"
        )
        console.print(f"  截图已保存: {screenshot_path}")

        return profile

    # ------------------------------------------------------------------
    # 2. 采集笔记列表（虚拟滚动）
    # ------------------------------------------------------------------

    async def scrape_note_list(self) -> list[dict]:
        """在用户主页笔记 tab 下，自动滚动收集所有笔记。"""
        console.print("\n[bold cyan][ 采集笔记列表 ][/bold cyan]")
        page = self._page

        # 确保在笔记 tab
        try:
            note_tab = page.locator(
                'div[class*="tab"] div:has-text("笔记"), '
                'div[class*="tabs"] span:has-text("笔记"), '
                'a[class*="tab"]:has-text("笔记")'
            ).first
            if await note_tab.is_visible(timeout=3000):
                await note_tab.click()
                await asyncio.sleep(1)
        except Exception:
            pass

        await self._scroll_to_top()
        await self._dismiss_login_popup()

        # 注入 JS 自动滚动收集器
        scroll_js = f"""
        () => {{
            window._noteCollector = {{ notes: new Map(), scanCount: 0 }};

            function collectNotes() {{
                const sections = document.querySelectorAll(
                    'section.note-item, section[class*="note"], div[class*="note-item"], a[class*="note"]'
                );
                sections.forEach(s => {{
                    const titleEl = s.querySelector(
                        '.title span, a .title span, .note-title, span[class*="title"], .desc'
                    );
                    const likeEl = s.querySelector(
                        '.like-wrapper .count, .engagement .count, span[class*="like"], span[class*="count"]'
                    );
                    if (titleEl) {{
                        const title = titleEl.textContent.trim();
                        if (!title) return;
                        const likes = likeEl ? likeEl.textContent.trim() : '0';
                        const key = title.substring(0, 30);
                        if (!window._noteCollector.notes.has(key)) {{
                            const link = s.closest('a') || s.querySelector('a');
                            const href = link ? link.href : '';
                            window._noteCollector.notes.set(key, {{ title, likes, href }});
                        }}
                    }}
                }});
                window._noteCollector.scanCount = window._noteCollector.notes.size;
            }}

            async function autoScrollCollect() {{
                window._scrollDone = false;
                let prevCount = 0, sameStreak = 0;
                for (let i = 0; i < {self.max_scroll_rounds}; i++) {{
                    collectNotes();
                    window.scrollBy(0, {self.scroll_step_px});
                    await new Promise(r => setTimeout(r, {self.scroll_delay_ms}));
                    const current = window._noteCollector.notes.size;
                    if (current === prevCount) {{
                        sameStreak++;
                        if (sameStreak > {self.stale_threshold}) break;
                    }} else {{
                        sameStreak = 0;
                    }}
                    prevCount = current;
                }}
                window._scrollDone = true;
            }}

            autoScrollCollect();
        }}
        """

        await page.evaluate(scroll_js)

        # 轮询等待滚动完成
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("滚动扫描笔记中...", total=None)

            while True:
                done = await page.evaluate("() => window._scrollDone === true")
                count = await page.evaluate(
                    "() => window._noteCollector ? window._noteCollector.scanCount : 0"
                )
                progress.update(task, description=f"滚动扫描笔记中... 已发现 {count} 条")
                if done:
                    break
                await asyncio.sleep(1)

        # 分批提取数据
        total = await page.evaluate(
            "() => window._noteCollector.notes.size"
        )
        console.print(f"  扫描完成，共发现 [bold]{total}[/bold] 条笔记")

        notes: list[dict] = []
        batch_size = 100
        extracted = 0
        while extracted < total:
            batch = await page.evaluate(
                f"""
                () => {{
                    const all = Array.from(window._noteCollector.notes.values());
                    return all.slice({extracted}, {extracted + batch_size});
                }}
                """
            )
            if not batch:
                break
            notes.extend(batch)
            extracted += len(batch)

        console.print(f"  已提取 [bold]{len(notes)}[/bold] 条笔记数据")
        return notes

    # ------------------------------------------------------------------
    # 3. 精读笔记详情
    # ------------------------------------------------------------------

    def _select_sample_notes(
        self, note_list: list[dict], sample_count: int = 4
    ) -> list[dict]:
        """从笔记列表中按策略选取精读样本。"""
        if not note_list:
            return []
        if len(note_list) <= sample_count:
            return list(note_list)

        selected: dict[str, dict] = {}

        # 最新1条 (列表第一条)
        selected["latest"] = note_list[0]

        # 互动最高1条
        def _parse_likes(n: dict) -> int:
            raw = n.get("likes", "0")
            raw = raw.replace(",", "").strip()
            multiplier = 1
            if raw.endswith("万"):
                raw = raw[:-1]
                multiplier = 10000
            try:
                return int(float(raw) * multiplier)
            except (ValueError, TypeError):
                return 0

        most_popular = max(note_list, key=_parse_likes)
        selected["popular"] = most_popular

        # 标题最个人化（最长标题近似）
        longest_title = max(note_list, key=lambda n: len(n.get("title", "")))
        selected["personal"] = longest_title

        # 最早期1条（列表末尾）
        selected["earliest"] = note_list[-1]

        # 去重并补足
        unique: list[dict] = []
        seen_keys: set[str] = set()
        for n in selected.values():
            key = n.get("title", "")[:30]
            if key not in seen_keys:
                seen_keys.add(key)
                unique.append(n)
        # 如果去重后不足 sample_count，从列表中补充
        for n in note_list:
            if len(unique) >= sample_count:
                break
            key = n.get("title", "")[:30]
            if key not in seen_keys:
                seen_keys.add(key)
                unique.append(n)

        return unique[:sample_count]

    async def deep_read_notes(
        self,
        note_list: list[dict],
        sample_count: int = 4,
    ) -> list[dict]:
        """对选取的笔记进行精读，提取详细内容和截图。"""
        samples = self._select_sample_notes(note_list, sample_count)
        if not samples:
            console.print("[yellow]  没有可精读的笔记[/yellow]")
            return []

        console.print(
            f"\n[bold cyan][ 精读笔记详情 ][/bold cyan]  "
            f"共 {len(samples)} 条"
        )

        page = self._page
        profile_url = page.url  # 记住主页 URL 以便返回
        results: list[dict] = []

        for idx, note in enumerate(samples, 1):
            href = note.get("href", "")
            title = note.get("title", "未知标题")
            console.print(f"\n  [{idx}/{len(samples)}] [bold]{title[:50]}[/bold]")

            if not href:
                console.print("    [yellow]无链接，跳过[/yellow]")
                results.append({"title": title, "error": "no_href"})
                continue

            # 导航到笔记详情页
            try:
                await page.goto(href, wait_until="domcontentloaded", timeout=20000)
                await self._wait_for_load(timeout=10000)
                await self._dismiss_login_popup()
                await asyncio.sleep(1)
            except Exception as e:
                console.print(f"    [red]加载失败: {e}[/red]")
                results.append({"title": title, "error": str(e)})
                await page.goto(profile_url, wait_until="domcontentloaded")
                await self._wait_for_load()
                continue

            # 提取笔记详情
            detail: dict = await page.evaluate(
                """
                () => {
                    const getText = (sels) => {
                        for (const s of sels) {
                            const el = document.querySelector(s);
                            if (el) {
                                const t = el.innerText || el.textContent || '';
                                if (t.trim()) return t.trim();
                            }
                        }
                        return '';
                    };

                    const content = getText([
                        '#detail-desc', 'div[class*="content"] .desc',
                        'div[class*="note-content"]', 'div.content .note-text',
                        'div[class*="detail"] .desc', 'span[class*="note-text"]',
                    ]);

                    const title = getText([
                        '#detail-title', 'div[class*="title"]',
                        'div.content .title', 'h1',
                    ]);

                    // 标签
                    const tagEls = document.querySelectorAll(
                        'a.tag, a[class*="tag"], span[class*="tag"] a, #detail-desc a[href*="search"]'
                    );
                    const tags = Array.from(tagEls)
                        .map(e => e.textContent.trim())
                        .filter(t => t.startsWith('#'))
                        .map(t => t.replace(/^#+/, ''));

                    // 发布日期
                    const date = getText([
                        'span[class*="date"], span[class*="time"]',
                        'div[class*="date"], div[class*="time"]',
                        '.publish-date', '.note-date',
                    ]);

                    // 互动数据
                    const getLikeCount = (sels) => {
                        for (const s of sels) {
                            const el = document.querySelector(s);
                            if (el) {
                                const t = el.textContent.trim();
                                if (t && t !== '点赞' && t !== '收藏' && t !== '评论') return t;
                            }
                        }
                        return '0';
                    };

                    const likes = getLikeCount([
                        'span[class*="like"] .count', '.like-wrapper .count',
                        'span[class*="like-count"]',
                    ]);
                    const collects = getLikeCount([
                        'span[class*="collect"] .count', '.collect-wrapper .count',
                        'span[class*="collect-count"]',
                    ]);
                    const commentsCount = getLikeCount([
                        'span[class*="chat"] .count', '.comment-wrapper .count',
                        'span[class*="comment-count"]',
                    ]);

                    // 前20条评论
                    const commentEls = document.querySelectorAll(
                        'div[class*="comment"] .content, div[class*="comment-item"]'
                    );
                    const comments = Array.from(commentEls).slice(0, 20).map(el => {
                        const authorEl = el.querySelector(
                            '.author, .name, span[class*="name"], a[class*="name"]'
                        );
                        const textEl = el.querySelector(
                            '.text, .note-text, p, span[class*="content"]'
                        );
                        return {
                            author: authorEl ? authorEl.textContent.trim() : '',
                            text: textEl ? textEl.textContent.trim()
                                         : el.innerText?.trim().substring(0, 200) || '',
                        };
                    }).filter(c => c.text);

                    return {
                        title: title || '',
                        content: content || '',
                        tags,
                        date: date || '',
                        likes,
                        collects,
                        comments_count: commentsCount,
                        comments,
                    };
                }
                """
            )

            # 截取笔记页面整体截图（包含图片，对多模态分析至关重要）
            screenshots: list[str] = []
            safe_title = re.sub(r'[^\w]', '_', title[:30])
            note_screenshot = await self._take_screenshot(
                f"note_{idx}_{safe_title}", full_page=True
            )
            screenshots.append(note_screenshot)
            console.print(f"    截图: {note_screenshot}")

            # 截取笔记中的每张图片
            image_screenshots: list[str] = []
            try:
                image_locators = page.locator(
                    'div[class*="slide"] img, div[class*="carousel"] img, '
                    'div[class*="image"] img, div[class*="swiper"] img, '
                    'div[class*="note-content"] img'
                )
                img_count = await image_locators.count()
                for i in range(min(img_count, 20)):  # 最多截20张图
                    try:
                        img_el = image_locators.nth(i)
                        if await img_el.is_visible(timeout=1000):
                            img_path = (
                                self._user_dir
                                / f"note_{idx}_{safe_title}_img_{i}.png"
                            )
                            await img_el.screenshot(path=str(img_path))
                            image_screenshots.append(str(img_path))
                    except Exception:
                        continue
                if image_screenshots:
                    console.print(f"    图片截图: {len(image_screenshots)} 张")
            except Exception:
                pass

            detail["screenshots"] = screenshots
            detail["image_screenshots"] = image_screenshots
            detail["href"] = href
            # 用详情页的标题覆盖，如果为空则保留列表标题
            if not detail["title"]:
                detail["title"] = title

            results.append(detail)

            # 返回主页
            try:
                await page.goto(profile_url, wait_until="domcontentloaded", timeout=15000)
                await self._wait_for_load(timeout=8000)
                await self._dismiss_login_popup()
            except Exception:
                pass

        return results

    # ------------------------------------------------------------------
    # 4. 采集收藏
    # ------------------------------------------------------------------

    async def scrape_favorites(self) -> dict:
        """点击主页收藏 tab，采集收藏内容。"""
        console.print("\n[bold cyan][ 采集收藏内容 ][/bold cyan]")
        page = self._page

        # 点击收藏 tab
        try:
            fav_tab = page.locator(
                'div[class*="tab"] div:has-text("收藏"), '
                'div[class*="tabs"] span:has-text("收藏"), '
                'a[class*="tab"]:has-text("收藏")'
            ).first
            if await fav_tab.is_visible(timeout=3000):
                await fav_tab.click()
                await asyncio.sleep(1.5)
            else:
                console.print("  [yellow]未找到收藏 tab[/yellow]")
                return {"visible": False, "items": [], "total_count": 0}
        except Exception:
            console.print("  [yellow]无法切换到收藏 tab[/yellow]")
            return {"visible": False, "items": [], "total_count": 0}

        await self._dismiss_login_popup()

        # 检查是否为私密收藏
        try:
            private_indicator = page.locator(
                'div:has-text("私密"), div:has-text("仅自己可见"), '
                'div[class*="private"], div[class*="empty"]'
            ).first
            is_private = await private_indicator.is_visible(timeout=2000)
            if is_private:
                text = await private_indicator.inner_text()
                if "私密" in text or "仅自己可见" in text:
                    console.print("  [yellow]收藏为私密状态，不可见[/yellow]")
                    return {"visible": False, "items": [], "total_count": 0}
        except Exception:
            pass

        await self._scroll_to_top()

        # 注入收藏收集器（用不同变量名避免冲突）
        fav_scroll_js = f"""
        () => {{
            window._favCollector = {{ notes: new Map(), scanCount: 0 }};

            function collectFavs() {{
                const sections = document.querySelectorAll(
                    'section.note-item, section[class*="note"], div[class*="note-item"], a[class*="note"]'
                );
                sections.forEach(s => {{
                    const titleEl = s.querySelector(
                        '.title span, a .title span, .note-title, span[class*="title"], .desc'
                    );
                    const authorEl = s.querySelector(
                        '.author, .name, span[class*="author"], span[class*="name"]'
                    );
                    const likeEl = s.querySelector(
                        '.like-wrapper .count, .engagement .count, span[class*="like"], span[class*="count"]'
                    );
                    if (titleEl) {{
                        const title = titleEl.textContent.trim();
                        if (!title) return;
                        const author = authorEl ? authorEl.textContent.trim() : '';
                        const likes = likeEl ? likeEl.textContent.trim() : '0';
                        const key = title.substring(0, 30);
                        if (!window._favCollector.notes.has(key)) {{
                            window._favCollector.notes.set(key, {{ title, author, likes }});
                        }}
                    }}
                }});
                window._favCollector.scanCount = window._favCollector.notes.size;
            }}

            async function autoScrollCollectFav() {{
                window._favScrollDone = false;
                let prevCount = 0, sameStreak = 0;
                for (let i = 0; i < {self.max_scroll_rounds}; i++) {{
                    collectFavs();
                    window.scrollBy(0, {self.scroll_step_px});
                    await new Promise(r => setTimeout(r, {self.scroll_delay_ms}));
                    const current = window._favCollector.notes.size;
                    if (current === prevCount) {{
                        sameStreak++;
                        if (sameStreak > {self.stale_threshold}) break;
                    }} else {{
                        sameStreak = 0;
                    }}
                    prevCount = current;
                }}
                window._favScrollDone = true;
            }}

            autoScrollCollectFav();
        }}
        """

        await page.evaluate(fav_scroll_js)

        # 轮询等待
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("滚动扫描收藏中...", total=None)

            while True:
                done = await page.evaluate("() => window._favScrollDone === true")
                count = await page.evaluate(
                    "() => window._favCollector ? window._favCollector.scanCount : 0"
                )
                progress.update(task, description=f"滚动扫描收藏中... 已发现 {count} 条")
                if done:
                    break
                await asyncio.sleep(1)

        # 提取收藏数据
        total = await page.evaluate("() => window._favCollector.notes.size")
        items: list[dict] = []
        batch_size = 100
        extracted = 0
        while extracted < total:
            batch = await page.evaluate(
                f"""
                () => {{
                    const all = Array.from(window._favCollector.notes.values());
                    return all.slice({extracted}, {extracted + batch_size});
                }}
                """
            )
            if not batch:
                break
            items.extend(batch)
            extracted += len(batch)

        console.print(f"  收藏共 [bold]{len(items)}[/bold] 条")

        # 切回笔记 tab
        try:
            note_tab = page.locator(
                'div[class*="tab"] div:has-text("笔记"), '
                'div[class*="tabs"] span:has-text("笔记"), '
                'a[class*="tab"]:has-text("笔记")'
            ).first
            if await note_tab.is_visible(timeout=2000):
                await note_tab.click()
                await asyncio.sleep(1)
        except Exception:
            pass

        return {
            "visible": True,
            "items": items,
            "total_count": len(items),
        }

    # ------------------------------------------------------------------
    # 6. 综合采集入口
    # ------------------------------------------------------------------

    async def run(self, url: str) -> dict:
        """完整采集流程：资料 -> 笔记列表 -> 精读 -> 收藏。"""
        start_time = time.time()
        console.print(
            "\n[bold green]========================================[/bold green]"
        )
        console.print("[bold green]  小红书用户数据采集开始[/bold green]")
        console.print(
            "[bold green]========================================[/bold green]\n"
        )

        await self._launch()

        try:
            # 1) 用户资料
            profile = await self.scrape_profile(url)

            # 2) 笔记列表
            notes = await self.scrape_note_list()

            # 3) 精读笔记
            deep_reads = await self.deep_read_notes(notes, self.sample_deep_read)

            # 4) 收藏
            # 先回到主页
            await self._page.goto(url, wait_until="domcontentloaded", timeout=15000)
            await self._wait_for_load()
            await self._dismiss_login_popup()
            favorites = await self.scrape_favorites()

            elapsed = time.time() - start_time

            result = {
                "profile": profile,
                "notes": notes,
                "deep_reads": deep_reads,
                "favorites": favorites,
                "meta": {
                    "scraped_at": datetime.now().isoformat(),
                    "elapsed_seconds": round(elapsed, 1),
                    "total_notes": len(notes),
                    "scanned_notes": len(notes),
                    "deep_read_count": len(deep_reads),
                    "favorites_visible": favorites.get("visible", False),
                    "favorites_count": favorites.get("total_count", 0),
                },
            }

            # 保存原始数据到 JSON
            self._ensure_user_dir()
            json_path = self._user_dir / "raw_data.json"
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)

            console.print(
                f"\n[bold green]========================================[/bold green]"
            )
            console.print(
                f"[bold green]  采集完成  "
                f"耗时 {elapsed:.1f}s[/bold green]"
            )
            console.print(
                f"  笔记 {len(notes)} 条 | "
                f"精读 {len(deep_reads)} 条 | "
                f"收藏 {favorites.get('total_count', 0)} 条"
            )
            console.print(f"  数据已保存: {json_path}")
            console.print(
                f"[bold green]========================================[/bold green]\n"
            )

            return result

        finally:
            await self.close()


# ------------------------------------------------------------------
# CLI 快捷入口
# ------------------------------------------------------------------

async def main() -> None:
    """命令行快捷入口。"""
    import sys

    if len(sys.argv) < 2:
        console.print(
            "[bold red]用法: python xhs_scraper.py <小红书用户主页URL>[/bold red]"
        )
        console.print(
            "  示例: python xhs_scraper.py "
            "https://www.xiaohongshu.com/user/profile/xxxxxx"
        )
        sys.exit(1)

    url = sys.argv[1]
    scraper = XHSScraper()
    result = await scraper.run(url)
    console.print(f"\n共采集笔记 {result['meta']['total_notes']} 条")


if __name__ == "__main__":
    asyncio.run(main())
