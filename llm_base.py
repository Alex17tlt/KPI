"""Standalone OpenRouter LLM helper module.

Drop this file into any project and set OPENROUTER_API_KEY in your environment
(or .env file, if python-dotenv is installed). Only hard dependency: `requests`.
`Pillow` is optional (used to resize/compress images before sending or saving).

Quick usage:
    import llm

    text = llm.ask("Summarize this in one sentence: ...")
    data = llm.ask_json("Return {\"sentiment\": \"pos|neg\"} for: ...", required_keys=["sentiment"])
    ok   = llm.is_it("can you ban this account?", "a ban request", majority_vote=True)
    cat  = llm.choose("proxy is dead", ["billing", "proxy", "account"])
    desc = llm.ask_vision("What's in this image?", "screenshot.png")
    img  = llm.generate_image("minimalist blue icon on white background")
"""

from __future__ import annotations

import base64
import io
import json
import os
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from pprint import pprint
from typing import Any

import requests

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


# ── Configuration ────────────────────────────────────────────────────────────

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_IMAGE_URL = "https://openrouter.ai/api/v1/images"

DEFAULT_MODEL = os.getenv("LLM_MODEL_TEXT", "z-ai/glm-5.3")
DEFAULT_VISION_MODEL = os.getenv("LLM_MODEL_VISION", "google/gemini-3.8-flash")
DEFAULT_IMAGE_MODEL = os.getenv("LLM_MODEL_IMAGE", "google/gemini-2.5-flash-image")

LLM_FALLBACK_MODELS: list[str] = [
    "qwen/qwen3.6-plus",
    "qwen/qwen3.7-plus",
    "z-ai/glm-5.2",
]


# ── Core HTTP & retry helpers ────────────────────────────────────────────────

