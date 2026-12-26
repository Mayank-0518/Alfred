"""Fill the translations cache for every template: `uv run python -m scripts.warm_translations`.

Every key x every non-English core language in native script, plus Roman script for Hindi. Rows already
cached are skipped, so it is safe to rerun. Needs SARVAM_API_KEY and DATABASE_URL.
"""

import asyncio
import logging
import time

from app import i18n, sarvam
from app.errors import PermanentError

log = logging.getLogger("warm_translations")
INTERVAL = 1.1  # seconds between translate requests: about 55 a minute, under the 60/min PAYG limit


def throttled(translate: i18n.Translator, interval: float) -> i18n.Translator:
    last = 0.0

    async def call(text: str, lang: str, script: str) -> str:
        nonlocal last
        await asyncio.sleep(max(0.0, last + interval - time.monotonic()))
        last = time.monotonic()
        return await translate(text, lang, script)

    return call


def targets() -> list[tuple[str, str]]:
    langs = [lang for lang in i18n.LANGUAGES if lang != "en-IN"]
    return [(lang, "native") for lang in langs] + [("hi-IN", "Latn")]


async def warm(translate: i18n.Translator = sarvam.translate, interval: float = INTERVAL) -> tuple[int, int]:
    """Returns (stored, failed). Stops at once on a 402 (credits used up)."""
    translate = throttled(translate, interval)
    stored = failed = 0
    for lang, script in targets():
        for key in i18n.TEMPLATES:
            if await i18n.cached_template(key, lang, script) is not None:
                continue
            try:
                text = await i18n.translate_template(key, lang, script, translate)
            except PermanentError:
                raise
            except Exception as e:  # noqa: BLE001 - skip this one; a rerun picks it up
                log.warning("%s %s %s failed: %s", key, lang, script, type(e).__name__)
                failed += 1
                continue
            await i18n.store_template(key, lang, script, text)
            stored += 1
    return stored, failed


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    stored, failed = asyncio.run(warm())
    print(f"stored {stored}, failed {failed}")
