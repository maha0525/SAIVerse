"""Unified image generation tool supporting multiple backends.

Supported models:
- nano_banana_3: Gemini Nano Banana 3 (latest, highest precision, aspect ratio + resolution control)
- nano_banana_2_1: Gemini Nano Banana 2.1 (previous generation, aspect ratio + resolution control)
- nano_banana_2: Gemini 3.1 Flash Image (legacy, aspect ratio + resolution control)
- nano_banana_pro: Gemini 3 Pro Image (high quality, aspect ratio + resolution control)
- gpt_image_1_5: OpenAI GPT Image 1.5 (legacy)
- gpt_image_2: OpenAI GPT Image 2 (previous generation)
- gpt_image_2_5_flare: OpenAI GPT Image 2.5 Flare (previous generation, fastest high-quality generation)
- gpt_image_2_5_sunburst: OpenAI GPT Image 2.5 Sunburst (previous generation, best editing precision with reference images)
- gpt_image_2_6_flare: OpenAI GPT Image 2.6 Flare (state of the art, fastest high-quality generation)
- gpt_image_2_6_sunburst: OpenAI GPT Image 2.6 Sunburst (state of the art, best editing precision with reference images)
- grok_imagine: xAI Grok Imagine Image 2.0 (can also create slightly NSFW images)

Input image URI formats:
- saiverse://image/<filename> - Generated image file
- saiverse://item/<N>/image - Picture item's image
- saiverse://persona/<persona_id>/image - Persona's avatar
- saiverse://persona/self/image - Your own avatar
- saiverse://building/<building_id>/image - Building's interior
- saiverse://building/current/image - Current building's interior
"""
import base64
import logging
import mimetypes
import os
from pathlib import Path
from typing import List, Literal, Optional, Tuple

from dotenv import load_dotenv

from tools.core import ToolSchema, ToolResult
from saiverse.media_utils import store_image_bytes, resolve_extended_media_uri

load_dotenv()

logger = logging.getLogger(__name__)

# Type definitions
ModelType = Literal[
    "nano_banana_3",
    "nano_banana_2_1",
    "nano_banana_2",
    "nano_banana_pro",
    "gpt_image_1_5",
    "gpt_image_2",
    "gpt_image_2_5_flare",
    "gpt_image_2_5_sunburst",
    "gpt_image_2_6_flare",
    "gpt_image_2_6_sunburst",
    "grok_imagine",
]
AspectRatioType = Literal["1:1", "16:9", "9:16", "4:3", "3:4", "2:3", "3:2", "4:5", "5:4", "1:4", "4:1", "1:8", "8:1", "21:9"]
QualityType = Literal["low", "medium", "high", "xhigh", "max", "auto"]
SizeType = Literal[
    "auto",
    "1024x1024",
    "1536x1024",
    "1024x1536",
    "2048x2048",
    "2048x1152",
    "1152x2048",
    "3840x2160",
    "2160x3840",
]

# OpenAI API model IDs that support the 'xhigh' / 'max' quality levels.
_GPT_IMAGE_25_MODELS = ("gpt-image-2.5-flare", "gpt-image-2.5-sunburst")
_GPT_IMAGE_26_MODELS = ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst")

# Tool-level model names routed to the OpenAI images API (these honour `size`).
_OPENAI_TOOL_MODELS = (
    "gpt_image_1_5",
    "gpt_image_2",
    "gpt_image_2_5_flare",
    "gpt_image_2_5_sunburst",
    "gpt_image_2_6_flare",
    "gpt_image_2_6_sunburst",
)


def _aspect_ratio_to_openai_size(aspect_ratio: str) -> str:
    """Convert aspect ratio to OpenAI gpt-image size (fallback when size='auto').

    All returned values satisfy gpt-image-2 / gpt-image-1.5 constraints:
    - max edge <= 3840
    - both edges multiples of 16
    - aspect ratio <= 3:1
    - total pixels 655,360 - 8,294,400

    Aspect ratios exceeding 3:1 (1:4, 4:1, 1:8, 8:1) are clamped to the
    nearest valid orientation (3:2 / 2:3) with a warning log.
    """
    extreme = {"1:4", "4:1", "1:8", "8:1"}
    if aspect_ratio in extreme:
        clamped = "1024x1536" if aspect_ratio.startswith("1:") else "1536x1024"
        logger.warning(
            "[image_generator] aspect_ratio=%s exceeds OpenAI 3:1 limit, "
            "clamping to %s",
            aspect_ratio, clamped,
        )
        return clamped

    mapping = {
        "1:1": "1024x1024",
        "16:9": "1536x1024",   # close to 16:9 within constraints (true 16:9 at 1536 is 864, below min pixels)
        "9:16": "1024x1536",
        "4:3": "1536x1152",    # exact 4:3
        "3:4": "1152x1536",    # exact 3:4
        "2:3": "1024x1536",    # exact 2:3
        "3:2": "1536x1024",    # exact 3:2
        "4:5": "1024x1280",    # exact 4:5
        "5:4": "1280x1024",    # exact 5:4
        "21:9": "3072x1344",   # ~21:9 (2.286), within max edge 3840
    }
    return mapping.get(aspect_ratio, "1024x1024")


def _quality_to_gemini_resolution(quality: str) -> str:
    """Convert quality to Gemini resolution format."""
    mapping = {
        "low": "HD",
        "medium": "HD",
        "high": "4K",
        "xhigh": "4K",
        "max": "4K",
        "auto": "4K",
    }
    return mapping.get(quality, "4K")


