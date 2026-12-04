"""Small, dependency-free readers for AniWorld's current HTML markup."""
import re
from html import unescape


def attributes(tag):
    return {
        key.lower(): unescape(double or single)
        for key, double, single in re.findall(
            r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag
        )
    }


def text(html):
    return " ".join(unescape(re.sub(r"<[^>]*>", "", html or "")).split())


def class_content(html, tag, class_name):
    match = re.search(
        rf"""<{tag}\b[^>]*\sclass=["'][^"']*(?<![\w-]){re.escape(class_name)}(?![\w-])[^"']*["'][^>]*>(.*?)</{tag}>""",
        html or "",
        re.DOTALL,
    )
    return match[1] if match else ""


def language_flags(html):
    """Yield the language flag keys represented by current language chips."""
    for kind, chip in re.findall(
        r"""<span\b[^>]*class=["'][^"']*\blang-chip\s+lang-chip--(dub|sub)\b[^"']*["'][^>]*>(.*?)</span>""",
        html or "",
        re.DOTALL,
    ):
        flag = re.search(r"#icon-flag-(german|english)\b", chip)
        if flag:
            yield ("japanese-" if kind == "sub" else "") + flag[1]
