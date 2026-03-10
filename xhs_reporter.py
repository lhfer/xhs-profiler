"""
小红书用户分析 - HTML 报告生成器
使用 Jinja2 渲染交互式 HTML 报告
"""

import json
import os
from datetime import datetime

from jinja2 import Environment, FileSystemLoader, select_autoescape
from rich.console import Console

console = Console()


class XHSReporter:
    def __init__(self, template_dir: str = "templates"):
        self.template_dir = template_dir
        self.env = Environment(
            loader=FileSystemLoader(template_dir),
            autoescape=select_autoescape(["html"]),
        )
        # 注册自定义过滤器
        self.env.filters["tojson"] = lambda x: json.dumps(x, ensure_ascii=False)
        self.env.filters["confidence_color"] = self._confidence_color
        self.env.filters["confidence_label"] = self._confidence_label

    @staticmethod
    def _confidence_color(level: str) -> str:
        return {
            "high": "#22c55e",
            "medium": "#eab308",
            "low": "#9ca3af",
        }.get(level, "#9ca3af")

    @staticmethod
    def _confidence_label(level: str) -> str:
        return {
            "high": "高",
            "medium": "中",
            "low": "低",
        }.get(level, "未知")

    def _safe_get(self, data: dict, *keys, default=None):
        """安全地从嵌套 dict 取值"""
        current = data
        for key in keys:
            if isinstance(current, dict):
                current = current.get(key, default)
            else:
                return default
        return current

    def _prepare_context(self, profile, analysis, strategy, notes, favorites, meta):
        """准备模板渲染上下文，处理缺失数据"""
        has_strategy = strategy is not None and len(strategy) > 0
        has_favorites = (
            favorites is not None
            and favorites.get("visible", False)
            and len(favorites.get("items", [])) > 0
        )

        # 确保 analysis 有完整结构
        if analysis is None:
            analysis = {}

        dimensions = analysis.get("dimensions", {})

        # 提取 Big Five 数据
        big_five = self._safe_get(
            dimensions,
            "psychology",
            "big_five",
            default={
                "openness": 50,
                "conscientiousness": 50,
                "extraversion": 50,
                "agreeableness": 50,
                "neuroticism": 50,
            },
        )

        # 提取理想型雷达图数据
        ideal_type = dimensions.get("ideal_type", {})
        radar_scores = ideal_type.get(
            "radar_scores",
            {
                "aesthetic": 50,
                "cultural": 50,
                "self_expansion": 50,
                "attachment": 50,
                "growth_mindset": 50,
                "emotional_connection": 50,
            },
        )

        # 提取总览雷达图数据
        overview_radar = analysis.get(
            "overview_radar",
            {
                "openness": big_five.get("openness", 50),
                "independence": 50,
                "romanticism": 50,
                "social_influence": 50,
                "lifestyle_quality": 50,
            },
        )

        # 收藏分类统计
        fav_categories = {}
        if has_favorites:
            fav_categories = favorites.get("categories", {})

        # 笔记分类统计
        note_categories = {}
        if notes:
            for note in notes:
                cat = note.get("category", "其他")
                note_categories[cat] = note_categories.get(cat, 0) + 1

        return {
            "profile": profile or {},
            "analysis": analysis,
            "dimensions": dimensions,
            "strategy": strategy or {},
            "notes": notes or [],
            "favorites": favorites or {},
            "meta": meta or {},
            "has_strategy": has_strategy,
            "has_favorites": has_favorites,
            "big_five": big_five,
            "radar_scores": radar_scores,
            "overview_radar": overview_radar,
            "fav_categories": fav_categories,
            "note_categories": note_categories,
            "ideal_type": ideal_type,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    def generate(
        self,
        profile: dict,
        analysis: dict,
        strategy: dict | None,
        notes: list,
        favorites: dict,
        meta: dict,
        output_path: str | None = None,
    ) -> str:
        """
        生成 HTML 报告文件

        Args:
            profile: 用户基础信息
            analysis: 画像分析结果
            strategy: 追求策略（None 表示纯画像模式）
            notes: 笔记列表
            favorites: 收藏数据
            meta: 元数据
            output_path: 输出路径（None 则自动生成）

        Returns:
            生成的 HTML 文件路径
        """
        console.print("[bold #FF2442]正在生成报告...[/]")

        # 准备上下文
        context = self._prepare_context(
            profile, analysis, strategy, notes, favorites, meta
        )

        # 渲染模板
        try:
            template = self.env.get_template("report.html")
            html_content = template.render(**context)
        except Exception as e:
            console.print(f"[red]模板渲染失败: {e}[/]")
            raise

        # 确定输出路径
        if output_path is None:
            nickname = profile.get("nickname", "未知用户")
            date_str = datetime.now().strftime("%Y-%m-%d")
            has_strategy = strategy is not None and len(strategy) > 0
            suffix = "画像与追求策略" if has_strategy else "画像分析"
            filename = f"{nickname}_{suffix}_{date_str}.html"
            output_dir = meta.get("output_dir", "outputs")
            os.makedirs(output_dir, exist_ok=True)
            output_path = os.path.join(output_dir, filename)

        # 确保输出目录存在
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

        # 写入文件
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(html_content)

        file_size = os.path.getsize(output_path)
        console.print(
            f"[bold green]报告已生成: {output_path} ({file_size / 1024:.1f} KB)[/]"
        )

        return output_path