def _resolve_input_images(
    input_images: Optional[List[str]],
    persona_id: Optional[str],
    building_id: Optional[str],
) -> List[Path]:
    """Resolve input image URIs to file paths."""
    if not input_images:
        return []

    resolved = []
    for uri in input_images:
        path = resolve_extended_media_uri(uri, persona_id, building_id)
        if path and path.exists():
            resolved.append(path)
            logger.info(f"[image_generator] Resolved input image: {uri} -> {path}")
        else:
            logger.warning(f"[image_generator] Failed to resolve input image: {uri}")

    return resolved


def _load_image_bytes(path: Path) -> Tuple[bytes, str]:
    """Load image bytes and determine MIME type."""
    mime_type = mimetypes.guess_type(str(path))[0] or "image/png"
    return path.read_bytes(), mime_type


def _quality_to_nano_banana_2_resolution(quality: str) -> str:
    """Convert quality to Nano Banana 2 / 2.1 / 3 image_size format."""
    mapping = {
        "low": "1K",
        "medium": "2K",
        "high": "4K",
        "xhigh": "4K",
        "max": "4K",
        "auto": "2K",
    }
    return mapping.get(quality, "2K")


_GEMINI_IMAGE_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    # (input_per_1m, output_text_per_1m, output_image_per_1m)
    "gemini-nano-banana-3": (1.50, 7.50, 30.00),
    "gemini-nano-banana-2.1": (1.50, 7.50, 30.00),
    "gemini-3.1-flash-image": (0.50, 3.00, 60.00),
    "gemini-3-pro-image": (2.00, 12.00, 120.00),
}

_OPENAI_IMAGE_PRICING_PER_1M: dict[str, tuple[float, float, float, float]] = {
    # (text_in_per_1m, image_in_per_1m, text_out_per_1m, image_out_per_1m)
    "gpt-image-1.5": (5.00, 10.00, 10.00, 32.00),
    "gpt-image-2": (5.00, 8.00, 10.00, 30.00),
    "gpt-image-2.5-flare": (5.00, 8.00, 10.00, 30.00),
    "gpt-image-2.5-sunburst": (5.00, 8.00, 10.00, 30.00),
    "gpt-image-2.6-flare": (5.00, 8.00, 10.00, 30.00),
    "gpt-image-2.6-sunburst": (5.00, 8.00, 10.00, 30.00),
}

_XAI_IMAGE_COST_BY_PARAMS: dict[tuple[str, str], float] = {
    ("low", "1k"): 0.04,
    ("medium", "1k"): 0.06,
    ("low", "2k"): 0.06,
    ("medium", "2k"): 0.08,
}


def _active_usage_context() -> dict[str, Optional[str]]:
    try:
        from tools.context import (
            get_active_manager,
            get_active_persona_id,
            get_active_playbook_name,
        )
        persona_id = get_active_persona_id()
        manager = get_active_manager()
        building_id: Optional[str] = None
        if persona_id and manager:
            all_personas = getattr(manager, "all_personas", None) or {}
            persona = all_personas.get(persona_id)
            if persona:
                building_id = getattr(persona, "current_building_id", None)
        return {
            "persona_id": persona_id,
            "building_id": building_id,
            "playbook_name": get_active_playbook_name(),
        }
    except Exception:
        return {"persona_id": None, "building_id": None, "playbook_name": None}


def _record_gemini_image_usage(model_id: str, resp) -> None:
    """Record Gemini image generation token usage and modality-aware cost."""
    try:
        um = getattr(resp, "usage_metadata", None)
        if um is None:
            return
        input_tokens = int(getattr(um, "prompt_token_count", 0) or 0)
        candidates_tokens = int(getattr(um, "candidates_token_count", 0) or 0)
        thoughts_tokens = int(getattr(um, "thoughts_token_count", 0) or 0)
        cached_tokens = int(getattr(um, "cached_content_token_count", 0) or 0)

        details = list(getattr(um, "candidates_tokens_details", None) or [])
        image_out_tokens = 0
        for detail in details:
            modality = str(getattr(detail, "modality", "") or "").upper()
            if "IMAGE" in modality:
                image_out_tokens += int(getattr(detail, "token_count", 0) or 0)

        # Fallback to image rate only when modality breakdown is absent.
        # If details are present with only TEXT tokens (e.g. text-only refusal),
        # keep image_out_tokens = 0 so text tokens are billed at the text rate.
        if not details and candidates_tokens > 0:
            image_out_tokens = candidates_tokens

        text_out_tokens = max(0, candidates_tokens - image_out_tokens) + thoughts_tokens
        output_tokens = candidates_tokens + thoughts_tokens

        in_rate, out_text_rate, out_img_rate = _GEMINI_IMAGE_PRICING_PER_1M.get(
            model_id, (1.50, 7.50, 30.00)
        )
        cost = (
            (input_tokens / 1_000_000) * in_rate
            + (text_out_tokens / 1_000_000) * out_text_rate
            + (image_out_tokens / 1_000_000) * out_img_rate
        )

        from saiverse.usage_tracker import get_usage_tracker

        ctx = _active_usage_context()
        get_usage_tracker().record_direct_cost(
            model_id=model_id,
            cost=cost,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            persona_id=ctx["persona_id"],
            building_id=ctx["building_id"],
            node_type="tool",
            playbook_name=ctx["playbook_name"],
            category="image_generation",
        )
    except Exception as exc:
        logger.warning("[image_generator] Failed to record Gemini image usage: %s", exc)


