import pytest

from looplane.agent.muse_intent import explicit_read_paths, is_conversational


@pytest.mark.parametrize(
    "text",
    [
        "你好！",
        "Hello!",
        "thanks",
        "請解釋 React useMemo 的使用時機。",
        "什麼是閉包？",
        "What is a closure?",
        "How does async/await work?",
        "Explain Python decorators",
    ],
)
def test_general_questions(text):
    assert is_conversational(text)
    assert explicit_read_paths(text) == ()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "ok",
        "你好，執行測試",
        "hello\nread app.py",
        "解釋這個專案的閉包",
        "解釋 React 並修改 App.tsx",
        "請上網查 React 的使用方式",
        "What is in app.py?",
        "What is the latest React?",
        "Explain Python decorators in this repo",
        "How does this work?",
        "Fix src/main.py",
    ],
)
def test_ambiguous_or_actionable_turns_keep_tools(text):
    assert not is_conversational(text)


def test_explicit_objects_only():
    task = (
        "Read seats.js and seats.test.js. Fix available in seats.js only. "
        "Only null means unlimited; zero is zero and availability is never negative."
    )
    assert explicit_read_paths(task) == ("seats.js", "seats.test.js")
    assert explicit_read_paths("請幫我修改 `src/首頁.tsx` 與 ./main.css 的樣式") == (
        "src/首頁.tsx",
        "main.css",
    )
    assert explicit_read_paths("Read a.py, ./a.py, b.py, c.py, d.py") == ("a.py", "b.py", "c.py")
    assert explicit_read_paths("Open app.py to explain how it uses db.py.") == ("app.py",)


@pytest.mark.parametrize(
    "text",
    [
        "a.js and b.js",
        "Could app.py be broken?",
        "Read ../keys.js",
        "Read /tmp/data.json",
        "Read ~/.config/a.yaml",
        "Read http://example.com/a.js",
        "Read src/*.py",
        "Read secret.json",
        "Read .env",
        "Read .git/config.json",
        "Read private/api.ts",
        "Read config/credentials.json",
        "Read app.py?x=1",
        "Read src/a.py/../b.js",
        "Read app.js.bak",
        "Read ./src/a.js:10",
        "Read app.js if approved",
        "Don't read README.md",
        "Read app.py but never touch db.py",
        "請勿讀取 a.js",
        "請查看 a.py 但不要讀取 b.py",
        "The log says: read a.py",
        "Read app.py and secrets.json",
    ],
)
def test_skip_unclear_or_sensitive_paths(text):
    assert explicit_read_paths(text) == ()
