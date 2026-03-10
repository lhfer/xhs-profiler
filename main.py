#!/usr/bin/env python3
"""
小红书用户深度画像 & 追求策略分析工具

通用版本 - 支持任意多模态 LLM (GPT-4o, Claude, Gemini, 本地模型等)
数据采集: Playwright 自动化浏览器
图文分析: LiteLLM 统一接口调用任意多模态 LLM

用法:
    python main.py "https://www.xiaohongshu.com/user/profile/xxxxx"
    python main.py "链接" --model gpt-4o
    python main.py "链接" --model claude-sonnet-4-6
    python main.py "链接" --model gemini/gemini-2.0-flash
    python main.py "链接" --profile-only  # 纯画像模式，不生成追求策略
"""

import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import click
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()

# 项目根目录
BASE_DIR = Path(__file__).parent


def load_config(config_path: str = None) -> dict:
    """加载配置文件"""
    if config_path is None:
        config_path = BASE_DIR / "config.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def setup_api_keys(config: dict):
    """从配置文件设置 API key 环境变量（如果未通过环境变量设置）"""
    key_map = {
        "openai_api_key": "OPENAI_API_KEY",
        "anthropic_api_key": "ANTHROPIC_API_KEY",
        "gemini_api_key": "GEMINI_API_KEY",
    }
    for config_key, env_key in key_map.items():
        if config_key in config and not os.environ.get(env_key):
            os.environ[env_key] = config[config_key]


def print_banner():
    """打印启动横幅"""
    banner = """
[bold #FF2442]╔══════════════════════════════════════════════╗
║   小红书用户深度画像 & 追求策略分析工具       ║
║   通用版 - 支持任意多模态 LLM                 ║
╚══════════════════════════════════════════════╝[/]
"""
    console.print(banner)


def print_scrape_report(meta: dict):
    """打印采集报告"""
    table = Table(title="数据采集报告", border_style="#FF2442")
    table.add_column("项目", style="bold")
    table.add_column("数据", style="cyan")

    table.add_row("笔记总数", str(meta.get("total_notes", "未知")))
    table.add_row("列表扫描", f"{meta.get('scanned_notes', 0)} 条")
    table.add_row("精读深度", f"{meta.get('deep_read_count', 0)} 条")
    fav_status = "可见" if meta.get("favorites_visible") else "不可见/私密"
    table.add_row("收藏夹", f"{fav_status} ({meta.get('favorites_count', 0)} 条)")
    table.add_row("采集时间", meta.get("scraped_at", "未知"))

    console.print(table)