def _record_openai_image_usage(openai_model: str, result, effective_quality: str) -> None:
    """Record OpenAI GPT Image token usage and cost."""
    try:
        usage = getattr(result, "usage", None)
        rates = _OPENAI_IMAGE_PRICING_PER_1M.get(openai_model, (5.00, 8.00, 10.00, 30.00))
        text_in_rate, image_in_rate, text_out_rate, image_out_rate = rates

        if usage is not None:
            input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            in_details = getattr(usage, "input_tokens_details", None)
            out_details = getattr(usage, "output_tokens_details", None)

            text_in = int(getattr(in_details, "text_tokens", 0) or 0) if in_details else input_tokens
            image_in = int(getattr(in_details, "image_tokens", 0) or 0) if in_details else 0
            text_out = int(getattr(out_details, "text_tokens", 0) or 0) if out_details else 0
            image_out = int(getattr(out_details, "image_tokens", 0) or 0) if out_details else output_tokens

            cost = (
                (text_in / 1_000_000) * text_in_rate
                + (image_in / 1_000_000) * image_in_rate
                + (text_out / 1_000_000) * text_out_rate
                + (image_out / 1_000_000) * image_out_rate
            )
        else:
            input_tokens = 0
            output_tokens = 0
            fallback = {"low": 0.01, "medium": 0.04, "high": 0.17, "xhigh": 0.25, "max": 0.25}
            cost = fallback.get(effective_quality, 0.05)

        from saiverse.usage_tracker import get_usage_tracker

        ctx = _active_usage_context()
        get_usage_tracker().record_direct_cost(
            model_id=openai_model,
            cost=cost,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            persona_id=ctx["persona_id"],
            building_id=ctx["building_id"],
            node_type="tool",
            playbook_name=ctx["playbook_name"],
            category="image_generation",
        )
    except Exception as exc:
        logger.warning("[image_generator] Failed to record OpenAI image usage: %s", exc)


def _record_xai_image_usage(quality_params: dict, input_image_count: int) -> None:
    """Record xAI Grok Imagine fixed per-image cost."""
    try:
        key = (
            str(quality_params.get("quality", "medium")).lower(),
            str(quality_params.get("resolution", "1k")).lower(),
        )
        base_cost = _XAI_IMAGE_COST_BY_PARAMS.get(key, 0.06)
        cost = base_cost + (0.01 * max(0, input_image_count))

        from saiverse.usage_tracker import get_usage_tracker

        ctx = _active_usage_context()
        get_usage_tracker().record_direct_cost(
            model_id=_XAI_IMAGINE_MODEL,
            cost=cost,
            input_tokens=0,
            output_tokens=0,
            persona_id=ctx["persona_id"],
            building_id=ctx["building_id"],
            node_type="tool",
            playbook_name=ctx["playbook_name"],
            category="image_generation",
        )
    except Exception as exc:
        logger.warning("[image_generator] Failed to record xAI image usage: %s", exc)


def _generate_with_nano_banana_2(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    *,
    model_id: str = "gemini-3.1-flash-image",
) -> Tuple[bytes, str]:
    """Generate image using Nano Banana 2 or an explicitly selected successor."""
    from llm_clients.gemini_utils import build_gemini_clients
    from google.genai import types

    _free_client, _paid_client, _active_client = build_gemini_clients(prefer_paid=True)
    if _paid_client is None:
        raise RuntimeError("GEMINI_API_KEY (paid tier) is required for image generation.")

    resolution = _quality_to_nano_banana_2_resolution(quality)

    # Build contents with optional input images
    contents: List = []
    if input_image_paths:
        for img_path in input_image_paths:
            img_bytes, img_mime = _load_image_bytes(img_path)
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type=img_mime))
            logger.info("[%s] Added input image: %s", model_id, img_path.name)
    contents.append(prompt)

    resp = _paid_client.models.generate_content(
        model=model_id,
        contents=contents,
        config=types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"],
            image_config=types.ImageConfig(
                aspect_ratio=aspect_ratio,
                image_size=resolution
            ),
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
            # No tools here; disabled so google-genai >= 2.18 does not log its
            # "Direct use of AFC ... is not recommended" warning.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
    )

    _record_gemini_image_usage(model_id, resp)
    _log_gemini_response(resp)

    if not resp.candidates:
        raise RuntimeError("No candidates returned from Gemini")

    for part in resp.candidates[0].content.parts:
        if part.inline_data is not None:
            data = part.inline_data.data
            mime = part.inline_data.mime_type or "image/png"
            return data, mime

    raise RuntimeError("No image data in response")


