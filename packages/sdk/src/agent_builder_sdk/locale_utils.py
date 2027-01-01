# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Locale utilities for agent response localization."""

from typing import Optional

LOCALE_TO_LANGUAGE = {
    "ja": "Japanese",
    "ko": "Korean",
    "zh-CN": "Simplified Chinese",
    "zh-TW": "Traditional Chinese",
    "de": "German",
    "es": "Spanish",
    "fr": "French",
    "id": "Indonesian",
    "it": "Italian",
    "pt-BR": "Brazilian Portuguese",
    "tr": "Turkish",
    "tr-TR": "Turkish",
    "en-GB": "British English",
}


def get_locale_instruction(locale: Optional[str]) -> str:
    """Return a system prompt instruction for the given locale.

    A region without its own entry uses the language's entry: ``ja-JP`` gives Japanese.
    Returns empty string for English, None, or unknown locales. ``zh`` and ``pt`` are unknown
    without a listed region, because they do not say which variant the user reads.
    Agents must explicitly call this method to opt in to locale-aware responses.
    """
    if not locale or not isinstance(locale, str):
        return ""
    if locale == "en" or (locale.startswith("en") and locale not in LOCALE_TO_LANGUAGE):
        return ""
    language = LOCALE_TO_LANGUAGE.get(locale) or LOCALE_TO_LANGUAGE.get(locale.split("-")[0])
    if not language:
        return ""
    return f"Respond to the user in {language}. If the user writes in a different language, follow their lead."