def _headers() -> dict[str, str]:
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError(
            "OPENROUTER_API_KEY is not set. Add it to your environment or .env file."
        )
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _post_bounded(url: str, *, headers: dict, body: str, timeout: float) -> requests.Response:
    """POST and return within `timeout` seconds.

    The timeout passed to requests is only the connect timeout and the gap
    allowed between bytes. DNS lookup sits outside it, and a response that
    trickles resets it, so one call can block forever. The request runs on a
    daemon thread and is abandoned when the clock runs out.
    """
    if timeout <= 0:
        raise requests.Timeout(f"OpenRouter deadline exhausted ({timeout}s)")

    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["resp"] = requests.post(
                url,
                headers=headers,
                data=body,
                timeout=timeout,
            )
        except Exception as e:
            box["err"] = e

    worker = threading.Thread(target=run, name="openrouter-post", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise requests.Timeout(f"OpenRouter did not respond within {timeout}s")
    if "err" in box:
        raise box["err"]
    resp = box.get("resp")
    if resp is None:
        raise requests.Timeout("OpenRouter request ended without a response")
    return resp


def _build_messages(
    prompt: str,
    system: str | None = None,
    image_url: str | None = None,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    if image_url:
        content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    else:
        content = prompt
    messages.append({"role": "user", "content": content})
    return messages


def _normalize_messages(messages: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(messages, str):
        return [{"role": "user", "content": messages}]
    return messages


def call(
    model: str,
    messages: str | list[dict[str, Any]],
    timeout: int = 120,
    enable_reasoning: bool = False,
    fallback_models: list[str] | None = None,
) -> str:
    messages = _normalize_messages(messages)
    models_to_try = [model] + (
        fallback_models if fallback_models is not None else LLM_FALLBACK_MODELS
    )

    last_err: Exception | None = None
    for idx, m in enumerate(models_to_try):
        data: dict[str, Any] = {
            "model": m,
            "messages": messages,
        }

        if enable_reasoning:
            data["reasoning"] = {"effort": "medium", "max_tokens": 2000}

        print(f"\nRequesting OpenRouter (model={m}, attempt {idx + 1}/{len(models_to_try)})...")

        try:
            resp = _post_bounded(
                OPENROUTER_URL,
                headers=_headers(),
                body=json.dumps(data),
                timeout=timeout,
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            if content is not None:
                return content
            print(f"[llm] model {m} returned None content")
        except Exception as e:
            last_err = e
            detail = ""
            resp = getattr(e, "response", None)
            if resp is not None:
                detail = f" | {resp.text[:400]}"
            print(f"[llm] model {m} failed: {e}{detail}")

    raise last_err or RuntimeError(
        f"All models exhausted ({models_to_try}), last error unknown"
    )


def _strip_code_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    return cleaned


def call_json(
    model: str,
    messages: str | list[dict[str, Any]],
    timeout: int = 120,
    retries: int = 4,
    enable_reasoning: bool = False,
    required_keys: list[str] | None = None,
    fallback_models: list[str] | None = None,
) -> Any:
    """Call and parse JSON output. Strips ```json fences and retries on bad JSON."""
    messages = _normalize_messages(messages)
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        raw = call(
            model,
            messages,
            timeout=timeout,
            enable_reasoning=enable_reasoning,
            fallback_models=fallback_models,
        )

        print(f"\nLLM returned raw (attempt {attempt})\n")
        pprint(raw)

        if not raw:
            last_err = ValueError("LLM returned empty response")
            continue

        cleaned = _strip_code_fences(raw)

        # ── 1. syntax check ──────────────────────────────────────────────────
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as e:
            last_err = e
            print(f"[_call_json] decode failed on attempt {attempt}: {e}")
            continue

        # ── 2. structure check ───────────────────────────────────────────────
        if required_keys:
            if not isinstance(parsed, dict):
                last_err = ValueError(
                    f"Expected JSON object with keys {required_keys}, got {type(parsed).__name__}"
                )
                print(f"[_call_json] type validation failed on attempt {attempt}: {last_err}")
                continue
            missing = [k for k in required_keys if k not in parsed]
            if missing:
                last_err = ValueError(
                    f"Response JSON missing required key(s): {missing}. Got: {list(parsed.keys())}"
                )
                print(f"[_call_json] key validation failed on attempt {attempt}: {last_err}")
                continue

        return parsed

    raise last_err or RuntimeError(f"Failed to obtain valid JSON after {retries + 1} attempts")


# ── High-level text helpers ──────────────────────────────────────────────────

def ask(
    prompt: str,
    model: str | None = None,
    system: str | None = None,
    timeout: int = 120,
    enable_reasoning: bool = False,
    fallback_models: list[str] | None = None,
) -> str:
    """Pass a prompt, get a string back."""
    messages = _build_messages(prompt, system=system)
    return call(
        model=model or DEFAULT_MODEL,
        messages=messages,
        timeout=timeout,
        enable_reasoning=enable_reasoning,
        fallback_models=fallback_models,
    )


def ask_json(
    prompt: str,
    model: str | None = None,
    system: str | None = None,
    timeout: int = 120,
    retries: int = 4,
    enable_reasoning: bool = False,
    required_keys: list[str] | None = None,
    fallback_models: list[str] | None = None,
) -> Any:
    """Pass a prompt, get parsed JSON (dict/list) back."""
    messages = _build_messages(prompt, system=system)
    return call_json(
        model=model or DEFAULT_MODEL,
        messages=messages,
        timeout=timeout,
        retries=retries,
        enable_reasoning=enable_reasoning,
        required_keys=required_keys,
        fallback_models=fallback_models,
    )


# ── Yes/no, majority vote & classification helpers ───────────────────────────

def reply_is_yes(result: str) -> bool:
    return bool(result) and "yes" in result.lower()


def _ask_n_times(
    model: str,
    messages: list[dict[str, Any]],
    times: int = 3,
    timeout: int = 120,
    fallback_models: list[str] | None = None,
) -> list[bool]:
    """Call the LLM `times` times sequentially, return the list of yes/no verdicts."""
    verdicts: list[bool] = []
    for i in range(times):
        result = call(
            model=model,
            messages=messages,
            timeout=timeout,
            fallback_models=fallback_models,
        )
        print(f"raw reply ({i + 1}/{times}): {result}")
        verdicts.append(reply_is_yes(result))
    return verdicts


def _ask_n_times_parallel(
    model: str,
    messages: list[dict[str, Any]],
    times: int = 3,
    timeout: int = 120,
    fallback_models: list[str] | None = None,
) -> list[bool]:
    """Call the LLM `times` times in parallel threads, return the list of yes/no verdicts."""
    with ThreadPoolExecutor(max_workers=times) as ex:
        results = list(
            ex.map(
                lambda _: call(
                    model=model,
                    messages=messages,
                    timeout=timeout,
                    fallback_models=fallback_models,
                ),
                range(times),
            )
        )
    for i, result in enumerate(results):
        print(f"raw reply ({i + 1}/{times}): {result}")
    return [reply_is_yes(result) for result in results]


def is_it(
    text: str,
    target: str,
    model: str | None = None,
    majority_vote: bool = False,
    timeout: int = 120,
) -> bool:
    """Ask the LLM whether `text` mentions/indicates `target`. Returns True/False.

    If majority_vote is True, asks 3 times in parallel and returns the majority verdict.
    """
    prompt = f"""Does the following text (language may be non-English) indicate, describe, or partly include: {target}?
Text:
\"\"\"
{text}
\"\"\"
If yes, reply with "Yes". No other commentary. Only "No" or "Yes"."""

    chosen_model = model or DEFAULT_MODEL
    messages = _build_messages(prompt)

    if majority_vote:
        verdicts = _ask_n_times_parallel(chosen_model, messages, timeout=timeout)
        print(f"majority vote: {verdicts}")
        return verdicts.count(True) > verdicts.count(False)

    result = call(model=chosen_model, messages=messages, timeout=timeout)
    print(f"raw reply: {result}")
    return reply_is_yes(result)


def choose(
    text: str,
    options: list[str],
    model: str | None = None,
    timeout: int = 120,
) -> str | None:
    """Pick the ONE option from `options` that best matches `text`, or None."""
    prompt = f"""Pick the ONE option from the list below that the text best matches.
Reply with the option's label ONLY, verbatim, no commentary.

Text:
\"\"\"
{text}
\"\"\"

Options:
{json.dumps(options, ensure_ascii=False)}

If none of the options fits, reply with: none"""

    result = call(
        model=model or DEFAULT_MODEL,
        messages=_build_messages(prompt),
        timeout=timeout,
    )
    print(f"raw reply: {result}")

    if not result:
        return None

    cleaned = result.strip().strip('"').strip("'").lower()
    if cleaned == "none":
        return None

    for opt in options:
        if opt.lower() in cleaned or cleaned in opt.lower():
            return opt

    return None


# ── Image & vision helpers ───────────────────────────────────────────────────

def _to_b64(item: bytes | bytearray | str | Path) -> str:
    """Accept raw image bytes or a filesystem path."""
    if isinstance(item, (bytes, bytearray)):
        return base64.b64encode(item).decode("ascii")
    with open(item, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _png_size(path: str | Path) -> tuple[int, int] | None:
    """Return (width, height) of a PNG without external libs, or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        w, h = struct.unpack(">II", head[16:24])
        return w, h
    except Exception:
        return None


def optimize_image_for_llm(
    source: str | Path | bytes | bytearray,
    max_dim: int = 1280,
    quality: int = 85,
) -> tuple[str, tuple[int, int], tuple[int, int]]:
    """Resize an image (preserving aspect ratio), encode to JPEG, and return
    (data_url, orig_size, new_size) where sizes are (width, height).

    Falls back to a raw PNG data URL if Pillow is unavailable or processing fails.
    """
    try:
        from PIL import Image

        if isinstance(source, (str, Path)):
            im = Image.open(str(source))
        elif isinstance(source, (bytes, bytearray)):
            im = Image.open(io.BytesIO(source))
        else:
            raise TypeError(f"Unsupported source type: {type(source)}")

        orig_w, orig_h = im.size

        if im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", (orig_w, orig_h), (255, 255, 255))
            if im.mode == "P":
                im = im.convert("RGBA")
            mask = im.split()[-1] if im.mode in ("RGBA", "LA") else None
            bg.paste(im, mask=mask)
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        scale = min(1.0, max_dim / max(orig_w, orig_h))
        if scale < 1.0:
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            resample_filter = getattr(
                getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS
            )
            im = im.resize((new_w, new_h), resample=resample_filter)
        else:
            new_w, new_h = orig_w, orig_h

        out = io.BytesIO()
        im.save(out, format="JPEG", quality=quality, optimize=True)
        b64 = base64.b64encode(out.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}", (orig_w, orig_h), (new_w, new_h)

    except Exception as e:
        print(f"[optimize_image_for_llm] fallback due to: {e}")
        try:
            b64 = _to_b64(source)
            return f"data:image/png;base64,{b64}", (0, 0), (0, 0)
        except Exception:
            return "", (0, 0), (0, 0)


def ask_vision(
    prompt: str,
    image: str | Path | bytes | bytearray,
    model: str | None = None,
    system: str | None = None,
    timeout: int = 120,
    optimize: bool = True,
) -> str:
    """Send a prompt + image (path or raw bytes) to a vision model."""
    if optimize:
        data_url, _, _ = optimize_image_for_llm(image)
    else:
        data_url = f"data:image/png;base64,{_to_b64(image)}"
    if not data_url:
        raise ValueError("Failed to encode image for vision request")

    messages = _build_messages(prompt, system=system, image_url=data_url)
    return call(model=model or DEFAULT_VISION_MODEL, messages=messages, timeout=timeout)


def _as_jpeg(blob: bytes, quality: int = 80, max_bytes: int = 400_000) -> bytes:
    """Re-encode image bytes to JPEG under `max_bytes` (requires Pillow)."""
    from PIL import Image

    im = Image.open(io.BytesIO(blob))
    if im.mode != "RGB":
        im = im.convert("RGB")
    q = quality
    data = blob
    while q >= 40:
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=q, optimize=True)
        data = out.getvalue()
        if len(data) <= max_bytes:
            return data
        q -= 10
    return data


def generate_image(
    prompt: str,
    model: str | None = None,
    aspect_ratio: str = "1:1",
    timeout: int = 300,
    retries: int = 3,
    compress_jpeg: bool = True,
) -> bytes:
    """Generate an image via OpenRouter's Image API.

    aspect_ratio: one of "1:1", "16:9", "9:16", "3:2", "2:3", "3:4", "4:3",
    "4:5", "5:4", "21:9". Returns JPEG bytes (or raw bytes if compress_jpeg=False).
    """
    chosen_model = model or DEFAULT_IMAGE_MODEL
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        data = {
            "model": chosen_model,
            "prompt": prompt,
            "n": 1,
            "aspect_ratio": aspect_ratio,
        }
        try:
            print(f"\nRequesting image from OpenRouter (attempt {attempt}, aspect {aspect_ratio})...")
            resp = _post_bounded(
                OPENROUTER_IMAGE_URL,
                headers=_headers(),
                body=json.dumps(data),
                timeout=timeout,
            )
            resp.raise_for_status()
            images = resp.json().get("data") or []
            if not images or not images[0].get("b64_json"):
                last_err = ValueError("image API returned no image data")
                print(f"[generate_image] no image data on attempt {attempt}: {last_err}")
                continue
            raw = base64.b64decode(images[0]["b64_json"])
            if compress_jpeg:
                try:
                    jpeg = _as_jpeg(raw)
                    print(f"[generate_image] {len(raw)} bytes raw -> {len(jpeg)} bytes jpeg")
                    return jpeg
                except ImportError:
                    pass
            return raw
        except (requests.RequestException, ValueError, KeyError) as e:
            last_err = e
            print(f"[generate_image] failed on attempt {attempt}: {e}")
            continue

    raise last_err or RuntimeError(f"Failed to generate image after {retries + 1} attempts")