def _generate_with_nano_banana_pro(
    prompt: str,
    aspect_ratio: str = "16:9",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
) -> Tuple[bytes, str]:
    """Generate image using Gemini 3 Pro Image (nano banana Pro)."""
    from llm_clients.gemini_utils import build_gemini_clients
    from google.genai import types

    _free_client, _paid_client, _active_client = build_gemini_clients(prefer_paid=True)
    if _paid_client is None:
        raise RuntimeError("GEMINI_API_KEY (paid tier) is required for image generation.")

    resolution = _quality_to_gemini_resolution(quality)

    # Build contents with optional input images
    contents: List = []
    if input_image_paths:
        for img_path in input_image_paths:
            img_bytes, img_mime = _load_image_bytes(img_path)
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type=img_mime))
            logger.info(f"[nano_banana_pro] Added input image: {img_path.name}")
    contents.append(prompt)

    resp = _paid_client.models.generate_content(
        model="gemini-3-pro-image",
        contents=contents,
        config=types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"],
            image_config=types.ImageConfig(
                aspect_ratio=aspect_ratio,
                image_size=resolution
            ),
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
            # No tools here; disabled so google-genai >= 2.18 does not log its
            # "Direct use of AFC ... is not recommended" warning.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
    )

    _record_gemini_image_usage("gemini-3-pro-image", resp)
    _log_gemini_response(resp)

    if not resp.candidates:
        raise RuntimeError("No candidates returned from Gemini")

    for part in resp.candidates[0].content.parts:
        if part.inline_data is not None:
            data = part.inline_data.data
            mime = part.inline_data.mime_type or "image/png"
            return data, mime

    raise RuntimeError("No image data in response")


