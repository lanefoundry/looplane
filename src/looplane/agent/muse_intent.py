"""Conservative local routing hints. Neither hint authorizes a tool or reads the workspace."""

import re

_GREETING = re.compile(
    r"hi|hey|hello|good (?:morning|evening)|thanks?|thank you|你好|嗨|哈囉|早安|謝謝|感謝", re.I
)
# Match a whole question about known concepts. Additional clauses require normal routing.
_TOPIC = (
    r"(?:(?:React|JavaScript|TypeScript|Python|Vue|Rust|Go|JS|TS)\s+)?"
    r"(?:React|JavaScript|TypeScript|Python|Vue|Rust|Go|SQL|HTML|CSS|HTTP|HTTPS|REST|"
    r"API|JSON|GraphQL|useMemo|useCallback|useEffect|useState|useRef|hooks?|"
    r"closures?|promises?|async(?:/await)?|await|event loop|generics?|decorators?|"
    r"recursion|dependency injection|unit testing|memoization|garbage collection|"
    r"閉包|遞迴|非同步|事件迴圈|依賴注入|單元測試|泛型|快取|物件導向)"
)
_QUESTION = re.compile(
    rf"(?:please )?(?:what (?:is|are)|explain|how (?:does|do)) (?:an? |the )?{_TOPIC}(?: work)?"
    rf"|(?:請\s*)?(?:解釋|說明|介紹|什麼是)\s*{_TOPIC}(?:\s*的?(?:用法|原理|使用時機|概念))?"
    rf"|{_TOPIC}\s*(?:是什麼|怎麼用|如何使用|有什麼用|何時使用)",
    re.I,
)


def is_conversational(instruction: str) -> bool:
    """Opt out of tools only for a standalone greeting or a recognized general question."""
    text = instruction.strip().rstrip("!?！？。．.").strip()
    if not text or len(text) > 128 or not text.isprintable():
        return False
    return bool(_GREETING.fullmatch(text) or _QUESTION.fullmatch(text))


# No sentence scanning. Only a leading imperative and its direct objects qualify.
_ACTION = re.compile(
    r"(?:(?:please\s+)?(?:read|inspect|review|open|edit|update|modify|fix)\s+"
    r"(?:(?:the\s+)?files?\s+)?|(?:請\s*)?(?:幫我\s*)?(?:先\s*)?"
    r"(?:閱讀|讀取|查看|檢查|修改|更新|修正|修復)\s*(?:檔案\s*)?)",
    re.I,
)
_PATH = re.compile(
    r'(?P<quote>[`"\']?)(?P<path>(?:\./)?(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.'
    r"(?:[cm]?[jt]sx?|py|rs|go|java|kt|rb|php|swift|vue|svelte|css|scss|html|"
    r"md|txt|json|yaml|yml|toml|c|cpp|h|hpp|sql|sh))(?P=quote)"
    r"(?=$|\s|[,。，、！!]|\.(?:\s|$)|的)",
    re.I,
)
_MORE = re.compile(r"(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*[和與及、，]\s*)", re.I)
_UNSAFE = re.compile(
    r"\b(?:not|no|never\s+(?:read|open|edit|access|touch)|except|without|avoid|"
    r"exclude|skip|unless|if|don['’]t|only after|instead of|rather than)\b"
    r"|不|勿|別|禁止|排除|跳過|除非|如果|先問|://|[\\*?？\[\]{}$%]|\.\./",
    re.I,
)
_PRIVATE = re.compile(
    r"env(?:ironment)?\b|secret|password|passwd|credential|token|private|auth|sensitive|"
    r"key|id_rsa|id_ed25519|cookie|session|vault|kubeconfig|netrc|npmrc",
    re.I,
)


def explicit_read_paths(instruction: str) -> tuple[str, ...]:
    """Return at most three explicitly requested source paths for normal read approval."""
    text = instruction.strip()
    action = _ACTION.match(text)
    if not action or len(text) > 4096 or _UNSAFE.search(text):
        return ()
    pos = action.end()
    paths: list[str] = []
    while len(paths) < 3 and (match := _PATH.match(text, pos)):
        path = match["path"].removeprefix("./")
        if len(path) > 240 or _PRIVATE.search(path):
            return ()
        if path not in paths:
            paths.append(path)
        separator = _MORE.match(text, match.end())
        if not separator:
            break
        pos = separator.end()
    return tuple(paths)