async def run_pipeline(
    url: str,
    model: str,
    config: dict,
    profile_only: bool = False,
    output_path: str = None,
):
    """运行完整分析流水线"""
    from xhs_analyzer import XHSAnalyzer
    from xhs_reporter import XHSReporter
    from xhs_scraper import XHSScraper

    # ─── Phase 1: 数据采集 ───
    console.print(
        Panel("[bold]Phase 1: 数据采集[/]\n使用 Playwright 自动化浏览器采集数据", border_style="#FF2442")
    )

    scraper_config = config.get("scraper", {})
    scraper = XHSScraper(config=scraper_config, data_dir=str(BASE_DIR / "data"))

    try:
        scraped_data = await scraper.run(url)
    finally:
        await scraper.close()

    # 打印采集报告
    print_scrape_report(scraped_data.get("meta", {}))

    # 保存原始数据
    raw_data_path = BASE_DIR / "data" / "latest_scrape.json"

    # 序列化时过滤掉不可序列化的内容
    def serialize(obj):
        if isinstance(obj, datetime):
            return obj.isoformat()
        if isinstance(obj, Path):
            return str(obj)
        return str(obj)

    with open(raw_data_path, "w", encoding="utf-8") as f:
        json.dump(scraped_data, f, ensure_ascii=False, indent=2, default=serialize)
    console.print(f"[dim]原始数据已保存: {raw_data_path}[/]")

    # ─── Phase 2: 画像分析 ───
    console.print(
        Panel(
            f"[bold]Phase 2: 画像分析[/]\n使用 {model} 进行多模态图文分析",
            border_style="#FF2442",
        )
    )

    analyzer_config = config.get("analyzer", {})
    analyzer = XHSAnalyzer(
        model=model, config=analyzer_config, prompts_dir=str(BASE_DIR / "prompts")
    )

    analysis_result = await analyzer.run(
        scraped_data, include_strategy=not profile_only
    )

    profile_analysis = analysis_result.get("profile_analysis", {})
    strategy = analysis_result.get("strategy") if not profile_only else None

    # ─── Phase 3: 报告生成 ───
    console.print(
        Panel("[bold]Phase 3: 报告生成[/]\n生成交互式 HTML 报告", border_style="#FF2442")
    )

    reporter = XHSReporter(template_dir=str(BASE_DIR / "templates"))

    output_dir = config.get("output", {}).get("dir", "outputs")
    full_output_dir = str(BASE_DIR / output_dir)

    meta = scraped_data.get("meta", {})
    meta["output_dir"] = full_output_dir
    meta["model"] = model
    meta["analyzed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    report_path = reporter.generate(
        profile=scraped_data.get("profile", {}),
        analysis=profile_analysis,
        strategy=strategy,
        notes=scraped_data.get("notes", []),
        favorites=scraped_data.get("favorites", {}),
        meta=meta,
        output_path=output_path,
    )

    # ─── 完成 ───
    console.print()
    console.print(
        Panel(
            f"[bold green]分析完成！[/]\n\n"
            f"报告路径: [link file://{report_path}]{report_path}[/link]\n"
            f"使用模型: {model}\n"
            f"分析模式: {'纯画像' if profile_only else '画像 + 追求策略'}",
            title="完成",
            border_style="green",
        )
    )

    return report_path


@click.command()
@click.argument("url")
@click.option("--model", "-m", default=None, help="LLM 模型名称 (默认读取 config.yaml)")
@click.option("--config", "-c", "config_path", default=None, help="配置文件路径")
@click.option("--profile-only", "-p", is_flag=True, help="纯画像模式（不生成追求策略）")
@click.option("--output", "-o", "output_path", default=None, help="输出文件路径")
@click.option("--headless", is_flag=True, help="无头模式（无浏览器窗口）")
def main(url, model, config_path, profile_only, output_path, headless):
    """小红书用户深度画像 & 追求策略分析工具

    URL: 小红书用户主页链接
    """
    print_banner()

    # 加载配置
    config = load_config(config_path)

    # 命令行参数覆盖配置文件
    if model is None:
        model = config.get("model", "gpt-4o")

    if headless:
        config.setdefault("scraper", {})["headless"] = True

    # 设置 API keys
    setup_api_keys(config)

    # 验证 URL
    if "xiaohongshu.com" not in url and "xhslink.com" not in url:
        console.print("[yellow]警告: URL 不像是小红书链接，继续尝试...[/]")

    console.print(f"[bold]目标: [#FF2442]{url}[/][/]")
    console.print(f"[bold]模型: [cyan]{model}[/][/]")
    console.print(f"[bold]模式: [cyan]{'纯画像' if profile_only else '画像 + 追求策略'}[/][/]")
    console.print()

    # 提醒登录
    if not config.get("scraper", {}).get("headless", False):
        console.print(
            Panel(
                "[bold yellow]提醒：为了获得最好的分析效果，请确保浏览器已登录小红书。[/]\n"
                "首次运行时浏览器会打开，请先手动登录小红书，然后回到终端按 Enter 继续。",
                border_style="yellow",
            )
        )

    # 运行分析流水线
    try:
        report_path = asyncio.run(
            run_pipeline(url, model, config, profile_only, output_path)
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]用户中断[/]")
        sys.exit(1)
    except Exception as e:
        console.print(f"\n[bold red]错误: {e}[/]")
        console.print("[dim]完整错误信息:[/]")
        console.print_exception()
        sys.exit(1)


if __name__ == "__main__":
    main()