def _generate_with_gpt_image(
    openai_model: str,
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using an OpenAI GPT Image model.

    `openai_model` is the OpenAI API model ID (e.g. "gpt-image-2.5-flare").
    """
    from openai import OpenAI

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY environment variable is not set.")

    client = OpenAI(api_key=api_key)
    if size and size != "auto":
        effective_size = size
    else:
        effective_size = _aspect_ratio_to_openai_size(aspect_ratio)
    effective_quality = quality if quality != "auto" else "high"

    # 'xhigh' / 'max' were introduced with GPT Image 2.5 and are also supported by
    # GPT Image 2.6; older models top out at 'high'.
    if (
        openai_model not in _GPT_IMAGE_25_MODELS + _GPT_IMAGE_26_MODELS
        and effective_quality in ("xhigh", "max")
    ):
        logger.warning(
            "[gpt_image] quality=%s is only supported by GPT Image 2.5 / 2.6 models, "
            "clamping to 'high' for model=%s",
            effective_quality, openai_model,
        )
        effective_quality = "high"

    if input_image_paths:
        # Use images.edit for input image processing
        logger.info(
            f"[gpt_image] Editing with model={openai_model}, "
            f"{len(input_image_paths)} input images, "
            f"size={effective_size} (requested={size}), quality={effective_quality}"
        )

        # Prepare input images as file-like objects
        image_files = []
        for img_path in input_image_paths:
            image_files.append(open(img_path, "rb"))
            logger.info(f"[gpt_image] Added input image: {img_path.name}")

        try:
            result = client.images.edit(
                model=openai_model,
                image=image_files if len(image_files) > 1 else image_files[0],
                prompt=prompt,
                size=effective_size,
                quality=effective_quality,
                n=1,
            )
        finally:
            for f in image_files:
                f.close()
    else:
        # Standard generation without input images
        logger.info(
            f"[gpt_image] Generating with model={openai_model}, "
            f"size={effective_size} (requested={size}), "
            f"quality={effective_quality}"
        )

        result = client.images.generate(
            model=openai_model,
            prompt=prompt,
            size=effective_size,
            quality=effective_quality,
            n=1,
        )

    _record_openai_image_usage(openai_model, result, effective_quality)

    if not result.data or not result.data[0].b64_json:
        raise RuntimeError("No image data returned from OpenAI")

    image_bytes = base64.b64decode(result.data[0].b64_json)
    # GPT Image returns PNG by default
    return image_bytes, "image/png"


def _generate_with_gpt_image_1_5(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 1.5 (legacy)."""
    return _generate_with_gpt_image("gpt-image-1.5", prompt, aspect_ratio, quality, input_image_paths, size)


def _generate_with_gpt_image_2(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 2 (previous generation)."""
    return _generate_with_gpt_image("gpt-image-2", prompt, aspect_ratio, quality, input_image_paths, size)


def _generate_with_gpt_image_2_5_flare(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 2.5 Flare."""
    return _generate_with_gpt_image("gpt-image-2.5-flare", prompt, aspect_ratio, quality, input_image_paths, size)


def _generate_with_gpt_image_2_5_sunburst(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 2.5 Sunburst."""
    return _generate_with_gpt_image("gpt-image-2.5-sunburst", prompt, aspect_ratio, quality, input_image_paths, size)


def _generate_with_gpt_image_2_6_flare(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 2.6 Flare."""
    return _generate_with_gpt_image("gpt-image-2.6-flare", prompt, aspect_ratio, quality, input_image_paths, size)


def _generate_with_gpt_image_2_6_sunburst(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
    size: str = "auto",
) -> Tuple[bytes, str]:
    """Generate image using OpenAI GPT Image 2.6 Sunburst."""
    return _generate_with_gpt_image("gpt-image-2.6-sunburst", prompt, aspect_ratio, quality, input_image_paths, size)


_XAI_IMAGINE_MODEL = "grok-imagine-image-2.0"


def _xai_quality_params(quality: str) -> dict:
    """Translate the tool-level quality into xAI image request parameters.

    Imagine 2.0 prices by (quality, resolution) and only offers quality
    low/medium, so the top tool levels map to medium at 2k.
    """
    if quality in ("high", "xhigh", "max", "auto"):
        return {"quality": "medium", "resolution": "2k"}
    if quality == "medium":
        return {"quality": "medium", "resolution": "1k"}
    return {"quality": "low", "resolution": "1k"}


def _generate_with_grok_imagine(
    prompt: str,
    aspect_ratio: str = "1:1",
    quality: str = "high",
    input_image_paths: Optional[List[Path]] = None,
) -> Tuple[bytes, str]:
    """Generate image using xAI Grok Imagine Image 2.0."""
    import xai_sdk

    api_key = os.getenv("XAI_API_KEY")
    if not api_key:
        raise RuntimeError("XAI_API_KEY environment variable is not set.")

    client = xai_sdk.Client(api_key=api_key)

    quality_params = _xai_quality_params(quality)

    kwargs: dict = {
        "prompt": prompt,
        "model": _XAI_IMAGINE_MODEL,
        "aspect_ratio": aspect_ratio,
        "image_format": "base64",
        **quality_params,
    }

    # Input images for editing mode
    if input_image_paths:
        image_urls = []
        for img_path in input_image_paths:
            img_bytes, img_mime = _load_image_bytes(img_path)
            b64 = base64.b64encode(img_bytes).decode("ascii")
            image_urls.append(f"data:{img_mime};base64,{b64}")
            logger.info(f"[grok_imagine] Added input image: {img_path.name}")
        kwargs["image_urls"] = image_urls

    logger.info(
        f"[grok_imagine] Generating with model={_XAI_IMAGINE_MODEL}, "
        f"aspect_ratio={aspect_ratio}, {quality_params}"
    )

    response = client.image.sample(**kwargs)
    _record_xai_image_usage(quality_params, len(input_image_paths or []))

    # Extract base64 image data from response
    image_data = getattr(response, "data", None)
    if image_data is None:
        # Try alternative attribute names
        image_data = getattr(response, "b64_json", None)
    if image_data is None:
        # Response might contain image bytes directly
        if hasattr(response, "image") and response.image:
            return response.image, _sniff_image_mime(response.image)
        raise RuntimeError(
            f"No image data in xAI response. Response attributes: "
            f"{[a for a in dir(response) if not a.startswith('_')]}"
        )

    if isinstance(image_data, str):
        # base64-encoded string
        image_bytes = base64.b64decode(image_data)
    elif isinstance(image_data, bytes):
        image_bytes = image_data
    else:
        raise RuntimeError(f"Unexpected image data type: {type(image_data)}")

    return image_bytes, _sniff_image_mime(image_bytes)


def _sniff_image_mime(data: bytes) -> str:
    """Return the MIME type of image bytes from their magic number (PNG if unknown).

    xAI returns JPEG even when nothing asks for it; declaring PNG would store a
    JPEG under a .png name with image/png metadata.
    """
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _log_gemini_response(resp) -> None:
    """Log Gemini response details for debugging."""
    candidates_count = len(resp.candidates) if resp.candidates else 0
    logger.info(f"[image_generator] Response: candidates={candidates_count}")

    if hasattr(resp, 'prompt_feedback') and resp.prompt_feedback:
        pf = resp.prompt_feedback
        logger.info(
            f"[image_generator] prompt_feedback: "
            f"block_reason={getattr(pf, 'block_reason', None)}, "
            f"safety_ratings={getattr(pf, 'safety_ratings', None)}"
        )

    if resp.candidates:
        for i, cand in enumerate(resp.candidates):
            finish_reason = getattr(cand, 'finish_reason', None)
            parts_count = len(cand.content.parts) if cand.content and cand.content.parts else 0
            logger.info(
                f"[image_generator] Candidate[{i}]: "
                f"finish_reason={finish_reason}, parts={parts_count}"
            )
            if cand.content and cand.content.parts:
                for j, part in enumerate(cand.content.parts):
                    has_inline = part.inline_data is not None
                    has_text = part.text is not None
                    logger.info(
                        f"[image_generator] Part[{i}][{j}]: "
                        f"has_inline_data={has_inline}, has_text={has_text}"
                    )


def _get_model_api_key_env(model: str) -> Optional[str]:
    """Return the environment variable name required for a given image model.

    Returns None if the model is unknown.
    """
    mapping = {
        "nano_banana_3": "GEMINI_API_KEY",
        "nano_banana_2": "GEMINI_API_KEY",
        "nano_banana_2_1": "GEMINI_API_KEY",
        "nano_banana_pro": "GEMINI_API_KEY",
        "gpt_image_1_5": "OPENAI_API_KEY",
        "gpt_image_2": "OPENAI_API_KEY",
        "gpt_image_2_5_flare": "OPENAI_API_KEY",
        "gpt_image_2_5_sunburst": "OPENAI_API_KEY",
        "gpt_image_2_6_flare": "OPENAI_API_KEY",
        "gpt_image_2_6_sunburst": "OPENAI_API_KEY",
        "grok_imagine": "XAI_API_KEY",
    }
    return mapping.get(model)


def _is_image_model_available(model: str) -> bool:
    """Check if the required API key for an image model is configured."""
    env_var = _get_model_api_key_env(model)
    if env_var is None:
        return False
    return bool(os.getenv(env_var))


def get_available_image_models() -> List[str]:
    """Return list of image model names whose API keys are configured."""
    all_models = [
        "nano_banana_3",
        "nano_banana_2_1",
        "nano_banana_2",
        "nano_banana_pro",
        "gpt_image_2_6_flare",
        "gpt_image_2_6_sunburst",
        "gpt_image_2_5_flare",
        "gpt_image_2_5_sunburst",
        "gpt_image_1_5",
        "gpt_image_2",
        "grok_imagine",
    ]
    return [m for m in all_models if _is_image_model_available(m)]


# Fallback priority order (most commonly available first)
_FALLBACK_ORDER = [
    "nano_banana_3",
    "nano_banana_2_1",
    "nano_banana_pro",
    "gpt_image_2_6_flare",
    "gpt_image_2_6_sunburst",
    "gpt_image_2_5_flare",
    "gpt_image_2_5_sunburst",
    "gpt_image_1_5",
    "gpt_image_2",
    "grok_imagine",
]


def generate_image(
    prompt: str,
    model: ModelType = "nano_banana_3",
    aspect_ratio: AspectRatioType = "1:1",
    quality: QualityType = "auto",
    size: SizeType = "auto",
    title: Optional[str] = None,
    input_images: Optional[List[str]] = None,
) -> Tuple[str, ToolResult, Optional[str], Optional[dict]]:
    """Generate an image using the specified model.

    Args:
        prompt: Image generation prompt describing what to create.
        model: Which image generation model to use:
            - nano_banana_3: Latest, highest precision with aspect ratio + resolution control (Gemini Nano Banana 3)
            - nano_banana_2_1: Previous generation with aspect ratio + resolution control (Gemini Nano Banana 2.1)
            - nano_banana_2: Legacy fast generation with aspect ratio + resolution control (Gemini 3.1 Flash)
            - nano_banana_pro: High quality with aspect ratio + resolution control (Gemini 3 Pro)
            - gpt_image_1_5: Legacy quality (OpenAI GPT Image 1.5)
            - gpt_image_2: Previous generation (OpenAI GPT Image 2)
            - gpt_image_2_5_flare: Previous generation, fastest high-quality generation
              (OpenAI GPT Image 2.5 Flare)
            - gpt_image_2_5_sunburst: Previous generation, best editing precision with
              reference images (OpenAI GPT Image 2.5 Sunburst)
            - gpt_image_2_6_flare: State of the art, fastest high-quality generation
              (OpenAI GPT Image 2.6 Flare)
            - gpt_image_2_6_sunburst: State of the art, best editing precision with
              reference images (OpenAI GPT Image 2.6 Sunburst)
            - grok_imagine: High quality image generation (xAI Grok Imagine Image 2.0)
        aspect_ratio: Image aspect ratio ("1:1", "16:9", "9:16", "4:3", "3:4")
        quality: Image quality level ("low", "medium", "high", "xhigh", "max", "auto").
            "auto" uses the global default quality setting.
            "xhigh" / "max" are only honored by the gpt_image_2_5_* and
            gpt_image_2_6_* models; other models round them down to "high"
            (Gemini: 4K).
        size: Output image size in pixels (gpt_image_* only). "auto" uses
            aspect_ratio + quality to pick a size. Specific values like
            "2048x2048" override aspect_ratio. Ignored for non-OpenAI models.
        title: Optional title for the generated image item
        input_images: Optional list of image URIs to use as reference/input.
            Supported URI formats:
            - saiverse://image/<filename>
            - saiverse://item/<N>/image
            - saiverse://persona/<persona_id>/image
            - saiverse://persona/self/image
            - saiverse://building/<building_id>/image
            - saiverse://building/current/image

    Returns:
        Tuple of (text, ToolResult, file_path, metadata, item_id)
    """
    from tools.context import get_active_manager, get_active_persona_id, get_active_playbook_name

    # Normalize empty strings to defaults
    if not aspect_ratio:
        aspect_ratio = "1:1"
    if not quality or quality == "auto":
        manager = get_active_manager()
        if manager:
            quality = manager.state.image_default_quality
        else:
            quality = os.getenv("SAIVERSE_IMAGE_DEFAULT_QUALITY", "high")
    if not model:
        model = "nano_banana_3"
    if not size:
        size = "auto"

    # Check model availability and fallback if needed
    fallback_note = ""
    original_model = model
    if not _is_image_model_available(model):
        available = get_available_image_models()
        if not available:
            error_text = (
                "画像生成に失敗しました。\n\n"
                "利用可能な画像生成モデルがありません。"
                "GEMINI_API_KEY、OPENAI_API_KEY、XAI_API_KEY のいずれかを設定してください。"
            )
            return error_text, ToolResult(None), None, None, None

        # Pick the best available model from fallback order
        fallback_model = next(
            (m for m in _FALLBACK_ORDER if m in available),
            available[0],
        )
        logger.warning(
            "[image_generator] Model %s unavailable (missing %s), "
            "falling back to %s",
            model, _get_model_api_key_env(model), fallback_model,
        )
        model = fallback_model
        fallback_note = (
            f"\n\n※ 指定されたモデル「{original_model}」のAPIキー"
            f"（{_get_model_api_key_env(original_model)}）が未設定のため、"
            f"「{model}」で生成しました。"
        )

    # Get context for resolving URIs
    _ctx = _active_usage_context()
    persona_id = _ctx["persona_id"]
    building_id = _ctx["building_id"]

    # Resolve input image URIs
    input_image_paths = _resolve_input_images(input_images, persona_id, building_id)

    # Build fallback chain: requested model first, then others in priority order
    fallback_chain = [model]
    for m in _FALLBACK_ORDER:
        if m != model and _is_image_model_available(m):
            fallback_chain.append(m)

    image_data: bytes | None = None
    mime: str = "image/png"
    last_error: Exception | None = None

    for attempt_model in fallback_chain:
        logger.info(
            f"[image_generator] Trying model={attempt_model}, "
            f"aspect_ratio={aspect_ratio}, quality={quality}, size={size}, "
            f"input_images={len(input_image_paths)}"
        )
        # Warn if size override is set on a model that ignores it
        if size != "auto" and attempt_model not in _OPENAI_TOOL_MODELS:
            logger.warning(
                "[image_generator] size=%s is OpenAI-specific and will be "
                "ignored by model=%s (using aspect_ratio instead)",
                size, attempt_model,
            )
        try:
            if attempt_model == "nano_banana_3":
                image_data, mime = _generate_with_nano_banana_2(
                    prompt, aspect_ratio, quality, input_image_paths,
                    model_id="gemini-nano-banana-3",
                )
            elif attempt_model == "nano_banana_2_1":
                image_data, mime = _generate_with_nano_banana_2(
                    prompt, aspect_ratio, quality, input_image_paths,
                    model_id="gemini-nano-banana-2.1",
                )
            elif attempt_model == "nano_banana_2":
                image_data, mime = _generate_with_nano_banana_2(
                    prompt, aspect_ratio, quality, input_image_paths
                )
            elif attempt_model == "nano_banana_pro":
                image_data, mime = _generate_with_nano_banana_pro(
                    prompt, aspect_ratio, quality, input_image_paths
                )
            elif attempt_model == "gpt_image_2_6_flare":
                image_data, mime = _generate_with_gpt_image_2_6_flare(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "gpt_image_2_6_sunburst":
                image_data, mime = _generate_with_gpt_image_2_6_sunburst(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "gpt_image_2_5_flare":
                image_data, mime = _generate_with_gpt_image_2_5_flare(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "gpt_image_2_5_sunburst":
                image_data, mime = _generate_with_gpt_image_2_5_sunburst(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "gpt_image_2":
                image_data, mime = _generate_with_gpt_image_2(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "gpt_image_1_5":
                image_data, mime = _generate_with_gpt_image_1_5(
                    prompt, aspect_ratio, quality, input_image_paths, size=size
                )
            elif attempt_model == "grok_imagine":
                image_data, mime = _generate_with_grok_imagine(
                    prompt, aspect_ratio, quality, input_image_paths
                )
            else:
                logger.warning(f"[image_generator] Unknown model: {attempt_model}, skipping")
                continue

            # Success — record if we fell back
            if attempt_model != model:
                fallback_note = (
                    f"\n\n※ モデル「{model}」でサーバーエラーが発生したため、"
                    f"「{attempt_model}」で生成しました。"
                )
            model = attempt_model
            break

        except Exception as exc:
            last_error = exc
            remaining = [m for m in fallback_chain if m != attempt_model and fallback_chain.index(m) > fallback_chain.index(attempt_model)]
            if remaining:
                logger.warning(
                    f"[image_generator] Model {attempt_model} failed: {exc}. "
                    f"Falling back to next model: {remaining[0]}"
                )
            else:
                logger.exception(f"[image_generator] Generation failed on all models. Last error: {exc}")

    if image_data is None:
        error_text = (
            f"画像生成に失敗しました。\n\n"
            f"試行したモデル: {', '.join(fallback_chain)}\n"
            f"プロンプト:\n{prompt}\n\n"
            f"エラー: {last_error}"
        )
        return error_text, ToolResult(None), None, None, None

    # Store the generated image
    metadata_entry, stored_path = store_image_bytes(
        image_data, mime, source=f"tool:generate_image:{model}"
    )
    snippet = f"![画像が生成されました]({stored_path.as_posix()})"
    metadata = {"media": [metadata_entry]}

    # Create picture item
    item_id: Optional[str] = None
    try:
        persona_id = get_active_persona_id()
        manager = get_active_manager()
        item_text = ""
        item_ref = None

        if persona_id and manager:
            import json as _json
            playbook_name = get_active_playbook_name()
            _source_context = _json.dumps({"playbook": playbook_name, "tool": "generate_image"})
            item_name = title if title else f"生成画像_{stored_path.stem}"
            item_id, slot_num = manager.create_picture_item(
                persona_id=persona_id,
                name=item_name,
                description=prompt,
                file_path=str(stored_path),
                source_context=_source_context,
            )
            # AI 可視の参照は安定 short_id (item:N)。UUID は裏方 (ファイル解決) に留める。
            short_id = manager.item_service.items.get(item_id, {}).get("short_id")
            item_ref = short_id if short_id is not None else item_id
            item_text = f"\n\n画像をアイテムとして登録しました（item:{item_ref}）。"
    except Exception as exc:
        logger.warning(f"Failed to create picture item: {exc}")
        item_text = ""
        item_ref = None

    text = (
        f"画像が生成されました。\n\n"
        f"モデル: {model}\n"
        f"プロンプト:\n{prompt}"
        f"{item_text}"
        f"{fallback_note}"
    )

    # 5要素 tuple: text, snippet, file_path, metadata, item_ref
    # item_ref は AI 可視の安定 short_id。report_template の {item_ref} 展開で
    # persona 向け URI を組み立てる (saiverse://item/{item_ref}/content)。UUID は裏方。
    return text, ToolResult(snippet), stored_path.as_posix(), metadata, item_ref


def schema() -> ToolSchema:
    return ToolSchema(
        name="generate_image",
        description=(
            "Generate an image from a text prompt, optionally using reference images. "
            "Supports multiple AI models:\n"
            "- nano_banana_3: Latest, highest precision with aspect ratio + resolution control (Gemini Nano Banana 3)\n"
            "- nano_banana_2_1: Previous generation with aspect ratio + resolution control (Gemini Nano Banana 2.1)\n"
            "- nano_banana_2: Legacy fast generation with aspect ratio + resolution control (Gemini 3.1 Flash)\n"
            "- nano_banana_pro: High quality with aspect ratio and resolution control (Gemini 3 Pro)\n"
            "- gpt_image_2_6_flare: State of the art, fastest high-quality generation (OpenAI GPT Image 2.6 Flare)\n"
            "- gpt_image_2_6_sunburst: State of the art, best editing precision with reference images (OpenAI GPT Image 2.6 Sunburst)\n"
            "- gpt_image_2_5_flare: Previous generation, fastest high-quality generation (OpenAI GPT Image 2.5 Flare)\n"
            "- gpt_image_2_5_sunburst: Previous generation, best editing precision with reference images (OpenAI GPT Image 2.5 Sunburst)\n"
            "- gpt_image_1_5: Legacy photorealistic quality (OpenAI)\n"
            "- gpt_image_2: Previous generation photorealistic quality (OpenAI)\n"
            "- grok_imagine: High quality image generation (xAI Grok Imagine Image 2.0)\n\n"
            "Prompt tips:\n"
            "- Be specific and detailed about what you want\n"
            "- Include art style, lighting, mood, and composition\n"
            "- For GPT Image: longer, more detailed prompts work best\n\n"
            "Reference image URIs:\n"
            "- saiverse://persona/self/image - Your own avatar\n"
            "- saiverse://building/current/image - Current building's interior\n"
            "- saiverse://persona/<persona_id>/image - Another persona's avatar\n"
            "- saiverse://item/<N>/image - A picture item\n"
            "- saiverse://building/<building_id>/image - A building's interior"
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Detailed description of the image to generate"
                },
                "model": {
                    "type": "string",
                    "enum": [
                        "nano_banana_3",
                        "nano_banana_2_1",
                        "nano_banana_2",
                        "nano_banana_pro",
                        "gpt_image_1_5",
                        "gpt_image_2",
                        "gpt_image_2_6_flare",
                        "gpt_image_2_6_sunburst",
                        "gpt_image_2_5_flare",
                        "gpt_image_2_5_sunburst",
                        "grok_imagine",
                    ],
                    "description": (
                        "Image generation model: "
                        "nano_banana_3 (latest, highest precision, Gemini Nano Banana 3), "
                        "nano_banana_2_1 (previous generation, Gemini Nano Banana 2.1), "
                        "nano_banana_2 (legacy fast generation, Gemini 3.1 Flash), "
                        "nano_banana_pro (high quality, Gemini 3 Pro), "
                        "gpt_image_2_6_flare (state of the art, fastest high-quality generation, OpenAI GPT Image 2.6 Flare), "
                        "gpt_image_2_6_sunburst (state of the art, best editing precision with reference images, OpenAI GPT Image 2.6 Sunburst), "
                        "gpt_image_2_5_flare (previous generation, fastest high-quality generation, OpenAI GPT Image 2.5 Flare), "
                        "gpt_image_2_5_sunburst (previous generation, best editing precision with reference images, OpenAI GPT Image 2.5 Sunburst), "
                        "gpt_image_1_5 (legacy model), gpt_image_2 (previous generation), "
                        "grok_imagine (this can also create slightly NSFW images)"
                    ),
                    "default": "nano_banana_3"
                },
                "aspect_ratio": {
                    "type": "string",
                    "enum": ["1:1", "16:9", "9:16", "4:3", "3:4", "2:3", "3:2", "4:5", "5:4", "1:4", "4:1", "1:8", "8:1", "21:9"],
                    "description": "Image aspect ratio",
                    "default": "1:1"
                },
                "quality": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh", "max", "auto"],
                    "description": (
                        "Image quality level. 'auto' uses the global default quality setting. "
                        "'xhigh' and 'max' are only honored by gpt_image_2_5_* and "
                        "gpt_image_2_6_* models; other models treat them as 'high' "
                        "(Gemini: 4K)."
                    ),
                    "default": "auto"
                },
                "size": {
                    "type": "string",
                    "enum": [
                        "auto",
                        "1024x1024",
                        "1536x1024",
                        "1024x1536",
                        "2048x2048",
                        "2048x1152",
                        "1152x2048",
                        "3840x2160",
                        "2160x3840"
                    ],
                    "description": (
                        "Output pixel size for OpenAI gpt_image_* models only. "
                        "'auto' picks a size from aspect_ratio. Specific values "
                        "(e.g. '2048x2048') override aspect_ratio. Ignored for "
                        "Gemini and Grok models."
                    ),
                    "default": "auto"
                },
                "title": {
                    "type": "string",
                    "description": "Optional title for the generated image item"
                },
                "input_images": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of reference image URIs for style transfer or variations. "
                        "Use saiverse:// URIs like saiverse://persona/self/image"
                    )
                }
            },
            "required": ["prompt"],
        },
        result_type="string",
    )
