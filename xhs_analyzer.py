"""
小红书用户分析模块

使用 LiteLLM 统一接口调用任意多模态 LLM API，
对采集到的图文数据进行用户画像分析和追求策略生成。
"""

import base64
import json
import mimetypes
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import litellm
from PIL import Image
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn

console = Console()

# 图片尺寸上限，超过则等比缩放以节省 token
MAX_IMAGE_WIDTH = 1920
# 单次请求最大图片数
BATCH_IMAGE_LIMIT = 20


class XHSAnalyzer:
    """小红书用户多维度画像分析器。

    通过 LiteLLM 统一接口，将采集到的文字与截图数据
    发送给多模态 LLM 进行深度分析。

    Args:
        model: LiteLLM 模型标识，如 "gpt-4o", "claude-sonnet-4-6" 等。
        config: 配置字典，可包含 max_tokens, temperature 等参数。
        prompts_dir: prompt 模板文件目录路径。
    """

    def __init__(
        self,
        model: str,
        config: dict[str, Any],
        prompts_dir: str = "prompts",
    ) -> None:
        self.model = model
        self.config = config
        self.prompts_dir = prompts_dir

        # 从 config 中提取常用参数，提供合理默认值
        self.max_tokens: int = config.get("max_tokens", 4096)
        self.temperature: float = config.get("temperature", 0.7)

    # ------------------------------------------------------------------
    # 内部工具方法
    # ------------------------------------------------------------------

    def _call_llm(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int | None = None,
    ) -> str:
        """封装 litellm.completion 调用，带统一错误处理与重试。

        最多重试 3 次，每次重试间隔按指数退避递增。

        Args:
            messages: 标准 OpenAI 格式的消息列表。
            max_tokens: 本次调用的 max_tokens，不传则使用实例默认值。

        Returns:
            LLM 返回的文本内容。

        Raises:
            RuntimeError: 三次重试均失败后抛出。
        """
        tokens = max_tokens or self.max_tokens
        last_error: Exception | None = None

        for attempt in range(1, 4):
            try:
                response = litellm.completion(
                    model=self.model,
                    messages=messages,
                    max_tokens=tokens,
                    temperature=self.temperature,
                )
                content = response.choices[0].message.content
                if content is None:
                    raise ValueError("LLM returned empty content")
                return content.strip()

            except Exception as exc:
                last_error = exc
                wait = 2 ** attempt  # 2, 4, 8 秒
                console.print(
                    f"[yellow]LLM 调用失败 (第 {attempt}/3 次): {exc}，"
                    f"{wait}s 后重试...[/yellow]"
                )
                time.sleep(wait)

        raise RuntimeError(
            f"LLM 调用在 3 次重试后仍然失败: {last_error}"
        ) from last_error

    def _build_image_message(
        self,
        image_paths: list[str],
    ) -> list[dict[str, Any]]:
        """将图片文件列表转换为 LiteLLM 多模态 content blocks。

        每张图片会被：
        1. 检查宽度，超过 MAX_IMAGE_WIDTH 则等比缩放；
        2. 转为 PNG 格式的 base64 字符串；
        3. 包装成 ``{"type": "image_url", ...}`` 结构。

        Args:
            image_paths: 图片文件绝对 / 相对路径列表。

        Returns:
            可直接拼入 message content 数组的 image block 列表。
        """
        blocks: list[dict[str, Any]] = []

        for path in image_paths:
            if not os.path.isfile(path):
                console.print(f"[dim]跳过不存在的图片: {path}[/dim]")
                continue

            try:
                img = Image.open(path)

                # 超宽缩放
                if img.width > MAX_IMAGE_WIDTH:
                    ratio = MAX_IMAGE_WIDTH / img.width
                    new_size = (MAX_IMAGE_WIDTH, int(img.height * ratio))
                    img = img.resize(new_size, Image.LANCZOS)

                # 统一转 RGB（处理 RGBA / P 模式等）
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")

                # 根据原始文件类型选择编码格式
                mime = mimetypes.guess_type(path)[0] or "image/png"
                if mime not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                    mime = "image/png"
                fmt = mime.split("/")[1].upper()
                if fmt == "JPG":
                    fmt = "JPEG"

                import io

                buf = io.BytesIO()
                save_kwargs: dict[str, Any] = {}
                if fmt == "JPEG":
                    save_kwargs["quality"] = self.config.get(
                        "screenshot_quality", 80
                    )
                img.save(buf, format=fmt, **save_kwargs)
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

                blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime};base64,{b64}",
                        },
                    }
                )

            except Exception as exc:
                console.print(f"[red]处理图片失败 {path}: {exc}[/red]")

        return blocks

    def _load_prompt(self, name: str) -> str:
        """从 prompts 目录加载 prompt 模板文件。

        按以下顺序查找：
        1. ``{prompts_dir}/{name}``（原样）
        2. ``{prompts_dir}/{name}.md``

        Args:
            name: 模板名称，如 ``profile_analysis`` 或 ``profile_analysis.md``。

        Returns:
            模板文本内容。

        Raises:
            FileNotFoundError: 找不到对应模板文件。
        """
        candidates = [
            os.path.join(self.prompts_dir, name),
            os.path.join(self.prompts_dir, f"{name}.md"),
        ]

        for candidate in candidates:
            if os.path.isfile(candidate):
                return Path(candidate).read_text(encoding="utf-8")

        raise FileNotFoundError(
            f"找不到 prompt 模板: {name}（搜索路径: {candidates}）"
        )

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        """从 LLM 返回的文本中提取 JSON。

        支持裸 JSON 以及 ```json ... ``` 包裹的情况。
        """
        # 尝试直接解析
        stripped = text.strip()
        if stripped.startswith("{"):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                pass

        # 尝试提取 ```json ... ``` 代码块
        import re

        pattern = r"```(?:json)?\s*\n?(.*?)\n?\s*```"
        match = re.search(pattern, stripped, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1).strip())
            except json.JSONDecodeError:
                pass

        # 最后尝试找到第一个 { 和最后一个 } 之间的内容
        first_brace = stripped.find("{")
        last_brace = stripped.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            try:
                return json.loads(stripped[first_brace : last_brace + 1])
            except json.JSONDecodeError:
                pass

        raise ValueError(f"无法从 LLM 输出中提取有效 JSON:\n{text[:500]}...")

    def _collect_images(self, scraped_data: dict[str, Any]) -> list[str]:
        """从采集数据中收集所有可用截图路径。

        约定的数据结构：
        - scraped_data["screenshots"]  -> list[str]  主页截图
        - scraped_data["notes"][*]["screenshots"]  -> list[str]  笔记截图
        - scraped_data["notes"][*]["images"]  -> list[str]  笔记图片
        - scraped_data["deep_read_notes"][*]["screenshots"] -> list[str]
        """
        images: list[str] = []

        # 主页截图
        if "screenshots" in scraped_data:
            images.extend(scraped_data["screenshots"])

        # 笔记截图
        for note in scraped_data.get("notes", []):
            images.extend(note.get("screenshots", []))
            images.extend(note.get("images", []))

        # 精读笔记
        for note in scraped_data.get("deep_read_notes", []):
            images.extend(note.get("screenshots", []))
            images.extend(note.get("images", []))

        # 过滤掉不存在的文件
        return [p for p in images if os.path.isfile(p)]

    def _prepare_text_data(self, scraped_data: dict[str, Any]) -> dict[str, Any]:
        """提取纯文本数据用于注入 prompt（去除二进制 / 路径等大字段）。"""
        text_data: dict[str, Any] = {}

        # 用户基础信息
        for key in (
            "user_id",
            "nickname",
            "bio",
            "description",
            "ip_location",
            "followers",
            "following",
            "likes",
            "tags",
            "verified",
            "gender",
            "age",
        ):
            if key in scraped_data:
                text_data[key] = scraped_data[key]

        # 笔记文字信息
        notes_text = []
        for note in scraped_data.get("notes", []):
            note_info: dict[str, Any] = {}
            for k in (
                "title",
                "content",
                "likes",
                "comments",
                "collects",
                "shares",
                "tags",
                "publish_time",
                "type",
            ):
                if k in note:
                    note_info[k] = note[k]
            if note_info:
                notes_text.append(note_info)
        if notes_text:
            text_data["notes"] = notes_text

        # 精读笔记文字
        deep_notes_text = []
        for note in scraped_data.get("deep_read_notes", []):
            note_info = {}
            for k in (
                "title",
                "content",
                "likes",
                "comments",
                "collects",
                "shares",
                "tags",
                "publish_time",
                "type",
                "comment_list",
            ):
                if k in note:
                    note_info[k] = note[k]
            if note_info:
                deep_notes_text.append(note_info)
        if deep_notes_text:
            text_data["deep_read_notes"] = deep_notes_text

        return text_data

    # ------------------------------------------------------------------
    # 核心分析方法
    # ------------------------------------------------------------------

    def analyze_profile(self, scraped_data: dict[str, Any]) -> dict[str, Any]:
        """对用户进行 9 维度画像分析。

        维度：基础人口学、消费生活方式、心理人格(Big Five)、社会影响力、
        时间行为模式、社交互动偏好、情感状态、吸引力密码、理想型画像。

        Args:
            scraped_data: 采集器输出的完整数据字典。

        Returns:
            结构化的画像分析结果字典。
        """
        console.print(
            Panel("[bold cyan]开始用户画像分析[/bold cyan]", expand=False)
        )

        # 加载 prompt
        try:
            system_prompt = self._load_prompt("profile_analysis")
        except FileNotFoundError:
            console.print(
                "[yellow]未找到 profile_analysis prompt 模板，使用内置默认模板[/yellow]"
            )
            system_prompt = self._default_profile_prompt()

        # 准备数据
        text_data = self._prepare_text_data(scraped_data)
        all_images = self._collect_images(scraped_data)

        console.print(
            f"[dim]文字数据字段: {len(text_data)} 个，"
            f"图片: {len(all_images)} 张[/dim]"
        )

        # 图片分批处理
        if len(all_images) <= BATCH_IMAGE_LIMIT:
            # 单批直接发送
            result = self._analyze_profile_batch(
                system_prompt, text_data, all_images, batch_info=None
            )
        else:
            # 分批发送，最后汇总
            batches = [
                all_images[i : i + BATCH_IMAGE_LIMIT]
                for i in range(0, len(all_images), BATCH_IMAGE_LIMIT)
            ]
            console.print(
                f"[yellow]图片较多 ({len(all_images)} 张)，"
                f"分 {len(batches)} 批处理[/yellow]"
            )

            batch_results: list[dict[str, Any]] = []
            for idx, batch in enumerate(batches, 1):
                console.print(
                    f"[cyan]正在分析第 {idx}/{len(batches)} 批 "
                    f"({len(batch)} 张图片)...[/cyan]"
                )
                batch_result = self._analyze_profile_batch(
                    system_prompt,
                    text_data,
                    batch,
                    batch_info=f"第{idx}批，共{len(batches)}批",
                )
                batch_results.append(batch_result)

            # 汇总多批结果
            result = self._merge_batch_results(batch_results, text_data)

        console.print("[bold green]画像分析完成[/bold green]")
        return result

    def _analyze_profile_batch(
        self,
        system_prompt: str,
        text_data: dict[str, Any],
        image_paths: list[str],
        batch_info: str | None = None,
    ) -> dict[str, Any]:
        """对一批图片执行画像分析。"""
        # 构建 user message content
        user_content: list[dict[str, Any]] = []

        # 文字数据
        text_payload = json.dumps(text_data, ensure_ascii=False, indent=2)
        intro = "以下是用户数据:\n" + text_payload
        if batch_info:
            intro += f"\n\n(注意: 这是分批分析，当前为{batch_info})"
        user_content.append({"type": "text", "text": intro})

        # 图片
        image_blocks = self._build_image_message(image_paths)
        user_content.extend(image_blocks)

        # 结尾指令
        user_content.append(
            {
                "type": "text",
                "text": (
                    "请按照要求进行9维度画像分析，以JSON格式返回。"
                    "确保返回的是合法JSON，不要包含注释。"
                ),
            }
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        dimensions = [
            "基础人口学",
            "消费生活方式",
            "心理人格",
            "社会影响力",
            "时间行为模式",
            "社交互动偏好",
            "情感状态",
            "吸引力密码",
            "理想型画像",
        ]

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("正在分析用户画像...", total=None)
            for dim in dimensions:
                progress.update(task, description=f"正在分析: {dim}...")
                time.sleep(0.1)  # 视觉反馈用

            raw = self._call_llm(messages, max_tokens=self.max_tokens)
            progress.update(task, description="解析分析结果...")

        return self._extract_json(raw)

    def _merge_batch_results(
        self,
        batch_results: list[dict[str, Any]],
        text_data: dict[str, Any],
    ) -> dict[str, Any]:
        """将多批分析结果汇总为最终画像。"""
        console.print("[cyan]正在汇总多批分析结果...[/cyan]")

        merge_prompt = (
            "你是一个专业的用户画像分析师。以下是对同一位用户分多批次分析的结果，"
            "请将它们整合为一份完整、一致的9维度画像分析报告。\n\n"
            "如果不同批次的结论有冲突，请根据证据强度取较可信的结论。\n"
            "请以JSON格式返回完整的合并结果，格式与单批分析一致。"
        )

        batch_texts = []
        for i, result in enumerate(batch_results, 1):
            batch_texts.append(
                f"--- 第{i}批分析结果 ---\n"
                + json.dumps(result, ensure_ascii=False, indent=2)
            )

        messages = [
            {"role": "system", "content": merge_prompt},
            {
                "role": "user",
                "content": "\n\n".join(batch_texts)
                + "\n\n请合并以上结果，返回完整JSON。",
            },
        ]

        raw = self._call_llm(messages, max_tokens=self.max_tokens)
        return self._extract_json(raw)

    def generate_strategy(
        self,
        profile_analysis: dict[str, Any],
        scraped_data: dict[str, Any],
    ) -> dict[str, Any]:
        """基于画像分析结果生成追求策略。

        Args:
            profile_analysis: analyze_profile 返回的画像分析结果。
            scraped_data: 原始采集数据。

        Returns:
            包含 core_principle, persona, phases, conversation_scripts 的策略字典。
        """
        console.print(
            Panel("[bold cyan]开始生成追求策略[/bold cyan]", expand=False)
        )

        try:
            system_prompt = self._load_prompt("strategy")
        except FileNotFoundError:
            console.print(
                "[yellow]未找到 strategy prompt 模板，使用内置默认模板[/yellow]"
            )
            system_prompt = self._default_strategy_prompt()

        text_data = self._prepare_text_data(scraped_data)

        user_message = (
            "以下是用户画像分析结果:\n"
            + json.dumps(profile_analysis, ensure_ascii=False, indent=2)
            + "\n\n以下是用户原始数据:\n"
            + json.dumps(text_data, ensure_ascii=False, indent=2)
            + "\n\n请根据画像分析生成详细的追求策略，以JSON格式返回。"
            "确保返回的是合法JSON，不要包含注释。"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]

        phases = [
            "刷存在感",
            "建立连接",
            "深化互动",
            "私聊突破",
            "转移微信",
        ]

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("正在生成策略...", total=None)
            for phase in phases:
                progress.update(task, description=f"规划阶段: {phase}...")
                time.sleep(0.1)

            raw = self._call_llm(messages, max_tokens=self.max_tokens)
            progress.update(task, description="解析策略结果...")

        result = self._extract_json(raw)
        console.print("[bold green]策略生成完成[/bold green]")
        return result

    # ------------------------------------------------------------------
    # 综合入口
    # ------------------------------------------------------------------

    def run(
        self,
        scraped_data: dict[str, Any],
        include_strategy: bool = True,
    ) -> dict[str, Any]:
        """综合分析入口，依次执行画像分析和策略生成。

        Args:
            scraped_data: 采集器输出的完整数据字典。
            include_strategy: 是否生成追求策略，默认 True。

        Returns:
            完整分析结果，包含 profile_analysis, strategy(可选), meta。
        """
        start_time = time.time()

        console.print(
            Panel(
                f"[bold magenta]小红书用户分析[/bold magenta]\n"
                f"模型: {self.model}\n"
                f"用户: {scraped_data.get('nickname', '未知')}",
                title="XHS Analyzer",
                expand=False,
            )
        )

        # 1. 画像分析
        profile_analysis = self.analyze_profile(scraped_data)

        # 2. 追求策略（可选）
        strategy: Optional[dict[str, Any]] = None
        if include_strategy:
            strategy = self.generate_strategy(profile_analysis, scraped_data)

        elapsed = time.time() - start_time

        result: dict[str, Any] = {
            "profile_analysis": profile_analysis,
            "meta": {
                "model": self.model,
                "analyzed_at": datetime.now(timezone.utc).isoformat(),
                "elapsed_seconds": round(elapsed, 1),
                "image_count": len(self._collect_images(scraped_data)),
            },
        }

        if strategy is not None:
            result["strategy"] = strategy

        console.print(
            Panel(
                f"[bold green]分析完成[/bold green]\n"
                f"耗时: {elapsed:.1f}s",
                expand=False,
            )
        )

        return result

    # ------------------------------------------------------------------
    # 内置默认 prompt 模板（当 prompts/ 目录无模板时使用）
    # ------------------------------------------------------------------

    @staticmethod
    def _default_profile_prompt() -> str:
        return """你是一位资深的社交媒体用户画像分析师，擅长从小红书用户的笔记内容、互动数据和视觉素材中提取深层洞察。

请对以下小红书用户进行 **9 维度** 深度画像分析。分析时请结合文字数据和截图中的视觉信息（穿搭风格、场景、表情、滤镜偏好等）。

## 9 个分析维度

1. **demographics** - 基础人口学：年龄段、性别、所在城市、职业推断、教育水平推断
2. **consumption** - 消费生活方式：消费水平、品牌偏好、生活方式标签、兴趣领域
3. **psychology** - 心理人格 (Big Five)：开放性、尽责性、外向性、宜人性、神经质（0-100分）
4. **social_influence** - 社会影响力：影响力等级、内容质量、粉丝粘性、变现潜力
5. **time_patterns** - 时间行为模式：活跃时段、发布频率、内容季节性
6. **interaction_preferences** - 社交互动偏好：互动风格、回复倾向、社群参与度
7. **emotional_status** - 情感状态：当前情感状态推断、情感需求、安全感水平
8. **attraction_code** - 吸引力密码：什么内容/人设最能吸引此用户的注意
9. **ideal_type** - 理想型画像：基于心理学理论推断其理想伴侣特征
   - aesthetic（审美偏好）、cultural（文化契合）、self_expansion（自我拓展）
   - attachment（依恋模式）、growth_mindset（成长型思维）、emotional_connection（情感连接）
   - 每个子维度包含 evidence, theory, conclusion, confidence
   - radar_scores: 各子维度 0-100 分

## 返回格式（严格JSON）

```json
{
    "summary": "一句话用户画像总结",
    "tags": ["标签1", "标签2", "标签3"],
    "dimensions": {
        "demographics": {
            "analysis": "详细分析...",
            "confidence": "high/medium/low",
            "evidence": ["证据1", "证据2"]
        },
        "consumption": { ... },
        "psychology": {
            "analysis": "详细分析...",
            "big_five": {
                "openness": 85,
                "conscientiousness": 70,
                "extraversion": 60,
                "agreeableness": 75,
                "neuroticism": 40
            },
            "confidence": "medium",
            "evidence": ["..."]
        },
        "social_influence": { ... },
        "time_patterns": { ... },
        "interaction_preferences": { ... },
        "emotional_status": { ... },
        "attraction_code": { ... },
        "ideal_type": {
            "aesthetic": {"evidence": "...", "theory": "...", "conclusion": "...", "confidence": "..."},
            "cultural": { ... },
            "self_expansion": { ... },
            "attachment": { ... },
            "growth_mindset": { ... },
            "emotional_connection": { ... },
            "radar_scores": {"aesthetic": 85, "cultural": 70, "self_expansion": 65, "attachment": 60, "growth_mindset": 75, "emotional_connection": 80}
        }
    }
}
```

请严格按照上述JSON格式返回，不要包含任何注释或额外文字。"""

    @staticmethod
    def _default_strategy_prompt() -> str:
        return """你是一位情感策略专家，擅长根据用户画像制定个性化的社交策略。

请根据提供的用户画像分析结果和原始数据，生成一套完整的追求策略。

## 返回格式（严格JSON）

```json
{
    "core_principle": "核心策略原则（一句话）",
    "persona": {
        "dos": ["应该展现的特质1", "应该展现的特质2"],
        "donts": ["应该避免的行为1", "应该避免的行为2"]
    },
    "phases": [
        {
            "name": "刷存在感",
            "duration": "1-2周",
            "actions": ["具体行动1", "具体行动2"],
            "sample_comments": ["示例评论1", "示例评论2"],
            "branches": {
                "positive": "对方积极回应时的下一步",
                "neutral": "对方无明显反应时的调整",
                "negative": "对方冷淡时的应对"
            }
        },
        {
            "name": "建立连接",
            "duration": "2-3周",
            "actions": ["..."],
            "sample_comments": ["..."],
            "branches": { "positive": "...", "neutral": "...", "negative": "..." }
        },
        {
            "name": "深化互动",
            "duration": "2-4周",
            "actions": ["..."],
            "sample_comments": ["..."],
            "branches": { "positive": "...", "neutral": "...", "negative": "..." }
        },
        {
            "name": "私聊突破",
            "duration": "1-2周",
            "actions": ["..."],
            "sample_comments": ["..."],
            "branches": { "positive": "...", "neutral": "...", "negative": "..." }
        },
        {
            "name": "转移微信",
            "duration": "时机成熟时",
            "actions": ["..."],
            "sample_comments": ["..."],
            "branches": { "positive": "...", "neutral": "...", "negative": "..." }
        }
    ],
    "conversation_scripts": {
        "comments": [
            {"target_note": "笔记类型/主题", "script": "评论内容", "strategy": "策略说明"}
        ],
        "first_dm": ["私信版本1", "私信版本2"],
        "topics": ["可聊话题1", "可聊话题2"],
        "wechat_transition": "转微信的话术"
    }
}
```

策略要求：
1. 高度个性化，紧扣用户画像中的兴趣、性格和价值观
2. 每个阶段有明确的行动指引和话术示例
3. 包含分支策略应对不同反应
4. 评论和话术要自然，不要模板感
5. 严格按照JSON格式返回，不要包含注释"""
